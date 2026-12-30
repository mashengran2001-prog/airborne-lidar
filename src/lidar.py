"""飞马 D-LiDAR2000，原始观测到实景航带点云。"""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import shutil
import time
import traceback
import uuid

import numpy as np

from adjustment import flight_geometry
from carrier import phase_constraints
from station import align_track, estimate as station_tie
from laser import DEFAULT_DEVICE, DEFAULT_FOV, Mapping, read_mount, write_strip
from mosaic import NOISE_RULE, Grid, level, merge, overlaps, summarize, verify_output
from navigation import solve_navigation
from survey import discover, read_imu, read_positions, select_positions, station_for

from runtime_portable import HOME as HOME_DIR

RUNS = HOME_DIR / "runs"
DEFAULT_ROOT = Path.home()
DEFAULT_EPSG = 4547
DEFAULT_CELL_MM = 250
OUTPUTS = (
    "mosaic.las",
    "trajectory.out",
    "trajectory.csv",
    "navigation.json",
    "height.tif",
    "intensity.tif",
    "coverage.tif",
    "density.tif",
    "report.html",
)


def settings(epsg=DEFAULT_EPSG, cell_mm=DEFAULT_CELL_MM, leveling=False):
    return dict(
        epsg=epsg,
        cell_mm=cell_mm,
        leveling=leveling,
        fov=DEFAULT_FOV,
        isolated_echo_rule=NOISE_RULE,
        algorithm="2026.12.28-scale-strip-v2",
        **({"relative_domain": "measured_swath_v1"} if leveling else {}),
    )


def save_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf8")
    tmp.replace(path)


def stamp(files):
    records = []
    for path in files:
        st = path.stat()
        records.append({"path": str(path), "bytes": st.st_size, "mtime_ns": st.st_mtime_ns})
    return records


def navigation(flight, folder, progress):
    progress("解码原始 IMU、GNSS 载波和机载 RTK，按 GPS 周秒配对")
    imu = read_imu(flight.imr)
    fixes = select_positions(flight, imu)
    raw = phase_constraints(flight.observations, fixes)
    progress(
        f"有效固定解 {len(fixes.time):,} 条，原始观测 {raw.summary['matched_epochs']:,} 历元，"
        f"可用相位差 {raw.summary['steps']:,} 组"
    )
    positions = read_positions(flight.nav)
    span = (positions.week == flight.week) & (positions.time >= flight.start) & (positions.time <= flight.end)
    trajectory, fit = solve_navigation(imu, fixes, raw, progress)
    if trajectory[0, 0] > flight.start or trajectory[-1, 0] < flight.end:
        raise ValueError("解算轨迹未完整覆盖激光时段")
    fit["carrier"] = raw.summary
    fit["scan_window_positions"] = int(span.sum())
    fit["scan_window_fixed"] = int((span & (positions.quality == 50)).sum())
    fit["scan_window_s"] = [flight.start, flight.end]
    fit["gps_week"] = flight.week
    fit["source"] = "FMNAV RTK + IMR" if not raw.summary["steps"] else "FMCOMPB GPS L1 TDCP + FMNAV RTK + IMR"
    fit["base_tie"] = {"applied": False, "reason": "未找到同名同期的本地基站观测，保留机载固定解基准"}
    if flight.station is not None:
        progress("核对同期本地基站和机载 GPS 双频观测")
        try:
            tie = station_tie(flight.station, flight.observations, fixes, flight.start, flight.end)
        except (ValueError, ArithmeticError, OSError, np.linalg.LinAlgError) as exc:
            fit["base_tie"] = dict(applied=False, file=str(flight.station), reason=str(exc))
        else:
            align_track(trajectory, tie)
            if not np.isfinite(trajectory).all():
                raise ValueError("基站水平联测给出非有限坐标")
            fit["base_tie"] = tie
            fit["source"] += " + 本地 GPS 双频水平联测"
            progress(f"采用本地基站水平联测，共 {tie['epoch_count']:,} 个共同历元，高程保持不变")
    if not fit["base_tie"]["applied"]:
        progress("未作基站水平改正，" + fit["base_tie"]["reason"])
    fit["nav_bad_crc"] = positions.bad_crc
    fit["out_layout"] = [
        "gps_sow",
        "latitude_rad",
        "longitude_rad",
        "ellipsoid_height_m",
        "vn_m_s",
        "ve_m_s",
        "vd_m_s",
        "roll_rad",
        "pitch_rad",
        "heading_rad",
        "wander_rad",
        "an_m_s2",
        "ae_m_s2",
        "ad_m_s2",
        "body_x_rad_s",
        "body_y_rad_s",
        "body_z_rad_s",
    ]
    # SBET binary layout (17 float64 values per epoch, GPS seconds of week and radians).
    trajectory.astype("<f8", copy=False).tofile(folder / "trajectory.out")
    check = np.fromfile(folder / "trajectory.out", dtype="<f8").reshape(-1, 17)
    if not np.array_equal(check, trajectory):
        raise RuntimeError("新轨迹文件回读失败")
    # CSV reports the closest IMU timestamp to every GNSS fix.
    idx = np.searchsorted(trajectory[:, 0], fixes.time).clip(1, len(trajectory) - 1)
    idx -= fixes.time - trajectory[idx - 1, 0] < trajectory[idx, 0] - fixes.time
    s = trajectory[idx]
    samples = np.column_stack([s[:, 0], np.rad2deg(s[:, 1:3]), s[:, 3], np.rad2deg(s[:, 7:10])])
    np.savetxt(
        folder / "trajectory.csv",
        samples,
        fmt=["%.8f", "%.10f", "%.10f", "%.4f", "%.6f", "%.6f", "%.6f"],
        delimiter=",",
        comments="",
        header="gps_sow,latitude_deg,longitude_deg,ellipsoid_height_m,roll_deg,pitch_deg,heading_deg",
    )
    return trajectory, fit


