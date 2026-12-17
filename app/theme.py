"""Colors and metrics for pi-clock."""

BG = (12, 14, 18)
PANEL = (24, 27, 34)
PANEL_HI = (32, 36, 45)
FG = (235, 238, 242)
DIM = (140, 148, 158)
ACCENT = (86, 140, 245)
RED = (224, 82, 65)
RED_DARK = (120, 38, 30)
GREEN = (72, 199, 118)
AMBER = (240, 173, 60)

HEADER_MIN_H = 88
HEADER_MAX_H = 140

SKINS = ("original", "clear", "daylight", "large")
_NAMES = ("BG", "PANEL", "PANEL_HI", "FG", "DIM", "ACCENT", "RED", "RED_DARK", "GREEN", "AMBER")
_ORIGINAL = dict(zip(_NAMES, (BG, PANEL, PANEL_HI, FG, DIM, ACCENT, RED, RED_DARK, GREEN, AMBER)))
_PALETTES = {
    "original": _ORIGINAL,
    "clear": dict(zip(_NAMES, (
        (9, 12, 16), (23, 29, 37), (39, 48, 60), (250, 252, 255), (186, 198, 211),
        (37, 110, 231), (232, 87, 75), (106, 30, 28), (86, 216, 139), (255, 192, 74)))),
    "daylight": dict(zip(_NAMES, (
        (244, 241, 233), (255, 255, 253), (222, 226, 217), (20, 28, 28), (75, 86, 81),
        (21, 83, 70), (166, 35, 27), (255, 221, 213), (18, 108, 54), (143, 87, 0)))),
    "large": dict(zip(_NAMES, (
        (13, 27, 40), (20, 38, 53), (40, 58, 74), (250, 253, 255), (194, 209, 223),
        (255, 224, 106), (239, 91, 73), (108, 32, 29), (105, 225, 154), (255, 224, 106)))),
}
current = "original"
ON_ACCENT = (255, 255, 255)


def apply(skin):
    """Apply a palette at the start of a frame; all panes read it dynamically."""
    global current, ON_ACCENT
    current = skin if skin in SKINS else "original"
    globals().update(_PALETTES[current])
    ON_ACCENT = BG if current == "large" else (255, 255, 255)
