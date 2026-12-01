"""Tag tab: PyQt6 port of tag_tui.py's interactive flow (candidate list,
manual entry, confirm-then-write, the batch/per-book series dialogs).
Reuses tag_tui.py's pure helpers and result dataclasses directly --
resolve_series/build_manual_metadata/apply_edits/format_candidate_lines/
CandidateResult/ManualEntryResult/ConfirmResult -- rather than
reimplementing any of that logic; only the *presentation* differs.

The central problem this file solves: Textual's `push_screen_wait()`
(push a screen, `await` until it's dismissed) has no direct PyQt6
equivalent, and the actual tagging work (network calls, pikepdf I/O) must
run off the GUI thread so the window doesn't freeze -- but only the GUI
thread may build/exec a QDialog. TagFlowController (a plain, framework-
agnostic class -- an almost line-for-line port of TagApp's own
orchestration methods from tag_tui.py) runs on a background QThread via
TagWorker. Every place the original does
`await self.push_screen_wait(SomeScreen(...))`, this does a blocking
`self._ask(kind, payload)` call instead:

  1. `_ask()` builds a fresh single-slot `queue.Queue`, calls the
     `notify` callback given to the controller (TagWorker._notify, which
     just emits `dialog_requested`), then blocks the *worker* thread on
     that queue's `.get()`. This part is functionally identical to
     `tag_tui.py`'s Textual version and to this file's own earlier
     Tkinter version -- queue.Queue is still the right primitive for a
     one-shot cross-thread mailbox regardless of which GUI toolkit is
     asking the question.
  2. TagTab's `_on_dialog_requested` slot (connected to `dialog_requested`
     with Qt's default auto/queued cross-thread connection, so it runs on
     the GUI thread no matter which thread emitted the signal) builds the
     matching QDialog subclass and calls `.exec()` -- Qt's own "block
     here (this thread only) until this modal window closes" primitive,
     playing the same role `Toplevel`+`wait_window()` played in the
     Tkinter version. Once the dialog closes, its `.value` attribute is
     read and put on the response queue.
  3. The worker thread's `.get()` unblocks and `_ask()` returns.

This is simpler than the Tkinter version needed to be: Qt's cross-thread
signal delivery replaces both the shared `request_queue` *and* the
`root.after(POLL_MS, ...)` polling loop that used to drain it -- there's
no polling here at all, and (unlike Tkinter, where the main thread's
`_poll()` and window-close handling both raced against an independent
queue) a dialog request can never sit "pending" while the GUI thread does
something else: `.exec()` blocks the entire GUI event loop until that one
dialog closes, so by construction there's nothing else for the GUI thread
to be doing at the same time.
"""

from __future__ import annotations

import contextlib
import queue
import tempfile
import threading
from dataclasses import replace
from pathlib import Path

from PyQt6.QtCore import QObject, Qt, QThread, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QKeySequence, QPixmap, QShortcut
from PyQt6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from back_cover import describe_question, locate_back_cover, move_back_cover, prepare_question
from matcher import extract_product_id, find_candidates, load_known_urls, load_manual_overrides, row_from_match, scan_pdfs
from pdf_writer import backup, label_one, write_metadata
from provenance import ProductMetadata, Source, Status
from renamer import rename_one
from review import ReviewRow
from tag_tui import (
    CandidateResult,
    ConfirmResult,
    ManualEntryResult,
    apply_edits,
    build_manual_metadata,
    describe_write,
    format_candidate_lines,
    resolve_series,
)

from gui_app import (
    PAGE_LABELS_HINT,
    REMOVE_JAVASCRIPT_HINT,
    DRY_RUN_HINT,
    REFRESH_LIBRARY_HINT,
    RENAME_HINT,
    _add_background_picker,
    _add_check,
    _add_convert_images_picker,
    _add_metadata_picker,
    _add_hyperlink_picker,
    _make_description_label,
    _make_log_widget,
    _StyledTextEdit,
    _add_back_cover_picker,
    build_client_safe,
)
from pdf_encryption import remove_encryption
from watermark_removal import describe_detection, detect_watermark, remove_watermark

# ---------------------------------------------------------------------------
# Orchestration -- runs on a background thread. Framework-agnostic (no Qt
# import here at all): it only needs a `notify(kind, payload, response_q)`
# callback and a `log(line)` callback, both supplied by TagWorker below.
# ---------------------------------------------------------------------------


