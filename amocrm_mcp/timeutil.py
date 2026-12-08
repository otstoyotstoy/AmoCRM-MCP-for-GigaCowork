"""Даты: человеко-читаемый ввод → unix timestamp и обратно (в часовом поясе аккаунта)."""
from __future__ import annotations

import re
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from .config import cfg

_FORMATS = ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "%d.%m.%Y", "%Y-%m-%d %H:%M", "%Y-%m-%d",
            "%d.%m.%y %H:%M", "%d.%m.%y", "%Y.%m.%d", "%Y/%m/%d", "%d-%m-%Y")

_MONTHS = {
    "январ": 1, "янв": 1, "феврал": 2, "фев": 2, "март": 3, "мар": 3, "апрел": 4, "апр": 4, "ма": 5,
    "июн": 6, "июл": 7, "август": 8, "авг": 8, "сентябр": 9, "сен": 9, "октябр": 10, "окт": 10,
    "ноябр": 11, "ноя": 11, "декабр": 12, "дек": 12,
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "april": 4, "may": 5, "june": 6, "jun": 6,
    "july": 7, "jul": 7, "august": 8, "aug": 8, "september": 9, "sep": 9, "october": 10, "oct": 10,
    "november": 11, "nov": 11, "december": 12, "dec": 12,
}
_UNITS = {"мин": "minutes", "минут": "minutes", "час": "hours", "дн": "days", "ден": "days", "сут": "days",
          "недел": "weeks", "нед": "weeks", "месяц": "months", "мес": "months", "год": "years", "лет": "years",
          "minute": "minutes", "min": "minutes", "hour": "hours", "day": "days", "week": "weeks", "month": "months", "year": "years"}


def _month(word: str) -> int | None:
    w = word.lower().strip(".")
    for k in sorted(_MONTHS, key=len, reverse=True):
        if w.startswith(k) and (len(k) >= 3 or w in ("май", "мая", "маю", "мае")):
            return _MONTHS[k]
    return None


def parse_dmy(value) -> tuple[int, int, int | None] | None:
    """Дата из текста в любом привычном виде → (день, месяц, год|None) без часового пояса.
    '05.12.1990', '5.12.90', '1990-12-05', '05/12/1990', '5 декабря 1990', '5 дек', 'December 5, 1990', '05.12'."""
    if value is None:
        return None
    s = str(value).strip().lower().replace("\u00a0", " ")
    s = re.sub(r"\s*г(ода|\.)?\s*$", "", s)
    m = re.match(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})", s)
    if m:
        y, mo, d = int(m[1]), int(m[2]), int(m[3])
    else:
        m = re.match(r"(\d{1,2})[-./](\d{1,2})(?:[-./](\d{2,4}))?(?!\d)", s)
        if m:
            d, mo, y = int(m[1]), int(m[2]), (int(m[3]) if m[3] else None)
        else:
            m = re.match(r"(\d{1,2})\s+([a-zа-я]+)\.?(?:\s+(\d{2,4}))?", s) or None
            if m and _month(m[2]):
                d, mo, y = int(m[1]), _month(m[2]), (int(m[3]) if m[3] else None)
            else:
                m = re.match(r"([a-zа-я]+)\.?\s+(\d{1,2}),?(?:\s+(\d{4}))?", s)
                if not (m and _month(m[1])):
                    return None
                d, mo, y = int(m[2]), _month(m[1]), (int(m[3]) if m[3] else None)
    if y is not None and y < 100:
        y += 2000 if y <= (datetime.now().year % 100) + 1 else 1900
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return None
    if y is not None:
        try:
            date(y, mo, d)
        except ValueError:
            if not (mo == 2 and d == 29):
                return None
    return d, mo, y


def _hm(s: str) -> dtime | None:
    m = re.search(r"(?:\bв\s*|\s|^)(\d{1,2})[:.](\d{2})(?::(\d{2}))?\s*$", s)
    if not m:
        return None
    h, mi = int(m[1]), int(m[2])
    return dtime(h, mi, int(m[3] or 0)) if h < 24 and mi < 60 else None


_TZ = None


def tz():
    """Часовой пояс аккаунта. Неверное имя или отсутствие базы поясов не ломает работу — берём UTC+3."""
    global _TZ
    if _TZ is None:
        try:
            _TZ = ZoneInfo(cfg.timezone)
        except Exception:
            from datetime import timezone
            _TZ = timezone(timedelta(hours=3), "MSK")
    return _TZ


def now() -> datetime:
    return datetime.now(tz())


