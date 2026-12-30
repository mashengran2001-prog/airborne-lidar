"""Deterministic decimation for the offline 3D display. No fitted or invented points."""

from pathlib import Path
import base64, json, math, zlib, os
import numpy as np
import laspy
from field_sources import load, save_json
from runtime_portable import ZONE

PACK = np.dtype([('xyz', '<u2', (3,)), ('class', 'u1'), ('rgb', 'u1', (3,)), ('h', '<i2')])


class CloudSample:
    def __init__(self, path, m, log):
        self.path = path
        self.m = m
        self.log = log
        self.offset = np.array([m['extent'][0], m['extent'][1], 1000.0])
        self.zone = [int(round((v - self.offset[i % 2]) * 1000)) for i, v in enumerate(ZONE)]
        self.stride = max(1, math.ceil(m['las']['points'] / 460000))
        self.overview = []
        self.detail = []
        self.cursor = 0
        self.local = 0

    def take(self, a):
        self.overview.append(a[(-self.cursor) % self.stride :: self.stride].copy())
        self.cursor += len(a)
        if not self.zone:
            return
        x0, y0, x1, y1 = self.zone
        j = np.flatnonzero((a['X'] >= x0) & (a['X'] < x1) & (a['Y'] >= y0) & (a['Y'] < y1))
        if len(j):
            self.detail.append(a[j])
        self.local += len(j)

    def save(self):
        if self.cursor != self.m['las']['points']:
            raise RuntimeError('预览点数错误')
        folder = self.path / 'view' / 'cloud'
        folder.mkdir(exist_ok=True, parents=True)
        info = {'version': 1, 'input_points': self.cursor, 'samples': {}}
        for name, lists, original in [('all', self.overview, self.cursor), ('rain', self.detail, self.local)]:
            if not lists:
                continue
            a = np.concatenate(lists)
            lists.clear()
            if len(a) > 660000:
                a = a[np.linspace(0, len(a) - 1, 660000, dtype='i8')]
            xyz = np.stack([a[k] for k in ('X', 'Y', 'Z')], axis=1)
            minima = xyz.min(axis=0)
            size = np.ptp(xyz, axis=0)
            step = np.maximum(1, np.ceil(size / 65534)).astype('i4')
            rec = np.zeros(len(a), PACK)
            rec['xyz'] = np.rint((xyz - minima) / step).astype('u2')
            if np.any(np.abs(rec['xyz'].astype('i4') * step + minima - xyz) > step * 0.5):
                raise RuntimeError('三维预览的坐标量化有误')
            rec['class'] = a['classification']
            rec['rgb'] = np.stack([a[c] >> 8 for c in ('red', 'green', 'blue')], axis=1)
            flag = np.any(rec['rgb'] != 0, axis=1)
            if not np.array_equal(flag, a['RGBSource'] > 0):
                raise ValueError('三维有色标记不符')
            h = a['HeightAGL']
            rec['h'] = np.where(h < -9000, -32768, np.rint(h * 100).clip(-32767, 32767)).astype('i2')
            packet = base64.b64encode(zlib.compress(rec.tobytes(), 4)).decode('ascii')
            meta = dict(
                id=self.path.name,
                day=self.m['date'],
                name=name,
                n=len(a),
                total=original,
                origin=(self.offset + minima * 0.001).round(3).tolist(),
                step_mm=step.tolist(),
                span_m=(size * 0.001).round(3).tolist(),
            )
            temp = folder / ('.' + name + str(os.getpid()) + '.tmp')
            temp.write_text(
                'window.cloudFromLAS(' + json.dumps(meta, separators=(',', ':')) + ',"' + packet + '");',
                encoding='ascii',
            )
            final = folder / (name + '.js')
            temp.replace(final)
            info['samples'][name] = dict(**meta, bytes=final.stat().st_size)
        save_json(folder / 'samples.json', info)
        self.log('三维点云抽样通过 ' + self.path.name + ' ' + str({k: r['n'] for k, r in info['samples'].items()}))
        return info


def ensure_cloud(path, m, log):
    where = path / 'view' / 'cloud'
    record = where / 'samples.json'
    if record.exists():
        summary = load(record)
        if (
            summary.get('version') == 1
            and summary['input_points'] == m['las']['points']
            and all(
                (where / (k + '.js')).exists() and (where / (k + '.js')).stat().st_size == v['bytes']
                for k, v in summary['samples'].items()
            )
        ):
            return summary
    cloud = CloudSample(path, m, log)
    with laspy.open(path / 'classified.las') as src:
        for block in src.chunk_iterator(2000000):
            cloud.take(block.array)
    return cloud.save()
