"""按源点云和改正模型逐点核对新成果的整数坐标、回波属性及航带号。"""

from datetime import datetime
import argparse
import json
from pathlib import Path
import time
import laspy
import numpy as np

from adjustment import correction_mm
from mosaic import grid_key

from runtime_portable import HOME as BASE


def verify(folder):
    folder = Path(folder).resolve()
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
    with laspy.open(folder / "mosaic.las") as both:
        dst = both.header
        for leg in legs:
            source = BASE / "runs" / leg["directory"] / "mosaic.las"
            print(f"核对 {source}", flush=True)
            ids = np.arange(65536, dtype=np.uint16)
            if joint:
                ids[:] = 0
                for strip in meta["strips"]:
                    if strip["flight"] == leg["flight"]:
                        ids[strip["original_strip"]] = strip["strip"]
            count = 0
            with laspy.open(source) as each:
                if not np.array_equal(each.header.scales, dst.scales):
                    raise ValueError("LAS 坐标比例不一致")
                d = (each.header.offsets - dst.offsets) / dst.scales
                if not np.allclose(d, np.rint(d), rtol=0, atol=1e-5):
                    raise ValueError("两份坐标的存储原点无法无损转换")
                shift = np.rint(d).astype("i8")
                for aa in each.chunk_iterator(500000):
                    bb = both.read_points(len(aa))
                    x, y = aa.array, bb.array
                    if len(x) != len(y):
                        raise ValueError("联合结果提前结束")
                    for dim, delta in zip(("X", "Y", "Z"), shift):
                        expected = x[dim].astype("i8") + delta
                        if dim == "Z" and models:
                            assigned = ids[x["point_source_id"]]
                            for line in np.unique(assigned):
                                model = models.get(str(line))
                                if model is None:
                                    continue
                                mask = (assigned == line) & (x["classification"] == 1)
                                keys = grid_key(x["X"][mask], x["Y"][mask], each.header.offsets, cell)
                                expected[mask] += correction_mm(keys, cell, model)
                        if not np.array_equal(expected, y[dim]):
                            raise ValueError(f"坐标与记录的改正不符 {dim} 记录 {count}")
                    for dim in ("intensity", "bit_fields", "classification", "user_data", "scan_angle", "gps_time"):
                        if not np.array_equal(x[dim], y[dim]):
                            raise ValueError(f"属性变化 {dim} 记录 {count}")
                    flags = 247 if joint else 255
                    if not np.array_equal(x["classification_flags"] & flags, y["classification_flags"] & flags):
                        raise ValueError("除重叠位以外的分类标记发生变化")
                    if not np.array_equal(ids[x["point_source_id"]], y["point_source_id"]):
                        raise ValueError("航带号转换错误")
                    count += len(x)
            if count != leg["points"]:
                raise ValueError(f"源点数不匹配 {count}")
            result["points"] += count
            result["flights"].append(dict(flight=leg["flight"], points=count, integer_origin_change_mm=shift.tolist()))
        if result["points"] != dst.point_count or len(both.read_points(1)):
            raise ValueError("联合成果中发现额外记录")
    result.update(state="passed", elapsed_s=round(time.monotonic() - started, 2))
    (folder / "point_check.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="逐点核对平差或联合前后的 LAS")
    parser.add_argument("folder", type=Path)
    verify(parser.parse_args().folder)
