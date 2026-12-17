"""Drawing primitives and shared controls for independent screen renderers."""
import pygame
from app import theme, ui
from app.i18n import t

def label(surf, value, size, rect, color=None, bold=False, align="left", shrink=False):
    """Fit one text line inside its assigned cell without touching neighbours.
    When shrink=True (numeric values), reduce font size to fit rather than
    ellipsizing digits, signs, or degree/unit markers; if still wider at the
    minimum font size, fall back to bounded truncation so ink never escapes rect."""
    value = str(value)
    cur_size = max(8, int(size))
    font = ui.get_font(cur_size, bold)
    if shrink:
        while value and cur_size > 8 and font.size(value)[0] > rect.w:
            cur_size -= 1
            font = ui.get_font(cur_size, bold)
        if value and font.size(value)[0] > rect.w:
            value = ui.fit_text(value, font, rect.w)
    else:
        value = ui.fit_text(value, font, rect.w)
    image = font.render(value, True, theme.FG if color is None else color)
    target = image.get_rect(centery=rect.centery)
    if align == "right":
        target.right = rect.right
    elif align == "center":
        target.centerx = rect.centerx
    else:
        target.left = rect.left
    surf.blit(image, target)
    return target


_ICON_SURF_CACHE = {}
_ICON_SURF_CAP = 64
_ICON_SURF_MAX_IMG_BYTES = 64 * 1024


def icon(surf, name, size, rect, color):
    if not ui.icons_available():
        return
    key = (name, int(size), color, ui.get_icon_font)
    image = _ICON_SURF_CACHE.get(key)
    if image is None:
        font = ui.get_icon_font(size)
        char = ui.icon_char(name)
        if not (font and char):
            return
        image = font.render(char, True, color)
        if isinstance(image, pygame.Surface):
            nbytes = image.get_width() * image.get_height() * image.get_bytesize()
            if nbytes <= _ICON_SURF_MAX_IMG_BYTES:
                if len(_ICON_SURF_CACHE) >= _ICON_SURF_CAP:
                    _ICON_SURF_CACHE.clear()
                _ICON_SURF_CACHE[key] = image
    surf.blit(image, image.get_rect(center=rect.center))



def speech_indicator(app, surf, rect, force=True, backdrop=None):
    """Show speech availability/state; the clock owns the read/stop action.
    Returns True if any pixel was painted onto surf."""
    pane = getattr(app, "_active_pane", None)
    visible = bool(
        app.reader.enabled and app.reader.available()
        and pane is not None and pane.id != "settings"
    )
    app.voice_rect = rect.copy() if visible else pygame.Rect(0, 0, 0, 0)
    state = app.reader.status()[0] if visible else None
    key = (visible, state, theme.current, tuple(rect), ui.icons_available(), ui.get_icon_font)
    if not force and surf is getattr(app, "_voice_surf", None) and key == getattr(app, "_voice_key", None):
        return False
    prev_dirty = getattr(app, "_voice_dirty_rect", None)
    cur_dirty = rect.inflate(10, 10).clip(surf.get_rect())
    if not force and backdrop is not None:
        restore = prev_dirty.clip(surf.get_rect()) if (prev_dirty and prev_dirty.w) else cur_dirty
        surf.blit(backdrop, restore, restore)
        if visible and prev_dirty and restore != cur_dirty:
            surf.blit(backdrop, cur_dirty, cur_dirty)
    if visible:
        if state is not None:
            pygame.draw.circle(surf, theme.ACCENT, rect.center, 15)
            if state == "play":
                pygame.draw.rect(surf, theme.ON_ACCENT,
                                 pygame.Rect(rect.centerx - 5, rect.centery - 5, 10, 10), border_radius=1)
            else:
                icon(surf, "hourglass_top", 20, rect, theme.ON_ACCENT)
        else:
            icon(surf, "volume_up", 26, rect, theme.DIM)
        app._voice_dirty_rect = cur_dirty.copy()
    else:
        app._voice_dirty_rect = pygame.Rect(0, 0, 0, 0)
    app._voice_surf = surf
    app._voice_key = key
    return True


def information(app, surf, rect, force=True):
    return app.ticker.draw(surf, rect, app.weather, app.pid, app.settings["lang"], force=force)


