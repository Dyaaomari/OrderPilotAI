"""12-hour clock text for people. Stored values stay ISO 24-hour."""

from __future__ import annotations

from datetime import datetime


def _clock(value: datetime) -> str:
    return f"{value.hour % 12 or 12}:{value.minute:02d}"


def clock_en(value: datetime) -> str:
    return f"{_clock(value)} {'AM' if value.hour < 12 else 'PM'}"


def clock_ar(value: datetime) -> str:
    return f"{_clock(value)} {'ص' if value.hour < 12 else 'م'}"
