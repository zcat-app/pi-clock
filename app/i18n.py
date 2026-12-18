"""UI strings, cs/en. t(lang, key) with optional {fmt} interpolation."""
from datetime import date

_W = {
    "cs": ["pondělí", "úterý", "středa", "čtvrtek", "pátek", "sobota", "neděle"],
    "en": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
}
_M = {
    "cs": ["ledna", "února", "března", "dubna", "května", "června", "července",
           "srpna", "září", "října", "listopadu", "prosince"],
    "en": ["January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December"],
}
_HOLIDAYS = {
    "Nový rok": {"cs": "Nový rok", "en": "New Year's Day"},
    "Velký pátek": {"cs": "Velký pátek", "en": "Good Friday"},
    "Velikonoční pondělí": {"cs": "Velikonoční pondělí", "en": "Easter Monday"},
    "Svátek práce": {"cs": "Svátek práce", "en": "Labour Day"},
    "Den vítězství": {"cs": "Den vítězství", "en": "Victory Day"},
    "Den slovanských věrozvěstů": {"cs": "Den slovanských věrozvěstů",
                                   "en": "Sts. Cyril & Methodius Day"},
    "Jan Hus": {"cs": "Jan Hus", "en": "Jan Hus Day"},
    "Den české státnosti": {"cs": "Den české státnosti", "en": "Statehood Day"},
    "Den vzniku samostatného československého státu": {
        "cs": "Den vzniku samostatného československého státu",
        "en": "Independence Day"},
    "Den boje za svobodu a demokracii": {
        "cs": "Den boje za svobodu a demokracii",
        "en": "Freedom & Democracy Day"},
    "Štědrý den": {"cs": "Štědrý den", "en": "Christmas Eve"},
    "1. svátek vánoční": {"cs": "1. svátek vánoční", "en": "Christmas Day"},
    "2. svátek vánoční": {"cs": "2. svátek vánoční", "en": "St. Stephen's Day"},
}

STR = {
    "cs": {
        "nav_alerts": "Výluky", "themes": "Motivy", "appearance": "Vzhled", "skin_original": "Original", "skin_clear": "Clear Dark",
        "skin_daylight": "Daylight", "skin_large": "Large View",
        "read_aloud": "Přečíst", "stop_reading": "Zastavit", "enable_sound": "Zapnout zvuk",
        "towards": "směr", "stale_data": "neaktuální data", "no_voice": "Hlas chybí",
        # header / global
        "nameday": "svátek: {}",
        "prep": "připravuji…", "gen": "generuji…", "play": "přehrávám",
        # tabs
        "tab_weather": "Počasí", "tab_pid": "PID", "tab_dep": "Odjezdy",
        "tab_health": "Služby", "tab_settings": "Nastavení",
        # weather
        "weather_title": "Počasí · {}", "updated": "↻ {}", "stale_since": "neaktuální od {}",
        "loading_data": "načítám data…", "offline_retry": "bez spojení — zkouším znovu",
        "feels": "pocitově", "wind": "vítr", "precip": "srážky",
        "today": "dnes", "sun": "slunce", "rain_from": "déšť od {}",
        # health
        "health_title": "Stav služeb", "checks_every": "kontrola každých {} s",
        "no_services": "Žádné služby v config.json", "local": "místní", "remote": "vzdálená",
        "down": "Nedostupné", "usual_terminal": "obvykle {}",
        "up": "v pořádku", "summary": "{}/{} v pořádku",
        # pid alerts
        "alerts_unavailable": "Živé informace o výlukách nejsou k dispozici",
        "pid_title": "Výluky a mimořádné události", "closure": "Výluka",
        "incident": "Mimořádnost", "alerts_incomplete": "Neúplná data",
        "no_disruptions": "Bez výluk a mimořádných událostí",
        "alerts_active": "aktivní", "no_alerts": "bez výluk",
        "tap_dismiss": "klepnutím zhasnout",
        # departures
        "dep_title": "PID · odjezdy", "needs_key": "vyžaduje klíč",
        "dep_hint1": "Vlož Golemio API klíč do config.json (pid.api_key),",
        "dep_hint2": "poté sudo systemctl restart pi-clock",
        "dep_offline": "Golemio API nedostupné — zkouším znovu…",
        "no_departures": "Žádné nadcházející odjezdy",
        "substitute": "náhradní", "cancelled": "zrušeno", "now": "teď",
        # settings
        "settings_title": "Nastavení", "language": "Jazyk", "sound": "Zvuk",
        "on": "Zapnutý", "off": "Vypnutý",
        "piper_missing": "piper nenalezen — spusť deploy/setup-tts.sh",
        "tap_hint": "Klepnutím na čas přečtete panel nahlas",
    },
    "en": {
        "nav_alerts": "Alerts", "themes": "Themes", "appearance": "Appearance", "skin_original": "Original", "skin_clear": "Clear Dark",
        "skin_daylight": "Daylight", "skin_large": "Large View",
        "read_aloud": "Read aloud", "stop_reading": "Stop", "enable_sound": "Enable sound",
        "towards": "to", "stale_data": "stale data", "no_voice": "No voice",
        "nameday": "name day: {}",
        "prep": "preparing…", "gen": "generating…", "play": "playing",
        "tab_weather": "Weather", "tab_pid": "PID", "tab_dep": "Departures",
        "tab_health": "Services", "tab_settings": "Settings",
        "weather_title": "Weather · {}", "updated": "↻ {}", "stale_since": "stale since {}",
        "loading_data": "loading data…", "offline_retry": "offline — retrying",
        "feels": "feels like", "wind": "wind", "precip": "precip",
        "today": "today", "sun": "sun", "rain_from": "rain from {}",
        "health_title": "Services", "checks_every": "checks every {} s",
        "no_services": "No services in config.json", "local": "local", "remote": "remote",
        "down": "DOWN", "usual_terminal": "usually {}",
        "up": "up", "summary": "{}/{} up",
        "alerts_unavailable": "Live alerts unavailable",
        "pid_title": "PID · service alerts", "closure": "Planned disruption",
        "incident": "Incident", "alerts_incomplete": "Partial data",
        "no_disruptions": "No disruptions or emergencies",
        "alerts_active": "active", "no_alerts": "all clear",
        "tap_dismiss": "tap to dismiss",
        "dep_title": "PID · departures", "needs_key": "needs API key",
        "dep_hint1": "Put the Golemio API key into config.json (pid.api_key),",
        "dep_hint2": "then sudo systemctl restart pi-clock",
        "dep_offline": "Golemio API unreachable — retrying…",
        "no_departures": "No upcoming departures",
        "substitute": "replacement", "cancelled": "cancelled", "now": "now",
        "settings_title": "Settings", "language": "Language", "sound": "Sound",
        "on": "On", "off": "Off",
        "piper_missing": "piper missing — run deploy/setup-tts.sh",
        "tap_hint": "Tap the clock to read the active pane",
    },
}


