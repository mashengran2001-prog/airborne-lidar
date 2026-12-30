"""Progress, log lines and cancellation of one background job.

A `Reporter` is callable like `print`, so numerical functions only need a `log` argument. It also turns
nested stage fractions into one overall percentage and raises `Cancelled` when the user stops the job.
"""

import threading
import time
from contextlib import contextmanager, nullcontext

from store import now, save

# Share of the total time by stage, measured on complete runs.
STAGES = {
    'smooth': {'scan': 0.01, 'solve': 0.35, 'build': 0.46, 'export': 0.17, 'check': 0.01},
    'raw': {'scan': 0.02, 'solve': 0.78, 'export': 0.18, 'check': 0.02},
    'scan': {'scan': 1.0},
}


class Cancelled(BaseException):
    """The user stopped the job. Not an error, so ordinary `except Exception` handlers let it pass."""


class Console:
    """Used when a numerical function runs outside a job."""

    def __call__(self, *parts, **_):
        print(*parts, flush=True)

    def tick(self, fraction):
        pass

    def check(self):
        pass

    def span(self, start, end):
        return nullcontext()


CONSOLE = Console()


class Reporter:
    def __init__(self, folder, kind, **info):
        self.folder = folder
        self.path = folder / 'progress.json'
        self.shares = STAGES[kind]
        self.lock = threading.RLock()
        self.ranges = [(0.0, 1.0)]
        self.began = time.time()
        self.saved = self.polled = 0.0
        self.shown = -1.0
        self.info = dict(
            state='running',
            message='准备数据',
            step='scan',
            started=now(),
            events=[],
            done=0,
            total=0,
            fraction=0.0,
            stages={},
            **info,
        )

    def __call__(self, *parts, **changes):
        """Add one log line. `step`, `done`, `total`, `state` and other keywords update the record."""
        with self.lock:
            message = ' '.join(map(str, parts))
            step = changes.get('step')
            if step and step != self.info['step']:
                self._enter(step)
            self.info.update(changes)
            self.info.update(updated=now(), message=message)
            line = self.info['updated'][11:] + '   ' + message
            self.info['events'] = (self.info['events'] + [line])[-50:]
            print(line, flush=True)
            self._store(force=True)
        if self.info['state'] == 'running':
            self.check()

    def _enter(self, step):
        """Note when each stage began and move the bar to its first value."""
        self.info['stages'].setdefault(step, round(time.time() - self.began, 1))
        self.info['step'] = step
        self.ranges = [(0.0, 1.0)]
        self._place(0.0)

    def _place(self, inner):
        before = 0.0
        for name, share in self.shares.items():
            if name == self.info['step']:
                # Reused results can finish a stage early. The bar never moves backwards.
                self.info['fraction'] = round(max(self.info['fraction'], min(1.0, before + share * inner)), 4)
                return
            before += share

    def tick(self, fraction):
        """Report progress inside the current range, 0 to 1."""
        with self.lock:
            for start, end in reversed(self.ranges):
                fraction = start + (end - start) * min(1.0, max(0.0, fraction))
            self._place(fraction)
            if self.info['fraction'] - self.shown >= 0.002:
                self._store()
        self.check()

    @contextmanager
    def span(self, start, end):
        """Map `tick` values of a nested step into part of the current range."""
        depth = len(self.ranges)
        self.ranges.append((start, end))
        try:
            yield
        finally:
            del self.ranges[depth:]

    def check(self):
        """Raise `Cancelled` soon after the user asked to stop."""
        t = time.monotonic()
        if t - self.polled < 0.3:
            return
        self.polled = t
        if (self.folder / 'cancel.request').exists():
            raise Cancelled('已按要求停止')

    def _store(self, force=False):
        t = time.monotonic()
        if not force and t - self.saved < 0.5:
            return
        self.saved, self.shown = t, self.info['fraction']
        self.info['elapsed_s'] = round(time.time() - self.began, 1)
        try:
            save(self.path, self.info)
        except OSError as error:
            # The record is only for display. A locked file must not end hours of computation.
            print('进度记录暂未写入', error, flush=True)

    def finish(self, message, state, **changes):
        """Write the final record. This one must succeed, so errors are raised."""
        with self.lock:
            if state == 'completed':
                self.info['fraction'] = 1.0
            self.info.update(changes)
            self.info.update(state=state, message=message, updated=now(), elapsed_s=round(time.time() - self.began, 1))
            line = self.info['updated'][11:] + '   ' + message
            self.info['events'] = (self.info['events'] + [line])[-50:]
            print(line, flush=True)
            save(self.path, self.info)