def publish(folder, meta, strips, mapping, leveling, progress, started):
    cell_mm, epsg = meta["settings"]["cell_mm"], meta["epsg"]
    before = meta["pairs_before"]
    meta["leveling"] = bool(leveling and before)
    if meta["leveling"]:
        progress("按重叠实测格网和机载高程约束估计航带改正")
        sigma = meta["navigation"]["receiver_sigma_median_neu_m"][-1]
        meta["adjustment"] = level(strips, meta["strip_geometry"], cell_mm, sigma)
    meta["pairs"] = overlaps(strips) if meta["leveling"] else before
    grid = Grid(strips, cell_mm)
    progress("输出高程、反射强度、密度和覆盖航带数")
    meta["grid"] = grid.export(folder, mapping.crs)
    samples, flags = merge(strips, grid, folder / "mosaic.las", mapping.header(), progress)
    progress("回读核对 LAS 点数、航带编号、投影和 GeoTIFF")
    meta["cloud"] = verify_output(folder, strips, grid, epsg)
    if flags != meta["cloud"]["overlap_flags"]:
        raise RuntimeError("重叠标记数不一致")
    meta["preview_points"] = len(samples)
    meta["seconds"] = round(time.monotonic() - started, 2)
    save_json(folder / "summary.json", meta)
    progress("生成离线点云查看页和交互剖面")
    from report import make_report

    make_report(folder, meta, grid, samples)
    meta["verified_outputs"] = {f: (folder / f).stat().st_size for f in OUTPUTS}
    if not all(meta["verified_outputs"].values()):
        raise RuntimeError("检查发现空的成果文件")
    if meta.get("raw_directory"):
        progress("按原始回波逐点核对相对高程改正，检查坐标及属性")
        from verify_joint import verify

        verify(folder)
        meta["verified_outputs"]["point_check.json"] = (folder / "point_check.json").stat().st_size
        meta["point_check"] = "point_check.json"


