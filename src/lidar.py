"""飞马 D-LiDAR2000，原始观测到实景航带点云。"""

import os
import shutil
import time
import uuid
from datetime import datetime

import numpy as np

from adjustment import flight_geometry
from carrier import phase_constraints
from laser import DEFAULT_FOV, Mapping, read_mount, write_strip
from mosaic import NOISE_RULE, Grid, level, merge, overlaps, summarize, verify_output
from navigation import solve_navigation
from parallel import Gate, ordered, workers
from progress import CONSOLE
from records import Records, count_records
from report import make_report
from station import align_track
from station import estimate as station_tie
from store import save_report, stamp
from survey import read_imu, read_positions, select_positions, station_for
from verify_joint import verify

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


def solve_strips(mapping, flight, scratch, cell_mm, progress):
    """Georeference every strip and compute its cell statistics, several strips at once."""
    items = list(flight.strips.items())
    sizes = [sum(p.stat().st_size for p in paths) for _, paths in items]
    headers = {number: mapping.header() for number, _ in items}
    # Up to 90 returns in a 1279-byte packet, about 60 bytes each while a strip is in memory.
    count = min(len(items), workers(max(sizes) * 1.3))
    gate = Gate(sum(sizes))

    def one(item):
        number, paths = item
        path = scratch / f"strip_{number:04d}.las"
        entry, data = write_strip(mapping, paths, number, flight.week, path, headers[number], gate.add)
        strip = summarize(data, Records(path, 0, entry["points"]), number, mapping.offsets, cell_mm)
        entry["suspected_low"] = int((strip.noise_class == 7).sum())
        entry["suspected_high"] = int((strip.noise_class == 18).sum())
        return entry, strip

    progress(f"逐点解算 {len(items)} 条航带" + (f"，同时处理 {count} 条" if count > 1 else ""))
    entries, strips = [], []
    for entry, strip in ordered(one, items, count, gate, progress.tick):
        entries.append(entry)
        strips.append(strip)
        progress(f"航带 {strip.number:04d} 完成，{entry['points']:,} 点（{len(strips)}/{len(items)}）")
    return entries, strips