class TagFlowController:
    """Direct port of TagApp's orchestration methods (see tag_tui.py) --
    same control flow, same calls into matcher/pdf_writer/renamer, just
    synchronous (already off the main thread, so no asyncio.to_thread()
    wrapper is needed) and blocking on `_ask()` instead of
    `await push_screen_wait(...)`."""

    def __init__(
        self,
        pdfs: list[Path],
        client,
        manual_overrides: dict,
        known_urls: dict[str, str],
        metadata: str,
        rename: bool,
        root_mode: bool,
        notify,
        log,
        stop_event: threading.Event,
        convert_images: bool = False,
        convert_grayscale: bool = False,
        background_layer: bool = False,
        remove_background: bool = False,
        hyperlink: str | None = None,
        page_labels: bool = False,
        back_cover_to_page_2: bool = False,
        back_cover_to_end: bool = False,
        dry_run: bool = False,
        refresh_library: bool = False,
        remove_javascript: bool = False,
    ):
        self.pdfs = pdfs
        self.refresh_library = refresh_library
        self.dry_run = dry_run
        self.client = client
        self.manual_overrides = manual_overrides
        self.known_urls = known_urls
        self.metadata = metadata
        self.convert_images = convert_images
        self.convert_grayscale = convert_grayscale
        self.background_layer = background_layer
        self.remove_background = remove_background
        self.hyperlink = hyperlink
        self.page_labels = page_labels
        self.remove_javascript = remove_javascript
        self.back_cover_to_page_2 = back_cover_to_page_2
        self.back_cover_to_end = back_cover_to_end
        self.rename = rename
        self.root_mode = root_mode
        self._notify = notify
        self._log_cb = log
        self.stop_event = stop_event
        self.history: list[str] = []

    def _log(self, line: str) -> None:
        self.history.append(line)
        self._log_cb(line)

    def _progress(self, i: int) -> str:
        return f"[{i}/{len(self.pdfs)}]" if self.root_mode else ""

    def _ask(self, kind: str, payload: dict):
        if self.stop_event.is_set():
            return self.quit_result(kind)
        response_q: queue.Queue = queue.Queue(maxsize=1)
        self._notify(kind, payload, response_q)
        return response_q.get()

    @staticmethod
    def quit_result(kind: str):
        return {
            "batch_series": None,
            "series": "",
            "watermark": False,
            "back_cover": False,
            "candidate": CandidateResult(action="quit"),
            "manual_entry": ManualEntryResult(action="cancel"),
            "confirm": ConfirmResult(action="quit"),
        }[kind]

    def run(self) -> None:
        if self.dry_run and not (self.rename or self.page_labels):
            self._log("Dry run: nothing to preview -- turn on Set page labels and/or Rename.")
            return
        if self.refresh_library and self.client is not None:
            # Port of TagApp's: the library listing is cached with no
            # expiry, so this is the only way to see newly bought books.
            self._log_cb("Refreshing your DriveThruRPG library...")
            try:
                self.client.pull_library(refresh=True)
            except Exception as exc:
                # Port of TagApp's: carry on with the cached listing.
                self._log(f"Couldn't refresh your library ({exc}); using the cached copy.")
        default_series: str | None = None
        if self.root_mode and len(self.pdfs) > 1 and self.metadata != "off" and not self.dry_run:
            default_series = self._ask("batch_series", {})

        stopped = False
        for i, path in enumerate(self.pdfs, 1):
            if self.stop_event.is_set():  # the window is closing: no next book
                stopped = True
                break
            if self._process_one(path, self._progress(i), default_series):
                stopped = True
                break

        self._log("Stopped." if stopped or self.stop_event.is_set() else "Run complete.")

    def _remove_encryption(self, path: Path) -> bool:
        """Port of TagApp's: first of all; False means skip the book."""
        result = remove_encryption(path)
        if result.status == "removed":
            self._log(f"Removed encryption from {path.name}")
        elif result.status == "failed":
            # It opens, so the rest can still run on it.
            self._log(f"Couldn't remove encryption from {path.name}: {result.message}")
        elif result.status != "none":
            self._log(f"Skipped {path.name}: {result.message}")
            return False
        return True

    def _maybe_remove_watermark(self, path: Path) -> None:
        """Runs before anything else about `path` -- see tag_tui.py's
        own TagApp._maybe_remove_watermark() for the full reasoning
        (same ordering requirement, same "no separate on/off flag"
        design, ported near-verbatim like the rest of this class)."""
        # Log widget only, not self.history -- progress, not an outcome.
        self._log_cb(f"Checking {path.name} for a watermark...")
        detection = detect_watermark(path)
        if detection is None:
            return
        remove = self._ask("watermark", {"book_title": path.name, "detection": detection})
        if not remove:
            return
        # backup() must run here, before remove_watermark() touches the
        # file -- see tag_tui.py's matching comment for why (write_metadata()'s
        # own backup runs too late to capture the true pre-tagging original
        # otherwise). If the backup itself fails, the watermark is left in
        # place rather than removing it with no backup to fall back to.
        try:
            backup(path)
        except OSError as exc:
            self._log(f"Watermark removal skipped for {path.name}: backup failed: {exc}")
            return
        result = remove_watermark(path, detection.text)
        if result.success:
            self._log(f"Removed watermark from {path.name} ({result.removed} line(s))")
        else:
            self._log(f"Watermark removal failed for {path.name}: {result.message}")

    def _process_one(self, path: Path, progress: str, default_series: str | None) -> bool:
        if self.dry_run:
            # GUI only (the CLI has `rename --dry-run`/`page-labels
            # --dry-run`): what page labels and rename would do to the file
            # as it is now -- no matching, nothing written.
            if self.page_labels:
                label_one(path, dry_run=True, show_ranges=True, log=self._log)
            if self.rename:
                rename_one(path, dry_run=True, log=self._log)
            return False

        if not self._remove_encryption(path):
            return False
        self._maybe_remove_watermark(path)

        if self.metadata == "off":
            # Port of TagApp's: no matching, file steps only, and --rename
            # reads the metadata already in the file.
            self._write_and_maybe_rename(path, ReviewRow(filename=path.name))
            return False

        if path.name in self.manual_overrides:
            return self._confirm_and_write(
                path, progress, self.manual_overrides[path.name],
                header=f"Manual override found for {path.name}:",
                default_series=default_series,
            )

        if path.name in self.known_urls:
            product_id = self.known_urls[path.name]
            meta = self.client.get_product(product_id)
            if meta is not None:
                row = row_from_match(path.name, meta, 100.0, Status.APPROVED)
                series, _ = resolve_series(row.series, default_series)
                row.series = series
                self._log(f"Known URL matched: {meta.title}")
                self._write_and_maybe_rename(path, row)
                return False
            self._log(f"Known URL for {path.name} could not be fetched; falling back to search.")

        candidates = find_candidates(path, self.client)
        result: CandidateResult = self._ask(
            "candidate", {"path": path, "progress": progress, "candidates": candidates}
        )

        if result.action == "quit":
            return True
        if result.action == "skip":
            self._log(f"Skipped: {path.name}")
            return False
        if result.action == "manual":
            return self._manual_entry(path, progress, default_series)

        if result.action == "pick":
            assert result.index is not None
            meta, score = candidates[result.index]
            if meta.source == Source.DTRPG_LIBRARY and not meta.description:
                try:
                    meta = self.client.enrich(meta)
                except Exception as exc:
                    self._log(f"(couldn't fetch full details: {exc}; proceeding with what we have)")
        else:
            assert result.product_id is not None
            meta = self.client.get_product(result.product_id)
            if meta is None:
                self._log(f"Could not fetch product {result.product_id} from DriveThruRPG -- skipping.")
                return False
            score = 100.0

        return self._confirm_and_write(
            path, progress, meta, header=f"About to write: {meta.title}", score=score,
            default_series=default_series,
        )

    def _manual_entry(self, path: Path, progress: str, default_series: str | None) -> bool:
        result: ManualEntryResult = self._ask(
            "manual_entry", {"path": path, "progress": progress, "default_series": default_series}
        )
        if result.action == "cancel":
            self._log(f"Cancelled: {path.name}")
            return False
        assert result.meta is not None
        confirm: ConfirmResult = self._ask(
            "confirm", {"header": f"About to write: {result.meta.title}", "meta": result.meta, "progress": progress}
        )
        if confirm.action == "quit":
            return True
        if confirm.action == "skip":
            self._log("Skipped.")
            return False
        assert confirm.meta is not None
        confirmed_meta = self._maybe_ask_series(confirm.meta)
        row = row_from_match(path.name, confirmed_meta, 100.0, Status.APPROVED)
        self._write_and_maybe_rename(path, row)
        return False

    def _confirm_and_write(
        self,
        path: Path,
        progress: str,
        meta: ProductMetadata,
        header: str,
        score: float = 100.0,
        status: Status = Status.APPROVED,
        default_series: str | None = None,
    ) -> bool:
        series, _ = resolve_series(meta.series, default_series)
        if series != meta.series:
            meta = replace(meta, series=series)
        result: ConfirmResult = self._ask("confirm", {"header": header, "meta": meta, "progress": progress})
        if result.action == "quit":
            return True
        if result.action == "skip":
            self._log("Skipped.")
            return False
        assert result.meta is not None
        confirmed_meta = self._maybe_ask_series(result.meta)
        row = row_from_match(path.name, confirmed_meta, score, status)
        self._write_and_maybe_rename(path, row)
        return False

    def _maybe_ask_series(self, meta: ProductMetadata) -> ProductMetadata:
        if meta.series:
            return meta
        series = self._ask("series", {"book_title": meta.title})
        return replace(meta, series=series) if series else meta

    def _maybe_move_back_cover(self, path: Path) -> bool:
        """Port of TagApp._maybe_move_back_cover() -- see it for why this
        lives in tag rather than write_metadata()."""
        if not (self.back_cover_to_page_2 or self.back_cover_to_end):
            return False
        to = "page-2" if self.back_cover_to_page_2 else "end"
        self._log_cb(f"Looking for the back cover of {path.name}...")
        location = locate_back_cover(path, to)
        index, reason = location.index, location.reason
        if index is None and location.candidate is not None:
            # No thumbnails rather than a failed run when the temp folder
            # can't be created (full disk).
            try:
                thumbnails = tempfile.TemporaryDirectory(prefix="dtrpg-back-cover-")
            except OSError:
                thumbnails = contextlib.nullcontext(None)
            with thumbnails as tmp:
                question = prepare_question(path, location, to, Path(tmp) if tmp else None)
                confirmed = self._ask("back_cover", {"book_title": path.name, "question": question})
            if not confirmed:
                self._log(f"Back cover not moved for {path.name} (PDF page {question.page_index + 1} isn't the back cover)")
                return False
            index, reason = question.page_index, "confirmed by you"
        if index is None:
            self._log(f"Back cover not moved for {path.name}: {reason}")
            return False
        try:
            backup(path)
        except OSError as exc:
            self._log(f"Back cover not moved for {path.name}: backup failed: {exc}")
            return False
        result = move_back_cover(path, to, index, reason)
        self._log(f"{path.name}: {result.message}" if result.moved else f"Back cover not moved for {path.name}: {result.message}")
        # Page labels need to know: a cover with no barcode, confirmed by
        # hand, is invisible to their own barcode check.
        return to == "page-2" and (result.moved or index == 1)

    def _write_and_maybe_rename(self, path: Path, row: ReviewRow) -> None:
        # This controller already runs entirely on its own single worker
        # thread (no further threading inside write_metadata()), and
        # self._log() only appends to a plain list and calls a plain
        # callback (TagWorker._log, which just emits a Qt signal -- safe
        # from any thread) -- safe to call directly here with no
        # marshaling back to the GUI thread.
        back_cover_second = self._maybe_move_back_cover(path)
        result = write_metadata(
            path, row, metadata=self.metadata, convert_images=self.convert_images,
            convert_grayscale=self.convert_grayscale,
            background_layer=self.background_layer, remove_background=self.remove_background,
            hyperlink=self.hyperlink,
            page_labels=self.page_labels, back_cover_second=back_cover_second, log=self._log,
            remove_javascript=self.remove_javascript,
        )
        self._log(describe_write(path, result, self.metadata))
        if result.success and self.rename:
            rename_one(path, log=self._log, title=row.matched_title, series=row.series)


