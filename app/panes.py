"""Panes — one class per topic. All layout computed from the given rect,
target: 800x480 (5" touchscreen), scales up cleanly."""
import hashlib
import pygame
from urllib.parse import urlparse

from . import theme, ui
from .i18n import format_countdown, t
from tts import texts

_ROW_CACHE_MAX_ENTRIES = 32
_ROW_CACHE_MAX_BYTES = 2 * 1024 * 1024
_ROW_CACHE_MAX_ITEM_BYTES = 160 * 1024
_ROW_CACHE_KEY_STR_MAX = 128


def _bounded_str_key(s):
    if isinstance(s, str) and len(s) > _ROW_CACHE_KEY_STR_MAX:
        return (len(s), hashlib.blake2b(s.encode("utf-8", "replace"), digest_size=16).digest())
    return s

WMO = {
    0: ("jasno", "clear_day", "\u2600"),
    1: ("skoro jasno", "clear_day", "\u2600"),
    2: ("polojasno", "partly_cloudy_day", "\u26c5"),
    3: ("zata\u017eeno", "cloud", "\u2601"),
    45: ("mlha", "foggy", "\u2601"),
    48: ("n\u00e1mrza", "foggy", "\u2601"),
    51: ("mrholen\u00ed", "rainy_light", "\u2602"),
    53: ("mrholen\u00ed", "rainy_light", "\u2602"),
    55: ("mrholen\u00ed", "rainy_light", "\u2602"),
    56: ("namrzaj\u00edc\u00ed mrholen\u00ed", "rainy_light", "\u2602"),
    57: ("namrzaj\u00edc\u00ed mrholen\u00ed", "rainy_light", "\u2602"),
    61: ("slab\u00fd d\u00e9\u0161\u0165", "rainy", "\u2602"),
    63: ("d\u00e9\u0161\u0165", "rainy", "\u2602"),
    65: ("siln\u00fd d\u00e9\u0161\u0165", "rainy_heavy", "\u2602"),
    66: ("n\u00e1led\u00ed", "ac_unit", "\u2602"),
    67: ("n\u00e1led\u00ed", "ac_unit", "\u2602"),
    71: ("slab\u00e9 sn\u011b\u017een\u00ed", "snowing", "\u2744"),
    73: ("sn\u011b\u017een\u00ed", "snowing", "\u2744"),
    75: ("siln\u00e9 sn\u011b\u017een\u00ed", "snowing_heavy", "\u2744"),
    77: ("sn\u00edhov\u00e1 zrna", "snowing", "\u2744"),
    80: ("p\u0159eh\u00e1n\u011bky", "rainy_light", "\u2602"),
    81: ("p\u0159eh\u00e1n\u011bky", "rainy", "\u2602"),
    82: ("prudk\u00e9 p\u0159eh\u00e1n\u011bky", "rainy_heavy", "\u2602"),
    85: ("sn\u011bhov\u00e9 p\u0159eh\u00e1n\u011bky", "cloudy_snowing", "\u2744"),
    86: ("sn\u011bhov\u00e9 p\u0159eh\u00e1n\u011bky", "cloudy_snowing", "\u2744"),
    95: ("bou\u0159ka", "thunderstorm", "\u26a1"),
    96: ("bou\u0159ka s krupobit\u00edm", "thunderstorm", "\u26a1"),
    99: ("bou\u0159ka s krupobit\u00edm", "thunderstorm", "\u26a1"),
}


def wmo(code):
    return WMO.get(code, ("\u2014", "air", "\u2022"))


def weather_icon(code, size, color=None):
    """Rendered icon Surface for a WMO code \u2014 Material Symbols, unicode fallback."""
    color = theme.FG if color is None else color
    _, mname, fallback = wmo(code)
    f = ui.get_icon_font(size)
    ch = ui.icon_char(mname) if f else None
    if f and ch:
        return f.render(ch, True, color)
    return ui.get_font(size).render(fallback, True, color)


def _temp_color(t):
    if t is None:
        return theme.FG
    if t <= 0:
        return (31, 95, 143) if theme.current == "daylight" else (140, 180, 245)
    if t >= 25:
        return theme.AMBER
    return theme.FG


