"""Device-local UI settings, persisted to state/settings.json."""
import json
import os
import tempfile

from app.theme import SKINS

DEFAULTS = {"lang": "cs", "sound": True, "skin": "original"}


def path(root):
    return os.path.join(root, "state", "settings.json")


def load(root):
    try:
        with open(path(root), encoding="utf-8") as f:
            d = json.load(f)
        result = dict(DEFAULTS)
        if isinstance(d, dict):
            if d.get("lang") in ("cs", "en"):
                result["lang"] = d["lang"]
            if isinstance(d.get("sound"), bool):
                result["sound"] = d["sound"]
            if d.get("skin") in SKINS:
                result["skin"] = d["skin"]
        return result
    except (OSError, ValueError):
        return dict(DEFAULTS)


def save(root, settings):
    os.makedirs(os.path.dirname(path(root)), exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=os.path.dirname(path(root)),
                                     encoding="utf-8", delete=False) as f:
        temporary = f.name
        json.dump(settings, f)
    try:
        os.replace(temporary, path(root))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
