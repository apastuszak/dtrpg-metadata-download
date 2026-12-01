"""Textual TUI for `tag`'s interactive flow.

Presentation-layer replacement for the old print()/input()-based
_tag_one()/_manual_entry_flow()/_prompt_manual_metadata() functions that
used to live in dtrpg-metadata-download.py -- built specifically so
manual metadata entry can use a real multi-line TextArea for Description,
which input() can't do. Everything else about the matching/writing/
renaming pipeline is untouched: this module only calls into
matcher.find_candidates()/row_from_match()/extract_product_id(),
pdf_writer.write_metadata(), and renamer.rename_one() --
the exact same functions the old code called, with the exact same
ProductMetadata/ReviewRow objects. rename/page-labels are not
interactive and have no TUI involvement at all.

Screens replace print()/input() calls one for one:
    BatchSeriesModal  <- cmd_tag()'s "same series for the whole batch?"
    SeriesModal       <- _prompt_series()'s per-book "Series (blank=none):"
                         ask, shown after ConfirmScreen closes, only if
                         the confirmed metadata's series is still blank
    CandidateScreen   <- _tag_one()'s candidate list + choice prompt
    ManualEntryScreen <- _prompt_manual_metadata()'s field-by-field prompts
    ConfirmScreen     <- the "About to write: X" / "Proceed? [y/N/q]" step,
                         shared by every path exactly as the old code
                         shared write_metadata()+_prompt_series() calls;
                         now a full editable form of every field about
                         to be written, not just series

Orchestration is one linear coroutine (TagApp._run_flow, run as a
Textual worker) that `await self.push_screen_wait(...)`s through each
file in turn -- a direct async translation of the old cmd_tag()/
_tag_one() control flow, not a message-passing state machine, which
made it far easier to verify against the original logic line by line.

Outcome lines ("Wrote metadata to X", "Renamed: X -> Y", "Skipped.",
etc.) are shown as toast notifications (self.notify) rather than a
persistent on-screen log -- Textual's screen stack fully occludes
whatever's beneath a pushed screen, so a permanently-visible sidebar
would fight the framework rather than use it. Every outcome line is
also appended to self.history (a plain list) for tests to inspect and
for the final summary. The app quits itself the moment the run (or a
mid-batch quit) is done -- no "press q to exit" screen -- and the same
history is handed to App.exit(message=...), which Textual prints to
the real terminal after it's torn down the alternate screen, not
inside the TUI itself.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Footer, Header, Input, Label, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from back_cover import BackCoverQuestion, describe_question, locate_back_cover, move_back_cover, prepare_question
from dtrpg_client import DtrpgClient
from matcher import extract_product_id, find_candidates, row_from_match
from pdf_writer import backup, write_metadata
from provenance import ProductMetadata, Source, Status
from renamer import rename_one
from review import ReviewRow
from pdf_encryption import remove_encryption
from watermark_removal import WatermarkDetection, describe_detection, detect_watermark, remove_watermark

# ---------------------------------------------------------------------------
# Pure helpers -- no Textual dependency, so they're testable without
# driving keystrokes through a screen.
# ---------------------------------------------------------------------------


def resolve_series(row_series: str, default_series: str | None) -> tuple[str, bool]:
    """Mirrors the old _prompt_series()'s three branches exactly:
    the match already has a series (no prompt needed), a batch-wide
    default was already answered (apply it silently, even if blank,
    never prompt again), or neither (needs an interactive prompt).
    Returns (series_to_use, needs_prompt).
    """
    if row_series:
        return row_series, False
    if default_series is not None:
        return default_series, False
    return "", True


def build_manual_metadata(
    title: str,
    publisher: str,
    series: str,
    series_index: str,
    description: str,
    tags_raw: str,
    isbn: str,
    product_url: str,
) -> ProductMetadata | None:
    """Mirrors the old _prompt_manual_metadata()'s validation/construction.
    Returns None if Title is blank -- the same "cancel" signal as before.
    A typed DriveThruRPG URL also gives product_id, the same way
    load_manual_overrides() derives it -- without one, dc:identifier and
    the sidecars' DriveThruRPG identifier are left empty.
    """
    title = title.strip()
    if not title:
        return None
    tags = [t.strip() for t in tags_raw.split(";") if t.strip()]
    product_url = product_url.strip()
    return ProductMetadata(
        title=title,
        series=series.strip(),
        series_index=series_index.strip(),
        publisher=publisher.strip(),
        tags=tags,
        description=description.strip(),
        product_url=product_url,
        source=Source.MANUAL,
        isbn=isbn.strip(),
        product_id=(extract_product_id(product_url) or "") if product_url else "",
    )


def apply_edits(
    meta: ProductMetadata,
    *,
    title: str,
    publisher: str,
    series: str,
    series_index: str,
    description: str,
    tags_raw: str,
    isbn: str,
    product_url: str,
) -> ProductMetadata | None:
    """Rebuilds meta from ConfirmScreen's edited field values. Preserves
    source/authors/product_id -- the fields the edit form doesn't expose,
    since they aren't hand-typed data (product_id in particular must stay
    whatever was actually matched/fetched, so dc:identifier and --rename
    still point at the right DriveThruRPG page even if the user tweaks
    the title). Only hand-typed metadata (manual entry, or an override)
    takes it from a URL typed here, and only when the URL names one.
    Returns None if Title was cleared, the same "cancel" signal as
    build_manual_metadata.
    """
    title = title.strip()
    if not title:
        return None
    tags = [t.strip() for t in tags_raw.split(";") if t.strip()]
    product_url = product_url.strip()
    product_id = meta.product_id
    if product_url and (meta.source == Source.MANUAL or not product_id):
        product_id = extract_product_id(product_url) or product_id
    return replace(
        meta,
        title=title,
        publisher=publisher.strip(),
        series=series.strip(),
        series_index=series_index.strip(),
        description=description.strip(),
        tags=tags,
        isbn=isbn.strip(),
        product_url=product_url,
        product_id=product_id,
    )


def format_candidate_lines(meta: ProductMetadata, score: float | None = None) -> str:
    """Mirrors _print_candidate()'s field selection/order as a single
    renderable string instead of print() calls."""
    lines = [meta.title if score is None else f"({score:.1f}) {meta.title}"]
    if meta.publisher:
        lines.append(f"publisher: {meta.publisher}")
    if meta.authors:
        lines.append(f"authors:   {meta.authors_str()}")
    if meta.series:
        lines.append(f"series:    {meta.series} #{meta.series_index}")
    lines.append(f"source:    {meta.source.value if hasattr(meta.source, 'value') else meta.source}")
    return "\n".join(lines)


def describe_write(path: Path, result, metadata: str) -> str:
    """The outcome line for one write_metadata() call."""
    if not result.success:
        return f"FAILED: {result.message}"
    if metadata == "off":
        return f"Done with {path.name} (metadata tagging off)"
    labels = {"calibre": "Calibre", "grimmory": "Calibre + Grimmory sidecar", "bookorbit": "BookOrbit sidecar only"}
    return f"Wrote metadata to {path.name} ({labels.get(metadata, metadata)})"


# ---------------------------------------------------------------------------
# Screen result types
# ---------------------------------------------------------------------------


@dataclass
class CandidateResult:
    action: Literal["pick", "url", "manual", "skip", "quit"]
    index: int | None = None
    product_id: str | None = None


@dataclass
class ManualEntryResult:
    action: Literal["submit", "cancel"]
    meta: ProductMetadata | None = None


@dataclass
class ConfirmResult:
    action: Literal["confirm", "skip", "quit"]
    meta: ProductMetadata | None = None


# ---------------------------------------------------------------------------
# Screens
# ---------------------------------------------------------------------------


class BatchSeriesModal(ModalScreen[str | None]):
    """Once, only in --root mode with more than one file: asks for a
    batch-wide series name up front. A non-blank answer is applied to
    every book in the run with no further prompting; a blank answer
    means None -- the books aren't all one series, so each book is
    prompted individually instead (see resolve_series's docstring)."""

    DEFAULT_CSS = """
    BatchSeriesModal { align: center middle; }
    BatchSeriesModal > Vertical {
        width: 60; height: auto; border: thick $primary; padding: 1 2;
    }
    """

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("Series name for this batch:")
            yield Label("Leave blank if all books are not in the same series.")
            yield Input(id="series")
            yield Button("Continue", id="continue", variant="primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self._submit()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._submit()

    def _submit(self) -> None:
        self.dismiss(self.query_one("#series", Input).value.strip() or None)


class SeriesModal(ModalScreen[str]):
    """Shown once per file, right after ConfirmScreen closes, only if
    the confirmed metadata's series is still blank at that point -- the
    user had every chance to fill it in on ConfirmScreen itself (which
    starts pre-filled with any batch default or match-provided series),
    so this is a final deliberate-choice check, not a first ask. Called
    out as its own dialog rather than a second silent pass over the
    same field. Leaving it blank here means no series, same convention
    as BatchSeriesModal.
    """

    DEFAULT_CSS = """
    SeriesModal { align: center middle; }
    SeriesModal > Vertical {
        width: 60; height: auto; border: thick $primary; padding: 1 2;
    }
    """

    def __init__(self, book_title: str):
        super().__init__()
        self.book_title = book_title

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(f"Series for {self.book_title}:", markup=False)
            yield Label("Leave blank for no series.")
            yield Input(id="series")
            yield Button("Continue", id="continue", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#series", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self._submit()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._submit()

    def _submit(self) -> None:
        self.dismiss(self.query_one("#series", Input).value.strip())


def open_in_viewer(path: Path) -> None:
    """Opens a file in the system's default viewer, without waiting."""
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    elif sys.platform == "win32":
        os.startfile(path)  # noqa: S606 -- a local thumbnail this app just wrote
    else:
        subprocess.Popen(["xdg-open", str(path)])


class BackCoverModal(ModalScreen[bool]):
    """Asked only when a back-cover move is on and no barcode was found:
    is this candidate page the back cover? A terminal can't show the page
    itself, so "Open page" opens its thumbnail in the system viewer."""

    DEFAULT_CSS = """
    BackCoverModal { align: center middle; }
    BackCoverModal > Vertical {
        width: 80; height: auto; border: thick $warning; padding: 1 2;
    }
    """

    def __init__(self, book_title: str, question: BackCoverQuestion):
        super().__init__()
        self.book_title = book_title
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical():
            for line in describe_question(self.book_title, self.question):
                yield Label(line, markup=False)
            with Horizontal():
                yield Button("Yes, move it", id="yes", variant="primary")
                yield Button("No, leave it", id="no")
                if self.question.candidate_png is not None:
                    yield Button("Open page", id="open")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "open":
            try:
                open_in_viewer(self.question.candidate_png)
            except OSError as exc:
                self.notify(f"Couldn't open the page: {exc}", severity="error", markup=False)
            return
        self.dismiss(event.button.id == "yes")


class WatermarkModal(ModalScreen[bool]):
    """Shown once per file, before anything else about that file happens
    (even matching) -- see TagApp._process_one()'s own comment for why
    this has to run first, not just early. Yes/No only, no text entry:
    detect_watermark() already found the one candidate this asks about,
    so there's nothing left to type."""

    DEFAULT_CSS = """
    WatermarkModal { align: center middle; }
    WatermarkModal > Vertical {
        width: 70; height: auto; border: thick $warning; padding: 1 2;
    }
    """

    def __init__(self, book_title: str, detection: WatermarkDetection):
        super().__init__()
        self.book_title = book_title
        self.detection = detection

    def compose(self) -> ComposeResult:
        with Vertical():
            for line in describe_detection(self.book_title, self.detection):
                yield Label(line, markup=False)
            with Horizontal():
                yield Button("Remove it", id="yes", variant="primary")
                yield Button("Leave it", id="no")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")


class CandidateScreen(Screen[CandidateResult]):
    """Replaces _tag_one()'s candidate list + choice prompt. Shown even
    when there are no candidates at all, with just the URL/id: input plus
    manual-entry/skip/quit -- unlike the old y/N/q-only empty state, this
    keeps the URL-paste escape hatch available exactly when it matters
    most (search found nothing, but the user might still have the link).
    """

    BINDINGS = [
        Binding("m", "manual", "Manual entry"),
        Binding("q", "quit_batch", "Quit"),
        Binding("escape", "skip", "Skip"),
    ]

    def __init__(self, path: Path, progress: str, candidates: list[tuple[ProductMetadata, float]]):
        super().__init__()
        self.path = path
        self.progress = progress
        self.candidates = candidates

    def compose(self) -> ComposeResult:
        yield Header()
        with VerticalScroll():
            if self.candidates:
                yield Label(f"{self.progress} -- Choose a Book from the List Provided ({self.path.name}):", markup=False)
                yield OptionList(
                    *[
                        # Text(), not a bare str: OptionList parses a str
                        # prompt as markup, and these are catalog titles.
                        Option(Text(format_candidate_lines(meta, score)), id=str(i))
                        for i, (meta, score) in enumerate(self.candidates)
                    ],
                    id="candidates",
                )
            else:
                yield Label(f"{self.progress} -- No candidates found for {self.path.name}.", markup=False)
            yield Label("Paste a DriveThruRPG URL, or type id:PRODUCT_ID (Enter or Use URL to submit):")
            yield Input(id="url", placeholder="https://www.drivethrurpg.com/... or id:12345")
            with Horizontal():
                yield Button("Use URL", id="use_url")
                yield Button("Manual entry (m)", id="manual")
                yield Button("Skip (Esc)", id="skip")
                yield Button("Quit (q)", id="quit")
        yield Footer()

    def on_mount(self) -> None:
        if self.candidates:
            self.query_one("#candidates", OptionList).focus()
        else:
            self.query_one("#url", Input).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        assert event.option.id is not None
        self.dismiss(CandidateResult(action="pick", index=int(event.option.id)))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._submit_url()

    def _submit_url(self) -> None:
        text = self.query_one("#url", Input).value.strip()
        if not text:
            return
        product_id = extract_product_id(text)
        if product_id:
            self.dismiss(CandidateResult(action="url", product_id=product_id))
        else:
            self.notify("Could not parse a product ID/URL from that.", severity="error")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "use_url":
            self._submit_url()
        elif event.button.id == "manual":
            self.action_manual()
        elif event.button.id == "skip":
            self.action_skip()
        elif event.button.id == "quit":
            self.action_quit_batch()

    def action_manual(self) -> None:
        self.dismiss(CandidateResult(action="manual"))

    def action_skip(self) -> None:
        self.dismiss(CandidateResult(action="skip"))

    def action_quit_batch(self) -> None:
        self.dismiss(CandidateResult(action="quit"))


class ManualEntryScreen(Screen[ManualEntryResult]):
    """Replaces _prompt_manual_metadata()'s field-by-field input()
    prompts -- the reason this whole rewrite exists: Description is a
    real multi-line TextArea here, not a single input() line. No quit
    binding here (the old code never offered one mid-prompt either --
    'q' isn't safe as a global binding on a screen that's almost entirely
    free-text fields, since a title/description could legitimately
    contain the letter q); Escape cancels, matching the old blank-Title
    cancel path -- both mean "return to the caller without writing
    anything," never "go back to the candidate list."
    """

    # ctrl+s submits regardless of scroll position -- this form has enough
    # fields (Title through Product URL, plus a multi-line Description)
    # that the Submit button can fall below the visible area on a
    # standard-size terminal, so relying on click-the-button alone isn't
    # enough; found by testing, not assumed.
    BINDINGS = [Binding("escape", "cancel", "Cancel"), Binding("ctrl+s", "submit", "Submit")]

    def __init__(self, path: Path, progress: str, default_series: str | None):
        super().__init__()
        self.path = path
        self.progress = progress
        self.default_series = default_series

    def compose(self) -> ComposeResult:
        yield Header()
        with VerticalScroll():
            yield Static(f"{self.progress} -- Enter metadata for {self.path.name}", markup=False)
            yield Label("Title (required):")
            yield Input(id="title")
            yield Label("Publisher:")
            yield Input(id="publisher")
            if self.default_series is not None:
                yield Label(f"Series (locked to this batch's answer): {self.default_series or '(blank)'}", markup=False)
            else:
                yield Label("Series:")
                yield Input(id="series")
            yield Label("Series index:")
            yield Input(id="series_index")
            yield Label("Description:")
            yield TextArea(id="description")
            yield Label("Tags, semicolon-separated:")
            yield Input(id="tags")
            yield Label("ISBN:")
            yield Input(id="isbn")
            yield Label("Product URL (for your own reference):")
            yield Input(id="product_url")
            with Horizontal():
                yield Button("Submit (ctrl+s)", id="submit", variant="primary")
                yield Button("Cancel (Esc)", id="cancel")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#title", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "submit":
            self.action_submit()
        else:
            self.action_cancel()

    def action_cancel(self) -> None:
        self.dismiss(ManualEntryResult(action="cancel"))

    def action_submit(self) -> None:
        if self.default_series is not None:
            series = self.default_series
        else:
            series = self.query_one("#series", Input).value
        meta = build_manual_metadata(
            title=self.query_one("#title", Input).value,
            publisher=self.query_one("#publisher", Input).value,
            series=series,
            series_index=self.query_one("#series_index", Input).value,
            description=self.query_one("#description", TextArea).text,
            tags_raw=self.query_one("#tags", Input).value,
            isbn=self.query_one("#isbn", Input).value,
            product_url=self.query_one("#product_url", Input).value,
        )
        if meta is None:
            self.notify("Title is required.", severity="error")
            self.query_one("#title", Input).focus()
            return
        self.dismiss(ManualEntryResult(action="submit", meta=meta))


class ConfirmScreen(Screen[ConfirmResult]):
    """The "About to write: X" / "Proceed? [y/N/q]" step every path
    shares in the old code (manual override, candidate pick; known-URL
    matches skip this entirely, matching their "deliberately non-
    interactive end to end" behavior). Shows every field that's about
    to be written -- not just series -- as an editable form pre-filled
    with the match's current values (including any already-resolved
    batch-default series), so nothing has to be exactly right in the
    original DriveThruRPG listing before it's confirmed. Authors/source
    are shown read-only underneath: informational only, since neither
    is actually written (see CLAUDE.md on dc:creator/publisher policy)
    or hand-editable here.
    """

    BINDINGS = [
        Binding("q", "quit_batch", "Quit"),
        Binding("escape", "skip", "Skip"),
        Binding("ctrl+s", "confirm", "Confirm"),
    ]

    def __init__(self, header: str, meta: ProductMetadata, progress: str):
        super().__init__()
        self.header = header
        self.meta = meta
        self.progress = progress

    def compose(self) -> ComposeResult:
        yield Header()
        with VerticalScroll():
            yield Static(self.progress, markup=False)
            yield Static(self.header, markup=False)
            if self.meta.authors:
                yield Static(f"authors: {self.meta.authors_str()}", markup=False)
            yield Static(f"source: {self.meta.source.value if hasattr(self.meta.source, 'value') else self.meta.source}", markup=False)
            yield Label("Title (required):")
            yield Input(id="title", value=self.meta.title)
            yield Label("Publisher:")
            yield Input(id="publisher", value=self.meta.publisher)
            yield Label("Series:")
            yield Input(id="series", value=self.meta.series)
            yield Label("Series index:")
            yield Input(id="series_index", value=self.meta.series_index)
            yield Label("Description:")
            yield TextArea(self.meta.description, id="description")
            yield Label("Tags, semicolon-separated:")
            yield Input(id="tags", value=self.meta.tags_str())
            yield Label("ISBN:")
            yield Input(id="isbn", value=self.meta.isbn)
            yield Label("Product URL:")
            yield Input(id="product_url", value=self.meta.product_url)
            with Horizontal():
                yield Button("Confirm (ctrl+s)", id="confirm", variant="primary")
                yield Button("Skip (Esc)", id="skip")
                yield Button("Quit (q)", id="quit")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#confirm", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "confirm":
            self.action_confirm()
        elif event.button.id == "skip":
            self.action_skip()
        elif event.button.id == "quit":
            self.action_quit_batch()

    def action_confirm(self) -> None:
        edited = apply_edits(
            self.meta,
            title=self.query_one("#title", Input).value,
            publisher=self.query_one("#publisher", Input).value,
            series=self.query_one("#series", Input).value,
            series_index=self.query_one("#series_index", Input).value,
            description=self.query_one("#description", TextArea).text,
            tags_raw=self.query_one("#tags", Input).value,
            isbn=self.query_one("#isbn", Input).value,
            product_url=self.query_one("#product_url", Input).value,
        )
        if edited is None:
            self.notify("Title is required.", severity="error")
            self.query_one("#title", Input).focus()
            return
        self.dismiss(ConfirmResult(action="confirm", meta=edited))

    def action_skip(self) -> None:
        self.dismiss(ConfirmResult(action="skip"))

    def action_quit_batch(self) -> None:
        self.dismiss(ConfirmResult(action="quit"))


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------


class TagApp(App[None]):
    """One persistent instance for the whole run -- a single file or a
    --root batch both go through this, so there's one interactive code
    path instead of two (the old code kept single-file tagging on plain
    print()/input() while --root used the same functions in a loop; here
    both just differ in whether BatchSeriesModal/progress-numbering is
    used, per root_mode).
    """

    CSS = """
    Screen { align: center top; }
    VerticalScroll { width: 90%; max-width: 100; padding: 1 2; }
    """

    def __init__(
        self,
        pdfs: list[Path],
        client: DtrpgClient,
        manual_overrides: dict,
        known_urls: dict[str, str],
        metadata: str,
        rename: bool,
        root_mode: bool,
        convert_images: bool = False,
        convert_grayscale: bool = False,
        background_layer: bool = False,
        remove_background: bool = False,
        hyperlink: str | None = None,
        page_labels: bool = False,
        back_cover_to_page_2: bool = False,
        back_cover_to_end: bool = False,
        refresh_library: bool = False,
        remove_javascript: bool = False,
    ):
        super().__init__()
        self.refresh_library = refresh_library
        self.pdfs = pdfs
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
        self.history: list[str] = []
        self._tmpdirs: list[Path] = []

    def on_mount(self) -> None:
        self.run_flow()

    def _log(self, line: str) -> None:
        self.history.append(line)
        self.notify(line, timeout=4, markup=False)

    def _progress(self, i: int) -> str:
        return f"[{i}/{len(self.pdfs)}]" if self.root_mode else ""

    @work
    async def run_flow(self) -> None:
        if self.refresh_library and self.client is not None:
            # The library listing is cached with no expiry; this is the
            # only way to pick up books bought since it was last pulled.
            self.notify("Refreshing your DriveThruRPG library...", timeout=10)
            try:
                await self._call(self.client.pull_library, refresh=True)
            except Exception as exc:
                # Offline, an expired key...: carry on with the cached
                # listing rather than end the run before the first book.
                self._log(f"Couldn't refresh your library ({exc}); using the cached copy.")
        default_series: str | None = None
        if self.root_mode and len(self.pdfs) > 1 and self.metadata != "off":
            default_series = await self.push_screen_wait(BatchSeriesModal())

        for i, path in enumerate(self.pdfs, 1):
            stop = await self._process_one(path, self._progress(i), default_series)
            if stop:
                self._log("Stopped.")
                break

        for tmpdir in self._tmpdirs:
            shutil.rmtree(tmpdir, ignore_errors=True)
        summary = "\n".join(["Run summary:", *self.history]) if self.history else "Run summary: nothing to report."
        self.exit(message=summary)

    async def _remove_encryption(self, path: Path) -> bool:
        """First of all, so every later step reads an unencrypted file
        (see pdf_encryption.py). False means skip the book: it needs a
        password to open, or can't be opened at all."""
        result = await self._call(remove_encryption, path)
        if result.status == "removed":
            self._log(f"Removed encryption from {path.name}")
        elif result.status == "failed":
            # It opens, so the rest can still run on it.
            self._log(f"Couldn't remove encryption from {path.name}: {result.message}")
        elif result.status != "none":
            self._log(f"Skipped {path.name}: {result.message}")
            return False
        return True

    async def _maybe_remove_watermark(self, path: Path) -> None:
        """Runs before anything else about `path` -- even matching --
        since detect_watermark()/remove_watermark() both re-save the PDF
        via PyMuPDF, and this project's whole ordering convention is that
        every non-pikepdf step touching a PDF's bytes runs before
        write_metadata()'s own pikepdf.open() (see CLAUDE.md's "Runs
        before pikepdf ever opens the file..."); doing it before matching
        too, rather than just before the write, means there's no window
        where a later step (image conversion, hyperlinking) could run
        against the still-watermarked file. No on/off flag -- the
        vendored script always ships with this project, so there's
        nothing to configure; the per-file Yes/No modal below is the
        only gate, matching "ask the user" being the whole point of this
        feature rather than one more flag to also remember to set.
        """
        # A toast only, not self._log() -- this is progress, not an
        # outcome worth a line in the run summary. Without it, the ~5s
        # text scan shows a blank screen that looks like a hang.
        self.notify(f"Checking {path.name} for a watermark...", timeout=6, markup=False)
        detection = await self._call(detect_watermark, path)
        if detection is None:
            return
        remove = await self.push_screen_wait(WatermarkModal(path.name, detection))
        if not remove:
            return
        # backup() must run here, before remove_watermark() touches the
        # file -- write_metadata() also makes a backup, but only much
        # later, after this step (and image conversion, hyperlinking,
        # etc.) have already run. Without this, the one-time .bak ends up
        # capturing the *watermark-removed* file instead of the true
        # pre-tagging original -- a real bug caught in review. If the
        # backup itself fails (e.g. disk full), the watermark is left in
        # place rather than removing it with no backup to fall back to.
        try:
            await self._call(backup, path)
        except OSError as exc:
            self._log(f"Watermark removal skipped for {path.name}: backup failed: {exc}")
            return
        result = await self._call(remove_watermark, path, detection.text)
        if result.success:
            self._log(f"Removed watermark from {path.name} ({result.removed} line(s))")
        else:
            self._log(f"Watermark removal failed for {path.name}: {result.message}")

    async def _process_one(self, path: Path, progress: str, default_series: str | None) -> bool:
        """Returns True if the user asked to stop the whole batch --
        the direct async equivalent of the old _tag_one()'s bool return."""
        if not await self._remove_encryption(path):
            return False
        await self._maybe_remove_watermark(path)

        if self.metadata == "off":
            # Nothing to match against: run the file steps, and let
            # --rename read the metadata already in the file.
            await self._write_and_maybe_rename(path, ReviewRow(filename=path.name))
            return False

        if path.name in self.manual_overrides:
            return await self._confirm_and_write(
                path,
                progress,
                self.manual_overrides[path.name],
                header=f"Manual override found for {path.name}:",
                default_series=default_series,
            )

        if path.name in self.known_urls:
            product_id = self.known_urls[path.name]
            meta = await self._call(self.client.get_product, product_id)
            if meta is not None:
                row = row_from_match(path.name, meta, 100.0, Status.APPROVED)
                series, _ = resolve_series(row.series, default_series)
                row.series = series
                self._log(f"Known URL matched: {meta.title}")
                await self._write_and_maybe_rename(path, row)
                return False
            self._log(f"Known URL for {path.name} could not be fetched; falling back to search.")

        candidates = await self._call(find_candidates, path, self.client)
        result = await self.push_screen_wait(CandidateScreen(path, progress, candidates))

        if result.action == "quit":
            return True
        if result.action == "skip":
            self._log(f"Skipped: {path.name}")
            return False
        if result.action == "manual":
            return await self._manual_entry(path, progress, default_series)

        if result.action == "pick":
            assert result.index is not None
            meta, score = candidates[result.index]
            if meta.source == Source.DTRPG_LIBRARY and not meta.description:
                try:
                    meta = await self._call(self.client.enrich, meta)
                except Exception as exc:
                    self._log(f"(couldn't fetch full details: {exc}; proceeding with what we have)")
        else:
            assert result.product_id is not None
            meta = await self._call(self.client.get_product, result.product_id)
            if meta is None:
                self._log(f"Could not fetch product {result.product_id} from DriveThruRPG -- skipping.")
                return False
            score = 100.0

        return await self._confirm_and_write(
            path, progress, meta, header=f"About to write: {meta.title}", score=score, default_series=default_series,
        )

    async def _manual_entry(self, path: Path, progress: str, default_series: str | None) -> bool:
        result = await self.push_screen_wait(ManualEntryScreen(path, progress, default_series))
        if result.action == "cancel":
            self._log(f"Cancelled: {path.name}")
            return False
        assert result.meta is not None
        # Still one more confirm step, matching the old _manual_entry_flow()
        # ("About to write: {title}" / "Proceed? [y/N/q]") -- manual entry
        # doesn't skip that just because it collected its own fields; it
        # also gives one more chance to tweak a field before writing.
        confirm = await self.push_screen_wait(
            ConfirmScreen(f"About to write: {result.meta.title}", result.meta, progress)
        )
        if confirm.action == "quit":
            return True
        if confirm.action == "skip":
            self._log("Skipped.")
            return False
        assert confirm.meta is not None
        confirmed_meta = await self._maybe_ask_series(confirm.meta)
        row = row_from_match(path.name, confirmed_meta, 100.0, Status.APPROVED)
        await self._write_and_maybe_rename(path, row)
        return False

    async def _confirm_and_write(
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
        result = await self.push_screen_wait(ConfirmScreen(header, meta, progress))
        if result.action == "quit":
            return True
        if result.action == "skip":
            self._log("Skipped.")
            return False

        assert result.meta is not None
        confirmed_meta = await self._maybe_ask_series(result.meta)
        row = row_from_match(path.name, confirmed_meta, score, status)
        await self._write_and_maybe_rename(path, row)
        return False

    async def _maybe_ask_series(self, meta: ProductMetadata) -> ProductMetadata:
        """Called right after ConfirmScreen closes, for every path that
        goes through it: if the confirmed metadata's series is still
        blank at that point, ask once more with a dedicated dialog
        before writing, rather than silently writing no series just
        because ConfirmScreen's own Series field was left blank."""
        if meta.series:
            return meta
        series = await self.push_screen_wait(SeriesModal(meta.title))
        return replace(meta, series=series) if series else meta

    async def _write_and_maybe_rename(self, path: Path, row: ReviewRow) -> None:
        # write_metadata() (and the image conversion inside it) runs on a
        # worker thread via self._call() below -- self.notify()/self.history
        # aren't safe to touch from a thread that isn't the app's own event
        # loop, so this log callback marshals back via call_from_thread()
        # (verified with a throwaway script: a plain background thread
        # calling self.call_from_thread(self._log, line) correctly lands in
        # self.history with no crash/hang) rather than calling self._log
        # directly from inside write_metadata's thread.
        def log_line(line: str) -> None:
            self.call_from_thread(self._log, line)

        # Moved here rather than by write_metadata()'s own back-cover step,
        # because only tag can ask about a back cover with no barcode.
        back_cover_second = await self._maybe_move_back_cover(path)
        result = await self._call(
            write_metadata, path, row, metadata=self.metadata, convert_images=self.convert_images,
            convert_grayscale=self.convert_grayscale,
            background_layer=self.background_layer, remove_background=self.remove_background,
            hyperlink=self.hyperlink,
            page_labels=self.page_labels, back_cover_second=back_cover_second, log=log_line,
            remove_javascript=self.remove_javascript,
        )
        self._log(describe_write(path, result, self.metadata))
        if result.success and self.rename:
            # Collected on the worker thread, shown here: notify() belongs
            # on the app's own thread.
            lines: list[str] = []
            await self._call(rename_one, path, False, lines.append, row.matched_title, row.series)
            for line in lines:
                self._log(line)

    async def _maybe_move_back_cover(self, path: Path) -> bool:
        """--back-cover-to-page-2/--back-cover-to-end for one file: a
        barcode locates the back cover automatically; with no barcode, ask
        about the candidate page (PDF-only releases usually have none).
        Backs up first, same as watermark removal, since this runs before
        write_metadata() makes its own backup."""
        if not (self.back_cover_to_page_2 or self.back_cover_to_end):
            return False
        to = "page-2" if self.back_cover_to_page_2 else "end"
        self.notify(f"Looking for the back cover of {path.name}...", timeout=6, markup=False)
        location = await self._call(locate_back_cover, path, to)
        index, reason = location.index, location.reason
        if index is None and location.candidate is not None:
            # No thumbnails rather than a failed run when the temp folder
            # can't be created (full disk).
            try:
                tmpdir = Path(tempfile.mkdtemp(prefix="dtrpg-back-cover-"))
                self._tmpdirs.append(tmpdir)
            except OSError:
                tmpdir = None
            question = await self._call(prepare_question, path, location, to, tmpdir)
            if await self.push_screen_wait(BackCoverModal(path.name, question)):
                index, reason = question.page_index, "confirmed by you"
            else:
                self._log(f"Back cover not moved for {path.name} (PDF page {question.page_index + 1} isn't the back cover)")
                return False
        if index is None:
            self._log(f"Back cover not moved for {path.name}: {reason}")
            return False
        try:
            await self._call(backup, path)
        except OSError as exc:
            self._log(f"Back cover not moved for {path.name}: backup failed: {exc}")
            return False
        result = await self._call(move_back_cover, path, to, index, reason)
        self._log(f"{path.name}: {result.message}" if result.moved else f"Back cover not moved for {path.name}: {result.message}")
        # Page labels need to know: a cover with no barcode, confirmed by
        # hand, is invisible to their own barcode check.
        return to == "page-2" and (result.moved or index == 1)

    async def _call(self, fn, *args, **kwargs):
        """Run a blocking call (pikepdf/requests I/O) off the event loop
        thread so the UI doesn't freeze while it's in flight."""
        return await asyncio.to_thread(fn, *args, **kwargs)