class TagWorker(QObject):
    """Lives on a background QThread; runs TagFlowController.run() there.
    `dialog_requested` carries a fresh single-slot queue.Queue per
    request -- TagFlowController._ask() blocks on that queue's .get() (a
    worker-thread concern, unaffected by which thread eventually answers
    it); this signal only handles the *notification* step, crossing from
    the worker thread to whichever thread the connected slot's receiver
    lives on (TagTab, on the GUI thread) via Qt's automatic queued
    cross-thread signal delivery -- emitting a signal is safe from any
    thread, unlike calling a GUI-thread object's methods directly."""

    dialog_requested = pyqtSignal(str, dict, object)
    log_line = pyqtSignal(str)
    finished = pyqtSignal()

    def __init__(
        self, pdfs, client, manual_overrides, known_urls,
        metadata, rename, root_mode, stop_event, convert_images=False,
        convert_grayscale=False,
        background_layer=False, remove_background=False,
        hyperlink=None, page_labels=False,
        back_cover_to_page_2=False, back_cover_to_end=False, dry_run=False,
        refresh_library=False, remove_javascript=False,
    ):
        super().__init__()
        self.controller = TagFlowController(
            pdfs=pdfs, client=client, manual_overrides=manual_overrides, known_urls=known_urls,
            metadata=metadata, rename=rename, root_mode=root_mode,
            notify=self._notify, log=self._log, stop_event=stop_event, convert_images=convert_images,
            convert_grayscale=convert_grayscale,
            background_layer=background_layer, remove_background=remove_background,
            hyperlink=hyperlink,
            page_labels=page_labels,
            back_cover_to_page_2=back_cover_to_page_2, back_cover_to_end=back_cover_to_end,
            dry_run=dry_run, refresh_library=refresh_library,
            remove_javascript=remove_javascript,
        )

    def _notify(self, kind: str, payload: dict, response_q: "queue.Queue") -> None:
        self.dialog_requested.emit(kind, payload, response_q)

    def _log(self, line: str) -> None:
        self.log_line.emit(line)

    def run(self) -> None:
        # A PyQt6 slot running on a QThread has no default exception
        # handler -- an uncaught exception here (a network error, a bad
        # write, anything _process_one/_write_and_maybe_rename don't
        # already catch) crashes the whole application (verified: SIGABRT,
        # not a Python traceback the GUI could recover from), taking down
        # a run the user might be halfway through with no chance to save
        # partial progress. Caught and logged the same way every other
        # step in this pipeline degrades instead of crashing.
        try:
            self.controller.run()
        except Exception as exc:
            self._log(f"ERROR: {exc}")
        self.finished.emit()


