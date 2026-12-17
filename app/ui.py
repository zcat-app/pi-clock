"""Small drawing helpers: fonts, chips, wrapped text, rounded rects."""
import os

import pygame

from . import theme

_FONT_CACHE = {}
_TEXT_SURF_CACHE = {}
_TEXT_SURF_BYTES = 0
_TEXT_SURF_MAX_ENTRIES = 64
_TEXT_SURF_MAX_BYTES = 1024 * 1024
_TEXT_SURF_MAX_STR_LEN = 128
_TEXT_SURF_MAX_IMG_BYTES = 96 * 1024


def clear_caches():
    """Clear cached fonts and text surfaces (call before pygame.quit())."""
    global _TEXT_SURF_BYTES
    _TEXT_SURF_CACHE.clear()
    _TEXT_SURF_BYTES = 0
    _FONT_CACHE.clear()


def _render_cached(s, font, color):
    global _TEXT_SURF_BYTES
    if not isinstance(s, str) or len(s) > _TEXT_SURF_MAX_STR_LEN:
        return font.render(s, True, color)
    try:
        ckey = (id(font), s, tuple(color))
    except TypeError:
        return font.render(s, True, color)
    entry = _TEXT_SURF_CACHE.get(ckey)
    if entry is not None and entry[0] is font:
        return entry[1]
    img = font.render(s, True, color)
    if isinstance(img, pygame.Surface):
        nbytes = img.get_width() * img.get_height() * img.get_bytesize()
        if nbytes <= _TEXT_SURF_MAX_IMG_BYTES:
            prev = _TEXT_SURF_CACHE.pop(ckey, None)
            if prev is not None:
                _TEXT_SURF_BYTES = max(0, _TEXT_SURF_BYTES - prev[2])
            if (len(_TEXT_SURF_CACHE) >= _TEXT_SURF_MAX_ENTRIES
                    or _TEXT_SURF_BYTES + nbytes > _TEXT_SURF_MAX_BYTES):
                _TEXT_SURF_CACHE.clear()
                _TEXT_SURF_BYTES = 0
            _TEXT_SURF_CACHE[ckey] = (font, img, nbytes)
            _TEXT_SURF_BYTES += nbytes
    return img

_REGULAR_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
]
_BOLD_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
]


def _find(bold):
    cands = _BOLD_CANDIDATES if bold else _REGULAR_CANDIDATES
    for c in cands:
        if os.path.exists(c):
            return c
    return pygame.font.get_default_font()


def get_font(size, bold=False):
    global _TEXT_SURF_BYTES
    if not _FONT_CACHE and _TEXT_SURF_CACHE:
        _TEXT_SURF_CACHE.clear()
        _TEXT_SURF_BYTES = 0
    size = max(8, int(size))
    key = (size, bold, theme.current)
    if key not in _FONT_CACHE:
        font_path = _find(bold)
        if theme.current != "original":
            filename = "AtkinsonHyperlegible-Bold.ttf" if bold else "AtkinsonHyperlegible-Regular.ttf"
            candidate = os.path.join(_ASSETS, filename)
            if os.path.isfile(candidate):
                font_path = candidate
        _FONT_CACHE[key] = pygame.font.Font(font_path, size)
    return _FONT_CACHE[key]


def rr(surf, rect, color, radius=14, width=0):
    pygame.draw.rect(surf, color, rect, width, border_radius=max(0, int(radius)))


def text(surf, s, font, pos, color=None):
    """Blit a single line at topleft pos. Returns the drawn Rect."""
    img = _render_cached(s, font, color if color is not None else theme.FG)
    rect = img.get_rect(topleft=pos)
    surf.blit(img, rect)
    return rect


def fit_text(s, font, max_w):
    """Fit single-line text into max_w with an ellipsis via bounded prefix search.
    Compares growing prefixes against max_w before reserving ellipsis width so
    strings that fit in full are never truncated, while long strings stay O(log(fitted_len))."""
    s = str(s)
    if not s or max_w <= 0:
        return ""
    n = len(s)
    probe = 32
    while probe < n and font.size(s[:probe])[0] <= max_w:
        probe *= 2
    if probe >= n:
        if font.size(s)[0] <= max_w:
            return s
        hi = n - 1
    else:
        hi = probe - 1
    ell = "…"
    ell_w = font.size(ell)[0]
    if ell_w > max_w:
        return ""
    budget = max_w - ell_w
    lo = 0
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if font.size(s[:mid])[0] <= budget:
            lo = mid
        else:
            hi = mid - 1
    while lo > 0 and font.size(s[:lo] + ell)[0] > max_w:
        lo -= 1
    return (s[:lo] + ell) if lo > 0 else ""


def chip(surf, s, font_size, pos, bg, fg=None, pad=(10, 6), max_width=None):
    """Draw a small pill with text. pos = topleft. Returns Rect."""
    f = get_font(font_size, bold=False)
    if max_width is not None:
        while s and f.size(s)[0] + pad[0] * 2 > max_width:
            s = s[:-2] + "…" if len(s) > 2 else ""
    w = f.size(s)[0] + pad[0] * 2
    h = f.get_height() + pad[1] * 2
    rect = pygame.Rect(pos, (w, h))
    rr(surf, rect, bg, radius=h // 2)
    surf.blit(_render_cached(s, f, fg if fg is not None else theme.FG), (rect.x + pad[0], rect.y + pad[1]))
    return rect


def wrap(s, font, max_w):
    """Basic word wrap. Returns list of lines."""
    lines = []
    cur = ""
    for word in s.split():
        trial = word if not cur else cur + " " + word
        if font.size(trial)[0] <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


# ---- Material Symbols icon font (optional, bundled in assets/fonts) -------
_ASSETS = os.path.join(os.path.dirname(__file__), "..", "assets", "fonts")
_ICON_FONT = os.path.join(_ASSETS, "MaterialSymbolsRounded.ttf")
_CODEPOINTS = os.path.join(_ASSETS, "MaterialSymbolsRounded.codepoints")
_icon_ok = None          # None = not probed yet
_icon_map = None         # name -> char


def icons_available():
    global _icon_ok
    if _icon_ok is None:
        _icon_ok = os.path.exists(_ICON_FONT) and os.path.exists(_CODEPOINTS)
    return _icon_ok


def get_icon_font(size):
    if not icons_available():
        return None
    key = ("icon", int(size))
    if key not in _FONT_CACHE:
        try:
            _FONT_CACHE[key] = pygame.font.Font(_ICON_FONT, int(size))
        except Exception:
            return None
    return _FONT_CACHE.get(key)


def icon_char(name):
    """Material Symbols icon name -> character, or None if unknown."""
    global _icon_map
    if _icon_map is None:
        _icon_map = {}
        try:
            with open(_CODEPOINTS, encoding="utf-8") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) == 2:
                        try:
                            _icon_map[parts[0]] = chr(int(parts[1], 16))
                        except ValueError:
                            pass
        except OSError:
            pass
    return _icon_map.get(name)
