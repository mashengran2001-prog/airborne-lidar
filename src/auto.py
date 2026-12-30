"""工作机上的自动处理队列。对稳定的输入按架次顺序执行完整的离线处理。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime
import json
import msvcrt
import os
from pathlib import Path
import sys
import time

# Keep the unattended numerical workload in this process small on the shared workstation.
if __name__ == "__main__" and len(sys.argv)>1 and sys.argv[1] in ("watch","batch"):
    import ctypes
    ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)
    for key in ("OPENBLAS_NUM_THREADS","MKL_NUM_THREADS","OMP_NUM_THREADS","NUMEXPR_NUM_THREADS"):
        os.environ[key] = "1"

from lidar import (DEFAULT_DEVICE, DEFAULT_ROOT, HOME_DIR, OUTPUTS, RUNS, process,
                   save_json, settings, stamp)
from survey import discover, list_files, same_record

INBOX = HOME_DIR / "inbox"
STATE = HOME_DIR / "state"
ACTIVITY = STATE / "queue.json"
STOP = STATE / "finish.request"
BASELINE = STATE / "prior_flights.json"


def read(path, otherwise=None):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return otherwise


@contextmanager
def single_instance(path):
    path.parent.mkdir(exist_ok=True, parents=True)
    with path.open("a+b") as file:
        if file.tell() == 0:
            file.write(b"\0")
            file.flush()
        file.seek(0)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            yield False
        else:
            try:
                yield True
            finally:
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)


def running():
    with single_instance(STATE/"watch.lock") as acquired:
        return not acquired


def unchanged(old, current):
    if old == current:
        return True
    if not old or len(old) != len(current):
        return False
    # Also recognise an unchanged second copy on a different drive. Never compare
    # an edited file to itself or infer equality from a flight ID.
    for a, b in zip(old, current):
        if a == b:
            continue
        left, right = Path(a["path"]), Path(b["path"])
        if left == right or a["bytes"] != b["bytes"]:
            return False
        try:
            if a != stamp([left])[0] or not same_record(left, right):
                return False
        except OSError:
            return False
    return True


def verified(flight, files, adjusted=False, raw_name=None):
    """Reuse only this program's completed and read-back-checked results for unchanged inputs."""
    for folder in sorted(RUNS.glob(flight+"_*"), reverse=True):
        status = read(folder/"status.json", {})
        if status.get("state") != "completed":
            continue
        report = read(folder/"summary.json", {})
        if report.get("settings") != settings(leveling=adjusted) or not unchanged(report.get("inputs"), files):
            continue
        if report.get("leveling") != adjusted or (raw_name and report.get("raw_directory") != raw_name):
            continue
        sizes = report.get("verified_outputs", {})
        try:
            if all(sizes.get(f, 0) > 0 and (folder/f).stat().st_size == sizes[f] for f in OUTPUTS):
                if adjusted:
                    proof = read(folder/"point_check.json", {})
                    if (proof.get("state") != "passed" or proof.get("points") != report["cloud"]["points"]
                            or (folder/"point_check.json").stat().st_size != sizes.get("point_check.json")):
                        continue
                return folder
        except OSError:
            continue
    return None


