"""Spoken-text templates (cs/en) for panes. Keep sentences short:
on a Pi 3, piper generates ~3x slower than real time."""
import math
import re

from app.i18n import wmo_desc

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
_CS_TENS = (
    "", "", "dvacet", "třicet", "čtyřicet", "padesát",
    "šedesát", "sedmdesát", "osmdesát", "devadesát",
)
_CS_HUNDREDS = (
    "", "sto", "dvě stě", "tři sta", "čtyři sta",
    "pět set", "šest set", "sedm set", "osm set", "devět set",
)
_CS_THOUSANDS = (
    "", "tisíc", "dva tisíce", "tři tisíce", "čtyři tisíce",
    "pět tisíc", "šest tisíc", "sedm tisíc", "osm tisíc", "devět tisíc",
)
_CS_VE_HOURS = frozenset({2, 3, 4, 12, 13, 14, 20, 21, 22, 23})


def _spell_cs(n):
    if n < 0 or n > 9999:
        return str(n)
    if n == 0:
        return "nula"
    parts = []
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


def _parse_int(raw):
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


def _format_cs_line(raw_line):
    """Spell out standard numeric or letter+number line IDs (<=9999); preserve unknowns and leading zeros."""
    text = str(raw_line)
    if _PURE_NUM_RE.fullmatch(text):
        return _spell_cs(int(text))
    m = _LETTER_NUM_RE.fullmatch(text)
    if m:
        return f"{m.group(1)} {_spell_cs(int(m.group(2)))}"
    return text


def _format_cs_time_clause(raw_time):
    """Spell out 24-hour H:MM / HH:MM Czech clock times; preserve unrecognized values verbatim."""
    raw = str(raw_time)
    m = _TIME_RE.fullmatch(raw.strip())
    if not m:
        return "v " + raw
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        return "v " + raw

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


def _cs_minutes_acc(minutes):
    n = abs(int(minutes))
    if n == 1:
        return "jednu minutu"
    if n == 2:
        return "dvě minuty"
    if 3 <= n <= 4:
        return f"{_spell_cs(n)} minuty"
    return f"{_spell_cs(n)} minut"


def _cs_hours_acc(hours):
    n = abs(int(hours))
    if n == 1:
        return "jednu hodinu"
    if n == 2:
        return "dvě hodiny"
    if 3 <= n <= 4:
        return f"{_spell_cs(n)} hodiny"
    return f"{_spell_cs(n)} hodin"


def _cs_duration_acc(minutes):
    hours, rem = divmod(minutes, 60)
    if rem == 0:
        return _cs_hours_acc(hours)
    return f"{_cs_hours_acc(hours)} a {_cs_minutes_acc(rem)}"


def _cs_timing_clause(dep):
    raw_time = dep.get("time")
    has_time = bool(raw_time) and (not isinstance(raw_time, str) or bool(raw_time.strip()))
    time_clause = _format_cs_time_clause(raw_time) if has_time else ""
    mins = _parse_int(dep.get("minutes"))
    if mins is not None and 60 <= mins <= 360:
        dur_clause = "za " + _cs_duration_acc(mins)
        return f"{dur_clause} {time_clause}" if time_clause else dur_clause
    if time_clause:
        return time_clause
    if mins is None:
        return ""
    return "za " + _cs_minutes_acc(mins)


def _departures_text_cs(deps):
    parts = []
    for dep in deps[:2]:
        prefix = "linka " + _format_cs_line(dep["line"])
        if dep.get("canceled"):
            parts.append(prefix + " je zrušena")
            continue
        timing = _cs_timing_clause(dep)
        if not timing:
            continue
        if dep.get("headsign"):
            prefix += " směr " + str(dep["headsign"])
        parts.append(f"{prefix} {timing}")
    if not parts:
        return ""
    return "Odjezdy: " + ", ".join(parts) + "."


def _cs_minutes(n):
    n = abs(int(n))
    if n == 1:
        return "1 minutu"
    if 2 <= n <= 4:
        return f"{n} minuty"
    return f"{n} minut"


def _en_minutes(n):
    n = abs(int(n))
    return "1 minute" if n == 1 else f"{n} minutes"


def _en_hours(n):
    n = abs(int(n))
    return "1 hour" if n == 1 else f"{n} hours"


def _en_duration(minutes):
    hours, rem = divmod(minutes, 60)
    if rem == 0:
        return _en_hours(hours)
    return f"{_en_hours(hours)} and {_en_minutes(rem)}"