def to_ts(value, end_of_day: bool = False) -> int | None:
    """Принимает unix timestamp, 'YYYY-MM-DD', 'YYYY-MM-DD HH:MM', ISO 8601, 'DD.MM.YYYY',
    а также 'today'/'сегодня', 'tomorrow'/'завтра', 'yesterday'/'вчера', '+3d', '-2h'."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("Дата не может быть true/false")
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip()
    if s.lstrip("-").isdigit():
        return int(s)
    low = s.lower()
    if low in ("now", "сейчас"):
        return int(now().timestamp())
    if low[:1] in "+-" and low[-1:] in "mhdw" and low[1:-1].isdigit():
        n = int(low[1:-1]) * (1 if low[0] == "+" else -1)
        unit = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}[low[-1]]
        return int((now() + timedelta(**{unit: n})).timestamp())
    rel = _relative(low, end_of_day)
    if rel is not None:
        return rel
    date_only = len(s) == 10
    dt = None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        for f in _FORMATS:
            try:
                dt = datetime.strptime(s, f)
                date_only = "%H" not in f
                break
            except ValueError:
                continue
    if dt is None:
        dmy = parse_dmy(s)
        if dmy:
            d, mo, y = dmy
            y = y or now().year
            t = _hm(low)
            dt = datetime.combine(date(y, mo, min(d, 28) if (mo, d) == (2, 29) else d), t or dtime(0, 0))
            date_only = t is None
    if dt is None:
        raise ValueError(f"Не понял дату «{value}». Примеры: 2026-12-31, 31.12.2026, 31.12.2026 15:00, "
                         "5 декабря 2026, завтра, завтра 15:00, через 3 дня, +2h")
    if date_only and end_of_day:
        dt = dt.replace(hour=23, minute=59, second=59)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz())
    return int(dt.timestamp())


def _relative(low: str, end_of_day: bool) -> int | None:
    """«завтра 15:00», «послезавтра», «через 3 дня», «через неделю», «2 дня назад», «in 3 days»."""
    base = {"сегодня": 0, "today": 0, "завтра": 1, "tomorrow": 1, "послезавтра": 2, "вчера": -1, "yesterday": -1,
            "позавчера": -2}
    m = re.match(r"(сегодня|today|завтра|tomorrow|послезавтра|вчера|yesterday|позавчера)\b(.*)$", low)
    if m:
        d = (now() + timedelta(days=base[m[1]])).date()
        t = _hm(m[2]) or (dtime(23, 59, 59) if end_of_day else dtime(0, 0))
        return int(datetime.combine(d, t, tz()).timestamp())
    m = re.match(r"(?:через|in|\+)\s*(\d+)?\s*([a-zа-я]+)", low) or re.match(r"(\d+)?\s*([a-zа-я]+)\s+(назад|ago)$", low)
    if m:
        unit = next((u for k, u in _UNITS.items() if m[2].startswith(k)), None)
        if unit:
            n = int(m[1] or 1) * (-1 if low.endswith(("назад", "ago")) else 1)
            if unit == "months":
                return int((now() + timedelta(days=30 * n)).timestamp())
            if unit == "years":
                return int((now() + timedelta(days=365 * n)).timestamp())
            return int((now() + timedelta(**{unit: n})).timestamp())
    return None


def _from_ts(ts) -> datetime | None:
    """unix-время → дата. Значения в миллисекундах понимаются; невозможные даты (год 0 или >9999) → None."""
    try:
        v = int(float(ts))
    except (TypeError, ValueError, OverflowError):
        return None
    if abs(v) >= 1_000_000_000_000:  # миллисекунды (в секундах это был бы год > 33000)
        v //= 1000
    try:
        return datetime.fromtimestamp(v, tz())
    except (ValueError, OSError, OverflowError):
        return None


def ts_num(v) -> int | None:
    """Число секунд из значения API (или None) — для сравнений, которые не должны падать на мусоре."""
    if isinstance(v, bool) or v in (None, ""):
        return None
    try:
        n = int(float(v))
    except (TypeError, ValueError, OverflowError):
        return None
    return n // 1000 if abs(n) >= 1_000_000_000_000 else n


def fmt(ts) -> str | None:
    if ts in (None, 0, ""):
        return None
    d = _from_ts(ts)
    return d.strftime("%Y-%m-%d %H:%M") if d else str(ts)


def fmt_date(ts) -> str | None:
    if ts in (None, 0, ""):
        return None
    d = _from_ts(ts)
    return d.strftime("%Y-%m-%d") if d else str(ts)