# ---------------------------------------------------------------------------
# Dialogs -- built and .exec()'d on the GUI thread only, one class per
# TagApp screen. Each exposes a `.value` attribute (deliberately not named
# `.result` -- QDialog already has a built-in `.result()` method returning
# its Accepted/Rejected exec() code, which this isn't) holding the typed
# result the caller reads once `.exec()` returns.
# ---------------------------------------------------------------------------


def _plain_label(text: str) -> QLabel:
    """A QLabel that can never render its text as rich text/HTML,
    regardless of content. A bare QLabel(text) defaults to
    Qt::AutoText, which auto-detects and renders anything that looks
    like markup -- and title/authors here can come straight from
    DriveThruRPG's *public* catalog (anyone can list a product there,
    same attacker-reachable-content reasoning as the CSV-injection fix
    in review.py), so a crafted title/author string could otherwise
    inject formatting, fake links, or altered-looking text into a
    screen whose whole purpose is showing the user exactly what's
    about to be written. Security-audit finding, not something a user
    reported."""
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


class BatchSeriesDialog(QDialog):
    def __init__(self, parent, payload: dict):
        super().__init__(parent)
        self.setWindowTitle("Series for this batch")
        self.value: str | None = None

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Series name for this batch:"))
        layout.addWidget(QLabel("Leave blank if all books are not in the same series."))
        self.edit = QLineEdit()
        self.edit.returnPressed.connect(self._submit)
        layout.addWidget(self.edit)
        button = QPushButton("Continue")
        button.clicked.connect(self._submit)
        layout.addWidget(button)
        self.edit.setFocus()

    def _submit(self) -> None:
        self.value = self.edit.text().strip() or None
        self.accept()

    def reject(self) -> None:
        # No real "cancel" state for this dialog -- window-close/Escape
        # still submits whatever's currently typed, matching the original
        # Tkinter version's WM_DELETE_WINDOW-→submit behavior.
        self.value = self.edit.text().strip() or None
        super().reject()


class SeriesDialog(QDialog):
    def __init__(self, parent, payload: dict):
        super().__init__(parent)
        book_title = payload["book_title"]
        self.setWindowTitle("Series")
        self.value: str = ""

        layout = QVBoxLayout(self)
        layout.addWidget(_plain_label(f"Series for {book_title}:"))
        layout.addWidget(QLabel("Leave blank for no series."))
        self.edit = QLineEdit()
        self.edit.returnPressed.connect(self._submit)
        layout.addWidget(self.edit)
        button = QPushButton("Continue")
        button.clicked.connect(self._submit)
        layout.addWidget(button)
        self.edit.setFocus()

    def _submit(self) -> None:
        self.value = self.edit.text().strip()
        self.accept()

    def reject(self) -> None:
        self.value = self.edit.text().strip()
        super().reject()


