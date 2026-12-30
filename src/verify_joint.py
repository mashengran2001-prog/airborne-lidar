"""按源点云和改正模型逐点核对新成果的整数坐标、回波属性及航带号。"""

import json
import time
from datetime import datetime

import laspy
import numpy as np

from adjustment import correction_mm
from mosaic import grid_key
from parallel import Gate, ordered, workers
from records import Counts, Records


def check_block(x, y, ids, shift, offsets, models, cell, joint):
    """Compare one block of source records `x` with the written records `y`."""
    lines = ids[x["point_source_id"]]
    if not np.array_equal(lines, y["point_source_id"]):
        raise ValueError("航带号转换错误")
    for dim, delta in zip("XYZ", shift):
        expected = x[dim].astype("i8") + delta
        if dim == "Z" and models:
            # Strips are stored one after another, so only a few numbers occur in one block.
            for line in np.flatnonzero(np.bincount(lines)):
                model = models.get(str(line))
                if model is None:
                    continue
                mask = (lines == line) & (x["classification"] == 1)
                keys = grid_key(x["X"][mask], x["Y"][mask], offsets, cell)
                expected[mask] += correction_mm(keys, cell, model)
        if not np.array_equal(expected, y[dim]):
            raise ValueError(f"坐标与记录的改正不符 {dim}")
    for dim in ("intensity", "bit_fields", "classification", "user_data", "scan_angle", "gps_time"):
        if not np.array_equal(x[dim], y[dim]):
            raise ValueError(f"属性变化 {dim}")
    flags = 247 if joint else 255
    if not np.array_equal(x["classification_flags"] & flags, y["classification_flags"] & flags):
        raise ValueError("除重叠位以外的分类标记发生变化")


def verify(folder, sources, tick):
    """Compare a joined or adjusted cloud with its source clouds, record by record.

    `sources` maps the recorded source folder names to their locations. Writes point_check.json and
    returns the counts of all records read from the result and from the sources.
    """
    meta = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    joint = bool(meta.get("legs"))
    if joint:
        legs = meta["legs"]
    elif meta.get("raw_directory"):
        legs = [dict(directory=meta["raw_directory"], flight=meta["flight"], points=meta["cloud"]["points"])]
    else:
        raise ValueError("需要联合点云或配对平差成果目录")
    models = meta.get("adjustment", {}).get("models", {})
    cell = meta["settings"]["cell_mm"]
    started = time.monotonic()
    result = dict(
        directory=str(folder),
        day=datetime.now().isoformat(timespec="seconds"),
        points=0,
        matches=[
            "xyz_integer_mm",
            "gps_time",
            "intensity",
            "return_bits",
            "scan_angle",
            "user_data",
            "classification",
            "flags_except_overlap",
            "mapped_point_source_id",
        ],
        flights=[],
    )
    if models:
        result["matches"][0] = "xy_integer_mm_and_modelled_z_integer_mm"
        result["z_rule"] = "observed height plus declared correction for class 1 only"
    if not joint:
        result["matches"][-2:] = ["all_flags", "point_source_id"]
    found, origin = Counts(), Counts()
    target = folder / "mosaic.las"
    with laspy.open(target) as r:
        dst = r.header
    total = dst.point_count
    gate = Gate(total)
    for leg in legs:
        source = sources[leg["directory"]] / "mosaic.las"
        ids = np.arange(65536, dtype=np.uint16)
        if joint:
            ids[:] = 0
            for strip in meta["strips"]:
                if strip["flight"] == leg["flight"]:
                    ids[strip["original_strip"]] = strip["strip"]
        with laspy.open(source) as r:
            src = r.header
        if not np.array_equal(src.scales, dst.scales):
            raise ValueError("LAS 坐标比例不一致")
        d = (src.offsets - dst.offsets) / dst.scales
        if not np.allclose(d, np.rint(d), rtol=0, atol=1e-5):
            raise ValueError("两份坐标的存储原点无法无损转换")
        shift = np.rint(d).astype("i8")
        count = src.point_count
        if count != leg["points"] or result["points"] + count > total:
            raise ValueError(f"源点数不匹配 {count}")
        begin = result["points"]
        # Blocks of whole records are independent, so several are compared at once.
        step = 2_000_000
        parts = [(at, min(step, count - at)) for at in range(0, count, step)]

        def compare(part, source=source, begin=begin, ids=ids, shift=shift, offsets=src.offsets):
            at, size = part
            local, original = Counts(), Counts()
            pairs = zip(Records(source, at, size).chunks(500000), Records(target, begin + at, size).chunks(500000))
            for x, y in pairs:
                original.add(x)
                local.add(y)
                check_block(x, y, ids, shift, offsets, models, cell, joint)
                gate.add(len(x))
            return local, original

        for local, original in ordered(compare, parts, min(len(parts), workers(step * 70)), gate, tick):
            found += local
            origin += original
        result["points"] += count
        result["flights"].append(dict(flight=leg["flight"], points=count, integer_origin_change_mm=shift.tolist()))
    if result["points"] != total:
        raise ValueError("联合成果中发现额外记录")
    result.update(state="passed", elapsed_s=round(time.monotonic() - started, 2))
    (folder / "point_check.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return found, origin