class Pane:
    id = "pane"
    icon = None  # Material Symbols name, e.g. "warning"
    manual_only = False  # excluded from auto-rotation (shown on tap only)

    def __init__(self, label, dwell=20):
        self.label = label
        self.dwell = dwell

    def on_activate(self):
        """Called when this pane becomes the active one (auto or manual)."""

    def on_deactivate(self):
        """Called when this pane stops being the active one."""

    def handle_tap(self, pos):
        """Taps on pane content outside the main tab bar."""

    def handle_scroll(self, dy):
        """Vertical drag on the pane content (pixels)."""
        return False

    def speech_slot(self, lang):
        """Coalescing slot key for background speech warming."""
        return (self.id, None, lang)

    def spoken_text(self, ctx, lang=None):
        """Text read aloud when the pane content is tapped."""
        return ""

    def pregen_ready(self, ctx):
        """Return True when this pane's data is ready for background warming."""
        return True

    def pregen_text(self, ctx, lang=None):
        """Text eligible for background warming (empty while not ready)."""
        if not self.pregen_ready(ctx):
            return ""
        return self.spoken_text(ctx, lang=lang)

    def read_aloud(self, ctx):
        """Read this pane, or cancel its current speech on a repeated clock tap."""
        r = ctx.get("reader")
        if r is None:
            return
        if r.status()[0] is not None and r.pane_id == self.id:
            r.stop_playback(reason="user_stop")
            return
        r.pane_id = self.id
        r.play(self.spoken_text(ctx))

    def _auto_pregen(self, ctx, key):
        """Keep this pane's summary warm, always reconciling slot with the scheduler."""
        r = ctx.get("reader")
        if r is None or not r.enabled:
            return
        lang = ctx.get("settings", {}).get("lang") or r.lang
        slot = self.speech_slot(lang)
        if not r.available():
            r.pregen("", lang, slot=slot)
            return
        text = self.pregen_text(ctx, lang=lang)
        r.pregen(text, lang, slot=slot)

    def render(self, surf, rect, ctx):
        pass

    def _header(self, surf, rect, title, note=None, note_color=None, right_pad=14):
        note_color = theme.DIM if note_color is None else note_color
        if theme.current == "daylight" and self.id in ("pid", "health"):
            right_pad = max(right_pad, 68)
        f = ui.get_font(max(16, int(rect.h * 0.055)) + 4, bold=True)
        title_rect = ui.text(surf, title, f, (rect.x + 14, rect.y + 10), theme.FG)
        top = rect.y + 10 + f.get_height() + 10
        if note:
            nf = ui.get_font(13)
            max_w = max(20, (rect.right - right_pad) - (title_rect.right + 10) - 20)
            txt = ui.fit_text(note, nf, max_w)
            w = nf.size(txt)[0] + 20
            ui.chip(
                surf, txt, 13, (rect.right - right_pad - w, rect.y + 12),
                theme.PANEL_HI if note_color is theme.DIM else theme.RED_DARK, note_color,
            )
        return top