class BackCoverDialog(QDialog):
    """Asked only when a back-cover move is on and no barcode was found
    (see tag_tui.py's BackCoverModal): shows the front cover and the
    candidate page side by side. Closing the window means "no"."""

    THUMB_HEIGHT = 360

    def __init__(self, parent, payload: dict):
        super().__init__(parent)
        question = payload["question"]
        self.setWindowTitle("Back cover?")
        self.value: bool = False

        layout = QVBoxLayout(self)
        for line in describe_question(payload["book_title"], question):
            layout.addWidget(_plain_label(line))
        pictures = QHBoxLayout()
        for caption, png in (("Front cover (PDF page 1)", question.front_png),
                             (f"PDF page {question.page_index + 1}", question.candidate_png)):
            column = QVBoxLayout()
            image = QLabel()
            pixmap = QPixmap(str(png)) if png is not None else QPixmap()
            if pixmap.isNull():
                image.setText("(couldn't show this page)")
            else:
                image.setPixmap(pixmap.scaledToHeight(self.THUMB_HEIGHT, Qt.TransformationMode.SmoothTransformation))
            column.addWidget(image)
            column.addWidget(_plain_label(caption))
            pictures.addLayout(column)
        layout.addLayout(pictures)

        buttons = QHBoxLayout()
        self.yes_button = QPushButton("Yes, move it")
        self.yes_button.clicked.connect(self._yes)
        buttons.addWidget(self.yes_button)
        self.no_button = QPushButton("No, leave it")
        self.no_button.setDefault(True)
        self.no_button.clicked.connect(self.reject)
        buttons.addWidget(self.no_button)
        layout.addLayout(buttons)

    def _yes(self) -> None:
        self.value = True
        self.accept()


class WatermarkDialog(QDialog):
    """Yes/No only, no text entry -- detect_watermark() already found
    the one candidate this asks about (see tag_tui.py's WatermarkModal,
    this dialog's TUI counterpart, for the full reasoning). Closing the
    window (reject()) leaves `value` at its default of False -- same
    "leave it" safe default as SeriesDialog's own reject() falls back to
    whatever's already in the text field, just here there's no field to
    fall back to."""

    def __init__(self, parent, payload: dict):
        super().__init__(parent)
        book_title = payload["book_title"]
        detection = payload["detection"]
        self.setWindowTitle("Possible watermark")
        self.value: bool = False

        layout = QVBoxLayout(self)
        for line in describe_detection(book_title, detection):
            layout.addWidget(_plain_label(line))
        buttons = QHBoxLayout()
        self.remove_button = QPushButton("Remove it")
        self.remove_button.setDefault(True)
        self.remove_button.clicked.connect(self._remove)
        buttons.addWidget(self.remove_button)
        self.leave_button = QPushButton("Leave it")
        self.leave_button.clicked.connect(self.reject)
        buttons.addWidget(self.leave_button)
        layout.addLayout(buttons)

    def _remove(self) -> None:
        self.value = True
        self.accept()


class CandidateDialog(QDialog):
    def __init__(self, parent, payload: dict):
        super().__init__(parent)
        path: Path = payload["path"]
        progress: str = payload["progress"]
        self.candidates: list[tuple[ProductMetadata, float]] = payload["candidates"]
        self.setWindowTitle(f"{progress} Candidates for {path.name}".strip())
        self.resize(620, 460)
        self.value: CandidateResult = CandidateResult(action="skip")

        layout = QVBoxLayout(self)
        self.list_widget: QListWidget | None = None
        if self.candidates:
            layout.addWidget(_plain_label(f"{progress} Choose a Book from the List Provided ({path.name}):".strip()))
            self.list_widget = QListWidget()
            for meta, score in self.candidates:
                self.list_widget.addItem(format_candidate_lines(meta, score).splitlines()[0])
            self.list_widget.setCurrentRow(0)
            self.list_widget.itemDoubleClicked.connect(lambda _item: self._pick())
            layout.addWidget(self.list_widget, 1)
        else:
            layout.addWidget(_plain_label(f"{progress} No candidates found for {path.name}.".strip()))

        buttons = QHBoxLayout()
        self.pick_button: QPushButton | None = None
        if self.list_widget is not None:
            self.pick_button = QPushButton("Pick")
            self.pick_button.clicked.connect(self._pick)
            buttons.addWidget(self.pick_button)
        self.manual_button = QPushButton("Manual entry")
        self.manual_button.clicked.connect(self._manual)
        buttons.addWidget(self.manual_button)
        self.skip_button = QPushButton("Skip (Esc)")
        self.skip_button.clicked.connect(self._skip)
        buttons.addWidget(self.skip_button)
        self.quit_button = QPushButton("Quit")
        self.quit_button.clicked.connect(self._quit)
        buttons.addWidget(self.quit_button)
        layout.addLayout(buttons)

        separator = QFrame()
        separator.setFrameShape(QFrame.Shape.HLine)
        separator.setFrameShadow(QFrame.Shadow.Sunken)
        layout.addWidget(separator)

        or_label = QLabel("–OR–")
        or_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        or_label.setStyleSheet("font-weight: bold;")
        layout.addWidget(or_label)

        layout.addWidget(QLabel("Paste a DriveThruRPG URL, or type id:PRODUCT_ID:"))
        url_row = QHBoxLayout()
        self.url_edit = QLineEdit()
        self.url_edit.returnPressed.connect(self._submit_url)
        url_row.addWidget(self.url_edit, 1)
        use_url_button = QPushButton("Use URL")
        use_url_button.clicked.connect(self._submit_url)
        url_row.addWidget(use_url_button)
        layout.addLayout(url_row)

        if self.list_widget is not None:
            self.list_widget.setFocus()
        else:
            self.url_edit.setFocus()

    def _pick(self) -> None:
        if self.list_widget is None:
            return
        row = self.list_widget.currentRow()
        if row < 0:
            return
        self.value = CandidateResult(action="pick", index=row)
        self.accept()

    def _submit_url(self) -> None:
        text = self.url_edit.text().strip()
        if not text:
            return
        product_id = extract_product_id(text)
        if product_id:
            self.value = CandidateResult(action="url", product_id=product_id)
            self.accept()
        else:
            QMessageBox.critical(self, "Candidates", "Could not parse a product ID/URL from that.")

    def _manual(self) -> None:
        self.value = CandidateResult(action="manual")
        self.accept()

    def _skip(self) -> None:
        self.value = CandidateResult(action="skip")
        self.accept()

    def _quit(self) -> None:
        self.value = CandidateResult(action="quit")
        self.accept()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        # Escape means Skip; window-close (the OS close button, handled
        # by reject() below since it's never intercepted here) means
        # Quit -- these are distinct outcomes today and must stay
        # distinct, matching the original Tkinter version's Escape-vs-
        # WM_DELETE_WINDOW split.
        if event.key() == Qt.Key.Key_Escape:
            self._skip()
            return
        super().keyPressEvent(event)

    def reject(self) -> None:
        self.value = CandidateResult(action="quit")
        super().reject()


