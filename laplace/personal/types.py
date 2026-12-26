"""Typed inputs and observations. Decisions about authority live outside the LLM."""

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Ho_Chi_Minh")


@dataclass(frozen=True)
class Source:
    subject: str
    text: str
    received: int
    incomplete: bool = False


@dataclass(frozen=True)
class Event:
    title: str
    start: datetime
    end: datetime
    location: str = ""
    all_day: bool = False


@dataclass(frozen=True)
class Candidate:
    event: Event
    evidence: str
    certain: bool


@dataclass(frozen=True)
class Detection:
    candidates: tuple[Candidate, ...]
    unclear: bool = False
