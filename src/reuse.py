"""Find finished, checked flight results whose inputs have not changed."""

from pathlib import Path

from lidar import OUTPUTS, settings
from store import load, stamp
from survey import same_record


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


def verified(runs, flight, files, adjusted=False, raw_name=None):
    """Reuse only this program's completed and read-back-checked results for unchanged inputs."""
    for folder in sorted(runs.glob(flight + "_*"), reverse=True):
        status = load(folder / "status.json", {})
        if status.get("state") != "completed":
            continue
        report = load(folder / "summary.json", {})
        if report.get("settings") != settings(leveling=adjusted) or not unchanged(report.get("inputs"), files):
            continue
        if report.get("leveling") != adjusted or (raw_name and report.get("raw_directory") != raw_name):
            continue
        sizes = report.get("verified_outputs", {})
        try:
            if all(sizes.get(f, 0) > 0 and (folder / f).stat().st_size == sizes[f] for f in OUTPUTS):
                if adjusted:
                    proof = load(folder / "point_check.json", {})
                    if (
                        proof.get("state") != "passed"
                        or proof.get("points") != report["cloud"]["points"]
                        or (folder / "point_check.json").stat().st_size != sizes.get("point_check.json")
                    ):
                        continue
                return folder
        except OSError:
            continue
    return None