class ManualEntryDialog(QDialog):
    def __init__(self, parent, payload: dict):
        super().__init__(parent)
        path: Path = payload["path"]
        progress: str = payload["progress"]
        self.default_series: str | None = payload["default_series"]
        self.setWindowTitle(f"Manual entry -- {path.name}")
        self.resize(540, 560)
        self.value: ManualEntryResult = ManualEntryResult(action="cancel")

        layout = QVBoxLayout(self)
        layout.addWidget(_plain_label(f"{progress} Enter metadata for {path.name}".strip()))

        form = QFormLayout()
        # QFormLayout's default field growth policy sizes each field to its
        # own size hint -- QLineEdit's is a fixed-ish default width, while
        # QPlainTextEdit's is Expanding, so Description ended up visibly
        # wider than every other field. This makes every field grow to
        # fill the same column width instead.
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.title_edit = QLineEdit()
        form.addRow("Title (required):", self.title_edit)
        self.publisher_edit = QLineEdit()
        form.addRow("Publisher:", self.publisher_edit)

        self.series_edit: QLineEdit | None = None
        if self.default_series is not None:
            form.addRow("Series (locked to this batch's answer):", QLabel(self.default_series or "(blank)"))
        else:
            self.series_edit = QLineEdit()
            form.addRow("Series:", self.series_edit)

        self.series_index_edit = QLineEdit()
        form.addRow("Series index:", self.series_index_edit)

        self.description_edit = _StyledTextEdit()
        self.description_edit.setFixedHeight(120)
        form.addRow("Description:", self.description_edit)

        self.tags_edit = QLineEdit()
        form.addRow("Tags, semicolon-separated:", self.tags_edit)
        self.isbn_edit = QLineEdit()
        form.addRow("ISBN:", self.isbn_edit)
        self.product_url_edit = QLineEdit()
        form.addRow("Product URL (for your own reference):", self.product_url_edit)
        layout.addLayout(form)

        buttons = QHBoxLayout()
        self.submit_button = QPushButton("Submit (ctrl+s)")
        self.submit_button.clicked.connect(self._submit)
        buttons.addWidget(self.submit_button)
        self.cancel_button = QPushButton("Cancel (Esc)")
        self.cancel_button.clicked.connect(self.reject)
        buttons.addWidget(self.cancel_button)
        layout.addLayout(buttons)

        # Control-s bound directly (not a global letter mnemonic) -- Qt
        # shortcuts are scoped to the widget/window they're attached to,
        # unlike Tkinter's Toplevel-level key bindings, which the original
        # version had to avoid for single letters specifically because
        # they *also* fired while a plain Entry had focus and was
        # receiving that same keystroke as typed text. That hazard has no
        # Qt equivalent; kept Ctrl+S/Escape-only anyway, matching the
        # original UX rather than introducing new mnemonics just because
        # Qt would allow them safely.
        QShortcut(QKeySequence("Ctrl+S"), self, activated=self._submit)
        self.title_edit.setFocus()

    def _submit(self) -> None:
        series_value = self.default_series if self.default_series is not None else self.series_edit.text()
        meta = build_manual_metadata(
            title=self.title_edit.text(),
            publisher=self.publisher_edit.text(),
            series=series_value,
            series_index=self.series_index_edit.text(),
            description=self.description_edit.toPlainText(),
            tags_raw=self.tags_edit.text(),
            isbn=self.isbn_edit.text(),
            product_url=self.product_url_edit.text(),
        )
        if meta is None:
            QMessageBox.critical(self, "Manual entry", "Title is required.")
            self.title_edit.setFocus()
            return
        self.value = ManualEntryResult(action="submit", meta=meta)
        self.accept()

    def reject(self) -> None:
        self.value = ManualEntryResult(action="cancel")
        super().reject()


