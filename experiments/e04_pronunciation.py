"""E04 — Isolated departure speech pronunciation normalizer (pure stdlib).

Normalizes structured departure fields into Czech or English spoken text with
the same trip-selection, timing-mode, cancellation, and optional delay semantics
as ``experiments.e02_fragments.format_whole_departures`` for valid inputs, while
ignoring malformed optional delays/counts instead of raising. Never rewrites
whole strings with regexes; preserves unknown tokens, leading-zero IDs, line
letters, and headsign spelling verbatim. No CLI, playback, I/O, or production
imports.
"""

from __future__ import annotations

import math
import re

_TIME_RE = re.compile(r"^([0-9]{1,2}):([0-9]{2})$")
_PURE_NUM_RE = re.compile(r"^(?:0|[1-9][0-9]{0,3})$")
_LETTER_NUM_RE = re.compile(r"^([A-Za-z]+)([1-9][0-9]{0,3})$")
_INT_STR_RE = re.compile(r"^[+-]?[0-9]{1,9}$")
_MAX_INT_ABS = 999_999_999

_CS_ONES = ("nula", "jedna", "dva", "tři", "čtyři", "pět", "šest", "sedm", "osm", "devět")
_CS_TEENS = (
    "deset", "jedenáct", "dvanáct", "třináct", "čtrnáct",
    "patnáct", "šestnáct", "sedmnáct", "osmnáct", "devatenáct",
)
_CS_TENS = ("", "", "dvacet", "třicet", "čtyřicet", "padesát", "šedesát", "sedmdesát", "osmdesát", "devadesát")
_CS_HUNDREDS = (
    "", "sto", "dvě stě", "tři sta", "čtyři sta",
    "pět set", "šest set", "sedm set", "osm set", "devět set",
)
_CS_THOUSANDS = (
    "", "tisíc", "dva tisíce", "tři tisíce", "čtyři tisíce",
    "pět tisíc", "šest tisíc", "sedm tisíc", "osm tisíc", "devět tisíc",
)
_CS_VE_HOURS = frozenset({2, 3, 4, 12, 13, 14, 20, 21, 22, 23})

