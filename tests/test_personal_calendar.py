"""Local persistence and day-boundary contracts."""

import unicodedata
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from laplace.personal import calendar
from laplace.personal.store import Store
from laplace.personal.types import TZ, Event

_DAY = datetime(2026, 12, 25, tzinfo=TZ)
_TOMORROW = _DAY + timedelta(days=1)
_MEETING = Event("Họp nhóm", _DAY.replace(hour=9), _DAY.replace(hour=10), "Phòng 3")


def test_calendar_reopens_filters_and_checks_conflicts_under_lock(tmp_path):
    path = str(tmp_path / "private")
    overnight = Event("Ca đêm", _DAY - timedelta(hours=2), _DAY.replace(hour=1))
    tomorrow = Event("Ngày mai", _TOMORROW, _TOMORROW + timedelta(days=1), all_day=True)
    with Store(path).transaction() as db:
        for event in (tomorrow, _MEETING, overnight):
            assert calendar.create_event(db, event) == "created"
    with Store(path).transaction() as db:
        duplicate = replace(_MEETING, title=unicodedata.normalize("NFD", " HỌP  NHÓM "))
        assert calendar.create_event(db, duplicate) == "duplicate"
        assert calendar.create_event(db, replace(_MEETING, start=_DAY)) == "conflict"
        assert calendar.list_events(db, _DAY.astimezone(UTC), _TOMORROW) == [overnight, _MEETING]
        assert calendar.list_events(db, _TOMORROW, tomorrow.end) == [tomorrow]
        adjacent = Event("Đọc sách", _MEETING.end, _DAY.replace(hour=11))
        assert calendar.create_event(db, adjacent) == "created"


def test_local_summary_shows_overnight_and_all_day_intervals_and_conflicts():
    overnight = Event("Ca đêm", _DAY - timedelta(hours=2), _DAY.replace(hour=1))
    adjacent = Event("Đọc sách", _DAY.replace(hour=1), _DAY.replace(hour=2))
    meeting = replace(_MEETING, start=_MEETING.start.astimezone(UTC))
    outside = Event("Ngày mai", _TOMORROW, _TOMORROW + timedelta(hours=1))
    today = [meeting, outside, overnight, adjacent]
    summary = calendar.format_day(today, _DAY.date())
    assert "25/12/2026" in summary and "09:00–10:00" in summary and "Phòng 3" in summary
    assert "24/12 22:00–01:00" in summary and "Ngày mai" not in summary
    assert "trùng giờ" not in summary
    today.append(Event("Nghỉ", _DAY - timedelta(days=1), _TOMORROW, all_day=True))
    summary = calendar.format_day(today, _DAY.date())
    assert "Cả ngày (24/12–25/12)" in summary and summary.count("[trùng giờ]") == 4
    assert "không có sự kiện" in calendar.format_day([outside], _DAY.date())


def test_summary_is_one_message_even_with_non_bmp_characters():
    text = "\U00020000" * 200
    event = replace(_MEETING, title=text, location=text)
    summary = calendar.format_day([event] * 100, _DAY.date())
    assert len(summary.encode("utf-16-le")) <= 3500 * 2
    assert "sự kiện khác" in summary and "100 sự kiện trùng giờ" in summary
