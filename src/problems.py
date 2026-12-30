"""Turn exceptions into messages that say what happened and what to do next."""

import errno
import re

import space

FULL = {39, 112, 1295}  # Windows: disk full, quota exceeded
IN_USE = {32, 33}
GONE = {2, 3, 15, 21, 53, 55, 59, 64, 67, 121, 433, 1117, 1167, 1392}  # missing path, drive not ready, network lost
CHINESE = re.compile('[\u4e00-\u9fff]')


def fullest(folders):
    """The folder with the least free space, for write errors that do not name their file."""
    rooms = {}
    for folder in filter(None, folders):
        try:
            rooms[folder] = space.free(folder)
        except OSError:
            continue
    return min(rooms, key=rooms.get, default=None)


def explain(error, folders=()):
    """One or two sentences for the task page. The full traceback stays in the log.

    `folders` are the places that the job writes to.
    """
    text = str(error).strip()
    if isinstance(error, MemoryError):
        detail = text + '。' if CHINESE.search(text) else ''
        return f'内存不足。{detail}请关闭其他占用内存的程序，或减少一次处理的架次后重试'
    if isinstance(error, OSError) and not CHINESE.search(error.strerror or text):
        return explain_file(error, folders)
    if CHINESE.search(text):
        return text
    kind = type(error).__name__
    first = text.splitlines()[0][:160] if text else '没有更多说明'
    return f'程序内部错误（{kind}：{first}）。请打开完整日志，复制内容反馈'


def explain_file(error, folders):
    code = getattr(error, 'winerror', None)
    name = error.filename or error.filename2
    where = f'：{name}' if name else ''
    if error.errno == errno.ENOSPC or code in FULL:
        place = name or fullest(folders)
        disk = f'{space.disk(place)} ' if place else '磁盘'
        return f'{disk}空间不足。请清理空间后重试，已完成的计算会直接复用'
    if code in IN_USE:
        return f'文件正被其他程序使用{where}。请关闭占用它的软件后重试'
    if isinstance(error, PermissionError):
        return f'没有读写权限，或文件正被占用{where}。请检查文件夹权限和正在打开它的软件'
    if isinstance(error, FileNotFoundError) or code in GONE:
        return f'找不到文件，数据盘可能已断开{where}。请确认磁盘连接后重试'
    if error.errno == errno.EIO or code == 23:
        return f'磁盘读写出错{where}。请检查磁盘或数据线，必要时把数据复制到其他磁盘后重试'
    return f'文件读写失败{where}（{error.strerror or error}）'
