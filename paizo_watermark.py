"""Finds and removes the paizo.com download watermark (part of `tag`'s
watermark check -- see watermark_removal.py, which calls this first).

Paizo's download system (iText) appends one block to each page's content:

    q BT
      0.50196 0.50196 0.50196 rg /Xi0 8 Tf ... (paizo.com, Name <email>, Date) Tj   x2
      0 0 0.06275 0 k            /Xi1 1 Tf ... (5809298) Tj ... (643335) Tj      x6
    ET Q

The grey name line (top and bottom edge) and the six tiny near-white
numbers are drawn in that one block, so the whole block is removed. Each
page is stamped twice (the same block also opens the first content
stream), so every block on the page goes. A block is found by the shape of
its "paizo.com, Name <email>, Date" line, not by fixed values (the name,
date and numbers differ per book and per page), and only when the q...Q
group draws nothing but text -- a matching line inside the book's own
content is left alone. Fonts used only by the block are dropped from the
page's resources.

Nothing else changes: the XMP, the document JavaScript (`--remove-
javascript` handles that), links and annotations are kept. pikepdf saves
with `fix_metadata_version=False`, so the XMP isn't re-serialized.
"""

from __future__ import annotations

import re

import pikepdf

# "paizo.com, <name> <<email>>, <date>" -- the whole shape, not just the
# prefix: the book's own text can say "online at paizo.com, where...".
MARKER = re.compile(rb"paizo\.com, [^<>]+ <[^<>\s]+@[^<>\s]+>, ")
_TEXT_MARKER = re.compile(MARKER.pattern.decode())

# Operators a watermark group may contain: text and its state, nothing
# that draws page content.
_TEXT_OPS = {"q", "Q", "BT", "ET", "Tf", "Tm", "Td", "TD", "T*", "Tj", "TJ", "'", '"',
             "rg", "RG", "g", "G", "k", "K", "cs", "CS", "sc", "scn", "SC", "SCN",
             "Tc", "Tw", "Tz", "TL", "Tr", "Ts", "gs"}
_SHOW_OPS = ("Tj", "TJ", "'", '"')


def is_paizo_line(text: str) -> bool:
    """Whether a detected watermark line is this one (so removal uses
    this module, not the corner-line removal)."""
    return bool(_TEXT_MARKER.search(text))


def _streams(page: pikepdf.Page) -> list[pikepdf.Stream]:
    contents = page.obj.get("/Contents")
    if contents is None:
        return []
    if isinstance(contents, pikepdf.Array):
        return [s for s in contents if isinstance(s, pikepdf.Stream)]
    return [contents] if isinstance(contents, pikepdf.Stream) else []


def _shown_text(operands) -> bytes:
    parts = []
    for operand in operands:
        if isinstance(operand, pikepdf.String):
            parts.append(bytes(operand))
        elif isinstance(operand, pikepdf.Array):
            parts.extend(bytes(p) for p in operand if isinstance(p, pikepdf.String))
    return b"".join(parts)


def _text_only(ops) -> bool:
    return all(str(op) in _TEXT_OPS for _, op in ops)


def _fonts_used(ops) -> set[str]:
    return {str(operands[0]) for operands, op in ops if str(op) == "Tf" and operands}


def _watermark_block(ops) -> tuple[int, int, bytes] | None:
    """(start, end, line) of the first q...Q group that draws the
    watermark line and nothing but text, or None. iText's stream starts
    with a Q closing the q it wrapped the original content in, which this
    stream doesn't open."""
    open_q: list[int] = []
    candidates: dict[int, bytes] = {}  # q of each group showing the marker -> its line
    for i, (operands, operator) in enumerate(ops):
        op = str(operator)
        if op == "q":
            open_q.append(i)
        elif op == "Q":
            if open_q:  # a Q with no q here closes one from an earlier stream
                start = open_q.pop()
                if start in candidates and _text_only(ops[start:i + 1]):
                    return start, i, candidates[start]
        elif op in _SHOW_OPS and open_q:
            shown = _shown_text(operands)
            if MARKER.search(shown):
                candidates.setdefault(open_q[-1], shown)
    return None


def _decode(line: bytes) -> str:
    match = MARKER.search(line)
    # str() of a pikepdf.String decodes PDF text encoding (accented names).
    return str(pikepdf.String(line[match.start():])).strip() if match else ""


def find(pdf: pikepdf.Pdf) -> tuple[str, int] | None:
    """(the watermark line, pages stamped) or None. Read-only. Streams
    that don't contain "paizo" at all aren't parsed, which keeps this
    quick; the full shape is checked on the shown text, since a kerned TJ
    array splits the line in the raw bytes."""
    line = ""
    pages = 0
    for page in pdf.pages:
        for stream in _streams(page):
            data = stream.read_bytes()
            if b"paizo" not in data:
                continue
            block = _watermark_block(list(pikepdf.parse_content_stream(stream)))
            if block is not None:
                line = line or _decode(block[2])
                pages += 1
                break
    return (line, pages) if pages else None


def clean_page(page: pikepdf.Page) -> int:
    """Removes every watermark block on the page and returns how many."""
    streams = _streams(page)
    removed = 0
    removed_fonts: set[str] = set()
    for stream in streams:
        if b"paizo" not in stream.read_bytes():
            continue
        ops = list(pikepdf.parse_content_stream(stream))
        changed = False
        while (block := _watermark_block(ops)) is not None:
            start, end, _ = block
            removed_fonts |= _fonts_used(ops[start:end + 1])
            ops = ops[:start] + ops[end + 1:]
            removed += 1
            changed = True
        if changed:
            stream.write(pikepdf.unparse_content_stream(ops))
    if removed_fonts:
        # Drop the watermark's fonts unless the page still uses them.
        still_used: set[str] = set()
        for stream in streams:
            still_used |= _fonts_used(pikepdf.parse_content_stream(stream))
        resources = page.obj.get("/Resources")
        fonts = resources.get("/Font") if isinstance(resources, pikepdf.Dictionary) else None
        if isinstance(fonts, pikepdf.Dictionary):
            for name in removed_fonts - still_used:
                if name in fonts:
                    del fonts[name]
    return removed
