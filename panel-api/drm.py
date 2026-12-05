"""drm card enumeration — shared by panel-api's GPU metrics (amd_gpus in
main.py) and the boot autostart's card count (gpu_autostart.py) so the two
can never disagree on what a card is."""

from __future__ import annotations

import glob
import os
import re

DRM_CLASS_DIR = "/sys/class/drm"

# connector symlinks (cardN-DP-1 & friends) share the card's device dir —
# a card is cardN and nothing else
_CARD_RE = re.compile(r"card[0-9]+")


def card_dirs() -> list[str]:
    """The host's drm cards, in card-number order."""
    paths = [
        p
        for p in glob.glob(f"{DRM_CLASS_DIR}/card[0-9]*")
        if _CARD_RE.fullmatch(os.path.basename(p))
    ]
    return sorted(paths, key=lambda p: int(os.path.basename(p)[len("card"):]))


def is_amd_gpu(card: str) -> bool:
    dev = f"{card}/device"
    return bool(glob.glob(f"{dev}/hwmon/hwmon*")) or os.path.exists(
        f"{dev}/gpu_busy_percent"
    )
