"""Select a complete screen renderer by the saved appearance key."""
from app.screens import original, clear, daylight, large

_RENDERERS = {
    "original": original,
    "clear": clear,
    "daylight": daylight,
    "large": large,
}


def get(name):
    return _RENDERERS.get(name, original)
