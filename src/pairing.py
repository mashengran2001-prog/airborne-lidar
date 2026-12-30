"""Match the selected folders and files to complete flights, and describe them for the window."""

import hashlib
import json
import re
import xml.etree.ElementTree as ET

import numpy as np

import survey
from jobs import absolute
from laser import estimate_returns, read_device, read_mount
from store import clean, stamp

NAVIGATION = ('.fmnav', '.fmcompb')
CALIBRATION = ('.xml', '.fmp')


class InputError(ValueError):
    """A problem with one of the selected paths. `field` is its key in the settings."""

    def __init__(self, field, message):
        super().__init__(message)
        self.field = field


def chosen(settings, field, name):
    try:
        return absolute(settings.get(field), name)
    except ValueError as error:
        raise InputError(field, str(error)) from None


def find_device(raw):
    """The calibration file stored with the raw data, for a job without an explicit one."""
    found = {}
    for path in sorted(p for p in (*raw.rglob('*'), *raw.parent.glob('*')) if p.suffix.lower() in CALIBRATION):
        try:
            found.setdefault(ET.tostring(read_device(path)), path)
        except (ValueError, OSError):
            continue
    if not found:
        raise InputError('device', '原始数据目录中没有找到设备检校文件，请手动选择')
    if len(found) > 1:
        names = '、'.join(p.name for p in list(found.values())[:3])
        raise InputError('device', f'找到 {len(found)} 份参数不同的检校文件（{names}），请手动选择一份')
    return next(iter(found.values()))


def get_inputs(settings):
    raw = chosen(settings, 'raw', '原始数据目录')
    if not raw.is_dir():
        raise InputError('raw', '原始数据目录不存在，或所在磁盘未连接')
    pos = None
    if clean(settings.get('pos')):
        pos = chosen(settings, 'pos', '定位数据')
        if pos.is_file():
            if pos.suffix.lower() not in NAVIGATION:
                raise InputError('pos', '定位文件请选择 .fmnav 或 .fmcompb，也可以选择包含两者的文件夹')
            pos = pos.with_suffix('.fmnav')
            if not pos.is_file() or not pos.with_suffix('.fmcompb').is_file():
                raise InputError('pos', '定位文件缺少同名的 .fmnav 或 .fmcompb，请补齐后重试')
        elif not pos.is_dir():
            raise InputError('pos', '定位数据不存在，或所在磁盘未连接')
        pos = pos.resolve()
    if not clean(settings.get('device')):
        return raw.resolve(), pos, find_device(raw).resolve()
    device = chosen(settings, 'device', '检校文件')
    if not device.is_file() or device.suffix.lower() not in CALIBRATION:
        raise InputError('device', '请选择设备检校文件（.xml 或 .fmp）')
    try:
        read_device(device)
    except ValueError as error:
        raise InputError('device', str(error)) from None
    return raw.resolve(), pos, device.resolve()


def collect(raw, pos):
    """All candidate files. Navigation data from a separate folder replaces that of the raw folder."""
    files = survey.list_files(raw)
    if not files['.lvx']:
        raise InputError('raw', '这个目录中没有 LVX 航带文件，请选择包含原始雷达数据的文件夹')
    if pos is None or pos == raw:
        return files
    if pos.is_file():
        files['.fmnav'] = [pos]
    else:
        extra = survey.list_files(pos)
        files['.fmnav'] = extra['.fmnav']
        known = {f.name.lower() for f in files['.imr']}
        files['.imr'] += sorted({f for f in extra['.imr'] if f.name.lower() not in known})
    return files


def tracks(flight, fixed):
    """Fixed positions of each strip in local metres, thinned for the small preview map."""
    segments = []
    for paths in flight.strips.values():
        left, right = survey.lvx_info(paths[0])[1], survey.lvx_info(paths[-1])[2]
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


def describe(name, flight, device, preview):
    """Check one flight completely and return its table row."""
    snapshot = stamp(flight.files() + [device])
    mount = read_mount(device, flight.serial)
    fixed = survey.select_positions(flight, survey.read_imu(flight.imr))
    count = int(((fixed.time >= flight.start) & (fixed.time <= flight.end)).sum())
    if snapshot != stamp(flight.files() + [device]):
        raise ValueError('输入文件在核查期间变化，请重新扫描')
    strips = [p for paths in flight.strips.values() for p in paths]
    return dict(
        name=name,
        date=name[:8],
        strips=len(flight.strips),
        week=int(flight.week),
        serial=flight.serial,
        span=round(float(flight.end - flight.start), 1),
        track=tracks(flight, fixed) if preview else [],
        pos=str(flight.nav),
        obs=str(flight.observations),
        imr=str(flight.imr),
        raw=str(strips[0].parent),
        fixed=count,
        device=mount.name,
        token=hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest(),
        size=sum(z['bytes'] for z in snapshot),
        returns=estimate_returns(strips),
        station=bool(flight.station),
    )


def split_issue(text):
    """Separate the flight name at the start of a problem line, so the window can show it in the table."""
    m = re.match(r'(\d{8}-\d{6}_\d{5})\s+(.*)', text, re.S)
    return dict(flight=m[1], reason=m[2]) if m else dict(flight='', reason=text)


def scan(settings, notify, only=None):
    """Returns the report for the window and the usable flights by name."""
    raw, pos, device = get_inputs(settings)
    notify('读取航带及定位时段')
    files = collect(raw, pos)
    skipped = []
    flights, issues = survey.discover(files, skipped)
    rows, valid = [], {}
    names = [n for n in sorted(flights) if only is None or n in only]
    for i, name in enumerate(names):
        notify(f'核对检校、惯导和固定解  {name}（{i + 1}/{len(names)}）')
        try:
            rows.append(describe(name, flights[name], device, only is None))
            valid[name] = flights[name]
        except Exception as exc:
            issues.append(name + '  ' + str(exc))
    for x in skipped:
        x['reason'] = '未确认为 80 米航测，已跳过'
    if not files['.fmnav'] and not skipped:
        issues.insert(0, '没有发现定位文件，请在定位数据中选择包含 .fmnav 和同名 .fmcompb 的文件夹')
    report = dict(
        raw=str(raw),
        pos=str(pos or ''),
        device=str(device),
        rows=rows,
        issues=issues,
        problems=[split_issue(x) for x in issues],
        skipped=skipped,
        lvx=len(files['.lvx']),
        navigation=len(files['.fmnav']),
    )
    return report, valid
