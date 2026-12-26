"""Bounded extraction for documents explicitly sent to the private calendar."""

import re
from pathlib import Path

from laplace.services.budget import TurnBudget
from laplace.services.documents import DocumentLimits, extract_document

_MAX_BYTES = 5 * 1024 * 1024
_MAX_TEXT = 64_000
_LIMITS = DocumentLimits(
    max_bytes=_MAX_BYTES, max_units=4_000, max_page_chars=_MAX_TEXT, max_unit_chars=_MAX_TEXT,
    parse_timeout_seconds=5,
)


def document_text(path: Path) -> tuple[str, bool]:
    """Return text and whether anything may be missing. Never dereference ICS URLs."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_BYTES:
            return "", True
        if path.suffix.lower() == ".ics":
            text = path.read_bytes().decode("utf-8-sig").strip()
            if "\x00" in text:
                return "", True
            complete = re.fullmatch(r"BEGIN:VCALENDAR\r?\n.*\nEND:VCALENDAR", text, re.I | re.S)
            return text[:_MAX_TEXT], not complete or len(text) > _MAX_TEXT
        document = extract_document({"file": path}, "file", _LIMITS, budget=TurnBudget())
        text = "\n".join(unit.text for unit in document.units)
        # Scanned pages, tables outside the body, headers, etc. may contain other dates.
        return text[:_MAX_TEXT], bool(document.limitations) or len(text) > _MAX_TEXT
    except Exception:
        # A local file or parser failure must never disclose a path or authorize an action.
        return "", True
