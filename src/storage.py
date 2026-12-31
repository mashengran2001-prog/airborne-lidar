"""Where intermediate results are kept: clearing them, or moving the workspace to another drive."""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import jobs
import space
from runtime_portable import BASE, EXE, FROZEN, HOME, STATE, UI
from store import load, save, stamp
from winapi import single_instance

FOLDER = 'AirborneLiDAR_workspace'
OWN_FILES = ('imagery', 'checkpoints')  # images and check points that the user has placed in the workspace
LONGEST = 90  # internal names add about 130 characters, and Windows paths end at 259


def clear():
    """Delete all intermediate results of this program. Returns False while a job is running."""
    with single_instance(STATE / 'processor.lock') as free:
        if not free:
            return False
        engine = STATE / 'engine'
        if engine.exists():
            shutil.rmtree(engine)
        return True


def new_workspace(selected):
    """The workspace folder to create inside the selected folder. Raises ValueError if it is unsuitable."""
    selected = jobs.absolute(str(selected), '文件夹').resolve()
    target = selected if selected.name == FOLDER else selected / FOLDER
    if target == HOME or HOME.is_relative_to(target) or target.is_relative_to(HOME):
        raise ValueError('这里就是当前的位置，请选择其他文件夹')
    if str(target).startswith(('\\\\', '//')):
        raise ValueError('请选择本机磁盘。网络位置会让处理变得很慢，也容易中断')
    if len(str(target)) > LONGEST:
        raise ValueError(f'路径过长，请选择更靠近盘符的文件夹（{LONGEST - len(FOLDER) - 1} 个字符以内）')
    return target


def _copy_images(folder, staging, target):
    """Copy images, rebasing only valid local image records. Never bless a changed source."""
    images = staging / folder.name
    shutil.copytree(folder, images)
    for image in folder.glob('????????_ms.tif'):
        meta = image.with_suffix('.json')
        if not meta.is_file():
            continue
        record = load(meta)
        if not isinstance(record, dict) or record.get('image') != stamp([image]):
            raise ValueError(f'{meta.name} 与当前影像不匹配，请先检查配套文件')
        copied = images / image.name
        record['image'] = stamp([copied])
        record['image'][0]['path'] = str(target / folder.name / image.name)
        save(images / meta.name, record)


def move(target):
    """Use `target` from the next start on.

    The job list, the settings, images and check points are copied. Intermediate results are deleted,
    because they only save time when the same flights are processed again.
    """
    with single_instance(STATE / 'processor.lock') as free:
        if not free:
            raise ValueError('有任务正在处理，请等它结束后再更换位置')
        own = [HOME / name for name in OWN_FILES if (HOME / name).is_dir()]
        size = sum(map(space.folder_size, own))
        if size > space.free(target):
            raise ValueError(f'新位置放不下配套影像，需要 {space.size_text(size)}')
        target.mkdir(parents=True, exist_ok=True)
        if any((target / name).exists() for name in (*OWN_FILES, 'portable_state')):
            raise ValueError('目标已有工作区或配套数据，为避免覆盖，请选择空目录')
        # Prepare a complete copy first. Windows rename refuses to overwrite existing folders.
        with tempfile.TemporaryDirectory(dir=target, prefix='.moving-') as tmp:
            staging = Path(tmp)
            state = staging / 'portable_state'
            state.mkdir()
            for folder in own:
                if folder.name == 'imagery':
                    _copy_images(folder, staging, target)
                else:
                    shutil.copytree(folder, staging / folder.name)
            for job in jobs.all_jobs(STATE):
                shutil.copytree(job, state / 'tasks' / job.name)
            settings = STATE / 'preferences.json'
            if settings.is_file():
                shutil.copy2(settings, state / settings.name)
            for folder in list(staging.iterdir()):
                folder.rename(target / folder.name)
        save(BASE / 'location.json', dict(workspace=str(target)))
        shutil.rmtree(STATE / 'engine', ignore_errors=True)


def restart():
    """Open a new window that uses the changed settings."""
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT='1')
    command = [str(EXE)] if FROZEN else [str(EXE), '-X', 'utf8', str(UI / 'entry.py')]
    subprocess.Popen(command, cwd=Path(EXE).parent if FROZEN else UI, env=env)
