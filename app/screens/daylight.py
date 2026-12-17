"""Daylight: an open ivory canvas with a side menu and ruled departure rows."""
import pygame
from app import theme
from app.i18n import t, localized_date, wmo_desc
from app.panes import weather_icon
from sources import namedays
from .common import (label, nav_button, speech_indicator, information, number, prepare_weather,
                     prepare_departures, stop_buttons, badge, departure_when,
                     empty_departures, viewport, scroll_marker, weather_stale_badge)

ORDER = ("weather", "departures", "pid", "health", "settings")


def shell(app, surf, now, active_id, alert_active):
    w, h = surf.get_size()
    app.tab_rects = [pygame.Rect(0, 0, 0, 0) for _ in app.panes]
    for position, pane_id in enumerate(ORDER):
        index = next(i for i, p in enumerate(app.panes) if p.id == pane_id)
        rect = pygame.Rect(6, 6 + position * (h - 46) // 5, 88, (h - 46) // 5 - 5)
        nav_button(app, surf, index, rect, active_id, alert_active, size=35,
                   caption=t(app.settings["lang"], "nav_alerts") if pane_id == "pid" else None, plain=True)
    pygame.draw.line(surf, theme.PANEL_HI, (100, 0), (100, h - 36), 1)
    app.clock_rect = pygame.Rect(110, 2, 250, 80)
    label(surf, now.strftime("%H:%M"), 59, pygame.Rect(114, 3, 246, 78), bold=True, shrink=True)
    label(surf, localized_date(now.date(), app.settings["lang"]), 18,
          pygame.Rect(378, 8, w - 392, 31), bold=True, align="right")
    name = namedays.holiday_today(now.date()) or (namedays.nameday_today(now.date()) if app.settings["lang"] == "cs" else "")
    label(surf, name or "", 22, pygame.Rect(380, 42, w - 394, 31), theme.DIM, align="right")
    pygame.draw.line(surf, theme.DIM, (112, 87), (w - 14, 87), 1)
    bottom = h - 36
    return pygame.Rect(104, 94, w - 104, bottom - 94)


def weather(pane, surf, rect, ctx):
    snap = prepare_weather(pane, ctx)
    current = snap["current"]
    lang = ctx["settings"]["lang"]
    if not current:
        label(surf, t(lang, "offline_retry" if (snap["fail"] or snap.get("status") == "error") else "loading_data"),
              24, rect, theme.DIM, align="center")
        return
    label(surf, number(current["temp"]) + "°", 111, pygame.Rect(rect.x + 10, rect.y - 2, 212, 126),
          bold=True, shrink=True)
    image = weather_icon(current["code"], 84)
    surf.blit(image, image.get_rect(center=(rect.x + 286, rect.y + 62)))
    left = rect.x + 365
    label(surf, snap["place"], 30, pygame.Rect(left, rect.y + 4, rect.right - left - 70, 39), bold=True)
    label(surf, t(lang, "feels") + " " + number(current["feels"]) + "°", 21,
          pygame.Rect(left, rect.y + 48, rect.right - left - 14, 31), shrink=True)
    label(surf, t(lang, "wind") + " " + number(current["wind"]) + " km/h", 21,
          pygame.Rect(left, rect.y + 81, rect.right - left - 14, 31), shrink=True)
    if snap.get("stale"):
        label(surf, wmo_desc(current["code"], lang), 27,
              pygame.Rect(rect.x + 12, rect.y + 127, left - rect.x - 20, 38), bold=True)
        weather_stale_badge(surf, pygame.Rect(left, rect.y + 132, rect.right - left - 14, 28), snap, lang, size=16)
    else:
        label(surf, wmo_desc(current["code"], lang), 27,
              pygame.Rect(rect.x + 12, rect.y + 127, rect.w - 24, 38), bold=True)
    y = rect.y + 174
    pygame.draw.line(surf, theme.PANEL_HI, (rect.x + 12, y), (rect.right - 14, y), 2)
    rows = snap["forecast"]
    for i, fc in enumerate(rows):
        width = (rect.w - 24) // max(1, len(rows))
        cell = pygame.Rect(rect.x + 12 + i * width, y + 5, width - 8, rect.bottom - y - 10)
        if i:
            pygame.draw.line(surf, theme.PANEL_HI, (cell.x - 5, cell.y + 5), (cell.x - 5, cell.bottom - 5), 1)
        label(surf, fc["label"], 22, pygame.Rect(cell.x + 5, cell.y, cell.w - 10, 30), bold=True, shrink=True)
        image = weather_icon(fc["code"], 29)
        surf.blit(image, image.get_rect(center=(cell.x + 25, cell.y + 58)))
        label(surf, number(fc["temp"]) + "°", 37,
              pygame.Rect(cell.x + 50, cell.y + 28, cell.w - 55, 55), bold=True, align="right", shrink=True)
        rain = "—" if fc.get("rain") is None else str(fc["rain"]) + "%"
        label(surf, fc["dt"].strftime("%H:%M") + " · " + rain, 14,
              pygame.Rect(cell.x + 4, cell.bottom - 22, cell.w - 8, 22), theme.DIM, shrink=True)


def departures(pane, surf, rect, ctx):
    if not ctx["pid"].enabled and not ctx["pid"].mock:
        pane.render(surf, rect, ctx)
        return
    stop_buttons(pane, surf, pygame.Rect(rect.x + 10, rect.y + 2, rect.w - 84, 46), ctx)
    snap, failed = prepare_departures(pane, ctx)
    rows = (snap or {}).get("departures", [])
    area = pygame.Rect(rect.x + 10, rect.y + 57, rect.w - 24, rect.h - 61)
    if not rows:
        empty_departures(surf, area, snap, failed, ctx["settings"]["lang"])
        return
    clip, indices = viewport(pane, surf, area, rows, 75)
    for i in indices:
        dep = rows[i]
        y = area.y + i * 75 - pane._scroll
        pygame.draw.line(surf, theme.PANEL_HI, (area.x, y + 74), (area.right, y + 74), 1)
        badge(surf, dep, pygame.Rect(area.x + 4, y + 14, 58, 46))
        label(surf, dep["headsign"] or "—", 25, pygame.Rect(area.x + 76, y, area.w - 315, 74), bold=True)
        label(surf, dep.get("time") or "", 20, pygame.Rect(area.right - 230, y, 88, 74),
              theme.DIM, align="right", shrink=True)
        label(surf, departure_when(dep, ctx["settings"]["lang"]), 30,
              pygame.Rect(area.right - 132, y, 122, 74),
              theme.RED if dep.get("canceled") else theme.FG, True, "right", shrink=True)
    surf.set_clip(clip)
    scroll_marker(pane, surf, area, len(rows), 75)


def render(app, pane, surf, rect):
    renderer = {"weather": weather, "departures": departures}.get(pane.id)
    if renderer:
        renderer(pane, surf, rect, app.ctx)
    else:
        pane.render(surf, rect, app.ctx)


def footer(app, surf, pane, force_ticker=True, force_speech=True, backdrop=None):
    w, h = surf.get_size()
    t_changed = information(app, surf, pygame.Rect(0, h - 34, w, 34), force=force_ticker)
    if pane.id == "weather":
        indicator = pygame.Rect(w - 60, app.content_rect.y + 8, 28, 28)
    else:
        indicator = pygame.Rect(w - 54, app.content_rect.y + 12, 28, 28)
    s_changed = speech_indicator(app, surf, indicator, force=force_speech, backdrop=backdrop)
    return bool(t_changed or s_changed)
