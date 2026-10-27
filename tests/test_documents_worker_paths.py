"""documents.py: real parser worker for DOCX/PDF plus every failure branch of the bridge."""

import subprocess

import pytest
from docx import Document
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, StreamObject

from laplace.config import Settings
from laplace.services import documents
from laplace.services.budget import TurnBudget
from laplace.services.documents import DocumentLimits, extract_document
from laplace.tools.base import ToolFailure

# Hand-written bytes without an xref table: pypdf reports them as corrupt.
CORRUPT_PDF = b"""%PDF-1.4
1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj
2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj
3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R
/Resources << /Font << /F1 5 0 R >> >> >> endobj
4 0 obj << /Length 44 >> stream
BT /F1 12 Tf 72 720 Td (Deadline 20/11) Tj ET
endstream
endobj
5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj
trailer << /Root 1 0 R >>
"""


def _limits(**overrides) -> DocumentLimits:
    base = dict(max_bytes=2_000_000, max_units=50, max_unit_chars=1_000, max_page_chars=1_000,
                max_expanded_bytes=5_000_000, parse_timeout_seconds=5,
                memory_limit_bytes=256 * 1024 * 1024)
    return DocumentLimits(**{**base, **overrides})


def _budget() -> TurnBudget:
    return TurnBudget(settings=Settings(_env_file=None))


def _extract(path, limits=None):
    return extract_document({"doc": path}, "doc", limits or _limits(), budget=_budget())


def test_docx_paragraphs_and_table_rows_are_extracted_by_the_worker(tmp_path) -> None:
    path = tmp_path / "notes.docx"
    doc = Document()
    doc.add_paragraph("Hạn chót nộp báo cáo là 20/11/2026.")
    doc.add_paragraph("   ")
    table = doc.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text, table.rows[0].cells[1].text = "Việc", "Người"
    doc.save(path)
    extracted = _extract(path)
    assert extracted.unit_kind == "paragraph/table row"
    assert [u.text for u in extracted.units][0].startswith("Hạn chót")
    assert any("Việc" in u.text and "Người" in u.text for u in extracted.units)
    assert extracted.limitations and "headers" in extracted.limitations[0]


def _text_pdf(path, text: str) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    content = StreamObject()
    content.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode())
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
    })
    page[NameObject("/Contents")] = writer._add_object(content)
    with path.open("wb") as stream:
        writer.write(stream)


def test_pdf_text_layer_is_extracted_and_blank_or_corrupt_pdfs_fail_safely(tmp_path) -> None:
    path = tmp_path / "text.pdf"
    _text_pdf(path, "Deadline 20/11")
    extracted = _extract(path)
    assert extracted.unit_kind == "page" and "20/11" in extracted.units[0].text
    assert extracted.units[0].locator == "page:1" and "OCR" in extracted.limitations[0]
    corrupt = tmp_path / "corrupt.pdf"
    corrupt.write_bytes(CORRUPT_PDF)
    with pytest.raises(ToolFailure, match="corrupt"):
        _extract(corrupt)
    blank = tmp_path / "blank.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with blank.open("wb") as stream:
        writer.write(stream)
    with pytest.raises(ToolFailure) as info:
        _extract(blank)
    assert info.value.error_code == "unsupported_content" and "OCR" in info.value.message


@pytest.mark.parametrize(
    ("payload", "fragment"),
    [
        (b"abc\x00def", "binary data"),
        ("xin chào".encode("utf-16"), "binary data"),
        (b"\xff\xfe\xfdabc", "not valid UTF-8"),
        (b"a\x01\x02\x03\x04\x05\x06\x07", "binary data"),
    ],
)
def test_txt_rejects_binary_and_invalid_encodings(tmp_path, payload, fragment) -> None:
    path = tmp_path / "bad.txt"
    path.write_bytes(payload)
    with pytest.raises(ToolFailure) as info:
        _extract(path)
    assert info.value.error_code == "unsupported_content" and fragment in info.value.message


