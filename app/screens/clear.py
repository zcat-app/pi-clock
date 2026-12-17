"""Clear Dark: compact top navigation, paired weather cards, clock-based speech."""
import pygame
from app import theme, ui
from app.i18n import t, localized_date, wmo_desc
from app.panes import weather_icon
from sources import namedays
from .common import (label, nav_button, speech_indicator, information, prepare_weather, number,
                     prepare_departures, stop_buttons, badge, departure_when,
                     empty_departures, viewport, scroll_marker, weather_stale_badge)

ORDER = ("weather", "departures", "pid", "health", "settings")


def shell(app, surf, now, active_id, alert_active):
    w, h = surf.get_size()
    app.clock_rect = pygame.Rect(10, 2, 190, 60)
    label(surf, now.strftime("%H:%M"), 49, pygame.Rect(14, 2, 188, 60), bold=True, shrink=True)
    label(surf, localized_date(now.date(), app.settings["lang"]).replace(", " + str(now.year), "").replace(" " + str(now.year), ""), 16,
          pygame.Rect(14, 60, 295, 25), theme.DIM)
    note = namedays.holiday_today(now.date()) or (namedays.nameday_today(now.date()) if app.settings["lang"] == "cs" else "")
    label(surf, note or "", 16, pygame.Rect(203, 10, 104, 46), theme.DIM)
    app.tab_rects = [pygame.Rect(0, 0, 0, 0) for _ in app.panes]
    for position, pane_id in enumerate(ORDER):
        index = next(i for i, p in enumerate(app.panes) if p.id == pane_id)
        rect = pygame.Rect(318 + position * (w - 322) // 5, 9, (w - 322) // 5 - 5, 74)
        nav_button(app, surf, index, rect, active_id, alert_active,
                   caption=t(app.settings["lang"], "nav_alerts") if pane_id == "pid" else None)
    bottom = h - 36
    return pygame.Rect(0, 90, w, bottom - 90)


def weather(pane, surf, rect, ctx):
    snap = prepare_weather(pane, ctx)
    lang = ctx["settings"]["lang"]
    current = snap["current"]
    if not current:
        label(surf, t(lang, "offline_retry" if (snap["fail"] or snap.get("status") == "error") else "loading_data"),
              24, rect, theme.DIM, align="center")
        return
    card = pygame.Rect(rect.x + 12, rect.y + 6, rect.w * 45 // 100 - 18, rect.h - 12)
    ui.rr(surf, card, theme.PANEL, radius=12)
    label(surf, snap["place"], 27, pygame.Rect(card.x + 16, card.y + 6, card.w - 32, 35), bold=True)
    image = weather_icon(current["code"], 82)
    surf.blit(image, image.get_rect(center=(card.x + 80, card.y + 106)))
    label(surf, number(current["temp"]) + "°", 94,
          pygame.Rect(card.x + 145, card.y + 38, card.w - 151, 114), bold=True, align="center", shrink=True)
    label(surf, wmo_desc(current["code"], lang), 27,
          pygame.Rect(card.x + 12, card.y + 152, card.w - 24, 36), bold=True, align="center")
    detail = t(lang, "feels") + " " + number(current["feels"]) + "° · " + t(lang, "wind") + " " + number(current["wind"]) + " km/h"
    label(surf, detail, 18, pygame.Rect(card.x + 12, card.y + 192, card.w - 24, 28),
          theme.DIM, align="center", shrink=True)
    weather_stale_badge(surf, pygame.Rect(card.x + 16, card.y + 234, card.w - 32, 28), snap, lang, size=16)
    daily = snap.get("today") or {}
    extra = t(lang, "precip") + " " + ("—" if current.get("precip") is None else f"{current['precip']:.1f} mm")
    if daily.get("tmin") is not None and daily.get("tmax") is not None:
        extra += " · " + number(daily["tmin"]) + "–" + number(daily["tmax"]) + "°"
    label(surf, extra, 16, pygame.Rect(card.x + 12, card.bottom - 52, card.w - 24, 24),
          theme.DIM, align="center", shrink=True)
    if daily.get("sunrise") and daily.get("sunset"):
        label(surf, f"{daily['sunrise']:%H:%M}–{daily['sunset']:%H:%M}", 16,
              pygame.Rect(card.x + 12, card.bottom - 28, card.w - 24, 24),
              theme.DIM, align="center", shrink=True)
    x = card.right + 12
    rows = snap["forecast"]
    for i, fc in enumerate(rows):
        height = card.h // max(1, len(rows))
        row = pygame.Rect(x, card.y + i * height, rect.right - x - 12, height - 6)
        ui.rr(surf, row, theme.PANEL, radius=8)
        label(surf, fc["label"], 25, pygame.Rect(row.x + 14, row.y, 85, row.h), bold=True, shrink=True)
        image = weather_icon(fc["code"], 35)
        surf.blit(image, image.get_rect(center=(row.centerx + 8, row.centery)))
        label(surf, number(fc["temp"]) + "°", 36,
              pygame.Rect(row.right - 108, row.y, 92, row.h), bold=True, align="right", shrink=True)


def departures(pane, surf, rect, ctx):
    if not ctx["pid"].enabled and not ctx["pid"].mock:
        pane.render(surf, rect, ctx)
        return
    stop_buttons(pane, surf, pygame.Rect(rect.x + 12, rect.y + 4, rect.w - 24, 46), ctx)
    snap, failed = prepare_departures(pane, ctx)
    rows = (snap or {}).get("departures", [])
    area = pygame.Rect(rect.x + 12, rect.y + 58, rect.w - 24, rect.h - 62)
    if not rows:
        empty_departures(surf, area, snap, failed, ctx["settings"]["lang"])
        return
    clip, indices = viewport(pane, surf, area, rows, 76)
    for i in indices:
        dep = rows[i]
        row = pygame.Rect(area.x, area.y + i * 76 - pane._scroll, area.w, 70)
        ui.rr(surf, row, theme.PANEL, radius=9)
        badge(surf, dep, pygame.Rect(row.x + 12, row.y + 12, 62, 46))
        label(surf, dep["headsign"] or "—", 28, pygame.Rect(row.x + 90, row.y, row.w - 365, row.h), bold=True)
        label(surf, dep.get("time") or "", 24, pygame.Rect(row.right - 258, row.y, 95, row.h),
              theme.DIM, align="right", shrink=True)
        label(surf, departure_when(dep, ctx["settings"]["lang"]), 32,
              pygame.Rect(row.right - 150, row.y, 135, row.h),
              theme.RED if dep.get("canceled") else theme.FG, True, "right", shrink=True)
    surf.set_clip(clip)
    scroll_marker(pane, surf, area, len(rows), 76)


def render(app, pane, surf, rect):
    renderer = {"weather": weather, "departures": departures}.get(pane.id)
    if renderer:
        renderer(pane, surf, rect, app.ctx)
    else:
        pane.render(surf, rect, app.ctx)


def footer(app, surf, pane, force_ticker=True, force_speech=True, backdrop=None):
    w, h = surf.get_size()
    t_changed = information(app, surf, pygame.Rect(0, h - 34, w, 34), force=force_ticker)
    s_changed = speech_indicator(app, surf, pygame.Rect(241, 49, 28, 28), force=force_speech, backdrop=backdrop)
    return bool(t_changed or s_changed)
