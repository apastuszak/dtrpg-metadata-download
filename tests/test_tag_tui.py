#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "pikepdf>=8.0",
#     "rapidfuzz>=3.0",
#     "PyYAML>=6.0",
#     "requests>=2.31",
#     "lxml>=4.9",
#     "textual>=4.0",
#     "pymupdf>=1.24",
#     "pillow>=10.0",
# ]
# ///
"""Smoke tests for tag_tui.py -- the project's first committed test file.

Everything else in this project is verified with ad hoc throwaway
scripts (see CLAUDE.md's "No test suite" section); this is a scoped
exception specifically for tag_tui.py, whose screen/message wiring is
meaningfully more failure-prone than the print()/input() code it
replaced -- a wrong widget id or a dropped await silently breaks a
whole interactive path in a way that's easy to miss by reading the
code, and hard to catch without actually driving it.

Run directly: ./tests/test_tag_tui.py (from the repo root, or anywhere
-- paths below are relative to this file, not the cwd). No pytest --
matches the project's own "runnable script, not a framework" style
throughout. Each test builds a throwaway PDF, drives tag_tui's screens
via Textual's Pilot exactly the way a real user would (arrow keys,
typed text, button clicks), then reopens the actual PDF/sidecar files
with pikepdf/json and asserts on what was actually written -- not just
that the app ran without raising, per this project's own verification
standard (see CLAUDE.md: "not sufficient... verify against the real
thing").
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import traceback
from pathlib import Path
from unittest.mock import MagicMock, patch

import pikepdf
from textual.widgets import Input, Label, TextArea

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from provenance import ProductMetadata, Source  # noqa: E402
from tag_tui import TagApp  # noqa: E402
from watermark_removal import WatermarkDetection, WatermarkRemovalResult  # noqa: E402


def _client(**overrides) -> MagicMock:
    client = MagicMock()
    client.search_library.return_value = []
    client.search_catalog.return_value = []
    for name, value in overrides.items():
        getattr(client, name).return_value = value
    return client


async def test_candidate_pick_write():
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "Book.pdf"
        pikepdf.new().save(pdf)
        client = _client(
            search_library=[
                ProductMetadata(
                    title="Picked Title", series="Picked Series", description="d",
                    source=Source.DTRPG_LIBRARY, product_id="1",
                )
            ],
        )
        app = TagApp(pdfs=[pdf], client=client, manual_overrides={}, known_urls={},
                     metadata="grimmory", rename=False, root_mode=False)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")  # select the (highlighted) first candidate
            await pilot.pause()
            await pilot.press("enter")  # confirm (default-focused button)
            await pilot.pause(delay=0.2)

        with pikepdf.open(pdf) as p:
            with p.open_metadata() as m:
                assert m.get("dc:title") == "Picked Title", m.get("dc:title")
        assert any("Wrote metadata" in line for line in app.history), app.history
    print("PASS: candidate_pick_write")


def _numbered_book(path: Path) -> list[str]:
    """8 pages: an unnumbered cover, two unnumbered front pages, footer
    numbers 2-5 (the first visible number is 2, so the page before it has
    to be worked back to 1), and an unnumbered back cover. Returns the
    labels --page-labels should produce."""
    import pymupdf as fitz

    doc = fitz.open()
    for printed in (None, None, None, 2, 3, 4, 5, None):
        page = doc.new_page()
        page.insert_text((72, 100), "Body text")
        if printed is not None:
            page.insert_text((page.rect.width / 2, page.rect.height - 30), str(printed))
    doc.save(path)
    doc.close()
    return ["Cover", "i", "1", "2", "3", "4", "5", "Cover"]


def _labels(path: Path) -> list[str]:
    import pymupdf as fitz

    doc = fitz.open(path)
    try:
        return [page.get_label() for page in doc]
    finally:
        doc.close()


def _barcode_book(path: Path, back_cover_second: bool) -> None:
    """Front cover, three body pages, and a back cover (text "BACK" plus a
    drawn barcode) either second or last."""
    import random

    import pymupdf as fitz

    doc = fitz.open()
    order = ["FRONT", "BACK", "BODY 1", "BODY 2", "BODY 3"] if back_cover_second else ["FRONT", "BODY 1", "BODY 2", "BODY 3", "BACK"]
    for text in order:
        page = doc.new_page()
        page.insert_text((72, 100), text)
        if text == "BACK":
            rnd, x = random.Random(1), 400.0
            for _ in range(30):
                w = rnd.choice([1.0, 1.5, 2.0, 3.0])
                page.draw_rect(fitz.Rect(x, 650, x + w, 700), color=None, fill=(0, 0, 0))
                x += w + rnd.choice([1.0, 1.5, 2.0, 3.0])
    doc.save(path)
    doc.close()


def _page_texts(path: Path) -> list[str]:
    import pymupdf as fitz

    with fitz.open(path) as doc:
        return [page.get_text("text").strip() for page in doc]


async def test_back_cover_to_end_flag():
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "Book.pdf"
        _barcode_book(pdf, back_cover_second=True)
        client = _client(
            search_library=[
                ProductMetadata(title="Picked Title", series="S", description="d",
                                source=Source.DTRPG_LIBRARY, product_id="1")
            ],
        )
        app = TagApp(pdfs=[pdf], client=client, manual_overrides={}, known_urls={},
                     metadata="grimmory", rename=False, root_mode=False,
                     back_cover_to_end=True)
        async with app.run_test() as pilot:
            await pilot.pause(delay=0.3)
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("enter")
            for _ in range(150):
                if any("Wrote metadata" in line for line in app.history):
                    break
                await pilot.pause(delay=0.1)

        assert _page_texts(pdf) == ["FRONT", "BODY 1", "BODY 2", "BODY 3", "BACK"], _page_texts(pdf)
        assert any("moved the back cover to the end" in line for line in app.history), app.history
    print("PASS: back_cover_to_end_flag")


async def test_back_cover_without_barcode_asks():
    """No barcode (a PDF-only release): tag asks about the last page
    instead of guessing, and only moves it on "yes"."""
    import pymupdf as fitz

    for answer, expected in (("#yes", ["FRONT", "BACK", "BODY 1", "BODY 2"]),
                             ("#no", ["FRONT", "BODY 1", "BODY 2", "BACK"])):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "Book.pdf"
            doc = fitz.open()
            for text in ("FRONT", "BODY 1", "BODY 2", "BACK"):
                doc.new_page().insert_text((72, 100), text)
            doc.save(pdf)
            doc.close()
            client = _client(search_library=[
                ProductMetadata(title="T", series="S", description="d", source=Source.DTRPG_LIBRARY, product_id="1")
            ])
            app = TagApp(pdfs=[pdf], client=client, manual_overrides={}, known_urls={},
                         metadata="grimmory", rename=False, root_mode=False,
                         back_cover_to_page_2=True)
            async with app.run_test() as pilot:
                await pilot.pause(delay=0.3)
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("enter")
                for _ in range(150):
                    if app.screen.query("#no"):
                        break
                    await pilot.pause(delay=0.1)
                labels = [str(w.render()) for w in app.screen.query(Label)]
                assert any("No barcode found" in line for line in labels), labels
                assert any("PDF page 4 of 4" in line for line in labels), labels
                await pilot.click(answer)
                for _ in range(150):
                    if any("Wrote metadata" in line for line in app.history):
                        break
                    await pilot.pause(delay=0.1)
            assert _page_texts(pdf) == expected, (answer, _page_texts(pdf))
    print("PASS: back_cover_without_barcode_asks")


def _book_with_javascript(path: Path) -> None:
    """A two-page book with a document script, a script that runs on open,
    and a link that runs a script and then jumps to page 2."""
    pdf = pikepdf.new()
    pdf.add_blank_page()
    pdf.add_blank_page()
    script = pikepdf.Dictionary(S=pikepdf.Name.JavaScript, JS=pikepdf.String("//123//"))
    names = pikepdf.NameTree.new(pdf)
    names["doc"] = pdf.make_indirect(script)
    pdf.Root.Names = pikepdf.Dictionary(JavaScript=names.obj)
    pdf.Root.OpenAction = pikepdf.Dictionary(S=pikepdf.Name.JavaScript, JS=pikepdf.String("app.alert(1)"))
    jump = pikepdf.Dictionary(S=pikepdf.Name.GoTo, D=pikepdf.Array([pdf.pages[1].obj, pikepdf.Name.Fit]))
    pdf.pages[0].obj.Annots = pikepdf.Array([pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name.Annot, Subtype=pikepdf.Name.Link, Rect=[0, 0, 10, 10],
        A=pikepdf.Dictionary(S=pikepdf.Name.JavaScript, JS=pikepdf.String("x()"), Next=jump),
    ))])
    pdf.save(path)


def _javascript_left(path: Path) -> list[str]:
    """Where JavaScript is still found in the book, and whether its link
    still jumps to page 2."""
    with pikepdf.open(path) as pdf:
        found = []
        if "/JavaScript" in pdf.Root.get("/Names", {}):
            found.append("document script")
        if "/OpenAction" in pdf.Root:
            found.append("open action")
        if pdf.pages[0].Annots[0].A.S != pikepdf.Name.GoTo:
            found.append("link script")
        return found


async def test_encrypted_book_decrypted_before_tagging():
    """A permissions-only encrypted book is decrypted as the first step
    and then tagged as usual."""
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "Book.pdf"
        book = pikepdf.new()
        book.add_blank_page()
        book.save(pdf, encryption=pikepdf.Encryption(owner="secret", user="", R=4))
        client = _client(
            search_library=[
                ProductMetadata(title="Picked Title", series="S", description="d",
                                source=Source.DTRPG_LIBRARY, product_id="1")
            ],
        )
        app = TagApp(pdfs=[pdf], client=client, manual_overrides={}, known_urls={},
                     metadata="calibre", rename=False, root_mode=False)
        async with app.run_test() as pilot:
            await pilot.pause(delay=0.3)
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("enter")
            for _ in range(50):
                if any("Wrote metadata" in line for line in app.history):
                    break
                await pilot.pause(delay=0.1)

        assert app.history[0] == "Removed encryption from Book.pdf", app.history
        with pikepdf.open(pdf) as p:
            assert not p.is_encrypted
            with p.open_metadata() as m:
                assert m.get("dc:title") == "Picked Title", "the metadata must still be written"
    print("PASS: encrypted_book_decrypted_before_tagging")


async def test_remove_javascript_flag():
    """--remove-javascript on a book that's tagged (not metadata off): the
    scripts go in the same save as the metadata, and the link still jumps."""
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "Book.pdf"
        _book_with_javascript(pdf)
        client = _client(
            search_library=[
                ProductMetadata(title="Picked Title", series="S", description="d",
                                source=Source.DTRPG_LIBRARY, product_id="1")
            ],
        )
        app = TagApp(pdfs=[pdf], client=client, manual_overrides={}, known_urls={},
                     metadata="grimmory", rename=False, root_mode=False,
                     remove_javascript=True)
        async with app.run_test() as pilot:
            await pilot.pause(delay=0.3)
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("enter")
            for _ in range(50):
                if any("Wrote metadata" in line for line in app.history):
                    break
                await pilot.pause(delay=0.1)

        assert _javascript_left(pdf) == [], _javascript_left(pdf)
        with pikepdf.open(pdf) as p:
            with p.open_metadata() as m:
                assert m.get("dc:title") == "Picked Title", "the metadata must still be written"
        assert any("Removed JavaScript" in line for line in app.history), app.history
    print("PASS: remove_javascript_flag")


async def test_page_labels_flag():
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "Book.pdf"
        expected = _numbered_book(pdf)
        client = _client(
            search_library=[
                ProductMetadata(title="Picked Title", series="S", description="d",
                                source=Source.DTRPG_LIBRARY, product_id="1")
            ],
        )
        app = TagApp(pdfs=[pdf], client=client, manual_overrides={}, known_urls={},
                     metadata="grimmory", rename=False, root_mode=False,
                     page_labels=True)
        async with app.run_test() as pilot:
            await pilot.pause(delay=0.3)
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("enter")
            # Label detection runs its render checks in child processes
            # (see page_render.py), so the write takes a moment.
            for _ in range(150):
                if any("Wrote metadata" in line for line in app.history):
                    break
                await pilot.pause(delay=0.1)

        assert _labels(pdf) == expected, _labels(pdf)
        assert any("Page labels set" in line for line in app.history), app.history
    print("PASS: page_labels_flag")


async def test_manual_override_confirm():
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "Override.pdf"
        pikepdf.new().save(pdf)
        override = ProductMetadata(title="Override Title", series="Override Series", source=Source.MANUAL)
        app = TagApp(pdfs=[pdf], client=_client(), manual_overrides={pdf.name: override}, known_urls={},
                     metadata="grimmory", rename=False, root_mode=False)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")  # confirm (default-focused button; override's series is pre-filled)
            await pilot.pause(delay=0.2)

        with pikepdf.open(pdf) as p:
            with p.open_metadata() as m:
                assert m.get("dc:title") == "Override Title"
    print("PASS: manual_override_confirm")


async def test_confirm_screen_edit_before_write():
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "EditMe.pdf"
        pikepdf.new().save(pdf)
        client = _client(search_library=[ProductMetadata(
            title="Original Title", publisher="Original Publisher", series="Original Series",
            description="Original description", tags=["one", "two"], isbn="1234567890",
            source=Source.DTRPG_LIBRARY, product_id="1",
        )])
        app = TagApp(pdfs=[pdf], client=client, manual_overrides={}, known_urls={},
                     metadata="grimmory", rename=False, root_mode=False)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")  # pick the candidate
            await pilot.pause()
            # The confirm form should be pre-filled with every value about
            # to be written, not just series -- the actual feature.
            screen = pilot.app.screen
            assert screen.query_one("#title", Input).value == "Original Title"
            assert screen.query_one("#publisher", Input).value == "Original Publisher"
            assert screen.query_one("#series", Input).value == "Original Series"
            assert screen.query_one("#description", TextArea).text == "Original description"
            assert screen.query_one("#isbn", Input).value == "1234567890"
            # Edit Title and Publisher before confirming.
            screen.query_one("#title", Input).value = "Edited Title"
            screen.query_one("#publisher", Input).value = "Edited Publisher"
            await pilot.press("ctrl+s")
            await pilot.pause(delay=0.2)

        with pikepdf.open(pdf) as p:
            with p.open_metadata() as m:
                assert m.get("dc:title") == "Edited Title", m.get("dc:title")
                assert m.get("dc:creator") == ["Edited Publisher"], m.get("dc:creator")
    print("PASS: confirm_screen_edit_before_write")


async def test_series_dialog_when_blank():
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "NoSeries.pdf"
        pikepdf.new().save(pdf)
        client = _client(search_library=[ProductMetadata(
            title="Standalone Book", description="d", source=Source.DTRPG_LIBRARY, product_id="1",
        )])
        app = TagApp(pdfs=[pdf], client=client, manual_overrides={}, known_urls={},
                     metadata="grimmory", rename=False, root_mode=False)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")  # pick the only candidate
            await pilot.pause()
            assert "ConfirmScreen" in str(type(pilot.app.screen))
            await pilot.press("ctrl+s")  # confirm with Series left blank
            await pilot.pause()
            # Series still blank after confirming -> a dedicated dialog,
            # not just a silently-blank field, asks one more time.
            assert "SeriesModal" in str(type(pilot.app.screen))
            await pilot.click("#series")
            await pilot.press(*"Typed Series")
            await pilot.click("#continue")
            await pilot.pause(delay=0.2)

        with pikepdf.open(pdf) as p:
            with p.open_metadata() as m:
                raw = p.Root.Metadata.read_bytes().decode("utf-8")
                assert "Typed Series" in raw, raw
    print("PASS: series_dialog_when_blank")


async def test_known_url_auto_write_no_screen():
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "URLBook.pdf"
        pikepdf.new().save(pdf)
        client = _client(get_product=ProductMetadata(title="URL Title", source=Source.DTRPG_CATALOG, product_id="9"))
        app = TagApp(pdfs=[pdf], client=client, manual_overrides={}, known_urls={pdf.name: "9"},
                     metadata="grimmory", rename=False, root_mode=False)
        async with app.run_test() as pilot:
            # No key presses at all -- a known_urls match must write with
            # zero interaction, exactly like the old code's "deliberately
            # non-interactive end to end" known_urls branch.
            await pilot.pause(delay=0.3)

        with pikepdf.open(pdf) as p:
            with p.open_metadata() as m:
                assert m.get("dc:title") == "URL Title"
    print("PASS: known_url_auto_write_no_screen")


async def test_manual_entry_multiline_description():
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "Manual.pdf"
        pikepdf.new().save(pdf)
        app = TagApp(pdfs=[pdf], client=_client(), manual_overrides={}, known_urls={},
                     metadata="grimmory", rename=False, root_mode=False)
        multiline = "First paragraph.\n\nSecond paragraph, with more detail."
        import tag_tui
        real_write = tag_tui.write_metadata
        written_ids = []

        def spy_write(path, row, *args, **kwargs):
            written_ids.append(row.product_id)
            return real_write(path, row, *args, **kwargs)

        spy = patch.object(tag_tui, "write_metadata", spy_write)
        spy.start()
        async with app.run_test() as pilot:
            await pilot.pause()  # empty candidate screen (no candidates)
            await pilot.click("#manual")
            await pilot.pause()
            await pilot.click("#title")
            await pilot.press(*"Manually Typed Book")
            desc = pilot.app.screen.query_one("#description", TextArea)
            desc.text = multiline
            pilot.app.screen.query_one("#product_url", Input).value = (
                "https://www.drivethrurpg.com/en/product/56586/manual-book")
            # The Submit button can fall below the visible area on a
            # standard terminal (this form has a lot of fields) -- use
            # the ctrl+s shortcut instead of clicking, exactly the fix
            # that was added after this test first caught the problem.
            await pilot.press("ctrl+s")
            await pilot.pause()
            await pilot.press("enter")  # the "About to write" confirm step
            await pilot.pause()
            await pilot.press("enter")  # series dialog -- leave blank
            await pilot.pause(delay=0.2)
        spy.stop()

        with pikepdf.open(pdf) as p:
            with p.open_metadata() as m:
                assert m.get("dc:title") == "Manually Typed Book"
                assert m.get("dc:description") == multiline, repr(m.get("dc:description"))
        # The typed URL must also give the DriveThruRPG identifier, the
        # way a manual_overrides.yaml product_url does.
        assert written_ids == ["56586"], written_ids
        sidecar = json.loads((pdf.parent / "Manual.metadata.json").read_text())
        assert sidecar["metadata"]["description"] == multiline
    print("PASS: manual_entry_multiline_description (the actual feature)")


async def test_empty_state_url_paste():
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "NoCandidates.pdf"
        pikepdf.new().save(pdf)
        client = _client(get_product=ProductMetadata(title="Via URL", source=Source.DTRPG_CATALOG, product_id="42"))
        app = TagApp(pdfs=[pdf], client=client, manual_overrides={}, known_urls={},
                     metadata="grimmory", rename=False, root_mode=False)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.click("#url")
            await pilot.press(*"id:42")
            await pilot.press("enter")
            await pilot.pause()
            await pilot.click("#confirm")
            await pilot.pause()
            await pilot.click("#continue")  # series dialog -- leave blank
            await pilot.pause(delay=0.2)

        with pikepdf.open(pdf) as p:
            with p.open_metadata() as m:
                assert m.get("dc:title") == "Via URL"
    print("PASS: empty_state_url_paste")


async def test_use_url_button_with_candidates_present():
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "Book.pdf"
        pikepdf.new().save(pdf)
        # A real candidate is shown AND highlighted -- pasting a URL and
        # clicking "Use URL" (rather than pressing Enter, or clicking
        # Pick) must use the pasted URL, not the highlighted candidate.
        client = _client(
            search_library=[ProductMetadata(title="Wrong Candidate", source=Source.DTRPG_LIBRARY, product_id="1")],
            get_product=ProductMetadata(title="Via URL Button", source=Source.DTRPG_CATALOG, product_id="42"),
        )
        app = TagApp(pdfs=[pdf], client=client, manual_overrides={}, known_urls={},
                     metadata="grimmory", rename=False, root_mode=False)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.click("#url")
            await pilot.press(*"id:42")
            await pilot.click("#use_url")
            await pilot.pause()
            await pilot.click("#confirm")
            await pilot.pause()
            await pilot.click("#continue")  # series dialog -- leave blank
            await pilot.pause(delay=0.2)

        with pikepdf.open(pdf) as p:
            with p.open_metadata() as m:
                assert m.get("dc:title") == "Via URL Button", m.get("dc:title")
    print("PASS: use_url_button_with_candidates_present")


async def test_skip():
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "Skip.pdf"
        pikepdf.new().save(pdf)
        client = _client(search_library=[ProductMetadata(title="X", description="d", source=Source.DTRPG_LIBRARY, product_id="1")])
        app = TagApp(pdfs=[pdf], client=client, manual_overrides={}, known_urls={},
                     metadata="grimmory", rename=False, root_mode=False)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("escape")  # skip at the candidate screen
            await pilot.pause(delay=0.2)

        with pikepdf.open(pdf) as p:
            with p.open_metadata() as m:
                assert m.get("dc:title") is None
        assert any("Skipped" in line for line in app.history)
    print("PASS: skip")


async def test_quit_mid_batch_second_file_untouched():
    with tempfile.TemporaryDirectory() as tmp:
        pdf1 = Path(tmp) / "A.pdf"
        pdf2 = Path(tmp) / "B.pdf"
        pikepdf.new().save(pdf1)
        pikepdf.new().save(pdf2)
        client = _client(search_library=[ProductMetadata(title="X", description="d", source=Source.DTRPG_LIBRARY, product_id="1")])
        app = TagApp(pdfs=[pdf1, pdf2], client=client, manual_overrides={}, known_urls={},
                     metadata="grimmory", rename=False, root_mode=True)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.click("#continue")  # blank batch series -> ask per book
            await pilot.pause()
            await pilot.press("q")  # quit at the very first candidate screen
            await pilot.pause(delay=0.2)

        with pikepdf.open(pdf1) as p:
            with p.open_metadata() as m:
                assert m.get("dc:title") is None
        with pikepdf.open(pdf2) as p:
            with p.open_metadata() as m:
                assert m.get("dc:title") is None
        assert "Stopped." in app.history
    print("PASS: quit_mid_batch_second_file_untouched")


async def test_rename_flag():
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "RenameMe.pdf"
        pikepdf.new().save(pdf)
        client = _client(search_library=[ProductMetadata(
            title="Renamed Title", series="Renamed Series", description="d",
            source=Source.DTRPG_LIBRARY, product_id="1",
        )])
        app = TagApp(pdfs=[pdf], client=client, manual_overrides={}, known_urls={},
                     metadata="grimmory", rename=True, root_mode=False)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause(delay=0.2)

        expected = pdf.with_name("Renamed Series - Renamed Title.pdf")
        assert expected.exists(), list(Path(tmp).iterdir())
        assert not pdf.exists()
    print("PASS: rename_flag")


async def test_bookorbit_mode():
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "Combo.pdf"
        pikepdf.new().save(pdf)
        client = _client(search_library=[ProductMetadata(
            title="Combo Title", description="d", source=Source.DTRPG_LIBRARY, product_id="1",
        )])
        app = TagApp(pdfs=[pdf], client=client, manual_overrides={}, known_urls={},
                     metadata="bookorbit", rename=False, root_mode=False)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")  # pick candidate
            await pilot.pause()
            await pilot.press("enter")  # confirm
            await pilot.pause()
            await pilot.press("enter")  # series dialog -- leave blank
            await pilot.pause(delay=0.2)

        with pikepdf.open(pdf) as p:
            with p.open_metadata() as m:
                assert m.get("dc:title") is None, "--metadata bookorbit should wipe embedded metadata"
        assert pdf.with_suffix(".opf").exists()
        assert not pdf.with_name("Combo.metadata.json").exists(), "bookorbit writes only the .opf sidecar"
    print("PASS: bookorbit_mode")


async def test_metadata_off_still_renames():
    """--metadata off matches nothing (no client, no screens) and writes
    nothing, but --rename still names the file from the metadata already
    on disk -- here a Grimmory sidecar from an earlier run."""
    from review import ReviewRow
    from sidecar_writer import write_grimmory_sidecar

    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "Untouched.pdf"
        pikepdf.new().save(pdf)
        write_grimmory_sidecar(pdf, ReviewRow(filename=pdf.name, matched_title="Off Title", series="Off Series"))
        app = TagApp(pdfs=[pdf], client=None, manual_overrides={}, known_urls={},
                     metadata="off", rename=True, root_mode=False)
        async with app.run_test() as pilot:
            await pilot.pause(delay=0.5)

        renamed = pdf.with_name("Off Series - Off Title.pdf")
        assert renamed.exists(), (list(Path(tmp).iterdir()), app.history)
        assert sorted(f.name for f in Path(tmp).iterdir()) == [
            "Off Series - Off Title.metadata.json", renamed.name,
        ], "metadata off must write nothing and make no .bak"
        with pikepdf.open(renamed) as p:
            with p.open_metadata() as m:
                assert m.get("dc:title") is None, "metadata off must not write XMP"
        assert any("metadata tagging off" in line for line in app.history), app.history
    print("PASS: metadata_off_still_renames")


async def test_batch_default_series_prefilled():
    with tempfile.TemporaryDirectory() as tmp:
        pdf1 = Path(tmp) / "A.pdf"
        pdf2 = Path(tmp) / "B.pdf"
        pikepdf.new().save(pdf1)
        pikepdf.new().save(pdf2)
        client = _client(search_library=[ProductMetadata(title="X", description="d", source=Source.DTRPG_LIBRARY, product_id="1")])
        app = TagApp(pdfs=[pdf1, pdf2], client=client, manual_overrides={}, known_urls={},
                     metadata="grimmory", rename=False, root_mode=True)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.click("#series")
            await pilot.press(*"Shared Series")
            await pilot.click("#continue")
            await pilot.pause()
            # File 1: pick candidate -- the confirm form's Series field
            # should already be pre-filled with the batch answer, with
            # nothing left to type (just editable if the user wants to).
            await pilot.press("enter")
            await pilot.pause()
            assert pilot.app.screen.query_one("#series", Input).value == "Shared Series"
            await pilot.press("enter")
            await pilot.pause()
            # File 2: same.
            await pilot.press("enter")
            await pilot.pause()
            assert pilot.app.screen.query_one("#series", Input).value == "Shared Series"
            await pilot.press("enter")
            await pilot.pause(delay=0.2)

        for pdf in (pdf1, pdf2):
            with pikepdf.open(pdf) as p:
                raw = p.Root.Metadata.read_bytes().decode("utf-8")
                assert "Shared Series" in raw, raw
    print("PASS: batch_default_series_prefilled")


async def test_watermark_detected_and_removed():
    # detect_watermark()/remove_watermark() themselves are verified with
    # ad hoc scripts against the real sibling script (see
    # watermark_removal.py's own module docstring and CLAUDE.md's "No
    # test suite" section on why pikepdf/PDF-writing logic isn't tested
    # here) -- this only guards the modal's own wiring: it must appear
    # before matching starts, and confirming it must call
    # remove_watermark() with exactly the detected text before the rest
    # of the flow runs. Mocked the same way DtrpgClient is everywhere
    # else in this file, so this test doesn't depend on the sibling
    # project (or its real absolute path, which has no business in a
    # committed file) being present on whatever machine runs it.
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "Watermarked.pdf"
        pikepdf.new().save(pdf)
        detection = WatermarkDetection(text="www.drivethrurpg.com", page_count=10, total_pages=10)
        client = _client(search_library=[ProductMetadata(title="X", description="d", source=Source.DTRPG_LIBRARY, product_id="1")])
        app = TagApp(pdfs=[pdf], client=client, manual_overrides={}, known_urls={},
                     metadata="grimmory", rename=False, root_mode=False)
        with (
            patch("tag_tui.detect_watermark", return_value=detection) as mock_detect,
            patch("tag_tui.remove_watermark", return_value=WatermarkRemovalResult(success=True, removed=10)) as mock_remove,
        ):
            async with app.run_test() as pilot:
                await pilot.pause()
                # Watermark modal must appear before the candidate screen.
                assert "WatermarkModal" in type(pilot.app.screen).__name__
                labels = [str(w.render()) for w in pilot.app.screen.query("Label")]
                assert any("www.drivethrurpg.com" in label for label in labels), labels
                assert any("10 of 10" in label for label in labels), labels
                await pilot.click("#yes")
                await pilot.pause()
                # Normal candidate-pick flow continues after the modal closes.
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause(delay=0.2)

        mock_detect.assert_called_once_with(pdf)
        mock_remove.assert_called_once_with(pdf, "www.drivethrurpg.com")
        assert any("Removed watermark" in line for line in app.history), app.history
    print("PASS: watermark_detected_and_removed")


async def test_watermark_removal_backs_up_original_first():
    # A real bug, caught in review: write_metadata() makes the one-time
    # .bak backup, but that runs well *after* watermark removal (which
    # happens before matching even starts) -- so without an explicit
    # backup() call in the watermark-removal path itself, the .bak ended
    # up capturing the *watermark-removed* file instead of the true
    # pre-tagging original. Guards the fix directly: remove_watermark()'s
    # mock asserts the backup already exists, with the pre-removal
    # content, at the moment it's called -- not just that a .bak exists
    # by the end of the run, which wouldn't distinguish "backed up before
    # removal" from "backed up after" (write_metadata() would have made
    # one either way once matching/writing actually happened).
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "Watermarked.pdf"
        pikepdf.new().save(pdf)
        original_bytes = pdf.read_bytes()
        detection = WatermarkDetection(text="www.drivethrurpg.com", page_count=1, total_pages=1)
        client = _client()

        def fake_remove_watermark(path, text, log=None):
            bak = path.with_suffix(".pdf.bak")
            assert bak.exists(), "backup() must run before remove_watermark() is called"
            assert bak.read_bytes() == original_bytes, "backup must capture the pre-removal original, not a copy made later"
            return WatermarkRemovalResult(success=True, removed=1)

        app = TagApp(pdfs=[pdf], client=client, manual_overrides={}, known_urls={},
                     metadata="grimmory", rename=False, root_mode=False)
        with (
            patch("tag_tui.detect_watermark", return_value=detection),
            patch("tag_tui.remove_watermark", side_effect=fake_remove_watermark) as mock_remove,
        ):
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.click("#yes")
                await pilot.pause()
                await pilot.press("escape")  # skip at the candidate screen -- backup already happened by now
                await pilot.pause(delay=0.2)

        mock_remove.assert_called_once()
    print("PASS: watermark_removal_backs_up_original_first")


async def test_watermark_declined_no_removal():
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "Watermarked.pdf"
        pikepdf.new().save(pdf)
        detection = WatermarkDetection(text="www.drivethrurpg.com", page_count=5, total_pages=5)
        client = _client(search_library=[ProductMetadata(title="X", description="d", source=Source.DTRPG_LIBRARY, product_id="1")])
        app = TagApp(pdfs=[pdf], client=client, manual_overrides={}, known_urls={},
                     metadata="grimmory", rename=False, root_mode=False)
        with (
            patch("tag_tui.detect_watermark", return_value=detection),
            patch("tag_tui.remove_watermark") as mock_remove,
        ):
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.click("#no")
                await pilot.pause()
                await pilot.press("escape")  # skip at the candidate screen
                await pilot.pause(delay=0.2)

        mock_remove.assert_not_called()
        assert not any("Removed watermark" in line for line in app.history), app.history
    print("PASS: watermark_declined_no_removal")


async def test_no_watermark_modal_when_none_detected():
    # detect_watermark() returning None (a real PDF with nothing detected)
    # must be fully invisible -- straight to the candidate screen, no
    # modal, matching every existing test above (none of which mock
    # detect_watermark at all, and all of them already passed before this
    # feature existed).
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "Clean.pdf"
        pikepdf.new().save(pdf)
        client = _client(search_library=[ProductMetadata(title="X", description="d", source=Source.DTRPG_LIBRARY, product_id="1")])
        app = TagApp(pdfs=[pdf], client=client, manual_overrides={}, known_urls={},
                     metadata="grimmory", rename=False, root_mode=False)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert "WatermarkModal" not in type(pilot.app.screen).__name__
            await pilot.press("escape")
            await pilot.pause(delay=0.2)
    print("PASS: no_watermark_modal_when_none_detected")


TESTS = [
    test_candidate_pick_write,
    test_page_labels_flag,
    test_remove_javascript_flag,
    test_encrypted_book_decrypted_before_tagging,
    test_back_cover_to_end_flag,
    test_back_cover_without_barcode_asks,
    test_manual_override_confirm,
    test_confirm_screen_edit_before_write,
    test_series_dialog_when_blank,
    test_known_url_auto_write_no_screen,
    test_manual_entry_multiline_description,
    test_empty_state_url_paste,
    test_use_url_button_with_candidates_present,
    test_skip,
    test_quit_mid_batch_second_file_untouched,
    test_rename_flag,
    test_bookorbit_mode,
    test_metadata_off_still_renames,
    test_batch_default_series_prefilled,
    test_watermark_detected_and_removed,
    test_watermark_removal_backs_up_original_first,
    test_watermark_declined_no_removal,
    test_no_watermark_modal_when_none_detected,
]


async def main() -> None:
    failed = 0
    for test in TESTS:
        try:
            await test()
        except Exception:
            failed += 1
            print(f"FAIL: {test.__name__}")
            traceback.print_exc()
    total = len(TESTS)
    print(f"\n{total - failed}/{total} passed")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
