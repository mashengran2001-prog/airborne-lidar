"""Local configuration and storage for the stand-alone executable."""

from pathlib import Path
import os, sys, json, tempfile, ctypes
from datetime import datetime

VERSION = '1.0.0'
FROZEN = bool(getattr(sys, 'frozen', False))
UI = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))
EXE = Path(sys.executable).resolve()
LOCATION = EXE.parent if FROZEN else UI
BASE = Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData' / 'Local')) / 'AirborneLiDAR'
PROFILE = {}
cfg = LOCATION / 'AirborneLiDAR.local.json'
if cfg.is_file():
    with cfg.open('r', encoding='utf-8-sig') as file:
        candidate = json.load(file)
    if (
        candidate.get('format') == 1
        and candidate.get('machine', '').casefold() == os.environ['COMPUTERNAME'].casefold()
    ):
        PROFILE = candidate


def path_of(key, fallback):
    s = PROFILE.get(key)
    if s and Path(s).is_absolute():
        return Path(s).resolve()
    return Path(fallback).resolve()


HOME = path_of('workspace', BASE / 'workspace')
STATE = path_of('state', HOME / 'portable_state')
if not STATE.is_relative_to(HOME) or STATE == HOME:
    raise ValueError('无效的本地任务目录')
PROJECT = path_of('project', Path.home() / 'Documents' / 'LiDAR')
KNOWN = PROJECT / 'white80_smooth'
ZONE = tuple(PROFILE.get('zone', ()))
if len(ZONE) != 4:
    ZONE = ()
DEVICE = path_of('device', LOCATION / 'device.xml')
DEFAULTS = dict(
    raw=str(PROFILE.get('raw', '')),
    pos='',
    device=str(DEVICE) if DEVICE.is_file() else '',
    output=str(PROJECT),
    mode='smooth',
    reuse=True,
)
for name in ('GDAL_DATA', 'PROJ_LIB', 'PROJ_DATA'):
    if name in os.environ and not Path(os.environ[name]).is_relative_to(UI):
        os.environ.pop(name, None)
if FROZEN:
    for key, relative in (('PROJ_DATA', 'pyproj/proj_dir/share/proj'), ('GDAL_DATA', 'rasterio/gdal_data')):
        if (UI / relative).is_dir():
            os.environ[key] = str(UI / relative)


def cli(folder, kind):
    return ([str(EXE)] if FROZEN else [str(EXE), '-X', 'utf8', str(UI / 'entry.py')]) + ['--' + kind, str(folder)]


def child_environment(detach=False):
    env = os.environ.copy()
    for key in (
        'PYTHONPATH',
        'PYTHONHOME',
        'QT_PLUGIN_PATH',
        'QT_QPA_PLATFORM_PLUGIN_PATH',
        'GDAL_DATA',
        'PROJ_LIB',
        'PROJ_DATA',
    ):
        env.pop(key, None)
    tmp = STATE / 'temp'
    tmp.mkdir(exist_ok=True, parents=True)
    env.update(TEMP=str(tmp), TMP=str(tmp), PYTHONIOENCODING='utf-8', PYTHONUTF8='1')
    if FROZEN:
        env['PYINSTALLER_RESET_ENVIRONMENT'] = '1'
        env['PATH'] = os.pathsep.join(
            s for s in env.get('PATH', '').split(os.pathsep) if str(UI).casefold() not in s.casefold()
        )
    return env
