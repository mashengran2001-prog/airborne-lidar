"""Selected-path adapter for the previously verified survey matching functions."""

from collections import defaultdict
from pathlib import Path
import hashlib
import numpy as np
import json
import os
import sys
from project_ui import HOME, UI, clean, absolute, save, load

import survey
from lidar import stamp
from laser import read_mount


def get_inputs(settings):
    raw = absolute(settings.get('raw'), '原始数据目录')
    device = absolute(settings.get('device'), '检校文件')
    if not raw.is_dir():
        raise ValueError('原始数据目录不存在或所在盘未连接')
    if not device.is_file() or device.suffix.lower() not in ('.xml', '.fmp'):
        raise ValueError('请选择可读取的 XML 或 FMP 检校文件')
    pos = None
    if clean(settings.get('pos')):
        pos = absolute(settings['pos'], '配套定位路径')
        if pos.is_file():
            if pos.suffix.lower() not in ('.fmnav', '.fmcompb'):
                raise ValueError('定位文件请选择 .fmnav 或 .fmcompb，也可选择包含两者的文件夹')
            pos = pos.with_suffix('.fmnav')
            if not pos.is_file() or not pos.with_suffix('.fmcompb').is_file():
                raise ValueError('定位文件缺少同名的 .fmnav 或 .fmcompb，请补齐后重试')
        elif not pos.is_dir():
            raise ValueError('配套定位目录或文件不存在')
        pos = pos.resolve()
    return raw.resolve(), pos, device.resolve()


def discover_paths(raw, pos):
    # survey.discover remains the only authority for LVX timing, pairing, duplicate
    # detection, GPS week, exclusions and flight height. Override only its file list,
    # in this dedicated one-request worker, and always restore it.
    files = survey.list_files(raw)
    if not files['.lvx']:
        raise ValueError('没有发现 LVX 航带，请选包含原始雷达数据的文件夹')
    if pos is not None:
        if pos.is_file():
            files['.fmnav'] = [pos]
        elif pos != raw:
            extra = survey.list_files(pos)
            files['.fmnav'] = extra['.fmnav']
            # A sensor folder may be separate from all navigation metadata.
            known = {f.name.lower() for f in files['.imr']}
            files['.imr'] += sorted({f for f in extra['.imr'] if f.name.lower() not in known})
    original = survey.list_files
    skipped = []
    try:
        survey.list_files = lambda root: files
        flights, issues = survey.discover(raw, skipped=skipped)
    finally:
        survey.list_files = original
    return flights, issues, skipped, files


def tracks(f, fixed):
    # Lightweight 2-D preview only. Use the fixed positions inside each LVX span.
    segments = []
    for strip in f.strips.values():
        left = survey.lvx_info(strip[0])[1]
        right = survey.lvx_info(strip[-1])[2]
        subset = np.flatnonzero((fixed.time >= left) & (fixed.time <= right))
        if len(subset):
            segments.append(fixed.llh[subset[:: max(1, len(subset) // 90)], :2])
    if not segments:
        return []
    base = segments[0][0]
    cosine = np.cos(np.deg2rad(base[0]))
    return [
        np.round(np.column_stack(((s[:, 1] - base[1]) * cosine, s[:, 0] - base[0])) * 111320, 1).tolist()
        for s in segments
    ]


def scan(settings, notify=print, only=None):
    raw, pos, device = get_inputs(settings)
    notify('读取航带及定位时段')
    flights, issues, skipped, files = discover_paths(raw, pos)
    rows = []
    valid = {}
    notify('检查设备检校、IMU 和固定解覆盖')
    for name, f in sorted(flights.items()):
        if only is not None and name not in only:
            continue
        try:
            snapshot = stamp(f.files() + [device])
            mount = read_mount(device, f.serial)
            imu = survey.read_imu(f.imr)
            fixed = survey.select_positions(f, imu)
            n = int(((fixed.time >= f.start) & (fixed.time <= f.end)).sum())
            if snapshot != stamp(f.files() + [device]):
                raise ValueError('输入文件在核查期间变化，请重新扫描')
            token = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
            rows.append(
                dict(
                    name=name,
                    date=name[:8],
                    strips=len(f.strips),
                    week=int(f.week),
                    serial=f.serial,
                    span=round(float(f.end - f.start), 1),
                    track=tracks(f, fixed) if only is None else [],
                    pos=str(f.nav),
                    obs=str(f.observations),
                    imr=str(f.imr),
                    raw=str(next(iter(f.strips.values()))[0].parent),
                    fixed=n,
                    device=mount.name,
                    token=token,
                    size=sum(z['bytes'] for z in snapshot),
                    station=bool(f.station),
                )
            )
            valid[name] = f
        except Exception as exc:
            issues.append(name + '  ' + str(exc))
    for x in skipped:
        x['reason'] = '未确认为 80 米，已跳过'
    if not files['.fmnav'] and not skipped:
        issues.insert(0, '没有发现定位文件。请另选含 .fmnav 和同名 .fmcompb 的目录')
    report = dict(
        raw=str(raw),
        pos=str(pos or ''),
        device=str(device),
        rows=rows,
        issues=issues,
        skipped=skipped,
        lvx=len(files['.lvx']),
        navigation=len(files['.fmnav']),
    )
    return report, valid
