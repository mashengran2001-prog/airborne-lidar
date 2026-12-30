"""同日同载荷联合拼接，原始解算与相对平差分别出图。"""

from __future__ import annotations

import csv
import json
import shutil
import time
import uuid
from datetime import datetime

import laspy
import numpy as np
import rasterio
from pyproj import CRS
from rasterio.windows import from_bounds

from adjustment import correction_mm
from mosaic import Grid, merge, overlaps, summarize, verify_output
from parallel import Gate, ordered, threads, workers
from progress import CONSOLE
from records import Columns, Header, Records
from registration import MODEL, fit_profile, profile_mm
from report import make_report
from store import save_report, stamp
from verify_joint import verify

OUTPUTS = (
    "mosaic.las",
    "height.tif",
    "coverage.tif",
    "density.tif",
    "intensity.tif",
    "height_difference.tif",
    "strip_sources.csv",
    "report.html",
)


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
        header = Header(point_format=6, version="1.4")
        header.scales = src.header.scales.copy()
        header.offsets = src.header.offsets.copy()
        header.system_identifier = "D-LiDAR2000"
        header.generating_software = "Airborne LiDAR"
        header.add_crs(CRS.from_epsg(epsg))
        return header


def joined_strips(job, header, first_number, progress):
    """Cell statistics of all strips of one flight, numbered and stored relative to the joined cloud.

    The points stay in the flight's checked mosaic. Only the integer storage origin and the strip
    number change when they are written, so physical coordinates and times are preserved exactly.
    """
    folder, data = job
    source = folder / "mosaic.las"
    with laspy.open(source) as src:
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
    shift = tuple(int(v) for v in np.rint(delta))
    if np.max(np.abs((np.stack([h.mins, h.maxs]) - header.offsets) / header.scales)) > 2147483647:
        raise ValueError("联合坐标超出当前 LAS 整数范围")
    if sum(line["points"] for line in data["strips"]) != h.point_count:
        raise ValueError("源点云长度与处理记录不符")
    records, start = [], 0
    for k, line in enumerate(data["strips"]):
        records.append(Records(source, start, line["points"], shift, line["strip"], first_number + k))
        start += line["points"]
    gate = Gate(start)

    def one(r):
        strip = summarize(Columns.read(r), r, r.number, header.offsets, data["settings"]["cell_mm"])
        gate.add(r.count)
        return strip

    progress(f"统计 {data['flight']} 的 {len(records)} 条航带")
    count = workers(max(r.count for r in records) * 45)
    strips = list(ordered(one, records, min(count, len(records)), gate, progress.tick))
    entries = []
    for strip, line in zip(strips, data["strips"]):
        if len(strip.noise_idx) != line["suspected_low"] + line["suspected_high"]:
            raise RuntimeError("相同原始回波的噪点标志不一致")
        entries.append(dict(line, flight=data["flight"], original_strip=line["strip"], strip=strip.number))
    return strips, entries


def find_existing(jobs, bundles):
    """A finished, checked join of exactly these two results in `bundles`, or None."""
    ids = [job[0].name for job in jobs]
    for folder in sorted(bundles.glob("*"), reverse=True):
        try:
            if json.loads((folder / "status.json").read_text(encoding="utf8"))["state"] != "completed":
                continue
            m = json.loads((folder / "summary.json").read_text(encoding="utf8"))
            if m.get("leveling") != jobs[0][1]["leveling"] or [leg["directory"] for leg in m["legs"]] != ids:
                continue
            if m["leveling"] and (m.get("cross_profile") or {}).get("model") != MODEL:
                # Joined by an earlier version, which left a step at the edge of the common area.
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


