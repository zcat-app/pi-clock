"""Large View: clock column, bottom dock, and three large departure rows."""
import pygame
from app import theme
from app.i18n import t, wmo_desc
from app.panes import weather_icon
from sources import namedays
from .common import (label, nav_button, speech_indicator, information, prepare_weather, number,
                     prepare_departures, stop_buttons, badge, departure_when,
                     empty_departures, viewport, scroll_marker, weather_stale_badge)

ORDER = ("weather", "departures", "pid", "health", "settings")


def shell(app, surf, now, active_id, alert_active):
    w, h = surf.get_size()
    app.clock_rect = pygame.Rect(10, 0, 164, 230)
    label(surf, now.strftime("%H"), 106, pygame.Rect(10, 0, 164, 122), theme.ACCENT, True, "center", shrink=True)
    label(surf, now.strftime("%M"), 106, pygame.Rect(10, 108, 164, 122), theme.ACCENT, True, "center", shrink=True)
    label(surf, now.strftime("%d.%m."), 30, pygame.Rect(12, 235, 160, 40), bold=True, align="center", shrink=True)
    note = namedays.holiday_today(now.date()) or (namedays.nameday_today(now.date()) if app.settings["lang"] == "cs" else "")
    label(surf, note or "", 21, pygame.Rect(12, 278, 160, 30), theme.DIM, align="center")
    pygame.draw.line(surf, theme.PANEL_HI, (184, 8), (184, h - 114), 3)
    app.tab_rects = [pygame.Rect(0, 0, 0, 0) for _ in app.panes]
    for position, pane_id in enumerate(ORDER):
        index = next(i for i, pane in enumerate(app.panes) if pane.id == pane_id)
        rect = pygame.Rect(8 + position * (w - 12) // 5, h - 106, (w - 12) // 5 - 5, 66)
        nav_button(app, surf, index, rect, active_id, alert_active, size=33,
                   caption=t(app.settings["lang"], "nav_alerts") if pane_id == "pid" else None)
    return pygame.Rect(194, 8, w - 202, h - 124)


def weather(pane, surf, rect, ctx):
    snap = prepare_weather(pane, ctx)
    current = snap["current"]
    lang = ctx["settings"]["lang"]
    if not current:
        label(surf, t(lang, "offline_retry" if (snap["fail"] or snap.get("status") == "error") else "loading_data"),
              24, rect, theme.DIM, align="center")
        return
    label(surf, snap["place"], 31, pygame.Rect(rect.x + 4, rect.y + 4, 205, 42), bold=True)
    if snap.get("stale"):
        label(surf, wmo_desc(current["code"], lang), 25,
              pygame.Rect(rect.x + 4, rect.y + 48, 240, 48), bold=True)
        weather_stale_badge(surf, pygame.Rect(rect.x + 4, rect.y + 102, 240, 28), snap, lang, size=16)
    else:
        label(surf, wmo_desc(current["code"], lang), 25,
              pygame.Rect(rect.x + 4, rect.y + 54, 245, 60), bold=True)
    image = weather_icon(current["code"], 75)
    surf.blit(image, image.get_rect(center=(rect.x + 286, rect.y + 70)))
    label(surf, number(current["temp"]) + "°", 104,
          pygame.Rect(rect.right - 236, rect.y - 5, 230, 132), theme.ACCENT, True, "right", shrink=True)
    pygame.draw.line(surf, theme.PANEL_HI, (rect.x, rect.y + 136), (rect.right, rect.y + 136), 2)
    label(surf, t(lang, "feels") + " " + number(current["feels"]) + "°", 24,
          pygame.Rect(rect.x + 4, rect.y + 144, 268, 42), bold=True, shrink=True)
    label(surf, t(lang, "wind") + " " + number(current["wind"]) + " km/h", 24,
          pygame.Rect(rect.x + 278, rect.y + 144, rect.w - 282, 42), bold=True, shrink=True)
    pygame.draw.line(surf, theme.PANEL_HI, (rect.x, rect.y + 195), (rect.right, rect.y + 195), 2)
    rows = snap["forecast"]
    width = rect.w // max(1, len(rows))
    for i, fc in enumerate(rows):
        cell = pygame.Rect(rect.x + i * width, rect.y + 211, width - 6, rect.h - 217)
        label(surf, fc["label"], 21, pygame.Rect(cell.x, cell.y, cell.w, 27),
              theme.DIM, True, "center", shrink=True)
        image = weather_icon(fc["code"], 33)
        surf.blit(image, image.get_rect(center=(cell.centerx, cell.y + 56)))
        label(surf, number(fc["temp"]) + "°", 40, pygame.Rect(cell.x, cell.y + 81, cell.w, 50),
              theme.ACCENT, True, "center", shrink=True)


def departures(pane, surf, rect, ctx):
    if not ctx["pid"].enabled and not ctx["pid"].mock:
        pane.render(surf, rect, ctx)
        return
    stop_buttons(pane, surf, pygame.Rect(rect.x, rect.y, rect.w, 48), ctx)
    snap, failed = prepare_departures(pane, ctx)
    rows = (snap or {}).get("departures", [])
    area = pygame.Rect(rect.x, rect.y + 60, rect.w, rect.h - 64)
    if not rows:
        empty_departures(surf, area, snap, failed, ctx["settings"]["lang"])
        return
    clip, indices = viewport(pane, surf, area, rows, 96)
    for i in indices:
        dep = rows[i]
        y = area.y + i * 96 - pane._scroll
        pygame.draw.line(surf, theme.PANEL_HI, (area.x, y + 94), (area.right, y + 94), 2)
        badge(surf, dep, pygame.Rect(area.x + 4, y + 16, 65, 56))
        label(surf, dep["headsign"] or "—", 29, pygame.Rect(area.x + 83, y + 3, area.w - 253, 50), bold=True)
        detail = dep.get("time") or ""
        if dep.get("delay_min"):
            detail += f" · +{dep['delay_min']} min"
        label(surf, detail, 20, pygame.Rect(area.x + 83, y + 55, area.w - 253, 28), theme.DIM)
        label(surf, departure_when(dep, ctx["settings"]["lang"]), 31,
              pygame.Rect(area.right - 160, y + 4, 150, 86),
              theme.RED if dep.get("canceled") else theme.ACCENT, True, "right", shrink=True)
    surf.set_clip(clip)
    scroll_marker(pane, surf, area, len(rows), 96)


def render(app, pane, surf, rect):
    renderer = {"weather": weather, "departures": departures}.get(pane.id)
    if renderer:
        renderer(pane, surf, rect, app.ctx)
    else:
        # Secondary pages still use their controller's default view. This
        # screen can replace any of them without changing another renderer.
        pane.render(surf, rect, app.ctx)


def footer(app, surf, pane, force_ticker=True, force_speech=True, backdrop=None):
    w, h = surf.get_size()
    t_changed = information(app, surf, pygame.Rect(0, h - 34, w, 34), force=force_ticker)
    s_changed = speech_indicator(app, surf, pygame.Rect(78, 326, 28, 28), force=force_speech, backdrop=backdrop)
    return bool(t_changed or s_changed)