def _stale_prefix(snap, lang):
    if not snap.get("stale"):
        return ""
    fetched = snap.get("fetched_at")
    if fetched is not None:
        hhmm = fetched.strftime("%H:%M")
        return (f"Stale data since {hhmm}. " if lang == "en"
                else f"Neaktuální data od {hhmm}. ")
    return "Stale data. " if lang == "en" else "Neaktuální data. "


def weather_text(snap, lang="cs"):
    """Weather NOW only — deliberately minimal: piper on a Pi 3 generates
    ~3-4x slower than real time, so every spoken clause costs seconds of
    cold generation. Details beyond 'now' live on the screen."""
    cur = snap.get("current") or {}
    if not cur:
        return ""
    prefix = _stale_prefix(snap, lang)
    if cur.get("temp") is None:
        return prefix + ("Temperature unavailable." if lang == "en"
                         else "Teplota není k dispozici.")
    temperature = round(cur["temp"])
    place = snap.get("place") or ("Prague" if lang == "en" else "Praha")
    desc = wmo_desc(cur.get("code"), lang)
    if lang == "en":
        parts = [p for p in (desc if desc != "—" else None, f"{temperature} degrees") if p]
        result = f"{place}: " + ", ".join(parts)
        if cur.get("feels") is not None:
            result += f", feels like {round(cur['feels'])}"
    else:
        parts = [p for p in (desc if desc != "—" else None, f"{temperature} stupňů") if p]
        result = f"{place}: " + ", ".join(parts)
        if cur.get("feels") is not None:
            result += f", pocitově {round(cur['feels'])}"
    return prefix + result + "."


def departures_text(deps, lang="cs", *, raw_cs=False):
    """Announce the first two trips, including cancellations and known times.

    Czech defaults to spoken pronunciation normalization (S07). Both languages
    announce hour+minute durations for 60..360 min departures (retaining clock
    time when given). Pass raw_cs=True only for historical R01 experiment controls.
    """
    if not deps:
        return ""
    if lang != "en" and not raw_cs:
        return _departures_text_cs(deps)
    rows = deps[:2]
    if not rows:
        return ""

    def when(d):
        if lang == "en":
            raw_time = d.get("time")
            has_time = bool(raw_time) and (not isinstance(raw_time, str) or bool(raw_time.strip()))
            time_val = raw_time.strip() if isinstance(raw_time, str) else raw_time
            time_clause = f"at {time_val}" if has_time else ""
            mins = _parse_int(d.get("minutes"))
            if mins is not None and 60 <= mins <= 360:
                dur_clause = "in " + _en_duration(mins)
                return f"{dur_clause} {time_clause}" if time_clause else dur_clause
            if time_clause:
                return time_clause
            if mins is None:
                return ""
            return "in " + _en_minutes(mins)
        if d.get("time"):
            return "v " + d["time"]
        m = d.get("minutes")
        if m is None:
            return ""
        return "za " + _cs_minutes(m)

    parts = []
    for departure in rows:
        prefix = ("line " if lang == "en" else "linka ") + departure["line"]
        if departure.get("canceled"):
            parts.append(prefix + (" is cancelled" if lang == "en" else " je zrušena"))
            continue
        timing = when(departure)
        if not timing:
            continue
        if departure.get("headsign"):
            prefix += (" to " if lang == "en" else " směr ") + departure["headsign"]
        parts.append(prefix + " " + timing)
    if not parts:
        return ""
    return ("Departures: " if lang == "en" else "Odjezdy: ") + ", ".join(parts) + "."


def alerts_text(alerts, lang="cs", complete=True):
    if not alerts:
        return ""
    if lang == "en":
        lines = sorted({line.strip() for alert in alerts
                        for line in alert.get("lines", "").split(",") if line.strip()})
        count = len(alerts)
        noun = "notice" if count == 1 else "notices"
        prefix = "Service alerts (partial data): " if not complete else "Service alerts: "
        result = f"{prefix}{count} {noun}"
        if lines:
            result += " affecting lines " + ", ".join(lines[:6])
            if len(lines) > 6:
                result += " and other lines"
        return result + ". Details are displayed in Czech."
    head = "Neúplná data. Pozor: " if not complete else "Pozor: "
    return head + " ".join(a["text"] for a in alerts[:3])