class ConfirmDialog(QDialog):
    def __init__(self, parent, payload: dict):
        super().__init__(parent)
        header: str = payload["header"]
        meta: ProductMetadata = payload["meta"]
        progress: str = payload["progress"]
        self.meta = meta
        self.setWindowTitle("Confirm")
        self.resize(560, 580)
        self.value: ConfirmResult = ConfirmResult(action="skip")

        layout = QVBoxLayout(self)
        layout.addWidget(_plain_label(f"{progress} {header}".strip()))
        if meta.authors:
            layout.addWidget(_plain_label(f"authors: {meta.authors_str()}"))
        source_value = meta.source.value if hasattr(meta.source, "value") else meta.source
        layout.addWidget(QLabel(f"source: {source_value}"))

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.title_edit = QLineEdit(meta.title)
        form.addRow("Title (required):", self.title_edit)
        self.publisher_edit = QLineEdit(meta.publisher)
        form.addRow("Publisher:", self.publisher_edit)
        self.series_edit = QLineEdit(meta.series)
        form.addRow("Series:", self.series_edit)
        self.series_index_edit = QLineEdit(meta.series_index)
        form.addRow("Series index:", self.series_index_edit)

        self.description_edit = _StyledTextEdit()
        self.description_edit.setPlainText(meta.description)
        self.description_edit.setFixedHeight(120)
        form.addRow("Description:", self.description_edit)

        self.tags_edit = QLineEdit(meta.tags_str())
        form.addRow("Tags, semicolon-separated:", self.tags_edit)
        self.isbn_edit = QLineEdit(meta.isbn)
        form.addRow("ISBN:", self.isbn_edit)
        self.product_url_edit = QLineEdit(meta.product_url)
        form.addRow("Product URL:", self.product_url_edit)
        layout.addLayout(form)

        buttons = QHBoxLayout()
        self.confirm_button = QPushButton("Confirm (ctrl+s)")
        self.confirm_button.setDefault(True)
        self.confirm_button.clicked.connect(self._confirm)
        buttons.addWidget(self.confirm_button)
        skip_button = QPushButton("Skip (Esc)")
        skip_button.clicked.connect(self._skip)
        buttons.addWidget(skip_button)
        quit_button = QPushButton("Quit")
        quit_button.clicked.connect(self._quit)
        buttons.addWidget(quit_button)
        layout.addLayout(buttons)

        QShortcut(QKeySequence("Ctrl+S"), self, activated=self._confirm)
        self.confirm_button.setFocus()

    def _confirm(self) -> None:
        edited = apply_edits(
            self.meta,
            title=self.title_edit.text(),
            publisher=self.publisher_edit.text(),
            series=self.series_edit.text(),
            series_index=self.series_index_edit.text(),
            description=self.description_edit.toPlainText(),
            tags_raw=self.tags_edit.text(),
            isbn=self.isbn_edit.text(),
            product_url=self.product_url_edit.text(),
        )
        if edited is None:
            QMessageBox.critical(self, "Confirm", "Title is required.")
            self.title_edit.setFocus()
            return
        self.value = ConfirmResult(action="confirm", meta=edited)
        self.accept()

    def _skip(self) -> None:
        self.value = ConfirmResult(action="skip")
        self.accept()

    def _quit(self) -> None:
        self.value = ConfirmResult(action="quit")
        self.accept()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        # Same Escape-means-Skip / window-close-means-Quit split as
        # CandidateDialog -- see its keyPressEvent for the full rationale.
        if event.key() == Qt.Key.Key_Escape:
            self._skip()
            return
        super().keyPressEvent(event)

    def reject(self) -> None:
        self.value = ConfirmResult(action="quit")
        super().reject()


_DIALOG_CLASSES = {
    "batch_series": BatchSeriesDialog,
    "candidate": CandidateDialog,
    "manual_entry": ManualEntryDialog,
    "confirm": ConfirmDialog,
    "series": SeriesDialog,
    "watermark": WatermarkDialog,
    "back_cover": BackCoverDialog,
}


# ---------------------------------------------------------------------------
# The Tag tab itself
# ---------------------------------------------------------------------------


