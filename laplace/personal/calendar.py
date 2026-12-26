"""Local agenda, with half-open intervals in Vietnam local time."""

import re
import sqlite3
import unicodedata
from datetime import date, datetime, time, timedelta

from .types import TZ, Event

_DAY = timedelta(days=1)
_LINK = re.compile(
    r"(?:\b[a-z][a-z0-9+.-]*://|\b(?:www\.|mailto:|tel:)|(?<!\S)\S+@|"
    r"\b[\w-]+\.[a-z]{2,63}\b)\S*",
    re.IGNORECASE,
)


def list_events(db: sqlite3.Connection, start: datetime, end: datetime) -> list[Event]:
    if start.tzinfo is None or end.tzinfo is None or end <= start:
        raise ValueError("Invalid calendar interval")
    rows = db.execute(
        'SELECT * FROM agenda WHERE begins < ? AND ends > ? ORDER BY begins',
        (end.timestamp(), start.timestamp()),
    )
    return [Event(row['title'], datetime.fromtimestamp(row['begins'], TZ),
                  datetime.fromtimestamp(row['ends'], TZ), row['location'], bool(row['all_day']))
            for row in rows]


def _normalized(title: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", title).casefold().split())


def inspect_event(db: sqlite3.Connection, event: Event) -> str:
    overlaps = list_events(db, event.start, event.end)
    title = _normalized(event.title)
    for other in overlaps:
        if other.start == event.start and other.end == event.end:
            if _normalized(other.title) == title:
                return "duplicate"
    return "conflict" if overlaps else "free"


def create_event(db: sqlite3.Connection, event: Event) -> str:
    """Called under the same write transaction that consumes the approval."""
    status = inspect_event(db, event)
    if status != 'free':
        return status
    db.execute('INSERT INTO agenda VALUES (?,?,?,?,?)',
               (event.title, event.start.timestamp(), event.end.timestamp(),
                event.location, event.all_day))
    return 'created'


def _short(text: str, limit: int) -> str:
    line = _LINK.sub("[ẩn]", " ".join(text.split()))
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _clock(instant: datetime, day: date) -> str:
    local = instant.astimezone(TZ)
    return local.strftime("%H:%M" if local.date() == day else "%d/%m %H:%M")


def format_day(events: list[Event], day: date) -> str:
    """Vietnamese plain-text agenda, bounded by Telegram UTF-16 code units."""
    start = datetime.combine(day, time.min, TZ)
    end = start + _DAY
    agenda = sorted(
        (event for event in events if event.start < end and start < event.end),
        key=lambda event: event.start,
    )
    heading = f"Lịch ngày {day:%d/%m/%Y} (giờ Việt Nam)"
    if not agenda:
        return heading + "\nHôm nay không có sự kiện."

    # In start order, only the furthest end can extend a group of overlaps.
    conflicts = set()
    furthest = 0
    for index in range(1, len(agenda)):
        if agenda[index].start < agenda[furthest].end:
            conflicts.update((index, furthest))
        if agenda[index].end > agenda[furthest].end:
            furthest = index
    if conflicts:
        heading += f"\nCó {len(conflicts)} sự kiện trùng giờ."
    lines = [heading]
    remaining = 3500 - len(heading) - 40  # reserve space for the omitted count
    for index, event in enumerate(agenda):
        if event.all_day:
            slot = "Cả ngày"
            if event.start < start or event.end > end:
                first, last = event.start.astimezone(TZ), event.end.astimezone(TZ) - _DAY
                slot += f" ({first:%d/%m}–{last:%d/%m})"
        else:
            slot = f"{_clock(event.start, day)}–{_clock(event.end, day)}"
        title = _short(event.title, 100) or "(Không có tiêu đề)"
        line = f"• {slot}: {title}"
        if event.location:
            line += f" — {_short(event.location, 80)}"
        if index in conflicts:
            line += " [trùng giờ]"
        remaining -= 1 + len(line.encode("utf-16-le")) // 2
        if remaining < 0:
            lines.append(f"… Còn {len(agenda) - index} sự kiện khác.")
            break
        lines.append(line)
    return "\n".join(lines)