def process(root, flight, device, runs, log=CONSOLE, also_level=False, epsg=DEFAULT_EPSG, cell_mm=DEFAULT_CELL_MM):
    """Solve one flight from raw records.

    Writes the original cloud and, with `also_level` and overlapping strips, a second cloud with relative
    height adjustment. Returns both folders. The second is None if there is nothing to adjust.
    """
    started = time.monotonic()
    if cell_mm <= 0:
        raise ValueError("格网尺寸应为正数")
    mount = read_mount(device, flight.serial)
    sources = [*flight.files(), device]
    inputs = stamp(sources)
    folders = []

    def new_folder():
        name = flight.name + "_" + datetime.now().strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:6]
        folder = runs / name
        folder.mkdir(parents=True)
        folders.append(folder)
        return folder

    def check_input():
        listed = sorted(p for p in root.rglob(flight.name + "_Lidar2000_*.lvx") if p.is_file())
        used = sorted(p for group in flight.strips.values() for p in group)
        if stamp(sources) != inputs or listed != used or station_for(flight.nav) != flight.station:
            raise RuntimeError("处理期间输入文件发生变化，请在采集文件稳定后重新运行")

    def mark(folder, message, state="running"):
        save_report(
            folder / "status.json",
            dict(state=state, step=message, pid=os.getpid(), elapsed_s=round(time.monotonic() - started, 2)),
        )

    folder = new_folder()
    scratch = folder / "working"
    log(f"匹配到 {flight.name}，共 {len(flight.strips)} 条航带")
    try:
        mark(folder, "解算轨迹")
        with log.span(0, 0.08):
            trajectory, nav = navigation(flight, folder, log)
        site = flight.imr.parent
        if site.name.upper() in ("DATA", "IMU", "POS"):
            site = site.parent
        save_report(folder / "navigation.json", nav)
        mapping = Mapping(trajectory, mount, epsg)
        mark(folder, "逐点解算航带")
        scratch.mkdir()
        with log.span(0.08, 0.6):
            entries, strips = solve_strips(mapping, flight, scratch, cell_mm, log)
        log("检查航带重叠区的高程差")
        before = overlaps(strips)
        meta = dict(
            flight=flight.name,
            site=site.name,
            sensor=flight.serial,
            inputs=inputs,
            time_local=datetime.now().isoformat(timespec="seconds"),
            navigation=nav,
            settings=settings(epsg, cell_mm),
            output=str(folder),
            excluded=[],
            epsg=epsg,
            device=mount.name,
            fov_half_deg=DEFAULT_FOV,
            optical_coefficients=mount.optics.tolist(),
            strips=entries,
            pairs_before=before,
            strip_geometry=flight_geometry(mapping, entries),
            leveling=False,
            pairs=before,
        )
        grid = Grid(strips, cell_mm)
        log("输出高程、反射强度、密度和覆盖航带数")
        meta["grid"] = grid.export(folder, mapping.crs)
        variants = [(folder, meta, grid)]
        if also_level and before:
            variants.append(adjusted_variant(new_folder(), folder, meta, strips, grid, mapping, log))
        mark(folder, "写入拼接点云")
        with log.span(0.62, 0.8):
            samples, written = merge(
                strips, grid, [(f / "mosaic.las", m["leveling"]) for f, m, _ in variants], mapping.header(), log
            )
        for (target, m, g), points in zip(variants, samples):
            publish(target, m, g, points, strips, written, log)
        with log.span(0.86, 1):
            confirm(variants, written, log)
        check_input()
        for target, m, _ in variants:
            m["seconds"] = round(time.monotonic() - started, 2)
            save_report(target / "summary.json", m)
            mark(target, "已完成", "completed")
        log(f"{flight.name}  解算完成，用时 {time.monotonic() - started:.0f} 秒")
        return folder, (variants[1][0] if len(variants) > 1 else None)
    except BaseException:
        # An unfinished flight cannot be reused. The job keeps the traceback, so free the disk space.
        for f in folders:
            shutil.rmtree(f, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def adjusted_variant(folder, primary, meta, strips, grid, mapping, log):
    """Fit relative strip heights and prepare the second output next to the original one."""
    for file in ("navigation.json", "trajectory.out", "trajectory.csv"):
        shutil.copy2(primary / file, folder / file)
    log("按重叠实测格网和机载高程约束估计航带改正")
    sigma = meta["navigation"]["receiver_sigma_median_neu_m"][-1]
    cell_mm = grid.cell_mm
    meta = dict(
        meta,
        output=str(folder),
        settings=settings(meta["epsg"], cell_mm, True),
        raw_directory=primary.name,
        time_local=datetime.now().isoformat(timespec="seconds"),
        leveling=True,
        adjustment=level(strips, meta["strip_geometry"], cell_mm, sigma),
    )
    meta["pairs"] = overlaps(strips)
    grid = grid.with_heights(strips)
    meta["grid"] = grid.export(folder, mapping.crs)
    return folder, meta, grid


def publish(folder, meta, grid, samples, strips, written, log):
    """Check structure and rasters, then write the record and the offline viewer."""
    log("核对投影、点数和 GeoTIFF，生成离线查看页")
    meta["cloud"] = verify_output(folder, strips, grid, meta["epsg"], written)
    meta["preview_points"] = len(samples)
    save_report(folder / "summary.json", meta)
    make_report(folder, meta, grid, samples)
    meta["verified_outputs"] = {f: (folder / f).stat().st_size for f in OUTPUTS}
    if not all(meta["verified_outputs"].values()):
        raise RuntimeError("检查发现空的成果文件")


def confirm(variants, written, log):
    """Read every point back from disk. Two clouds are checked against each other in one pass."""
    folder = variants[0][0]
    if len(variants) == 1:
        log("回读核对 LAS 点数、航带编号和分类")
        if count_records(folder / "mosaic.las", log.tick) != written:
            raise RuntimeError("LAS 回读的航带、分类或重叠标记与写出不一致")
        return
    target, meta, _ = variants[1]
    log("按原始回波逐点核对相对高程改正，检查坐标及属性")
    found, source = verify(target, {folder.name: folder}, log.tick)
    if found != written or source != written:
        raise RuntimeError("LAS 回读的航带、分类或重叠标记与写出不一致")
    meta["verified_outputs"]["point_check.json"] = (target / "point_check.json").stat().st_size
    meta["point_check"] = "point_check.json"
