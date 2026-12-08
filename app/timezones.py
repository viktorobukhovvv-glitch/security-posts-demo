from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TIMEZONE = "Europe/Moscow"
UTC = timezone.utc
_FIXED_OFFSET_PATTERN = re.compile(r"^UTC([+-])(\d{1,2})(?::?(\d{2}))?$")


def get_timezone(name: str | None) -> tzinfo:
    value = (name or DEFAULT_TIMEZONE).strip()
    if value == "UTC":
        return UTC

    match = _FIXED_OFFSET_PATTERN.fullmatch(value)
    if match:
        hours = int(match.group(2))
        minutes = int(match.group(3) or "0")
        if hours > 14 or minutes > 59 or (hours == 14 and minutes):
            raise ValueError("Смещение UTC должно быть в диапазоне от -14:00 до +14:00")
        offset = timedelta(hours=hours, minutes=minutes)
        if match.group(1) == "-":
            offset = -offset
        return timezone(offset, name=value)

    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(
            "Укажите часовой пояс IANA (например, Asia/Kamchatka) "
            "или фиксированное смещение UTC+12"
        ) from exc


def localize_datetime(value: datetime, timezone_name: str) -> datetime:
    zone = get_timezone(timezone_name)
    if value.tzinfo is not None:
        return value.astimezone(zone)

    localized = value.replace(tzinfo=zone, fold=0)
    round_trip = localized.astimezone(UTC).astimezone(zone).replace(tzinfo=None)
    if round_trip != value:
        raise ValueError(
            f"Местное время {value:%d.%m.%Y %H:%M} не существует "
            f"в часовом поясе {timezone_name} из-за перехода часов"
        )
    return localized


def to_utc_datetime(value: datetime, timezone_name: str = DEFAULT_TIMEZONE) -> datetime:
    if value.tzinfo is None:
        value = localize_datetime(value, timezone_name)
    return value.astimezone(UTC)


def parse_stored_datetime(value: str, naive_timezone: str = DEFAULT_TIMEZONE) -> datetime:
    parsed = datetime.fromisoformat(value)
    return to_utc_datetime(parsed, naive_timezone)


def to_utc_iso(value: datetime, timezone_name: str = DEFAULT_TIMEZONE) -> str:
    return to_utc_datetime(value, timezone_name).isoformat(timespec="seconds")


def to_local_datetime(value: str | datetime, timezone_name: str | None) -> datetime:
    parsed = parse_stored_datetime(value) if isinstance(value, str) else to_utc_datetime(value)
    return parsed.astimezone(get_timezone(timezone_name))


def local_today(
    now: datetime | None = None,
    timezone_name: str = DEFAULT_TIMEZONE,
) -> date:
    instant = to_utc_datetime(now) if now is not None else datetime.now(UTC)
    return instant.astimezone(get_timezone(timezone_name)).date()


def timezone_label(timezone_name: str, day: date | None = None) -> str:
    zone = get_timezone(timezone_name)
    if day is None:
        local_value = datetime.now(UTC).astimezone(zone)
    else:
        local_value = datetime.combine(day, time(12), zone)
    offset = local_value.utcoffset()
    if offset is None:
        return timezone_name
    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    hours, minutes = divmod(abs(total_minutes), 60)
    offset_label = f"UTC{sign}{hours:02d}:{minutes:02d}"
    if timezone_name == "UTC":
        return "UTC"
    if timezone_name in {offset_label, offset_label.replace(":00", "")}:
        return offset_label
    return f"{timezone_name} ({offset_label})"


def format_local_datetime(
    value: str | datetime | None,
    timezone_name: str | None = DEFAULT_TIMEZONE,
) -> str:
    if not value:
        return ""
    if isinstance(value, str) and "T" not in value and " " not in value:
        return date.fromisoformat(value).strftime("%d.%m.%Y")
    local_value = to_local_datetime(value, timezone_name)
    return local_value.strftime("%d.%m.%Y, %H:%M")
