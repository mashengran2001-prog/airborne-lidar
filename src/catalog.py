"""Create a local results page from completed, read-back-checked flights."""
from datetime import datetime
from html import escape
import json
import os
from pathlib import Path

from survey import result_is_80
import numpy as np
import rasterio
from PIL import Image
from rasterio.enums import Resampling

from report import ramp

from runtime_portable import HOME as BASE
INDEX = BASE / "results.html"


def thumbnail(folder):
    target = folder / "overview.png"
    if target.is_file():
        return
    with rasterio.open(folder / "height.tif") as ds:
        scale = min(660 / ds.width, 420 / ds.height, 1)
        shape = (max(1, round(ds.height*scale)), max(1, round(ds.width*scale)))
        z = ds.read(1, out_shape=shape, resampling=Resampling.average)
    active = np.isfinite(z)
    if not active.any():
        return
    low, high = np.percentile(z[active], [1, 99])
    u = ((z[active] - low)/max(high-low, 1e-5)).clip(0, 1)
    pixels = np.zeros((*z.shape, 4), dtype="u1")
    pixels[active, :3] = ramp()[(u*255).round().astype("u1")]
    pixels[active, 3] = 255
    tmp = target.with_name(f".overview-{os.getpid()}.tmp")
    Image.fromarray(pixels).save(tmp, format="PNG")
    tmp.replace(target)


def latest():
    found = {}
    for folder in sorted((BASE/"runs").glob("*"), reverse=True):
        try:
            status = json.loads((folder/"status.json").read_text(encoding="utf8"))
            if status.get("state") != "completed":
                continue
            meta = json.loads((folder/"summary.json").read_text(encoding="utf8"))
            if not result_is_80(meta):continue
            sizes = meta.get("verified_outputs", {})
            if not sizes or not all((folder/file).stat().st_size == size for file, size in sizes.items()):
                continue
            key = meta["flight"], meta["leveling"]
            if key not in found:
                found[key] = folder, meta
        except (OSError, ValueError, KeyError):
            continue
    return found


def write_catalog():
    pass
