"""The existing kiosk composition, retained as the Original renderer."""
import pygame
from app import theme, ui
from app.i18n import t, localized_date, localized_holiday
from sources import namedays


def header_h(h):
    return max(64, min(120, int(h * 0.17)))

# -- drawing ------------------------------------------------------------
def draw_header(app, screen, now, active_id, alert_active):
    w, h = screen.get_size()
    hh = header_h(h)
    pygame.draw.rect(screen, theme.BG, (0, 0, w, hh))
    pygame.draw.line(screen, theme.PANEL_HI, (0, hh), (w, hh), 2)

    # clock block (left)
    ch = int(hh * 0.50)
    f = ui.get_font(ch, bold=True)
    time_text = now.strftime("%H:%M")
    screen.blit(f.render(time_text, True, theme.FG), (14, 8))
    app.clock_rect = pygame.Rect(10, 2, f.size(time_text)[0] + 12, max(48, f.get_height() + 10))
    x = 14 + f.size(time_text)[0] + 8
    sf = ui.get_font(max(12, ch // 3))
    screen.blit(sf.render(now.strftime("%S"), True, theme.DIM), (x, 8 + ch - sf.get_height() - 2))

    # holiday / nameday chips right of the seconds
    d = now.date()
    holiday = namedays.holiday_today(d)
    nameday = namedays.nameday_today(d)
    lang = app.settings.get("lang", "cs")
    cy = 10
    if holiday:
        x += sf.size("00")[0] + 12
        r = ui.chip(screen, localized_holiday(holiday, lang),
                    max(11, ch // 4), (x, cy), theme.AMBER, max_width=max(20, 308 - x))
        x = r.right + 8
    if nameday and lang == "cs":  # Czech name days only make sense in cs
        x = max(x, 14 + f.size("00:00")[0] + sf.size("00")[0] + 24)
        if x < 266:
            ui.chip(screen, t(lang, "nameday", nameday), max(11, ch // 4),
                    (x, cy), theme.PANEL_HI, max_width=308 - x)

    # date line
    df = ui.get_font(max(14, int(hh * 0.20)))
    screen.blit(df.render(localized_date(d, lang), True, theme.DIM), (14, hh - df.get_height() - 8))

    # tabs (right): Material Symbols icons, text fallback if font missing
    n = len(app.panes)
    gap = 6
    margin = 12
    clock_w = 14 + max(f.size("00:00")[0] + 60, df.size("pátek 31. prosince 2099")[0])
    avail = w - max(clock_w, 320) - margin
    tab_w = (avail - gap * (n - 1)) / n
    th = hh - 24
    tf = ui.get_font(max(13, int(th * 0.34)), bold=True)
    icon_f = ui.get_icon_font(int(th * 0.58)) if ui.icons_available() else None
    x = w - margin - (tab_w * n + gap * (n - 1))
    y = 12
    app.tab_rects = []
    for i, p in enumerate(app.panes):
        r = pygame.Rect(int(x), y, int(tab_w), th)
        app.tab_rects.append(r)
        is_pid = p.id == "pid"
        active = p.id == active_id
        if is_pid and alert_active:
            bg, fg = theme.RED, (255, 255, 255)
        elif active:
            bg, fg = theme.ACCENT, (255, 255, 255)
        else:
            bg, fg = theme.PANEL_HI, (112, 118, 128)
        ui.rr(screen, r, bg, radius=min(12, th // 2))
        if active:  # white underline for unmistakable active state
            ui.rr(screen, pygame.Rect(r.x + 8, r.bottom - 6, r.w - 16, 4),
                  (255, 255, 255), radius=2)
        ui.rr(screen, r, bg, radius=min(12, th // 2))
        pane_icon = "monitor_heart" if p.id == "health" else p.icon
        ch = ui.icon_char(pane_icon) if (icon_f and pane_icon) else None
        if ch:
            img = icon_f.render(ch, True, fg)
            if img.get_height() > th - 8:  # glyph too tall -> shrink
                small = ui.get_icon_font(th - 10)
                if small:
                    img = small.render(ch, True, fg)
            screen.blit(img, (r.centerx - img.get_width() // 2,
                              r.centery - img.get_height() // 2))
        else:
            label = (t(app.settings.get("lang", "cs"), p.label_key)
                 if getattr(p, "label_key", None) else p.label)
            while tf.size(label)[0] > r.w - 12 and len(label) > 3:
                label = label[:-2] + "…"
            screen.blit(tf.render(label, True, fg),
                        (r.centerx - tf.size(label)[0] // 2, r.centery - tf.get_height() // 2))
        x += tab_w + gap


def shell(app, screen, now, active_id, alert_active):
    w, h = screen.get_size()
    draw_header(app, screen, now, active_id, alert_active)
    return pygame.Rect(0, header_h(h), w, h - header_h(h) - 34)


def render(app, pane, surf, rect):
    pane.render(surf, rect, app.ctx)


def footer(app, screen, pane, force_ticker=True, force_speech=True, backdrop=None):
    w, h = screen.get_size()
    app.voice_rect = pygame.Rect(0, 0, 0, 0)
    t_changed = app.ticker.draw(
        screen, pygame.Rect(0, h - 34, w, 34),
        app.weather, app.pid, app.settings["lang"], force=force_ticker,
    )
    s_changed = reader_status(app, screen, app.content_rect, force=force_speech, backdrop=backdrop)
    return bool(t_changed or s_changed)


def reader_status(app, screen, rect, force=True, backdrop=None):
    """Overlay chip: preparing/generating/playing feedback.
    Returns True if any pixel was painted onto screen."""
    st, _text = app.reader.status()
    lang = app.settings.get("lang", "cs")
    elapsed_sec = int(app.reader.elapsed()) if st in ("pending", "gen") else None
    key = (st, elapsed_sec, lang, theme.current, rect.y, screen.get_width(), ui.get_font)
    if not force and screen is getattr(app, "_voice_surf", None) and key == getattr(app, "_voice_key", None):
        return False
    prev_dirty = getattr(app, "_voice_dirty_rect", None)
    if not force and backdrop is not None and prev_dirty and prev_dirty.w:
        screen.blit(backdrop, prev_dirty, prev_dirty)
    if not st:
        app._voice_surf = screen
        app._voice_key = key
        app._voice_dirty_rect = pygame.Rect(0, 0, 0, 0)
        return bool(prev_dirty and prev_dirty.w)
    cache = getattr(app, "_reader_chip_cache", None)
    if cache is None or cache[0] != key:
        key_name = {"pending": "prep", "gen": "gen", "play": "play"}.get(st, "prep")
        label = t(lang, key_name)
        if elapsed_sec is not None:
            label += f" {elapsed_sec}s"
        color = theme.ACCENT if st == "play" else theme.AMBER
        f = ui.get_font(16, bold=True)
        w = f.size(label)[0] + 24
        h = f.get_height() + 12
        chip_rect = pygame.Rect(screen.get_width() // 2 - w // 2, rect.y + 8, w, h)
        rr_fill = (20, 23, 30) if st != "play" else (16, 26, 40)
        text_surf = f.render(label, True, color)
        cache = (key, chip_rect, rr_fill, color, text_surf)
        app._reader_chip_cache = cache
    _, chip, rr_fill, color, text_surf = cache
    ui.rr(screen, chip, rr_fill, radius=chip.h // 2)
    pygame.draw.rect(screen, color, chip, 2, border_radius=chip.h // 2)
    screen.blit(text_surf, (chip.centerx - text_surf.get_width() // 2,
                            chip.centery - text_surf.get_height() // 2))
    app._voice_surf = screen
    app._voice_key = key
    app._voice_dirty_rect = chip.copy()
    return True
