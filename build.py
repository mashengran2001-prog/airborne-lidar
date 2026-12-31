"""Build the Windows x64 application from this source directory."""

import argparse
import hashlib
import os
import struct
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE / 'src'
DIST = HERE / 'dist'
WORK = HERE / 'build'
PYTHON = HERE / '.venv' / 'Scripts' / 'python.exe'
EXE = DIST / 'AirborneLiDAR.exe'
DATA = (
    'check.svg',
    'partial.svg',
    'lidar.ico',
    'window.qss',
    'terrain.png',
    'field_cloud.html',
    'field_view.html',
    'viewer.html',
)
HIDDEN = ('lazrs', 'scipy.spatial.transform._rotation', 'PIL.WebPImagePlugin', 'PIL._webp')
EXCLUDED = ('tkinter', 'pytest', 'matplotlib')
METADATA = (
    'pyproj',
    'rasterio',
    'laspy',
    'pillow',
    'lazrs',
    'pyshp',
    'scipy',
    'numpy',
    'attrs',
    'affine',
    'contourpy',
    'certifi',
    'click',
)
# Settings of other Python, Qt or GDAL installations must not leak into the build.
FOREIGN = (
    'PYTHONPATH',
    'PYTHONHOME',
    'QT_PLUGIN_PATH',
    'QT_QPA_PLATFORM_PLUGIN_PATH',
    'PROJ_LIB',
    'PROJ_DATA',
    'GDAL_DATA',
    'VIRTUAL_ENV',
)


def check_machine():
    if os.name != 'nt' or sys.version_info[:2] != (3, 12) or struct.calcsize('P') != 8:
        raise SystemExit('Please build on Windows x64 with 64-bit CPython 3.12.')
    if not (SOURCE / 'entry.py').is_file():
        raise SystemExit('Extract the complete source ZIP before building.')
    if (SOURCE / 'AirborneLiDAR.local.json').exists():
        raise SystemExit('Build from the clean source folder. Keep per-machine settings next to the final executable.')


def environment():
    env = {k: v for k, v in os.environ.items() if k not in FOREIGN}
    return dict(env, PYTHONUTF8='1', PYTHONNOUSERSITE='1', PYTHONIOENCODING='utf-8')


def run(*args):
    subprocess.run([str(v) for v in args], cwd=HERE, env=environment(), check=True)


def install(wheelhouse):
    """Create .venv with exactly the versions of requirements.txt."""
    if not PYTHON.exists():
        run(sys.executable, '-m', 'venv', HERE / '.venv')
    index = ['--no-index', '--find-links', wheelhouse.resolve()] if wheelhouse else []
    options = ['--disable-pip-version-check', '--only-binary=:all:', '--timeout', '45']
    run(PYTHON, '-m', 'pip', 'install', *options, *index, '-r', HERE / 'requirements.txt')
    run(PYTHON, '-m', 'pip', 'check')


def freeze():
    """Pack everything into one executable."""
    command = [PYTHON, '-X', 'utf8', '-m', 'PyInstaller']
    command += ['--onefile', '--windowed', '--noconfirm', '--clean', '--noupx', '--name', 'AirborneLiDAR']
    command += ['--icon', SOURCE / 'lidar.ico', '--version-file', HERE / 'version.txt']
    command += ['--specpath', WORK, '--distpath', DIST, '--workpath', WORK, '--paths', SOURCE]
    command += ['--collect-data', 'rasterio', '--collect-submodules', 'rasterio', '--collect-submodules', 'laspy']
    for option, names in (
        ('--hidden-import', HIDDEN),
        ('--exclude-module', EXCLUDED),
        ('--copy-metadata', METADATA),
        ('--add-data', [f'{path}:.' for path in (*(SOURCE / n for n in DATA), HERE / 'THIRD-PARTY-NOTICES.txt')]),
    ):
        for name in names:
            command += [option, name]
    WORK.mkdir(exist_ok=True)
    DIST.mkdir(exist_ok=True)
    run(*command, SOURCE / 'entry.py')


def main():
    check_machine()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--wheelhouse', type=Path, help='use an offline folder of wheels for pip')
    parser.add_argument('--prepare-only', action='store_true', help='install and check, without building')
    options = parser.parse_args()
    install(options.wheelhouse)
    run(PYTHON, '-X', 'utf8', HERE / 'selftest.py')
    if options.prepare_only:
        return
    freeze()
    # A frozen program can miss a module or data file that the source folder has.
    run(PYTHON, '-X', 'utf8', HERE / 'selftest.py', '--exe', EXE)
    with EXE.open('rb') as f:
        checksum = hashlib.file_digest(f, 'sha256').hexdigest()
    print('Built', EXE)
    print('SHA256', checksum)


if __name__ == '__main__':
    main()