def combine(jobs, bundles, log=CONSOLE):
    """Join two flights of one day with common measured cells. Returns the folder, or None without overlap."""
    a, b = jobs[0][1], jobs[1][1]
    if not sites_compatible(a, b):
        return None
    old = find_existing(jobs, bundles)
    if old:
        return old
    diff = difference(jobs[0][0], jobs[1][0])
    if diff is None:
        return None
    begin = time.monotonic()
    moment = datetime.now()
    title = a["flight"][:8] + "_" + a["flight"][-5:] + "_" + b["flight"][-5:]
    adjusted = a["leveling"]
    if adjusted:
        title += "_relative"
    dest = bundles / (title + "_" + moment.strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:6])
    dest.mkdir(parents=True)

    def mark(state, step):
        save_report(dest / "status.json", dict(state=state, step=step, elapsed_s=round(time.monotonic() - begin, 2)))

    try:
        mark("running", "联合拼接")
        log(f"{a['flight'][-5:]} 与 {b['flight'][-5:]} 有共同实测格网，拼接" + ("平差版" if adjusted else "解算原值"))
        sources = [folder / n for folder, m in jobs for n in ("mosaic.las", "height.tif", "summary.json")]
        before = stamp(sources)
        dz, geo, cross = diff
        profile = None
        cross_before = dict(cross)
        if adjusted:
            log("按 50 米分区留出检验跨架次高差，保留各架次内部的接缝")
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
                log(
                    f"跨架次高差绝对值中位数 {100 * cross_before['median_abs_m']:.2f} → {100 * cross['median_abs_m']:.2f} 厘米"
                )
            else:
                log(profile["reason"])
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
            num_threads=threads(),
            predictor=3,
        ) as r:
            r.write(dz, 1)
            r.set_band_description(1, b["flight"] + " minus " + a["flight"] + " (m)")
        with rasterio.open(dest / "height_difference.tif") as r:
            if not np.array_equal(r.read(1), dz, equal_nan=True) or r.transform != geo:
                raise RuntimeError("跨架次高差图回读不一致")
        del diff, dz
        header = common_header(jobs[0][0], a["epsg"])
        strips, lines, legs = [], [], []
        models = {}
        for k, job in enumerate(jobs):
            folder, section = job
            first = len(strips) + 1
            with log.span(0.05 + 0.15 * k, 0.2 + 0.15 * k):
                found, entries = joined_strips(job, header, first, log)
            if profile and profile["applied"] and section["flight"] == profile["target"]:
                for strip in found:
                    model = {k: profile[k] for k in ("axis", "offset_m", "nodes", "along_nodes") if k in profile}
                    strip.adjustment = models[strip.number] = dict(profile=model)
                    strip.height += correction_mm(strip.key, section["settings"]["cell_mm"], strip.adjustment) * 0.001
            strips += found
            lines += entries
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
        log("核算全部航带对的共同格网和高差")
        pairs = overlaps(strips)
        grid = Grid(strips, a["settings"]["cell_mm"])
        geometry = grid.export(dest, CRS.from_epsg(a["epsg"]))
        with log.span(0.4, 0.7):
            (samples,), written = merge(strips, grid, [(dest / "mosaic.las", True)], header, log)
        cloud = verify_output(dest, strips, grid, a["epsg"], written)
        for key in ("points", "suspected_low", "suspected_high", "gridded_points"):
            if cloud[key] != a["cloud"][key] + b["cloud"][key]:
                raise RuntimeError("联合点云回波统计不匹配 " + key)
        if before != stamp(sources):
            raise RuntimeError("联合处理期间输入发生变化")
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
            time_local=moment.isoformat(timespec="seconds"),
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
        make_report(dest, meta, grid, samples)
        meta["verified_outputs"] = {f: (dest / f).stat().st_size for f in OUTPUTS}
        save_report(dest / "summary.json", meta)
        log("逐点核对联合点云的坐标、时间和属性")
        with log.span(0.75, 1):
            found, _ = verify(dest, {folder.name: folder for folder, _ in jobs}, log.tick)
        if found != written:
            raise RuntimeError("LAS 回读的航带、分类或重叠标记与写出不一致")
        meta["point_check"] = "point_check.json"
        meta["verified_outputs"]["point_check.json"] = (dest / "point_check.json").stat().st_size
        meta["seconds"] = round(time.monotonic() - begin, 2)
        save_report(dest / "summary.json", meta)
        mark("completed", "已完成")
        log(f"联合处理完成，共 {cloud['points']:,} 点")
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return dest
