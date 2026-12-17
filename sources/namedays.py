"""Czech holidays and bundled Czech name-days.

Czech state holidays are computed exactly, including the Easter ones
(Good Friday = Easter - 2, Easter Monday = Easter + 1) via the
anonymous Gregorian computus algorithm.

Name-days use the bundled MIT-licensed namedays-cs calendar.
"""
import json
import os
from datetime import date, timedelta

_STATIC = {(1, 1): 'Nový rok',
 (5, 1): 'Svátek práce',
 (5, 8): 'Den vítězství',
 (7, 5): 'Den slovanských věrozvěstů',
 (7, 6): 'Jan Hus',
 (9, 28): 'Den české státnosti',
 (10, 28): 'Den vzniku samostatného československého státu',
 (11, 17): 'Den boje za svobodu a demokracii',
 (12, 24): 'Štědrý den',
 (12, 25): '1. svátek vánoční',
 (12, 26): '2. svátek vánoční'}

_namedays = None
_namedays_loaded = False
_holiday_cache = {}


def easter_sunday(year: int) -> date:
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _holidays(year: int) -> dict:
    if year not in _holiday_cache:
        table = dict(_STATIC)
        e = easter_sunday(year)
        fri = e - timedelta(days=2)
        mon = e + timedelta(days=1)
        table[(fri.month, fri.day)] = "Velký pátek"
        table[(mon.month, mon.day)] = "Velikonoční pondělí"
        _holiday_cache[year] = table
    return _holiday_cache[year]


def holiday_today(d: date):
    return _holidays(d.year).get((d.month, d.day))


def nameday_today(d: date):
    global _namedays, _namedays_loaded
    if not _namedays_loaded:
        _namedays_loaded = True
        path = os.path.join(os.path.dirname(__file__), "..", "assets", "namedays.json")
        try:
            with open(path, encoding="utf-8") as f:
                _namedays = json.load(f)
        except (OSError, ValueError):
            _namedays = None
    if not _namedays:
        return None
    value = _namedays.get(f"{d.month:02d}-{d.day:02d}")
    return ", ".join(value) if isinstance(value, list) else value
