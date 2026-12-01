"""Removes a PDF's encryption when it opens without a password (`tag`).

Many publisher PDFs are encrypted with only an owner password: anyone can
open them, but the file asks readers to block printing, copying or
editing. Those restrictions get in the way of everything this project
does to a book, and some readers refuse to print such a file, so `tag`
removes the encryption from every book it processes, before any other
step. A book that needs a password just to open can't be read by any
step at all, so it's reported and skipped instead.

pikepdf (qpdf) opens an owner-password-only file with the empty user
password and can write it back unencrypted. The save uses
`fix_metadata_version=False`, like every save that isn't the metadata
write itself, so the XMP is copied as it is.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

import pikepdf

from pdf_writer import backup


@dataclass
class DecryptionResult:
    # "none" (not encrypted), "removed", "password" (needs a password to
    # open), "unreadable" (can't be opened at all) -- the book can't be
    # processed in either case -- or "failed" (opens, but the encryption
    # couldn't be removed: the book can still be processed). Nothing is
    # changed unless "removed".
    status: str
    message: str = ""


def remove_encryption(path: Path) -> DecryptionResult:
    """Rewrites `path` without encryption if it's encrypted and opens
    without a password, after the one-time backup. Never raises."""
    try:
        with pikepdf.open(path) as pdf:
            if not pdf.is_encrypted:
                return DecryptionResult("none")
    except pikepdf.PasswordError:
        return DecryptionResult("password", "it needs a password to open")
    except Exception as exc:
        return DecryptionResult("unreadable", f"could not open it: {exc}")

    try:
        backup(path)
    except OSError as exc:
        return DecryptionResult("failed", f"backup failed: {exc}")

    tmp: Path | None = None
    try:
        fd, name = tempfile.mkstemp(suffix=".pdf", prefix=".dtrpg-tmp-", dir=str(path.parent))
        tmp = Path(name)
        os.close(fd)
        with pikepdf.open(path) as pdf:
            pdf.save(tmp, encryption=False, fix_metadata_version=False)
        try:
            shutil.copymode(path, tmp)
        except OSError:
            pass
        os.replace(tmp, path)
        tmp = None
        return DecryptionResult("removed")
    except Exception as exc:
        return DecryptionResult("failed", str(exc))
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass
