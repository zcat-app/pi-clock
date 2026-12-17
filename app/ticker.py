"""A bounded, cached information ticker shared by all skins."""
import time
import pygame

from app import theme, ui
from app.i18n import t, wmo_desc


def entries(weather, pid, lang):
    info = []
    snap = weather.snapshot()
    current = snap.get("current")
    if current:
        temperature = current.get("temp")
        text = snap.get("place", "") + " · " + wmo_desc(current.get("code"), lang)
        text += " · " + ("—" if temperature is None else f"{round(temperature)}°C")
        if current.get("feels") is not None:
            text += " · " + t(lang, "feels") + f" {round(current['feels'])}°C"
        if snap.get("stale"):
            fetched = snap.get("fetched_at")
            stale_note = (
                t(lang, "stale_since", fetched.strftime("%H:%M"))
                if fetched is not None else t(lang, "stale_data")
            )
            text += " · " + stale_note
        info.append(dict(id="weather", text=text, pane="weather", stop=None, emergency=False))
    else:
        info.append(dict(id="weather", text=t(lang, "weather_title", snap.get("place", "")) + " · " +
                         t(lang, "offline_retry" if (snap.get("fail") or snap.get("status") == "error") else "loading_data"),
                         pane="weather", stop=None, emergency=False))
    if pid.enabled or pid.mock:
        for idx, stop in enumerate(pid.stops):
            data, failures = pid.snapshot(idx)
            rows = (data or {}).get("departures", [])[:2]
            name = stop.get("label") or stop["name"]
            if not rows:
                key = "dep_offline" if failures else "loading_data" if not data or data.get("stale") else "no_departures"
                info.append(dict(id=f"stop-{idx}", text=name + " · " + t(lang, key),
                                 pane="departures", stop=idx, emergency=False))
            for i, dep in enumerate(rows):
                when = t(lang, "cancelled") if dep.get("canceled") else t(lang, "now") if dep["minutes"] <= 0 else f"{dep['minutes']} min"
                text = f"{name} · {dep['line']} {t(lang, 'towards')} {dep.get('headsign') or '—'} · {when}"
                info.append(dict(id=f"stop-{idx}-{i}", text=text, pane="departures", stop=idx, emergency=False))
    alerts, alerts_complete = pid.alerts_snapshot()
    emergencies = [dict(id=a["id"], text=t(lang, "incident") + " · " + a["text"],
                        pane="pid", stop=None, emergency=True)
                   for a in alerts if a.get("kind", "mimoradnosti") == "mimoradnosti"]
    if not alerts_complete:
        info.append(dict(id="feed-status", text=t(lang, "alerts_incomplete"), pane="pid", stop=None, emergency=False))
    return info, emergencies


class Ticker:
    def __init__(self):
        self._info_i = 0
        self._incident_i = 0
        self._incident_turn = False
        self._current = None
        self._started = 0
        self._entries_at = -1
        self._render_key = None
        self._image = None
        self._rect = pygame.Rect(0, 0, 0, 0)
        self._last_surf = None
        self._last_paint_key = None
        self._last_overflow = 0

    def is_scrolling(self, now=None):
        """Return True while the current ticker item is actively scrolling pixels."""
        if self._current is None or self._last_overflow <= 0:
            return False
        now = time.monotonic() if now is None else now
        elapsed = now - self._started
        return 1.9 <= elapsed <= 2.1 + self._last_overflow / 55

    def draw(self, surf, area, weather, pid, lang, force=True):
        now = time.monotonic()
        second = (int(now), lang)
        if self._entries_at != second:
            self._info, self._incidents = entries(weather, pid, lang)
            self._entries_at = second
        group = self._incidents if self._incident_turn and self._incidents else self._info
        index = self._incident_i if self._incident_turn and self._incidents else self._info_i
        if not group:
            return False
        if self._current is None:
            self._current = group[index % len(group)]
            self._started = now
        else:
            # Refresh countdowns without restarting the scroll.
            refreshed = next((item for item in group if item["id"] == self._current["id"]), None)
            if refreshed is None:
                refreshed = group[index % len(group)]
                self._started = now
            self._current = refreshed
        item = self._current
        key = (item["text"], item["emergency"], lang, theme.current, ui.get_font)
        if key != self._render_key:
            text = item["text"] if len(item["text"]) <= 500 else item["text"][:499] + "…"
            self._image = ui.get_font(18, bold=True).render(text, True, theme.FG)
            self._render_key = key
        distance = max(0, now - self._started - 2) * 55
        overflow = max(0, self._image.get_width() - area.w + 28)
        self._last_overflow = overflow
        shift = min(distance, overflow)
        dest_x = int(area.x + 12 - shift)
        dest_y = area.centery - self._image.get_height() // 2
        paint_key = (self._render_key, tuple(area), dest_x)
        self._rect = area.copy()
        painted = False
        if force or surf is not self._last_surf or paint_key != self._last_paint_key:
            bg = theme.RED_DARK if item["emergency"] else theme.PANEL
            surf.fill(bg, area)
            pygame.draw.line(surf, theme.RED if item["emergency"] else theme.PANEL_HI,
                             area.topleft, area.topright, 2)
            old_clip = surf.get_clip()
            surf.set_clip(old_clip.clip(area.inflate(-12, -4)))
            surf.blit(self._image, (dest_x, dest_y))
            surf.set_clip(old_clip)
            self._last_surf = surf
            self._last_paint_key = paint_key
            painted = True
        if now - self._started >= 5 + overflow / 55:
            if item["emergency"]:
                self._incident_i += 1
            else:
                self._info_i += 1
            self._incident_turn = not item["emergency"] and bool(self._incidents)
            self._current = None
        return painted

    def hit(self, pos):
        if self._rect.collidepoint(pos):
            return self._current
        return None
