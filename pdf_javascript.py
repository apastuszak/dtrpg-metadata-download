"""Removes JavaScript from a PDF (`--remove-javascript` on `tag`).

PDF JavaScript can live in several places, and all of them are removed:

- document-level scripts: the /JavaScript name tree under /Names (where
  Paizo's download system puts its `iTextJS_0` stamp);
- JavaScript actions wherever an action can sit -- /OpenAction (runs when
  the file opens), /A on links, buttons and bookmarks, and every trigger
  in an /AA (additional actions) dictionary: document open/close/save/
  print, page open/close, and a form field's keystroke, format, validate
  and calculate scripts;
- a form's calculation order (/AcroForm /CO), which only lists fields
  whose calculate script is gone;
- the /JS of a rendition action.

Actions are chained through /Next: a JavaScript action in a chain is cut
out and the actions after it are kept, so a link that runs a script and
then jumps to a page still jumps. Everything that isn't JavaScript (links,
bookmarks, form fields and their values) is left alone. An XFA form keeps
its scripts (they're part of the form's XML, and a dynamic XFA form can't
display without it); `xfa` reports one so the caller can say so.

Works on an already open pikepdf.Pdf, so pdf_writer.write_metadata() can
do it inside its own final save instead of adding another one.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pikepdf

# Keys whose value is an action (or, for /Next, a chain of them).
_ACTION_KEYS = ("/A", "/OpenAction", "/Next")


@dataclass
class JavaScriptRemoval:
    document_scripts: int = 0  # entries in the /JavaScript name tree
    actions: int = 0           # JavaScript actions (and rendition scripts)
    calculation_order: bool = False
    xfa: bool = False

    @property
    def removed(self) -> int:
        return self.document_scripts + self.actions + int(self.calculation_order)

    def describe(self) -> str:
        parts = []
        if self.document_scripts:
            parts.append(f"{self.document_scripts} document script(s)")
        if self.actions:
            parts.append(f"{self.actions} script action(s)")
        if self.calculation_order:
            parts.append("the form's calculation order")
        return ", ".join(parts) if parts else "no JavaScript found"


def _is_javascript(action) -> bool:
    return isinstance(action, pikepdf.Dictionary) and action.get("/S") == pikepdf.Name.JavaScript


def _strip(value, result: JavaScriptRemoval):
    """An action or chain of actions without its JavaScript actions: a
    JavaScript action is replaced by whatever follows it (its /Next).
    Returns None when nothing is left. Non-JavaScript actions are
    returned as they are; their own /Next is handled when they're walked."""
    if _is_javascript(value):
        result.actions += 1
        following = value.get("/Next")
        return None if following is None else _strip(following, result)
    if isinstance(value, pikepdf.Dictionary):
        if value.get("/S") == pikepdf.Name.Rendition and "/JS" in value:
            del value["/JS"]
            result.actions += 1
        return value
    if isinstance(value, pikepdf.Array):
        kept = []
        for item in value:
            item = _strip(item, result)
            if isinstance(item, pikepdf.Array):
                kept.extend(item)
            elif item is not None:
                kept.append(item)
        return pikepdf.Array(kept) if kept else None
    return value


def _single_action(value):
    """/A, /OpenAction and /AA triggers hold one action, but a removed
    script followed by several actions leaves a list: the first runs and
    the rest move to the end of its own /Next, keeping their order."""
    if not isinstance(value, pikepdf.Array):
        return value
    first, rest = value[0], list(value)[1:]
    if rest:
        existing = first.get("/Next")
        if existing is None:
            chain = []
        elif isinstance(existing, pikepdf.Array):
            chain = list(existing)
        else:
            chain = [existing]
        first.Next = pikepdf.Array(chain + rest)
    return first


def _clean_dictionary(d: pikepdf.Dictionary, result: JavaScriptRemoval) -> None:
    for key in _ACTION_KEYS:
        if key not in d:
            continue
        value = d[key]
        # /OpenAction may also be a plain destination (an array naming a
        # page), which isn't an action at all.
        if key == "/OpenAction" and not isinstance(value, pikepdf.Dictionary):
            continue
        cleaned = _strip(value, result)
        if cleaned is None:
            del d[key]
        else:
            d[key] = cleaned if key == "/Next" else _single_action(cleaned)
    triggers = d.get("/AA")
    if isinstance(triggers, pikepdf.Dictionary):
        for trigger in list(triggers.keys()):
            cleaned = _strip(triggers[trigger], result)
            if cleaned is None:
                del triggers[trigger]
            else:
                triggers[trigger] = _single_action(cleaned)
        if not len(triggers):
            del d["/AA"]


def _walk(obj, result: JavaScriptRemoval) -> None:
    """Cleans `obj` and every direct object inside it. Indirect objects
    are skipped here: remove_javascript() visits each of them itself."""
    if isinstance(obj, pikepdf.Dictionary):
        _clean_dictionary(obj, result)
        children = [obj[key] for key in obj.keys()]
    elif isinstance(obj, pikepdf.Array):
        children = list(obj)
    else:
        return
    for child in children:
        if isinstance(child, (pikepdf.Dictionary, pikepdf.Array)) and not child.is_indirect:
            _walk(child, result)


def remove_javascript(pdf: pikepdf.Pdf) -> JavaScriptRemoval:
    """Removes the JavaScript from an open PDF, in place (the caller
    saves). Every indirect object is visited, so an action is found
    wherever it's referenced from."""
    result = JavaScriptRemoval()
    root = pdf.Root
    names = root.get("/Names")
    if isinstance(names, pikepdf.Dictionary) and "/JavaScript" in names:
        try:
            result.document_scripts = max(len(pikepdf.NameTree(names.JavaScript)), 1)
        except Exception:
            result.document_scripts = 1
        del names["/JavaScript"]
    form = root.get("/AcroForm")
    if isinstance(form, pikepdf.Dictionary):
        if "/CO" in form:
            del form["/CO"]
            result.calculation_order = True
        result.xfa = "/XFA" in form
    for obj in pdf.objects:  # the catalog (/Root) included
        if isinstance(obj, (pikepdf.Dictionary, pikepdf.Stream)):
            _walk(obj.stream_dict if isinstance(obj, pikepdf.Stream) else obj, result)
        elif isinstance(obj, pikepdf.Array):
            _walk(obj, result)
    return result


def has_javascript(path: Path) -> bool:
    """Read-only: whether remove_javascript() would remove anything. The
    file is opened, checked, and closed without saving. A PDF that can't
    be read counts as "maybe", so the real attempt reports why it failed
    instead of the book quietly passing as "no JavaScript"."""
    try:
        with pikepdf.open(path) as pdf:
            return remove_javascript(pdf).removed > 0
    except Exception:
        return True