def nav_button(app, surf, index, rect, active_id, alert_active, size=30, caption=None, plain=False):
    pane = app.panes[index]
    selected = pane.id == active_id
    bg = theme.ACCENT if selected else theme.PANEL
    fg = theme.ON_ACCENT if selected else theme.FG
    if selected or not plain:
        ui.rr(surf, rect, bg, radius=8)
    app.tab_rects[index] = rect
    icon(surf, pane.icon, size, pygame.Rect(rect.x, rect.y + 3, rect.w, rect.h - 25), fg)
    label(surf, caption or t(app.settings["lang"], pane.label_key), 15,
          pygame.Rect(rect.x + 3, rect.bottom - 25, rect.w - 6, 23), fg, True, "center")
    if pane.id == "pid" and alert_active:
        pygame.draw.circle(surf, theme.AMBER, (rect.right - 9, rect.y + 10), 4)


def prepare_weather(pane, ctx):
    pane._ctx = ctx
    snap = ctx["weather"].snapshot()
    pane._auto_pregen(ctx, ("w", snap["fetched_at"], ctx["settings"]["lang"]))
    return snap


def weather_stale_note(snap, lang):
    if not snap.get("stale"):
        return None
    fetched = snap.get("fetched_at")
    if fetched is not None:
        return t(lang, "stale_since", fetched.strftime("%H:%M"))
    return t(lang, "stale_data")


def weather_stale_badge(surf, rect, snap, lang, size=16):
    note = weather_stale_note(snap, lang)
    if not note:
        return None
    ui.rr(surf, rect, theme.RED_DARK, radius=min(10, rect.h // 2))
    label(surf, note, size, rect.inflate(-12, 0), theme.AMBER, bold=True, align="center")
    return rect


def prepare_departures(pane, ctx):
    pane._ctx = ctx
    pid = ctx["pid"]
    pane._pid = pid
    snap, failed = pid.snapshot(pane.sub_idx)
    pane._auto_pregen(ctx, ("d", pane.sub_idx, snap and snap["fetched_at"], ctx["settings"]["lang"]))
    return snap, failed


def stop_buttons(pane, surf, rect, ctx):
    pid = ctx["pid"]
    pane._sub_rects = []
    for i, stop in enumerate(pid.stops):
        width = rect.w // max(1, len(pid.stops))
        button = pygame.Rect(rect.x + i * width, rect.y, width - 6, rect.h)
        pane._sub_rects.append(button)
        selected = pane.sub_idx == i
        ui.rr(surf, button, theme.ACCENT if selected else theme.PANEL, radius=6)
        label(surf, stop.get("label") or stop["name"], 18, button.inflate(-14, 0),
              theme.ON_ACCENT if selected else theme.FG, True, "center")


def number(value):
    return "—" if value is None else str(round(value))


def departure_when(dep, lang):
    if dep.get("canceled"):
        return t(lang, "cancelled")
    return t(lang, "now") if dep["minutes"] <= 0 else f"{dep['minutes']} min"


def badge(surf, dep, rect):
    colors = {0: (151, 38, 48), 1: (0, 142, 75), 2: (18, 105, 85), 3: (0, 105, 180)}
    color = colors.get(dep.get("type"), (70, 80, 95))
    if dep.get("type") == 1:
        color = {"A": (0, 142, 75), "B": (204, 170, 0), "C": (190, 38, 45)}.get(dep["line"], color)
    ui.rr(surf, rect, color, radius=5)
    label(surf, dep["line"], 26, rect.inflate(-8, 0), (255, 255, 255), True, "center")


def empty_departures(surf, rect, snap, failed, lang):
    key = "dep_offline" if failed else "no_departures" if snap and not snap.get("stale") else "loading_data"
    label(surf, t(lang, key), 21, rect.inflate(-24, 0), theme.DIM, align="center")


def viewport(pane, surf, rect, rows, row_height):
    """Clamp shared scroll state; each renderer owns its rows and geometry."""
    pane._scroll = max(0, min(pane._scroll, max(0, len(rows) * row_height - rect.h)))
    clip = surf.get_clip()
    surf.set_clip(clip.clip(rect))
    first = int(pane._scroll // row_height)
    return clip, range(first, min(len(rows), first + rect.h // row_height + 2))


def scroll_marker(pane, surf, rect, count, row_height):
    total = count * row_height
    if total > rect.h:
        height = max(16, rect.h * rect.h // total)
        y = rect.y + pane._scroll / (total - rect.h) * (rect.h - height)
        ui.rr(surf, pygame.Rect(rect.right - 3, y, 3, height), theme.DIM, radius=2)
