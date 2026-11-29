#!/usr/bin/env python3
"""Colour correction for faded or colour-shifted film, applied to each frame.

Old film often has a colour cast that changes with brightness, for example
green highlights with blue shadows. White balance can't fix that, because it
scales each colour by the same amount at every brightness, and automatic
correction can't tell a cast from a scene that really is green or blue. So
the settings are chosen by eye, once per film, in scanner.py's colour panel
(key k). They're then applied unchanged to every frame, so the colour doesn't
flicker from frame to frame.

Each channel (red, green, blue) has three settings:
  lift   adds to or takes from that colour in the shadows (-0.25 to 0.25)
  gamma  brightens (above 1) or darkens (below 1) that colour in the mid-tones
  gain   scales that colour in the highlights (1 = unchanged)
The curve is y = (gain * x + lift * (1 - x)) ** (1 / gamma), for x from 0 to 1.

The settings are kept in colour.json next to this script. Only Pillow is
needed, and a correction takes about 0.05 s per frame on the Pi.

    python3 colour.py apply FOLDER
        Corrects every frameA#####.jpg in FOLDER with the current settings,
        for frames captured before they were set or changed. Originals are
        kept in FOLDER/uncorrected, and it always corrects from those, so it
        can be run again with new settings.
    python3 colour.py off
        Turns correction off for new captures (the settings are kept).
"""
import glob
import json
import os
import shutil
import sys

from PIL import Image

SETTINGS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "colour.json")
UNCORRECTED = "uncorrected"   # Subfolder for the original frames
NEUTRAL = {"lift": [0.0, 0.0, 0.0], "gamma": [1.0, 1.0, 1.0], "gain": [1.0, 1.0, 1.0]}


def neutral():
    return {key: list(values) for key, values in NEUTRAL.items()}


def isNeutral(settings):
    return all(settings[key] == NEUTRAL[key] for key in NEUTRAL)


def load(include_off=False):
    """The saved settings, or None when correction is off or was never set.
    With include_off, returns settings that are switched off too (with
    "enabled": False), so the panel can start from them."""
    try:
        with open(SETTINGS_FILE) as f:
            settings = json.load(f)
        for key in NEUTRAL:
            settings[key] = [float(v) for v in settings[key]][:3]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not settings.get("enabled", True) and not include_off:
        return None
    return settings


def save(settings):
    settings = dict(settings, enabled=settings.get("enabled", True))
    temp = SETTINGS_FILE + ".tmp"
    with open(temp, "w") as f:
        json.dump(settings, f, indent=2)
    os.replace(temp, SETTINGS_FILE)


def table(settings):
    """Pillow point() table for the settings: 256 entries per channel."""
    out = []
    for c in range(3):
        lift, gamma, gain = settings["lift"][c], settings["gamma"][c], settings["gain"][c]
        inverse = 1 / max(0.05, gamma)
        for v in range(256):
            x = v / 255
            y = min(1.0, max(0.0, gain * x + lift * (1 - x)))
            out.append(int(round(255 * y ** inverse)))
    return out


def apply(img, settings):
    """Returns the corrected copy of a PIL RGB image."""
    return img.point(table(settings))


def correct_file(path, settings, quality=95):
    """Corrects one frame in place, keeping the original in the uncorrected
    subfolder, or correcting from the original if it's already there. It's
    written to a temporary name and renamed, so a crash never leaves half a
    frame."""
    folder, name = os.path.split(path)
    keep = os.path.join(folder, UNCORRECTED)
    original = os.path.join(keep, name)
    if not os.path.exists(original):
        os.makedirs(keep, exist_ok=True)
        shutil.copy2(path, original)
    with Image.open(original) as img:
        corrected = apply(img.convert("RGB"), settings)
    temp = path + ".tmp"
    corrected.save(temp, "JPEG", quality=quality)
    os.replace(temp, path)


def save_frame(img, path, settings, quality=95):
    """Saves a newly blended frame (a PIL RGB image). With settings, the
    uncorrected frame goes into the uncorrected subfolder and the corrected
    one to path. Both are written to temporary names and renamed."""
    if settings:
        folder, name = os.path.split(path)
        keep = os.path.join(folder, UNCORRECTED)
        os.makedirs(keep, exist_ok=True)
        temp = os.path.join(keep, name + ".tmp")
        img.save(temp, "JPEG", quality=quality)
        os.replace(temp, os.path.join(keep, name))
        img = apply(img, settings)
    temp = path + ".tmp"
    img.save(temp, "JPEG", quality=quality)
    os.replace(temp, path)


def _main(args):
    if args[:1] == ["apply"] and len(args) == 2:
        settings = load()
        if settings is None:
            sys.exit("Colour correction is off. Set it with k in scanner.py.")
        frames = sorted(glob.glob(os.path.join(args[1], "frameA[0-9][0-9][0-9][0-9][0-9].jpg")))
        for i, path in enumerate(frames, 1):
            correct_file(path, settings)
            print("\r{} of {}".format(i, len(frames)), end="", flush=True)
        print("\nCorrected {} frames. Originals are in {}".format(
            len(frames), os.path.join(args[1], UNCORRECTED)))
        return True
    if args == ["off"]:
        settings = load(include_off=True) or neutral()
        settings["enabled"] = False
        save(settings)
        print("Colour correction is off for new captures.")
        return True
    return False


if __name__ == "__main__":
    if not _main(sys.argv[1:]):
        sys.exit(__doc__)