def t(lang, key, *fmt):
    s = STR.get(lang, STR["cs"]).get(key, STR["cs"].get(key, key))
    return s.format(*fmt) if fmt else s


def format_countdown(minutes, lang="cs", *, canceled=False):
    """Compact departure countdown: 'teď'/'now', '59 min', '1 h', '3 h 54 min'."""
    if canceled:
        return t(lang, "cancelled")
    if minutes is None or isinstance(minutes, bool):
        return "—"
    try:
        minutes = int(minutes)
    except (TypeError, ValueError, OverflowError):
        return "—"
    if minutes <= 0:
        return t(lang, "now")
    if minutes < 60:
        return f"{minutes} min"
    hours, rem = divmod(minutes, 60)
    return f"{hours} h" if rem == 0 else f"{hours} h {rem} min"


def localized_date(d: date, lang: str) -> str:
    if lang == "en":
        return f"{_W['en'][d.weekday()]}, {_M['en'][d.month - 1]} {d.day}, {d.year}"
    return f"{_W['cs'][d.weekday()]} {d.day}. {_M['cs'][d.month - 1]} {d.year}"


def localized_holiday(name, lang):
    return _HOLIDAYS.get(name, {}).get(lang, name)


WMO_EN = {
    0: "clear sky", 1: "mostly clear", 2: "partly cloudy", 3: "overcast",
    45: "fog", 48: "freezing fog", 51: "light drizzle", 53: "drizzle",
    55: "drizzle", 56: "freezing drizzle", 57: "freezing drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain",
    67: "freezing rain", 71: "light snow", 73: "snow", 75: "heavy snow",
    77: "snow grains", 80: "rain showers", 81: "rain showers",
    82: "heavy showers", 85: "snow showers", 86: "snow showers",
    95: "thunderstorm", 96: "thunderstorm w/ hail", 99: "thunderstorm w/ hail",
}


def wmo_desc(code, lang):
    if lang == "en":
        return WMO_EN.get(code, "—")
    from app.panes import WMO
    return WMO.get(code, ("—",))[0]