@pytest.mark.parametrize(
    ("name", "payload", "code", "fragment"),
    [
        ("missing.txt", None, "not_found", "not found"),
        ("big.txt", b"x" * 20, "unsupported_content", "byte document limit"),
        ("fake.pdf", b"not a pdf", "unsupported_content", "PDF signature"),
        ("legacy.docx", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1rest", "unsupported_content", "legacy"),
        ("fake.docx", b"not a zip", "unsupported_content", "DOCX signature"),
        ("image.png", b"\x89PNG....", "unsupported_content", "Only UTF-8 TXT"),
    ],
)
def test_resolution_failures_are_disclosure_safe(tmp_path, name, payload, code, fragment) -> None:
    path = tmp_path / name
    if payload is not None:
        path.write_bytes(payload)
    limits = _limits(max_bytes=10) if name == "big.txt" else _limits()
    with pytest.raises(ToolFailure) as info:
        extract_document({"doc": path}, "doc", limits, budget=_budget())
    assert info.value.error_code == code and fragment in info.value.message
    assert str(tmp_path) not in info.value.message
    with pytest.raises(ToolFailure) as unknown:
        extract_document({"doc": path}, "other-id", limits, budget=_budget())
    assert unknown.value.error_code == "not_found"


class _FakeProcess:
    def __init__(self, stdout: bytes, returncode: int = 0, *, timeout: bool = False) -> None:
        self._stdout, self.returncode, self._timeout = stdout, returncode, timeout
        self.killed = False

    def communicate(self, _input=None, timeout=None):
        if self._timeout and not self.killed:
            raise subprocess.TimeoutExpired("worker", timeout or 0)
        return self._stdout, b""

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True


@pytest.mark.parametrize(
    ("process", "code", "fragment"),
    [
        (_FakeProcess(b"", returncode=3), "runtime_error", "failed unexpectedly"),
        (_FakeProcess(b"not json"), "runtime_error", "invalid response"),
        (_FakeProcess(b'["list"]'), "runtime_error", "invalid response"),
        (_FakeProcess(b'{"status": "encrypted"}'), "unsupported_content", "Encrypted"),
        (_FakeProcess(b'{"status": "corrupt"}'), "unsupported_content", "corrupt"),
        (_FakeProcess(b'{"status": "limit"}'), "unsupported_content", "extraction limits"),
        (_FakeProcess(b'{"status": "weird"}'), "runtime_error", "failed unexpectedly"),
        (_FakeProcess(b'{"status": "ok", "units": "x"}'), "runtime_error", "invalid response"),
        (_FakeProcess(b'{"status": "ok", "units": [{"locator": 1, "text": "t"}]}'),
         "runtime_error", "invalid response"),
        (_FakeProcess(b'{"status": "ok", "units": [{"locator": "p:1", "text": "t"}] }' * 1),
         None, None),
        (_FakeProcess(b"", timeout=True), "timeout", "timed out"),
        (_FakeProcess(b"x" * (documents._MAX_PROTOCOL_BYTES + 1)), "runtime_error", "too much"),
    ],
)
def test_worker_bridge_maps_every_protocol_failure(tmp_path, monkeypatch, process, code,
                                                    fragment) -> None:
    monkeypatch.setattr(documents.subprocess, "Popen", lambda *a, **k: process)
    path = tmp_path / "doc.pdf"
    path.write_bytes(CORRUPT_PDF)
    if code is None:
        units = documents._parse_in_subprocess(path, "pdf", _limits(), budget=_budget())
        assert [u.locator for u in units] == ["p:1"]
        return
    with pytest.raises(ToolFailure) as info:
        documents._parse_in_subprocess(path, "pdf", _limits(), budget=_budget())
    assert info.value.error_code == code and fragment in info.value.message
    if code == "timeout":
        assert process.killed and info.value.retryable


def test_worker_unit_limit_and_memory_cap_is_best_effort(tmp_path, monkeypatch) -> None:
    many = b'{"status": "ok", "units": [' + b",".join(
        b'{"locator": "p:%d", "text": "t"}' % i for i in range(3)
    ) + b"]}"
    monkeypatch.setattr(documents.subprocess, "Popen", lambda *a, **k: _FakeProcess(many))
    path = tmp_path / "doc.pdf"
    path.write_bytes(CORRUPT_PDF)
    with pytest.raises(ToolFailure) as info:
        documents._parse_in_subprocess(path, "pdf", _limits(max_units=2), budget=_budget())
    assert "locator-unit limit" in info.value.message
    import resource

    seen = {}
    monkeypatch.setattr(resource, "setrlimit", lambda kind, limits: seen.update(cap=limits))
    documents._apply_memory_cap(64 * 1024 * 1024)
    assert seen["cap"][0] <= 64 * 1024 * 1024  # capped, never raised