class TagTab(QWidget):
    def __init__(self, config: dict):
        super().__init__()
        self.config_ = config

        layout = QVBoxLayout(self)
        layout.addWidget(_make_description_label(
            "Match and tag PDF(s) interactively -- choose a book from the list provided, enter "
            "metadata by hand, or paste a known URL, then confirm each one before it's written. "
            "Works on a single file or every PDF in a folder. With "
            "Metadata tagging off, nothing is matched: only the options you pick run -- e.g. just "
            "Rename or Set page labels on files that are already tagged."
        ))

        mode_row = QHBoxLayout()
        self.file_radio = QRadioButton("Single file")
        self.root_radio = QRadioButton("Whole folder")
        self.root_radio.setChecked(True)
        self.mode_group = QButtonGroup(self)
        self.mode_group.addButton(self.file_radio)
        self.mode_group.addButton(self.root_radio)
        mode_row.addWidget(self.file_radio)
        mode_row.addWidget(self.root_radio)
        mode_row.addStretch(1)
        layout.addLayout(mode_row)

        path_row = QHBoxLayout()
        self.path_edit = QLineEdit(config.get("root", ""))
        path_row.addWidget(self.path_edit, 1)
        browse_button = QPushButton("Browse...")
        browse_button.clicked.connect(self._browse)
        path_row.addWidget(browse_button)
        layout.addLayout(path_row)

        self.metadata_combo = _add_metadata_picker(layout)

        self.convert_combo = _add_convert_images_picker(layout)

        self.hyperlink_combo = _add_hyperlink_picker(layout)

        self.background_combo = _add_background_picker(layout)

        self.back_cover_combo = _add_back_cover_picker(layout)

        self.page_labels_check = _add_check(layout, "Set page labels (--page-labels)", PAGE_LABELS_HINT)
        self.remove_javascript_check = _add_check(
            layout, "Remove JavaScript (--remove-javascript)", REMOVE_JAVASCRIPT_HINT)
        self.rename_check = _add_check(layout, "Rename (--rename)", RENAME_HINT)
        self.refresh_check = _add_check(layout, "Refresh library (--refresh-library)", REFRESH_LIBRARY_HINT)
        self.dry_run_check = _add_check(layout, "Dry run", DRY_RUN_HINT)

        self.start_button = QPushButton("Start")
        self.start_button.clicked.connect(self._start)
        layout.addWidget(self.start_button, alignment=Qt.AlignmentFlag.AlignLeft)

        self.log_widget = _make_log_widget()
        layout.addWidget(self.log_widget, 1)

        self.stop_event = threading.Event()
        self.close_when_done = False
        self._thread: QThread | None = None
        self._worker: TagWorker | None = None

    def _browse(self) -> None:
        if self.file_radio.isChecked():
            p, _ = QFileDialog.getOpenFileName(self, "Select PDF", "", "PDF files (*.pdf)")
        else:
            p = QFileDialog.getExistingDirectory(self, "Root folder", self.path_edit.text() or ".")
        if p:
            self.path_edit.setText(p)

    def _log_line(self, line: str) -> None:
        self.log_widget.appendPlainText(line)

    def _start(self) -> None:
        if self._thread is not None and self._thread.isRunning():
            return
        path_str = self.path_edit.text().strip()
        if not path_str:
            QMessageBox.critical(self, "Tag", "No file/folder given.")
            return

        root_mode = self.root_radio.isChecked()
        if root_mode:
            root = Path(path_str)
            pdfs = scan_pdfs(root)
            if not pdfs:
                QMessageBox.critical(self, "Tag", f"No PDFs found under {root}")
                return
            known_urls = load_known_urls(root)
        else:
            path = Path(path_str)
            if not path.exists():
                QMessageBox.critical(self, "Tag", f"File not found: {path}")
                return
            if path.suffix.lower() != ".pdf":
                QMessageBox.critical(self, "Tag", f"Not a PDF: {path}")
                return
            pdfs = [path]
            known_urls = load_known_urls(path.parent)

        dry_run = self.dry_run_check.isChecked()
        metadata = self.metadata_combo.currentData()
        client = None
        if metadata != "off" and not dry_run:  # nothing is matched otherwise
            try:
                client = build_client_safe(self.config_)
            except RuntimeError as exc:
                QMessageBox.critical(self, "Tag", str(exc))
                return

        manual_overrides_path = Path(self.config_.get("manual_overrides", "data/manual_overrides.yaml"))
        manual_overrides = load_manual_overrides(manual_overrides_path)

        self.stop_event = threading.Event()
        self._thread = QThread()
        self._worker = TagWorker(
            pdfs=pdfs, client=client, manual_overrides=manual_overrides, known_urls=known_urls,
            metadata=metadata, dry_run=dry_run,
            refresh_library=self.refresh_check.isChecked(),
            rename=self.rename_check.isChecked(), root_mode=root_mode, stop_event=self.stop_event,
            convert_images=self.convert_combo.currentData() == "rgb",
            convert_grayscale=self.convert_combo.currentData() == "grayscale",
            background_layer=self.background_combo.currentData() == "layer",
            remove_background=self.background_combo.currentData() == "remove",
            hyperlink=self.hyperlink_combo.currentData(),
            page_labels=self.page_labels_check.isChecked(),
            remove_javascript=self.remove_javascript_check.isChecked(),
            back_cover_to_page_2=self.back_cover_combo.currentData() == "page-2",
            back_cover_to_end=self.back_cover_combo.currentData() == "end",
        )
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.log_line.connect(self._log_line)
        self._worker.dialog_requested.connect(self._on_dialog_requested)
        self._worker.finished.connect(self._on_run_finished)

        self.start_button.setEnabled(False)
        self._thread.start()

    @pyqtSlot(str, dict, object)
    def _on_dialog_requested(self, kind: str, payload: dict, response_q) -> None:
        # A request already queued when the window was closed: answer it
        # the way _ask() answers one made after, not with a dialog.
        if self.stop_event.is_set():
            response_q.put(TagFlowController.quit_result(kind))
            return
        dialog = _DIALOG_CLASSES[kind](self, payload)
        dialog.exec()
        response_q.put(dialog.value)

    def _on_run_finished(self) -> None:
        if self._thread is not None:
            self._thread.quit()
            self._thread.wait()
        self._thread = None
        self._worker = None
        self.start_button.setEnabled(True)
        if self.close_when_done:
            self.window().close()

    def stop(self) -> bool:
        """Called when the whole GUI window is closing. Returns True if it
        can close now, or False while a run is still going -- the caller
        must then keep the window open: destroying a QThread whose worker
        is still in run() aborts the whole process, and the worker can't be
        interrupted mid-call (network or pikepdf I/O, where a cut-off
        metadata save could also damage the book). Instead stop_event is
        set, so the worker answers any next dialog with "quit" and doesn't
        start another book, and the window closes itself when the current
        book is done (`close_when_done`, see _on_run_finished)."""
        self.stop_event.set()
        if self._thread is None or not self._thread.isRunning():
            return True
        if not self.close_when_done:
            self.close_when_done = True
            self._log_line("Closing: finishing the current book first...")
        return False
