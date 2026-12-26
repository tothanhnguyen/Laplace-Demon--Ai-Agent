"""Parser worker functions exercised in-process (subprocess runs are not measured)."""

import io
import json

import pytest
from docx import Document

from laplace.services import documents
from laplace.services.documents import _ParseFailure, _worker_extract, _worker_main
from tests.test_documents_worker_paths import CORRUPT_PDF, _text_pdf


@pytest.fixture(autouse=True)
def _no_rlimit_in_test_process(monkeypatch):
    """The worker caps RLIMIT_AS for itself; applying it to pytest (Linux) starves the
    whole suite of address space (MemoryError, threads that cannot start)."""
    monkeypatch.setattr(documents, "_apply_memory_cap", lambda _limit: None)


def _request(path, fmt="pdf", **overrides) -> dict:
    base = {"path": str(path), "format": fmt, "max_units": 50, "max_unit_chars": 1_000,
            "max_page_chars": 1_000, "memory_limit_bytes": 256 * 1024 * 1024}
    return {**base, **overrides}


def test_worker_extracts_pdf_and_docx_in_process(tmp_path) -> None:
    pdf = tmp_path / "t.pdf"
    _text_pdf(pdf, "Deadline 20/11")
    response = _worker_extract(_request(pdf))
    assert response["status"] == "ok" and response["units"][0]["locator"] == "page:1"
    docx = tmp_path / "t.docx"
    doc = Document()
    doc.add_paragraph("Một đoạn.")
    doc.add_table(rows=1, cols=1).rows[0].cells[0].text = "ô"
    doc.save(docx)
    response = _worker_extract(_request(docx, "docx"))
    assert [u["locator"] for u in response["units"]] == ["paragraph:1", "table:1/row:1"]


@pytest.mark.parametrize(
    ("mutation", "kind"),
    [
        ({"extra": 1}, "invalid"),
        ({"format": "txt"}, "invalid"),
        ({"max_units": True}, "invalid"),
        ({"max_units": 0}, "invalid"),
        ({"path": 5}, "invalid"),
    ],
)
def test_worker_rejects_malformed_requests(tmp_path, mutation, kind) -> None:
    with pytest.raises(_ParseFailure) as info:
        _worker_extract({**_request(tmp_path / "x.pdf"), **mutation})
    assert info.value.kind == kind


def _corrupt_pdf(path):
    path.write_bytes(CORRUPT_PDF)


def _bad_docx(path):
    path.write_bytes(b"PK\x03\x04 not really a docx")


def _empty_docx(path):
    Document().save(path)


@pytest.mark.parametrize(
    ("name", "fmt", "writer", "kind"),
    [("c.pdf", "pdf", _corrupt_pdf, "corrupt"), ("c.docx", "docx", _bad_docx, "corrupt"),
     ("e.docx", "docx", _empty_docx, "unsupported")],
)
def test_worker_failure_kinds(tmp_path, name, fmt, writer, kind) -> None:
    path = tmp_path / name
    writer(path)
    with pytest.raises(_ParseFailure) as info:
        _worker_extract(_request(path, fmt))
    assert info.value.kind == kind


def test_worker_unit_limit_is_reported_as_limit(tmp_path) -> None:
    big = tmp_path / "big.pdf"
    _text_pdf(big, "x" * 50)
    with pytest.raises(_ParseFailure) as info:
        _worker_extract(_request(big, max_units=1, max_page_chars=10, max_unit_chars=10))
    assert info.value.kind in ("limit", "unsupported")


def _run_main(monkeypatch, stdin_bytes: bytes) -> dict:
    out = io.BytesIO()
    monkeypatch.setattr(documents.sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin_bytes)))
    monkeypatch.setattr(documents.sys, "stdout", io.TextIOWrapper(out))
    assert _worker_main() == 0
    return json.loads(out.getvalue())


def test_worker_main_protocol(monkeypatch, tmp_path) -> None:
    assert _run_main(monkeypatch, b"not json") == {"status": "invalid"}
    assert _run_main(monkeypatch, b"[1]") == {"status": "invalid"}
    assert _run_main(monkeypatch, b"x" * (64 * 1024 + 1)) == {"status": "invalid"}
    pdf = tmp_path / "t.pdf"
    _text_pdf(pdf, "Deadline 20/11")
    response = _run_main(monkeypatch, json.dumps(_request(pdf)).encode())
    assert response["status"] == "ok" and "20/11" in response["units"][0]["text"]
    monkeypatch.setattr(documents, "_worker_extract", lambda _r: 1 / 0)
    assert _run_main(monkeypatch, json.dumps(_request(pdf)).encode()) == {"status": "crash"}
