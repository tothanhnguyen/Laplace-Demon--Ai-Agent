from pathlib import Path

from docx import Document

from laplace.personal.document import document_text

_EVENT = "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSUMMARY:Họp\r\nEND:VEVENT\r\nEND:VCALENDAR"


def test_telegram_document_parser_handles_calendar_text_and_partial_documents(tmp_path: Path):
    calendar = tmp_path / "invitation.ICS"
    calendar.write_bytes(_EVENT.encode())
    assert document_text(calendar) == (_EVENT, False)
    calendar.write_bytes(b"BEGIN:VCALENDAR\nmissing end")
    assert document_text(calendar)[1]
    plain = tmp_path / "notes.txt"
    plain.write_text("A\nB", encoding="utf-8")
    assert document_text(plain) == ("A\nB", False)
    plain.write_bytes(b"\x00secret")
    assert document_text(plain) == ("", True)
    document = Document()
    document.add_paragraph("Meeting")
    path = tmp_path / "meeting.docx"
    document.save(path)
    assert document_text(path) == ("Meeting", True)
    assert document_text(tmp_path / "missing.pdf") == ("", True)