def process(
    root,
    flight_id=None,
    device=DEFAULT_DEVICE,
    epsg=DEFAULT_EPSG,
    cell_mm=DEFAULT_CELL_MM,
    leveling=False,
    log=print,
    only_navigation=False,
    also_level=False,
):
    started = time.monotonic()
    root = Path(root).resolve()
    device = Path(device).resolve()
    if cell_mm <= 0:
        raise ValueError("格网尺寸应为正数")
    log(f"查找同架次原始文件  {root}")
    candidates, issues = discover(root, flight_id)
    if len(candidates) != 1:
        info = "\n".join([*candidates, *issues])
        raise ValueError(f"匹配到 {len(candidates)} 个架次，请选一个完整架次。\n{info}")
    flight = next(iter(candidates.values()))
    if not only_navigation:
        mount = read_mount(device, flight.serial)
    sources = flight.files()
    if not only_navigation:
        sources.append(device)
    files = stamp(sources)
    name = flight.name + "_" + datetime.now().strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:6]
    folder = RUNS / name
    folder.mkdir(parents=True)
    log(f"输出目录  {folder}")
    primary = folder

    def check_input():
        listed = sorted(p for p in root.rglob(flight.name + "_Lidar2000_*.lvx") if p.is_file())
        used = sorted(p for group in flight.strips.values() for p in group)
        if stamp(sources) != files or listed != used or station_for(flight.nav) != flight.station:
            raise RuntimeError("处理期间输入文件发生变化，请在采集文件稳定后重新运行")

    def progress(message, state="running"):
        log(message)
        save_json(
            folder / "status.json",
            dict(state=state, step=message, pid=os.getpid(), elapsed_s=round(time.monotonic() - started, 2)),
        )

    try:
        progress(f"匹配到 {flight.name}，共 {len(flight.strips)} 条航带")
        trajectory, nav = navigation(flight, folder, progress)
        site = flight.imr.parent
        if site.name.upper() in ("DATA", "IMU", "POS"):
            site = site.parent
        meta = dict(
            flight=flight.name,
            site=site.name,
            sensor=flight.serial,
            inputs=files,
            time_local=datetime.now().isoformat(timespec="seconds"),
            navigation=nav,
            settings=settings(epsg, cell_mm, leveling),
            output=str(folder),
            excluded=issues,
        )
        save_json(folder / "navigation.json", nav)
        if not only_navigation:
            mapping = Mapping(trajectory, mount, epsg)
            meta.update(
                epsg=epsg,
                device=mount.name,
                fov_half_deg=DEFAULT_FOV,
                optical_coefficients=mount.optics.tolist(),
                strips=[],
            )
            scratch = folder / "working"
            scratch.mkdir()
            strips = []
            for number, paths in flight.strips.items():
                progress(f"逐点解算航带 {number:04d}（{len(strips) + 1}/{len(flight.strips)}）")
                path = scratch / f"strip_{number:04d}.las"
                entry = write_strip(mapping, paths, number, flight.week, path)
                meta["strips"].append(entry)
                progress(f"航带 {number:04d} 共 {entry['points']:,} 点，计算实测格网")
                s = summarize(path, number, cell_mm)
                entry["suspected_low"] = int((s.noise_class == 7).sum())
                entry["suspected_high"] = int((s.noise_class == 18).sum())
                strips.append(s)
            progress("检查航带重叠区的高程差")
            before = overlaps(strips)
            meta["pairs_before"] = before
            meta["strip_geometry"] = flight_geometry(mapping, meta["strips"])
            variants = [leveling]
            if also_level and before and not leveling:
                variants.append(True)
            for index, adjusted in enumerate(variants):
                if index:
                    folder = RUNS / (
                        flight.name + "_" + datetime.now().strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:6]
                    )
                    folder.mkdir()
                    for file in ("navigation.json", "trajectory.out", "trajectory.csv"):
                        shutil.copy2(primary / file, folder / file)
                    meta = dict(
                        meta,
                        output=str(folder),
                        settings=settings(epsg, cell_mm, True),
                        raw_directory=primary.name,
                        time_local=datetime.now().isoformat(timespec="seconds"),
                    )
                    log(f"保留原始解算，另存相对平差成果  {folder}")
                publish(folder, meta, strips, mapping, adjusted, progress, started)
                check_input()
                meta["seconds"] = round(time.monotonic() - started, 2)
                save_json(folder / "summary.json", meta)
                progress(f"完成，用时 {meta['seconds']:.1f} 秒  {folder}", "completed")
            for s in strips:
                s.path.unlink()
            scratch.rmdir()
        else:
            check_input()
            meta["seconds"] = round(time.monotonic() - started, 2)
            save_json(folder / "summary.json", meta)
            progress(f"轨迹已完成，用时 {meta['seconds']:.1f} 秒  {folder}", "completed")
        if not only_navigation:
            try:
                from catalog import write_catalog

                write_catalog()
            except Exception as exc:
                log(f"点云已完成，成果总览未更新  {exc}")
                (folder / "catalog_error.log").write_text(traceback.format_exc(), encoding="utf8")
        return primary
    except Exception as exc:
        (folder / "error.log").write_text(traceback.format_exc(), encoding="utf8")
        progress(f"失败  {exc}", "failed")
        raise