class WeatherPane(Pane):
    id = "weather"
    icon = "partly_cloudy_day"
    label_key = "tab_weather"

    def spoken_text(self, ctx, lang=None):
        r = ctx.get("reader")
        lang = lang or (r.lang if r else "cs")
        return texts.weather_text(ctx["weather"].snapshot(), lang)

    def render(self, surf, rect, ctx):
        self._ctx = ctx
        lang = ctx["settings"].get("lang", "cs")
        snap = ctx["weather"].snapshot()
        self._auto_pregen(ctx, ("w", snap["fetched_at"], lang))
        note = None
        note_col = theme.DIM
        if snap["fetched_at"]:
            hhmm = snap["fetched_at"].strftime("%H:%M")
            note = t(lang, "stale_since", hhmm) if snap.get("stale") else t(lang, "updated", hhmm)
            note_col = theme.AMBER if snap.get("stale") else theme.DIM
        elif snap.get("stale"):
            note = t(lang, "stale_data")
            note_col = theme.AMBER
        top = self._header(surf, rect, t(lang, "weather_title", snap["place"] or "Praha"), note, note_col)
        if snap.get("nowcast"):
            ui.chip(surf, "☂ " + t(lang, "rain_from", snap["nowcast"][0]["dt"].strftime("%H:%M")),
                    15, (rect.x + 14, top), theme.AMBER)
            top += 34  # rain nowcast banner
        bottom = rect.bottom - 12

        if snap["status"] != "ok" or not snap["current"]:
            msg = t(lang, "offline_retry" if (snap.get("fail") or snap.get("status") == "error") else "loading_data")
            f = ui.get_font(18)
            ui.text(surf, msg, f, (rect.centerx - f.size(msg)[0] // 2, rect.centery), theme.DIM)
            return

        cur = snap["current"]
        from app.i18n import wmo_desc
        desc = wmo_desc(cur["code"], lang)

        # -- left card: now -------------------------------------------------
        cw = int(rect.w * 0.40)
        card = pygame.Rect(rect.x + 12, top, cw, bottom - top)
        ui.rr(surf, card, theme.PANEL, radius=16)
        big_size = max(12, int(card.h * 0.24))
        big = ui.get_font(big_size, bold=True)
        temp_str = "—" if cur["temp"] is None else f"{round(cur['temp'])}°"
        iimg = weather_icon(cur["code"], int(card.h * 0.18))
        while big_size > 12 and big.size(temp_str)[0] + 14 + iimg.get_width() > card.w - 20:
            big_size -= 2
            big = ui.get_font(big_size, bold=True)
        timg = big.render(temp_str, True, _temp_color(cur["temp"]))
        ty = card.y + int(card.h * 0.08)
        total = timg.get_width() + 14 + iimg.get_width()
        surf.blit(timg, (card.centerx - total // 2, ty))
        surf.blit(iimg, (card.centerx - total // 2 + timg.get_width() + 14, ty + big.get_height() - iimg.get_height() - 6))
        df = ui.get_font(int(card.h * 0.07))
        ui.text(surf, desc, df, (card.centerx - df.size(desc)[0] // 2, ty + big.get_height() + 6), theme.DIM)
        rows = [
            (t(lang, "feels"), ("—" if cur["feels"] is None else f"{round(cur['feels'])}°C")),
            (t(lang, "wind"), ("—" if cur["wind"] is None else f"{round(cur['wind'])} km/h")),
            (t(lang, "precip"), ("—" if cur["precip"] is None else f"{cur['precip']:.1f} mm")),
        ]
        td = snap.get("today")
        if td:
            if td.get("tmin") is not None and td.get("tmax") is not None:
                rows.append((t(lang, "today"),
                             f"{round(td['tmin'])}–{round(td['tmax'])}°"))
            if td.get("sunrise") is not None and td.get("sunset") is not None:
                rows.append((t(lang, "sun"),
                             f"{td['sunrise']:%H:%M}–{td['sunset']:%H:%M}"))
        ry = ty + big.get_height() + df.get_height() + 18
        lf = ui.get_font(int(card.h * 0.062))
        vf = ui.get_font(int(card.h * 0.062), bold=True)
        for label, val in rows:
            surf.blit(lf.render(f"{label:8s}", True, theme.DIM), (card.x + 22, ry))
            surf.blit(vf.render(val, True, theme.FG), (card.x + 22 + lf.size("pocitovo ")[0], ry))
            ry += lf.get_height() + 10

        # -- right column: +3/+6/+12/+24 ------------------------------------
        x0 = card.right + 12
        area = pygame.Rect(x0, top, rect.right - 12 - x0, bottom - top)
        n = len(snap["forecast"]) or 1
        rh = (area.h - 8 * (n - 1)) / n
        val_f = ui.get_font(int(rh * 0.34), bold=True)
        dim_f = ui.get_font(int(rh * 0.30))
        # Give each item a separate cell. The fallback weather glyph and
        # negative temperatures can be wider than the icon font.
        for i, fc in enumerate(snap["forecast"]):
            r = pygame.Rect(area.x, area.y + i * (rh + 8), area.w, rh)
            ui.rr(surf, r, theme.PANEL, radius=12)
            rain = f"☂ {fc['rain'] if fc['rain'] is not None else '–'}%"
            rain_color = theme.AMBER if (fc["rain"] or 0) >= 60 else theme.DIM
            cells = [
                ui.get_font(rh * 0.26).render(fc["label"], True, theme.ACCENT),
                weather_icon(fc["code"], int(rh * 0.44)),
                dim_f.render(fc["dt"].strftime("%H:%M"), True, theme.DIM),
                val_f.render(("—" if fc["temp"] is None else f"{round(fc['temp'])}°"), True, _temp_color(fc["temp"])),
                dim_f.render(rain, True, rain_color),
            ]
            edges = (0, 0.20, 0.34, 0.56, 0.74, 1)
            for j, img in enumerate(cells):
                left = r.left + round(r.width * edges[j])
                right = r.left + round(r.width * edges[j + 1])
                width = max(1, right - left - 12)
                if img.get_width() > width:
                    height = max(1, round(img.get_height() * width / img.get_width()))
                    img = pygame.transform.smoothscale(img, (width, height))
                dest = img.get_rect(center=((left + right) // 2, r.centery))
                if j == 0:
                    ui.rr(surf, dest.inflate(10, 8), theme.PANEL_HI, radius=10)
                surf.blit(img, dest)


class HealthPane(Pane):
    id = "health"
    icon = "dns"
    label_key = "tab_health"
    MIN_ROW_H = 44
    MAX_ROW_H = 64
    ROW_GAP = 8

    def on_activate(self):
        self._scroll = 0.0

    def handle_scroll(self, dy):
        limit = getattr(self, "_max_scroll", None)
        nxt = max(0.0, getattr(self, "_scroll", 0.0) - dy)
        if limit is not None:
            nxt = min(nxt, float(limit))
        self._scroll = nxt
        return bool(dy)

    def pregen_ready(self, ctx):
        health = ctx.get("health")
        if health is None:
            return False
        rows = health.snapshot()
        return bool(rows) and all(row.get("ok") is not None for row in rows)

    def spoken_text(self, ctx, lang=None):
        rows = ctx["health"].snapshot()
        r = ctx.get("reader")
        lang = lang or (r.lang if r else "cs")
        if not rows:
            return ""
        ok = [x for x in rows if x.get("ok")]
        down = [x["name"] for x in rows if x.get("ok") is False]
        if lang == "en":
            s = f"{len(ok)} of {len(rows)} services up"
            if down:
                s += ". Down: " + ", ".join(down)
        else:
            s = f"{len(ok)} z {len(rows)} služeb v pořádku"
            if down:
                s += ". Nedostupné: " + ", ".join(down)
        return s + "."

    def render(self, surf, rect, ctx):
        self._ctx = ctx
        lang = ctx["settings"].get("lang", "cs")
        rows = ctx["health"].snapshot()
        # speak-cache only when a service actually flips state
        self._auto_pregen(ctx, ("h", tuple((r["name"], r.get("ok")) for r in rows), lang))
        note = t(lang, "checks_every", ctx["cfg"].get("health", {}).get("poll_seconds", 60))
        top = self._header(surf, rect, t(lang, "health_title"), note)
        self._max_scroll = 0
        if not rows:
            ui.text(surf, t(lang, "no_services"), ui.get_font(18), (rect.x + 14, top), theme.DIM)
            return

        # Reserve dedicated footer space below the service list for the summary chip.
        summary_h = ui.get_font(13).get_height() + 12
        summary_y = rect.bottom - summary_h - 8
        list_bottom = summary_y - 10
        viewport = pygame.Rect(rect.x, top, rect.w, max(0, list_bottom - top))

        n = len(rows)
        gap = self.ROW_GAP
        fit_rh = (viewport.h - gap * (n - 1)) / n if n else self.MAX_ROW_H
        rh = max(self.MIN_ROW_H, min(self.MAX_ROW_H, int(fit_rh)))
        step = rh + gap
        content_h = n * step - gap
        max_scroll = max(0, content_h - viewport.h)
        self._max_scroll = max_scroll
        self._scroll = max(0.0, min(getattr(self, "_scroll", 0.0), float(max_scroll)))

        name_f = ui.get_font(int(rh * 0.36), bold=True)
        sub_f = ui.get_font(int(rh * 0.26))
        stat_f = ui.get_font(int(rh * 0.32), bold=True)
        ok_n = sum(1 for r in rows if r.get("ok"))

        old_clip = surf.get_clip()
        surf.set_clip(old_clip.clip(viewport))
        card_w = rect.w - (28 if max_scroll > 0 else 24)
        cache_meta = (card_w, rh, lang, theme.current, ui.get_font)
        if getattr(self, "_row_cache_meta", None) != cache_meta:
            self._row_cache_meta = cache_meta
            self._row_cache = {}
            self._row_cache_bytes = 0
        row_cache = self._row_cache

        for i, r in enumerate(rows):
            y = int(round(top + i * step - self._scroll))
            rr = pygame.Rect(rect.x + 12, y, card_w, rh)
            if rr.bottom <= viewport.top or rr.top >= viewport.bottom:
                continue
            ui.rr(surf, rr, theme.PANEL, radius=12)
            ok = r.get("ok")
            col = theme.GREEN if ok else (theme.DIM if ok is None else theme.RED)
            pygame.draw.circle(surf, col, (rr.x + 26, rr.centery), max(7, int(rh * 0.14)))

            checked_str = (r.get("checked_at") and r["checked_at"].strftime("%H:%M:%S")) if ok else ""
            rkey = (
                _bounded_str_key(r["name"]),
                _bounded_str_key(r.get("url", "")),
                bool(r.get("local")),
                ok,
                checked_str or "",
            )
            cached_row = row_cache.get(rkey)
            if cached_row is None:
                if ok:
                    right, rcol = checked_str or "", theme.DIM
                elif ok is None:
                    right, rcol = "…", theme.DIM
                else:
                    right, rcol = t(lang, "down"), theme.RED
                stat_w = stat_f.size(right)[0]
                stat_dx = card_w - 16 - stat_w
                stat_dy = rh // 2 - stat_f.get_height() // 2
                stat_img = stat_f.render(right, True, rcol)

                max_text_w = max(24, stat_dx - 12 - 52)
                name = ui.fit_text(r["name"], name_f, max_text_w)
                host = urlparse(r.get("url", "")).netloc or r.get("url", "")
                tag = t(lang, "local") if r.get("local") else t(lang, "remote")
                sub = ui.fit_text(f"{host} · {tag}", sub_f, max_text_w)

                pad_y = max(3, int(rh * 0.11))
                name_h = name_f.get_height()
                sub_h = sub_f.get_height()
                if name_h + sub_h + 2 * pad_y + 2 <= rh:
                    name_dy = pad_y
                    sub_dy = rh - pad_y - sub_h
                else:
                    name_dy = max(2, (rh - (name_h + sub_h + 2)) // 2)
                    sub_dy = name_dy + name_h + 2
                name_img = name_f.render(name, True, theme.FG)
                sub_img = sub_f.render(sub, True, theme.DIM)
                cached_row = (stat_img, stat_dx, stat_dy, name_img, name_dy, sub_img, sub_dy)
                item_bytes = sum(
                    img.get_width() * img.get_height() * img.get_bytesize()
                    for img in (stat_img, name_img, sub_img)
                    if isinstance(img, pygame.Surface)
                )
                if item_bytes <= _ROW_CACHE_MAX_ITEM_BYTES:
                    if (len(row_cache) >= _ROW_CACHE_MAX_ENTRIES
                            or getattr(self, "_row_cache_bytes", 0) + item_bytes > _ROW_CACHE_MAX_BYTES):
                        row_cache.clear()
                        self._row_cache_bytes = 0
                    row_cache[rkey] = cached_row
                    self._row_cache_bytes = getattr(self, "_row_cache_bytes", 0) + item_bytes

            stat_img, stat_dx, stat_dy, name_img, name_dy, sub_img, sub_dy = cached_row
            surf.blit(stat_img, (rr.x + stat_dx, rr.y + stat_dy))
            surf.blit(name_img, (rr.x + 52, rr.y + name_dy))
            surf.blit(sub_img, (rr.x + 52, rr.y + sub_dy))
        surf.set_clip(old_clip)

        if max_scroll > 0 and viewport.h > 0:
            bar_h = max(24, int(viewport.h * viewport.h / content_h))
            bar_y = viewport.top + int((viewport.h - bar_h) * (self._scroll / max_scroll))
            pygame.draw.rect(surf, theme.PANEL_HI,
                             (rect.right - 8, bar_y, 4, bar_h), border_radius=2)

        # summary chip strictly below viewport
        sc = theme.GREEN if ok_n == n else (theme.RED if ok_n == 0 else theme.AMBER)
        ui.chip(surf, t(lang, "summary", ok_n, n), 13, (rect.x + 14, summary_y), sc)


class PidPane(Pane):
    id = "pid"
    icon = "warning"
    label_key = "tab_pid"

    def __init__(self, label, dwell=20):
        super().__init__(label, dwell)
        self._rendered_alert_ids = ()

    def on_activate(self):
        self._scroll = 0
        self._rendered_alert_ids = ()

    def on_deactivate(self):
        self._rendered_alert_ids = ()

    def handle_scroll(self, dy):
        self._scroll = max(0, getattr(self, "_scroll", 0) - dy)
        return bool(dy)

    def pregen_ready(self, ctx):
        pid = ctx.get("pid")
        if pid is None:
            return False
        return bool(getattr(pid, "alerts_ready", True))

    def spoken_text(self, ctx, lang=None):
        pid = ctx["pid"]
        lang = lang or ctx["reader"].lang
        alerts, complete = pid.alerts_snapshot()
        if alerts:
            return texts.alerts_text(alerts, lang, complete=complete)
        return t(lang, "no_disruptions" if complete else "alerts_unavailable")

    def render(self, surf, rect, ctx):
        self._ctx = ctx
        lang = ctx["settings"].get("lang", "cs")
        pid = ctx["pid"]
        alerts, complete = pid.alerts_snapshot()
        self._rendered_alert_ids = ()
        self._auto_pregen(ctx, ("pid", tuple(a["id"] for a in alerts), complete, lang))
        if complete:
            note = str(len(alerts))
            note_col = theme.DIM
        else:
            note = (f"{len(alerts)} · {t(lang, 'alerts_incomplete')}"
                    if alerts else t(lang, "alerts_incomplete"))
            note_col = theme.AMBER
        if lang == "en":
            note += " · Czech feed"
        top = self._header(surf, rect, t(lang, "pid_title"), note, note_col)
        if not alerts:
            msg = t(lang, "no_disruptions" if complete else "alerts_unavailable")
            ui.text(surf, msg, ui.get_font(20), (rect.x + 14, top + 20), theme.DIM)
            return
        row_h = 84
        viewport = pygame.Rect(rect.x, top, rect.w, max(0, rect.bottom - top))
        self._scroll = min(getattr(self, "_scroll", 0), max(0, len(alerts) * row_h - viewport.h))
        first = int(self._scroll // row_h)
        clip = surf.get_clip()
        visible_clip = clip.clip(viewport)
        surf.set_clip(visible_clip)
        font = ui.get_font(17, bold=True)
        detail_f = ui.get_font(14)
        visible_ids = []
        for i in range(first, min(len(alerts), first + viewport.h // row_h + 2)):
            alert = alerts[i]
            card = pygame.Rect(rect.x + 12, top + i * row_h - self._scroll, rect.w - 24, row_h - 5)
            incident = alert.get("kind", "mimoradnosti") == "mimoradnosti"
            ui.rr(surf, card, theme.RED_DARK if incident else theme.PANEL, radius=12)
            title_visible = False
            for j, line in enumerate(ui.wrap(alert["text"], font, card.w - 24)[:2]):
                drawn = ui.text(surf, line, font, (card.x + 12, card.y + 5 + j * font.get_height()), theme.FG)
                if visible_clip.colliderect(drawn):
                    title_visible = True
            if title_visible:
                visible_ids.append(alert["id"])
            detail = t(lang, "incident" if incident else "closure")
            if alert.get("lines"):
                detail += " · " + alert["lines"]
            old_clip = surf.get_clip()
            surf.set_clip(old_clip.clip(card.inflate(-16, 0)))
            ui.text(surf, detail, detail_f, (card.x + 12, card.bottom - 22), theme.DIM)
            surf.set_clip(old_clip)
        surf.set_clip(clip)
        self._rendered_alert_ids = tuple(visible_ids)


# PID-style line badge colors
METRO_COLORS = {"A": (0, 165, 80), "B": (245, 215, 0), "C": (213, 45, 55), "D": (255, 150, 40)}
TYPE_COLORS = {0: (151, 38, 48), 2: (18, 105, 85), 3: (0, 105, 180),
               4: (0, 120, 170), 7: (110, 95, 60)}
TYPE_ICONS = {0: "tram", 1: "directions_subway", 2: "train",
              3: "directions_bus", 4: "sailing", 7: "cable_car"}


def _line_badge(surf, x, cy, line, rtype, rh):
    f = ui.get_font(int(rh * 0.38), bold=True)
    txt = line or "?"
    if rtype == 1 and txt.upper() in METRO_COLORS:
        bg = METRO_COLORS[txt.upper()]
        fg = (25, 25, 25) if txt.upper() == "B" else (255, 255, 255)
    else:
        bg, fg = TYPE_COLORS.get(rtype, (95, 100, 110)), (255, 255, 255)
    h = int(rh * 0.72)
    w = max(h, f.size(txt)[0] + int(h * 0.5))
    r = pygame.Rect(int(x), int(cy - h / 2), w, h)
    ui.rr(surf, r, bg, radius=8)
    surf.blit(f.render(txt, True, fg),
              (r.centerx - f.size(txt)[0] // 2, r.centery - f.get_height() // 2))
    return r.right


class DeparturesPane(Pane):
    """Per-stop departures; taller rows, touch-scrollable; tap content
    to hear a summary. Auto-rotation always resets to the default stop."""
    id = "departures"
    icon = "tram"
    label_key = "tab_dep"
    ROW_H = 62  # bigger items, scroll when they overflow

    def __init__(self, label, dwell=15):
        super().__init__(label, dwell)
        self.sub_idx = 0
        self._sub_rects = []
        self._pid = None
        self._ctx = None
        self._scroll = 0.0
        self._pending_stop = None

    def speech_slot(self, lang):
        return (self.id, self.sub_idx, lang)

    def on_activate(self):
        pid = self._pid
        old_sub = self.sub_idx
        if pid is not None and pid.enabled and not pid.mock:
            target = self._pending_stop if self._pending_stop is not None else pid.default_idx()
            self.sub_idx = target
            pid.set_active(self.sub_idx)
            pid.set_visible(True)
        elif self._pending_stop is not None:
            self.sub_idx = self._pending_stop
            if pid is not None:
                pid.set_active(self.sub_idx)
        self._pending_stop = None
        self._scroll = 0.0
        if self.sub_idx != old_sub and self._ctx is not None:
            reader = self._ctx.get("reader")
            if reader is not None:
                reader.stop_playback(reason="stop_reset")

    def on_deactivate(self):
        if self._pid is not None:
            self._pid.set_visible(False)

    def spoken_text(self, ctx, lang=None):
        pid = ctx.get("pid")
        if pid is None or not pid.stops:
            return ""
        snap, _ = pid.snapshot(self.sub_idx)
        deps = (snap or {}).get("departures", [])
        r = ctx.get("reader")
        lang = lang or (r.lang if r else "cs")
        return texts.departures_text(deps, lang)

    def handle_tap(self, pos):
        for i, r in enumerate(self._sub_rects):
            if r.collidepoint(pos):
                changed = (i != self.sub_idx)
                self.sub_idx = i
                self._scroll = 0.0
                if self._pid is not None:
                    self._pid.set_active(i)
                if changed and self._ctx is not None:
                    reader = self._ctx.get("reader")
                    if reader is not None:
                        reader.stop_playback(reason="stop_change")
                return True
        return False

    def handle_scroll(self, dy):
        self._scroll = max(0.0, self._scroll - dy)  # finger down (dy>0) reveals earlier rows
        return bool(dy)

    def render(self, surf, rect, ctx):
        pid = ctx["pid"]
        if self._pid is None:
            self._pid = pid
            self.on_activate()
        self._ctx = ctx
        lang = ctx["settings"].get("lang", "cs")
        if not pid.enabled and not pid.mock:
            top = self._header(surf, rect, t(lang, "dep_title"), t(lang, "needs_key"))
            f = ui.get_font(16)
            y = top + 16
            for ln in (t(lang, "dep_hint1"), t(lang, "dep_hint2")):
                surf.blit(f.render(ln, True, theme.DIM), (rect.x + 14, y))
                y += f.get_height() + 8
            return

        snap, fail = pid.snapshot(self.sub_idx)
        stale = snap and snap.get("stale")
        if stale:
            note = t(lang, "stale_since", snap["fetched_at"].strftime("%H:%M"))
        elif snap:
            note = t(lang, "updated", snap["fetched_at"].strftime("%H:%M:%S"))
        else:
            note = t(lang, "offline_retry" if fail else "loading_data")
        top = self._header(surf, rect, t(lang, "dep_title"), note, theme.AMBER if fail or stale else theme.DIM)
        self._auto_pregen(ctx, ("d", self.sub_idx,
                                snap and snap["fetched_at"], lang))

        # --- per-stop sub-tabs -------------------------------------------------
        st_h = 34
        y0 = top + 4
        f_sub = ui.get_font(15, bold=True)
        x = rect.x + 12
        self._sub_rects = []
        n_stops = max(1, len(pid.stops))
        max_label_w = min(140, max(44, (rect.w - 24 - 8 * (n_stops - 1)) // n_stops - 24))
        for i, s in enumerate(pid.stops):
            label = ui.fit_text(s.get("label") or s["name"], f_sub, max_label_w)
            w = f_sub.size(label)[0] + 24
            r = pygame.Rect(int(x), y0, w, st_h)
            self._sub_rects.append(r)
            active_sub = (i == self.sub_idx)
            ui.rr(surf, r, theme.ACCENT if active_sub else theme.PANEL_HI, radius=st_h // 2)
            surf.blit(f_sub.render(label, True, (255, 255, 255) if active_sub else theme.DIM),
                      (r.x + 12, r.y + (st_h - f_sub.get_height()) // 2))
            x += w + 8

        # --- rows (scrollable, clipped) ----------------------------------------
        rows_top = y0 + st_h + 10
        bottom = rect.bottom - 12
        area_h = bottom - rows_top
        if not snap or not snap["departures"]:
            f = ui.get_font(17)
            message = "dep_offline" if fail else ("loading_data" if stale or not snap else "no_departures")
            surf.blit(f.render(t(lang, message), True, theme.DIM),
                      (rect.x + 16, rows_top + 8))
            return
        deps = snap["departures"][:10]
        rh = self.ROW_H
        content_h = len(deps) * rh
        max_scroll = max(0, content_h - area_h)
        self._scroll = max(0.0, min(self._scroll, max_scroll))

        hf = ui.get_font(int(rh * 0.33))
        mf = ui.get_font(int(rh * 0.38), bold=True)
        df = ui.get_font(int(rh * 0.26))
        ifont = ui.get_icon_font(int(rh * 0.40)) if ui.icons_available() else None
        clip = pygame.Rect(rect.x, rows_top, rect.w, area_h)
        surf.set_clip(clip)
        first = int(self._scroll // rh)
        y = rows_top - (self._scroll - first * rh)
        for dep in deps[first:]:
            if y >= bottom:
                break
            self._render_row(surf, rect, y, rh, dep, hf, mf, df, ifont, lang)
            y += rh
        surf.set_clip(None)

        if max_scroll > 0:  # scrollbar
            bar_h = max(30, area_h * area_h / content_h)
            bar_y = rows_top + (area_h - bar_h) * (self._scroll / max_scroll)
            pygame.draw.rect(surf, theme.PANEL_HI,
                             (rect.right - 8, bar_y, 4, bar_h), border_radius=2)

    def _render_row(self, surf, rect, y, rh, dep, hf, mf, df, ifont, lang="cs"):
        rr_ = pygame.Rect(rect.x + 12, int(y), rect.w - 24, rh - 8)
        ui.rr(surf, rr_, theme.PANEL, radius=12)
        cy = rr_.centery
        x = rr_.x + 10
        iname = TYPE_ICONS.get(dep["type"])
        ch = ui.icon_char(iname) if (ifont and iname) else None
        if ch:
            img = ifont.render(ch, True, theme.DIM)
            surf.blit(img, (x, cy - img.get_height() // 2))
            x += img.get_width() + 10
        x = _line_badge(surf, x, cy, dep["line"], dep["type"], rh) + 12
        if dep["substitute"]:
            x = ui.chip(surf, t(lang, "substitute"), int(rh * 0.20), (x, cy - 11), theme.AMBER).right + 10
        term = self._pid.terminal_for(dep) if self._pid is not None else None
        txt = dep["headsign"] or "—"
        extra = ""
        if term and dep["headsign"] and dep["headsign"] != term:
            extra = t(lang, "usual_terminal", term)
        if dep["night"]:
            txt = "☾ " + txt
        canceled = bool(dep.get("canceled"))
        if canceled:
            txt = txt + "  · " + t(lang, "cancelled")
            main_col = theme.DIM
        else:
            main_col = theme.FG
        m = dep.get("minutes")
        if canceled:
            ctext = t(lang, "cancelled")
            right_w = 14 + df.size(ctext)[0]
        else:
            mtxt = format_countdown(m, lang)
            time_txt = dep.get("time")
            delay_txt = f"+{dep['delay_min']}" if dep.get("delay_min") else None
            right_w = 14 + mf.size(mtxt)[0]
            if time_txt:
                right_w += 8 + df.size(time_txt)[0]
            if delay_txt:
                right_w += 8 + df.size(delay_txt)[0]
        limit_x = rr_.right - right_w - 12
        room = max(0, limit_x - x)
        txt = ui.fit_text(txt, hf, room)
        if txt:
            surf.blit(hf.render(txt, True, main_col), (x, cy - hf.get_height() // 2))
        if extra and not canceled:
            ex_x = x + (hf.size(txt)[0] + 8 if txt else 0)
            extra = ui.fit_text(extra, df, limit_x - ex_x)
            if extra and extra != "…":
                surf.blit(df.render(extra, True, theme.AMBER), (ex_x, cy - df.get_height() // 2))
        if canceled:
            surf.blit(df.render(ctext, True, theme.RED),
                      (rr_.right - 14 - df.size(ctext)[0], cy - df.get_height() // 2))
            return
        mcol = theme.FG if (m is None or m > 3) else theme.GREEN
        mx = rr_.right - 14 - mf.size(mtxt)[0]
        surf.blit(mf.render(mtxt, True, mcol), (mx, cy - mf.get_height() // 2))
        if time_txt:
            mx = mx - 8 - df.size(time_txt)[0]
            surf.blit(df.render(time_txt, True, theme.DIM), (mx, cy - df.get_height() // 2))
        if delay_txt:
            mx = mx - 8 - df.size(delay_txt)[0]
            surf.blit(df.render(delay_txt, True, theme.AMBER), (mx, cy - df.get_height() // 2))


def _flag(surf, rect, code):
    """Tiny hand-drawn flags (no emoji font needed)."""
    x, y, w, h = rect
    if code == "cs":
        surf.fill((245, 245, 245), rect)
        surf.fill((213, 45, 45), (x, y + h // 2, w, h - h // 2))
        pygame.draw.polygon(surf, (0, 60, 175),
                            [(x, y), (x, y + h), (x + int(w * 0.42), y + h // 2)])
    else:  # us
        surf.fill((188, 30, 45), rect)
        for i in range(1, 7, 2):
            surf.fill((245, 245, 245), (x, y + i * h // 7, w, h // 7))
        surf.fill((20, 50, 120), (x, y, int(w * 0.44), int(h * 0.58)))
    pygame.draw.rect(surf, theme.FG, rect, 1)


class SettingsPane(Pane):
    """Language (switches whole UI + voice) + sound on/off.
    Manual-only: never part of auto-rotation."""
    id = "settings"
    icon = "tune"
    label_key = "tab_settings"
    manual_only = True

    def __init__(self, label, dwell=20):
        super().__init__(label, dwell)
        self._ctx = None
        self._lang_rects = []
        self._snd_rect = None

    def render(self, surf, rect, ctx):
        self._ctx = ctx
        st = ctx["settings"]
        lang = st["lang"]
        top = self._header(surf, rect, t(lang, "settings_title")) + 4
        gap = 16
        left_width = (rect.w - 40) * 52 // 100
        left = pygame.Rect(rect.x + 12, top, left_width, 296)
        right = pygame.Rect(left.right + gap, top, rect.right - left.right - gap - 12, 170)
        sound = pygame.Rect(right.x, top + 186, right.w, 110)
        self._sections = {"themes": left, "language": right, "sound": sound}
        for key, section in self._sections.items():
            ui.rr(surf, section, theme.PANEL, radius=12)
            pygame.draw.rect(surf, theme.PANEL_HI, section, 1, border_radius=12)
            ui.text(surf, t(lang, key), ui.get_font(20, True),
                    (section.x + 16, section.y + 12), theme.FG)

        self._skin_rects = []
        for i, skin in enumerate(theme.SKINS):
            r = pygame.Rect(left.x + 16, left.y + 44 + i * 60, left.w - 32, 50)
            self._skin_rects.append((skin, r))
            active = st.get("skin", "original") == skin
            ui.rr(surf, r, theme.ACCENT if active else theme.BG, radius=8)
            font = ui.get_font(20, True)
            text = t(lang, "skin_" + skin)
            surf.blit(font.render(text, True, theme.ON_ACCENT if active else theme.FG),
                      (r.x + 18, r.centery - font.get_height() // 2))

        self._lang_rects = []
        for i, (code, name) in enumerate((("cs", "Čeština"), ("en", "English"))):
            r = pygame.Rect(right.x + 16, right.y + 44 + i * 60, right.w - 32, 50)
            self._lang_rects.append((code, r))
            ui.rr(surf, r, theme.BG, radius=8)
            pygame.draw.rect(surf, theme.ACCENT if st["lang"] == code else theme.PANEL_HI,
                             r, 2, border_radius=8)
            _flag(surf, pygame.Rect(r.x + 14, r.centery - 10, 30, 20), code)
            font = ui.get_font(20, True)
            surf.blit(font.render(name, True, theme.FG), (r.x + 60, r.centery - font.get_height() // 2))

        self._snd_rect = pygame.Rect(sound.x + 16, sound.y + 44, sound.w - 32, 50)
        ui.rr(surf, self._snd_rect, theme.BG, radius=8)
        on = bool(st["sound"])
        font = ui.get_font(20, True)
        text = t(lang, "on" if on else "off")
        surf.blit(font.render(text, True, theme.FG),
                  (self._snd_rect.x + 16, self._snd_rect.centery - font.get_height() // 2))
        char = ui.icon_char("volume_up" if on else "volume_off")
        font = ui.get_icon_font(26)
        if char and font:
            surf.blit(font.render(char, True, theme.GREEN if on else theme.RED),
                      (self._snd_rect.right - 42, self._snd_rect.y + 10))

    def handle_tap(self, pos):
        if self._ctx is None:
            return False
        st = self._ctx["settings"]
        for skin, rect in getattr(self, "_skin_rects", []):
            if rect.collidepoint(pos):
                st["skin"] = skin
                self._ctx["save_settings"](st)
                return True
        for code, rect in self._lang_rects:
            if rect.collidepoint(pos):
                changed = (st["lang"] != code)
                if changed:
                    self._ctx["reader"].stop_playback(reason="lang_change")
                st["lang"] = code
                self._ctx["reader"].set_lang(code)
                self._ctx["save_settings"](st)
                if changed:
                    self._ctx["pregen_all"]()
                return True
        if self._snd_rect and self._snd_rect.collidepoint(pos):
            st["sound"] = not st["sound"]
            self._ctx["reader"].set_enabled(st["sound"])
            self._ctx["save_settings"](st)
            if st["sound"]:
                self._ctx["pregen_all"]()
            return True
        return False


def build_panes(cfg):
    rot = cfg.get("rotation", {})
    return [
        WeatherPane("", rot.get("weather_seconds", 25)),
        PidPane("", rot.get("pid_seconds", 20)),
        DeparturesPane("", rot.get("departures_seconds", 15)),
        HealthPane("", rot.get("health_seconds", 20)),
        SettingsPane("", 20),
    ]