_EN_ONES = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")
_EN_TEENS = (
    "ten", "eleven", "twelve", "thirteen", "fourteen",
    "fifteen", "sixteen", "seventeen", "eighteen", "nineteen",
)
_EN_TENS = ("", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")


def _spell_cs(n: int) -> str:
    if n < 0 or n > 9999:
        return str(n)
    if n == 0:
        return "nula"
    parts: list[str] = []
    thousands, rem = divmod(n, 1000)
    if thousands:
        parts.append(_CS_THOUSANDS[thousands])
    hundreds, rem = divmod(rem, 100)
    if hundreds:
        parts.append(_CS_HUNDREDS[hundreds])
    if rem >= 20:
        tens, ones = divmod(rem, 10)
        parts.append(_CS_TENS[tens])
        if ones:
            parts.append(_CS_ONES[ones])
    elif rem >= 10:
        parts.append(_CS_TEENS[rem - 10])
    elif rem > 0:
        parts.append(_CS_ONES[rem])
    return " ".join(parts)


def _spell_en(n: int) -> str:
    if n < 0 or n > 9999:
        return str(n)
    if n == 0:
        return "zero"
    parts: list[str] = []
    thousands, rem = divmod(n, 1000)
    if thousands:
        parts.append(f"{_EN_ONES[thousands]} thousand")
    hundreds, rem = divmod(rem, 100)
    if hundreds:
        parts.append(f"{_EN_ONES[hundreds]} hundred")
    if rem >= 20:
        tens, ones = divmod(rem, 10)
        parts.append(f"{_EN_TENS[tens]}-{_EN_ONES[ones]}" if ones else _EN_TENS[tens])
    elif rem >= 10:
        parts.append(_EN_TEENS[rem - 10])
    elif rem > 0:
        parts.append(_EN_ONES[rem])
    return " ".join(parts)


def _spell(n: int, lang: str) -> str:
    return _spell_en(n) if lang == "en" else _spell_cs(n)


def _parse_int(raw) -> int | None:
    """Parse an integral value or bounded ASCII integer string; return None if invalid."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if -_MAX_INT_ABS <= raw <= _MAX_INT_ABS else None
    if isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            return None
        if not (-_MAX_INT_ABS <= raw <= _MAX_INT_ABS):
            return None
        return int(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if _INT_STR_RE.fullmatch(text):
            return int(text)
    return None


def _format_line(raw_line, lang: str) -> str:
    """Spell out standard numeric or letter+number line IDs (<=9999); preserve unknowns and leading zeros."""
    text = str(raw_line)
    if _PURE_NUM_RE.fullmatch(text):
        return _spell(int(text), lang)
    m = _LETTER_NUM_RE.fullmatch(text)
    if m:
        return f"{m.group(1)} {_spell(int(m.group(2)), lang)}"
    return text


def _format_time_clause(raw_time, lang: str) -> str:
    """Spell out 24-hour H:MM / HH:MM clock times; preserve unrecognized values verbatim."""
    raw = str(raw_time)
    m = _TIME_RE.fullmatch(raw.strip())
    if not m:
        return ("at " if lang == "en" else "v ") + raw
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        return ("at " if lang == "en" else "v ") + raw

    if lang == "en":
        if hour == 0:
            if minute == 0:
                return "at zero hundred"
            if minute < 10:
                return f"at zero oh {_EN_ONES[minute]}"
            return f"at zero {_spell_en(minute)}"
        hour_txt = f"zero {_EN_ONES[hour]}" if hour < 10 else _spell_en(hour)
        if minute == 0:
            return f"at {hour_txt} hundred"
        if minute < 10:
            return f"at {hour_txt} oh {_EN_ONES[minute]}"
        return f"at {hour_txt} {_spell_en(minute)}"

    prep = "ve" if hour in _CS_VE_HOURS else "v"
    if hour == 1:
        hour_txt = "jednu"
    elif hour == 2:
        hour_txt = "dvě"
    else:
        hour_txt = _spell_cs(hour)

    if minute == 0:
        if hour == 1:
            return f"{prep} jednu hodinu"
        if 2 <= hour <= 4:
            return f"{prep} {hour_txt} hodiny"
        return f"{prep} {hour_txt} hodin"

    if minute < 10:
        min_unit = "dvě" if minute == 2 else _CS_ONES[minute]
        return f"{prep} {hour_txt} nula {min_unit}"
    return f"{prep} {hour_txt} {_spell_cs(minute)}"


def _cs_minutes_acc(minutes: int) -> str:
    n = abs(int(minutes))
    if n == 1:
        return "jednu minutu"
    if n == 2:
        return "dvě minuty"
    if 3 <= n <= 4:
        return f"{_spell_cs(n)} minuty"
    return f"{_spell_cs(n)} minut"


def _en_minutes(minutes: int) -> str:
    n = abs(int(minutes))
    return "one minute" if n == 1 else f"{_spell_en(n)} minutes"


def _cs_delay_phrase(minutes: int) -> str:
    n = abs(int(minutes))
    if n == 1:
        return "zpoždění jedna minuta"
    if n == 2:
        return "zpoždění dvě minuty"
    if 3 <= n <= 4:
        return f"zpoždění {_spell_cs(n)} minuty"
    return f"zpoždění {_spell_cs(n)} minut"


def _en_delay_phrase(minutes: int) -> str:
    n = abs(int(minutes))
    return "one minute delayed" if n == 1 else f"{_spell_en(n)} minutes delayed"


def _timing_clause(dep: dict, lang: str) -> str:
    raw_time = dep.get("time")
    if raw_time and (not isinstance(raw_time, str) or raw_time.strip()):
        return _format_time_clause(raw_time, lang)
    mins = _parse_int(dep.get("minutes"))
    if mins is None:
        return ""
    return ("in " if lang == "en" else "za ") + (
        _en_minutes(mins) if lang == "en" else _cs_minutes_acc(mins)
    )


def normalize(deps, lang: str = "cs", *, speak_delay: bool = False) -> str:
    """Format up to two departures with Czech/English spoken pronunciation normalization."""
    if lang not in ("cs", "en"):
        raise ValueError(f"Unsupported lang: {lang!r}")
    if not deps:
        return ""

    parts: list[str] = []
    for dep in deps[:2]:
        prefix = ("line " if lang == "en" else "linka ") + _format_line(dep["line"], lang)
        if dep.get("canceled"):
            parts.append(prefix + (" is cancelled" if lang == "en" else " je zrušena"))
            continue
        timing = _timing_clause(dep, lang)
        if not timing:
            continue
        if dep.get("headsign"):
            prefix += (" to " if lang == "en" else " směr ") + str(dep["headsign"])
        clause = f"{prefix} {timing}"
        if speak_delay:
            delay = _parse_int(dep.get("delay_min"))
            if delay is not None and delay > 0:
                clause += ", " + (_en_delay_phrase(delay) if lang == "en" else _cs_delay_phrase(delay))
        parts.append(clause)

    if not parts:
        return ""
    return ("Departures: " if lang == "en" else "Odjezdy: ") + ", ".join(parts) + "."
