"""同日同载荷联合拼接，原始解算与相对平差分别出图。"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime
from itertools import combinations
import json
from pathlib import Path
import time
import uuid

import laspy
import numpy as np
from pyproj import CRS
import rasterio
from rasterio.windows import from_bounds

from adjustment import correction_mm
from registration import fit_profile, profile_mm, extension_area
from catalog import latest, write_catalog
from lidar import HOME_DIR, save_json, stamp
from mosaic import Grid, merge, overlaps, summarize, verify_output
from report import make_report

BUNDLES = HOME_DIR / "bundles"


def difference(first, second):
    """Return second minus first at identically placed, observed cells. Never resample."""
    with rasterio.open(first / "height.tif") as a, rasterio.open(second / "height.tif") as b:
        if a.crs != b.crs or a.res != b.res:
            return None
        west = max(a.bounds.left, b.bounds.left)
        east = min(a.bounds.right, b.bounds.right)
        bottom = max(a.bounds.bottom, b.bounds.bottom)
        top = min(a.bounds.top, b.bounds.top)
        if west >= east or bottom >= top:
            return None
        wa = from_bounds(west, bottom, east, top, a.transform).round_offsets().round_lengths()
        wb = from_bounds(west, bottom, east, top, b.transform).round_offsets().round_lengths()
        geo = a.window_transform(wa)
        if not geo.almost_equals(b.window_transform(wb)):
            raise ValueError("两架次的实测格网未对齐")
        dz = b.read(1, window=wb) - a.read(1, window=wa)
        d = dz[np.isfinite(dz)]
        if not len(d):
            return None
        stats = dict(
            cells=len(d),
            area_m2=float(len(d) * a.res[0] * a.res[1]),
            median_second_minus_first_m=float(np.median(d)),
            median_abs_m=float(np.median(np.abs(d))),
            p95_abs_m=float(np.percentile(np.abs(d), 95)),
        )
        return dz, geo, stats


def sites_compatible(a, b):
    return (
        a["flight"] != b["flight"]
        and a["flight"][:8] == b["flight"][:8]
        and a["sensor"] == b["sensor"]
        and a["device"] == b["device"]
        and a["navigation"]["gps_week"] == b["navigation"]["gps_week"]
        and a["optical_coefficients"] == b["optical_coefficients"]
        and a["settings"] == b["settings"]
        and a["leveling"] == b["leveling"]
        and (not a["leveling"] or ("strip_geometry" in a and "strip_geometry" in b))
        and a["navigation"]["scan_window_s"][1] < b["navigation"]["scan_window_s"][0]
    )


def common_header(base, epsg):
    with laspy.open(base / "mosaic.las") as src:
        header = laspy.LasHeader(point_format=6, version="1.4")
        header.scales = src.header.scales.copy()
        header.offsets = src.header.offsets.copy()
        header.system_identifier = "D-LiDAR2000"
        header.generating_software = "Airborne LiDAR"
        header.add_crs(CRS.from_epsg(epsg))
        return header


def extract_strips(job, target, header, offset, log):
    """Shift integer storage origins exactly. Physical XYZ and times stay unchanged."""
    folder, data = job
    with laspy.open(folder / "mosaic.las") as src:
        h = src.header
        if (
            h.point_format.id != 6
            or not np.array_equal(h.scales, header.scales)
            or h.global_encoding.gps_time_type != header.global_encoding.gps_time_type
            or h.parse_crs() != header.parse_crs()
        ):
            raise ValueError("待联合的 LAS 时标、刻度、点格式或投影不一致")
        delta = (h.offsets - header.offsets) / header.scales
        if not np.allclose(delta, np.rint(delta), rtol=0, atol=1e-5):
            raise ValueError("两架次 LAS 存储原点不能按整毫米转换")
        delta = np.rint(delta).astype("i8")
        if np.max(np.abs((np.stack([h.mins, h.maxs]) - header.offsets) / header.scales)) > 2147483647:
            raise ValueError("联合坐标超出当前 LAS 整数范围")
        for line in data["strips"]:
            offset += 1
            path = target / f"line_{offset:04d}.las"
            log(f"联合航带 {offset:02d} 来自 {data['flight']} 原航带 {line['strip']:02d}")
            remaining = line["points"]
            with laspy.open(path, mode="w", header=header) as out:
                while remaining:
                    rec = src.read_points(min(750000, remaining))
                    if not len(rec) or np.any(rec.point_source_id != line["strip"]):
                        raise ValueError("源点云航带顺序或长度与处理记录不符")
                    for dim, change in zip(("X", "Y", "Z"), delta):
                        if change:
                            rec.array[dim][:] = rec.array[dim].astype("i8") + change
                    new = laspy.ScaleAwarePointRecord(rec.array, header.point_format, header.scales, header.offsets)
                    new.point_source_id[:] = offset
                    out.write_points(new)
                    remaining -= len(new)
            strip = summarize(path, offset, data["settings"]["cell_mm"], classified=True)
            if len(strip.noise_idx) != line["suspected_low"] + line["suspected_high"]:
                raise RuntimeError("相同原始回波的噪点标志不一致")
            entry = dict(line, flight=data["flight"], original_strip=line["strip"], strip=offset)
            yield strip, entry
        if len(src.read_points(1)):
            raise ValueError("未覆盖全部源点云")


def find_existing(jobs):
    ids = [job[0].name for job in jobs]
    for folder in sorted(BUNDLES.glob("*"), reverse=True):
        try:
            if json.loads((folder / "status.json").read_text(encoding="utf8"))["state"] != "completed":
                continue
            m = json.loads((folder / "summary.json").read_text(encoding="utf8"))
            if m.get("leveling") != jobs[0][1]["leveling"] or [leg["directory"] for leg in m["legs"]] != ids:
                continue
            profile = m.get("cross_profile") or {}
            if (
                profile.get("applied")
                and "along_validation" not in profile
                and extension_area(jobs[0][1], jobs[1][1], m["cross"]["area_m2"])
            ):
                continue
            check = json.loads((folder / "point_check.json").read_text(encoding="utf8"))
            if (
                check.get("state") == "passed"
                and check.get("points") == m["cloud"]["points"]
                and all((folder / f).stat().st_size == size for f, size in m["verified_outputs"].items())
            ):
                return folder
        except (OSError, ValueError, KeyError):
            continue
    return None


def combine(jobs, log=print):
    a, b = jobs[0][1], jobs[1][1]
    if not sites_compatible(a, b):
        return None
    old = find_existing(jobs)
    if old:
        return old
    diff = difference(jobs[0][0], jobs[1][0])
    if diff is None:
        return None
    begin = time.monotonic()
    now = datetime.now()
    title = a["flight"][:8] + "_" + a["flight"][-5:] + "_" + b["flight"][-5:]
    adjusted = a["leveling"]
    if adjusted:
        title += "_relative"
    dest = BUNDLES / (title + "_" + now.strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:6])
    dest.mkdir(parents=True)
    log(f"同日独立架次存在共同实测格网，联合成果写入 {dest}")

    def progress(step, state="running"):
        log(step)
        save_json(dest / "status.json", dict(state=state, step=step, elapsed_s=round(time.monotonic() - begin, 2)))

    try:
        progress("核对两架次的共同实测高程格网")
        sources = [folder / n for folder, m in jobs for n in ("mosaic.las", "height.tif", "summary.json")]
        before = stamp(sources)
        dz, geo, cross = diff
        profile = None
        cross_before = dict(cross)
        if adjusted:
            progress("按 50 米分区留出检验跨架次高差，保留各架次内部的接缝")
            profile = fit_profile(dz, geo, a, b)
            if profile["applied"]:
                row, col = np.where(np.isfinite(dz))
                delta = profile_mm(geo.c + (col + 0.5) * geo.a, geo.f + (row + 0.5) * geo.e, profile)
                sign = 1 if profile["target"] == b["flight"] else -1
                dz[row, col] += sign * delta * 0.001
                data = dz[row, col]
                cross.update(
                    median_second_minus_first_m=float(np.median(data)),
                    median_abs_m=float(np.median(abs(data))),
                    p95_abs_m=float(np.percentile(abs(data), 95)),
                )
                progress(
                    f"跨架次高差绝对值中位数 {100 * cross_before['median_abs_m']:.2f} → {100 * cross['median_abs_m']:.2f} 厘米"
                )
            else:
                progress(profile["reason"])
        with rasterio.open(
            dest / "height_difference.tif",
            "w",
            driver="GTiff",
            crs=CRS.from_epsg(a["epsg"]),
            transform=geo,
            height=dz.shape[0],
            width=dz.shape[1],
            count=1,
            dtype=dz.dtype,
            nodata=np.nan,
            tiled=True,
            compress="deflate",
            predictor=3,
        ) as r:
            r.write(dz, 1)
            r.set_band_description(1, b["flight"] + " minus " + a["flight"] + " (m)")
        with rasterio.open(dest / "height_difference.tif") as r:
            if not np.array_equal(r.read(1), dz, equal_nan=True) or r.transform != geo:
                raise RuntimeError("跨架次高差图回读不一致")
        del diff, dz
        header = common_header(jobs[0][0], a["epsg"])
        scratch = dest / "working"
        scratch.mkdir()
        strips, lines, legs = [], [], []
        models = {}
        for job in jobs:
            folder, section = job
            first = len(strips) + 1
            for strip, entry in extract_strips(job, scratch, header, len(strips), progress):
                if profile and profile["applied"] and section["flight"] == profile["target"]:
                    model = dict(profile=dict(axis=profile["axis"], nodes=profile["nodes"]))
                    if profile.get("along_nodes"):
                        model["profile"]["along_nodes"] = profile["along_nodes"]
                    strip.adjustment = models[strip.number] = model
                    strip.height += correction_mm(strip.key, section["settings"]["cell_mm"], model) * 0.001
                strips.append(strip)
                lines.append(entry)
            legs.append(
                dict(
                    flight=section["flight"],
                    site=section["site"],
                    first=first,
                    last=len(strips),
                    directory=folder.name,
                    points=section["cloud"]["points"],
                    scan_s=section["navigation"]["scan_window_s"],
                )
            )
        with (dest / "strip_sources.csv").open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["联合编号", "架次", "原航带编号", "回波总数", "起始GPS周秒", "结束GPS周秒", "原始文件"])
            for x in lines:
                writer.writerow(
                    [
                        x["strip"],
                        x["flight"],
                        x["original_strip"],
                        x["points"],
                        f"{x['first_s']:.8f}",
                        f"{x['last_s']:.8f}",
                        " | ".join(x["files"]),
                    ]
                )
        progress("核算全部航带对的共同格网和高差")
        pairs = overlaps(strips)
        grid = Grid(strips, a["settings"]["cell_mm"])
        geometry = grid.export(dest, CRS.from_epsg(a["epsg"]))
        samples, flags = merge(strips, grid, dest / "mosaic.las", header, progress)
        progress("回读联合点云与格网，核对两架次的回波总数及来源")
        cloud = verify_output(dest, strips, grid, a["epsg"])
        for key in ("points", "suspected_low", "suspected_high", "gridded_points"):
            if cloud[key] != a["cloud"][key] + b["cloud"][key]:
                raise RuntimeError("联合点云回波统计不匹配 " + key)
        if flags != cloud["overlap_flags"] or before != stamp(sources):
            raise RuntimeError("联合处理期间输入变化或重叠标记不一致")
        nav = dict(
            gps_week=a["navigation"]["gps_week"],
            imu_hz=a["navigation"]["imu_hz"],
            source="各架次分别解算，轨迹独立保留，联合成果按相对高程拼接"
            if adjusted
            else "各架次分别解算，轨迹独立保留",
            carrier={"steps": sum(x["navigation"]["carrier"]["steps"] for x in (a, b))},
        )
        for k in ("records", "scan_window_fixed", "scan_window_positions"):
            nav[k] = sum(x["navigation"][k] for x in (a, b))
        site = datetime.strptime(a["flight"][:8], "%Y%m%d").strftime("%Y-%m-%d") + " 联合点云"
        site += " · 相对平差" if adjusted else " · 解算原值"
        meta = dict(
            flight=title,
            site=site,
            time_local=now.isoformat(timespec="seconds"),
            output=str(dest),
            settings=a["settings"],
            inputs=before,
            legs=legs,
            strips=lines,
            pairs=pairs,
            sensor=a["sensor"],
            device=a["device"],
            fov_half_deg=a["fov_half_deg"],
            epsg=a["epsg"],
            leveling=adjusted,
            preview_points=len(samples),
            navigation=nav,
            grid=geometry,
            cloud=cloud,
            cross=cross,
        )
        if adjusted:
            meta.update(
                cross_before=cross_before,
                cross_profile=profile,
                adjustment=dict(method="same correction in each common cell of the target flight", models=models),
            )
        progress("制作双架次联合点云预览与来源表")
        make_report(dest, meta, grid, samples)
        outputs = (
            "mosaic.las",
            "height.tif",
            "coverage.tif",
            "density.tif",
            "intensity.tif",
            "height_difference.tif",
            "strip_sources.csv",
            "report.html",
        )
        meta["verified_outputs"] = {f: (dest / f).stat().st_size for f in outputs}
        meta["seconds"] = round(time.monotonic() - begin, 2)
        save_json(dest / "summary.json", meta)
        progress("按原始航带顺序逐点核对坐标、时间和属性")
        from verify_joint import verify

        verify(dest)
        meta["point_check"] = "point_check.json"
        meta["verified_outputs"]["point_check.json"] = (dest / "point_check.json").stat().st_size
        meta["seconds"] = round(time.monotonic() - begin, 2)
        save_json(dest / "summary.json", meta)
        for s in strips:
            s.path.unlink()
        scratch.rmdir()
        progress(f"联合处理完成，共 {cloud['points']:,} 点  {dest}", "completed")
    except Exception as exc:
        import traceback

        (dest / "error.log").write_text(traceback.format_exc(), encoding="utf8")
        progress(str(exc), "failed")
        raise
    write_catalog()
    return dest


def join_available(flight=None, day=None, log=print):
    items = latest()
    results = []
    for first, second in combinations(sorted(items), 2):
        if first[1] != second[1]:
            continue
        if flight and flight not in (first[0], second[0]):
            continue
        if day and first[0][:8] != day:
            continue
        target = combine([items[first], items[second]], log)
        if target:
            results.append(str(target))
    return results


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description="同日同设备、同投影并有实测交集的两个架次联合拼接")
    cli.add_argument("--day", required=True, help="YYYYMMDD")
    args = cli.parse_args()
    print(join_available(day=args.day))
