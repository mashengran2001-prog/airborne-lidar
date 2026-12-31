"""Run independent parts of one job side by side, within a modest share of the computer.

NumPy, SciPy, file access and hashing release the interpreter lock, so threads are enough.
At most half of the logical processors are used, fewer when memory is short.
"""

import os
import queue
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from runtime_portable import PROFILE
from winapi import available_memory


def threads(limit=8):
    """Processor share for one numerical call. `threads` in the local settings file overrides it."""
    chosen = os.environ.get('AIRBORNE_LIDAR_THREADS') or PROFILE.get('threads')
    if chosen:
        return max(1, int(chosen))
    return max(1, min(limit, (os.cpu_count() or 2) // 2))


def workers(memory_each, limit=4):
    """How many parts to run at once when each needs about `memory_each` bytes."""
    count = min(limit, threads())
    free = available_memory()
    if free and memory_each:
        count = min(count, int(0.6 * free // memory_each))
    return max(1, count)


class Stopped(Exception):
    """Raised inside a worker thread after another part failed or the job was cancelled."""


class Gate:
    """Lets worker threads report finished work and learn that they should stop."""

    def __init__(self, total):
        self.total = max(1, total)
        self.done = 0
        self.stop = threading.Event()
        self._lock = threading.Lock()

    def add(self, amount):
        if self.stop.is_set():
            raise Stopped
        with self._lock:
            self.done += amount

    @property
    def fraction(self):
        return self.done / self.total


def ordered(function, items, count, gate, tick):
    """Yield function(item) in input order while up to `count` items are processed at once.

    `tick` runs in the calling thread several times a second. An exception there, such as a cancel
    request, stops the other threads at their next `gate.add`.
    """
    with ThreadPoolExecutor(count, thread_name_prefix='lidar') as pool:
        waiting = [pool.submit(function, item) for item in items]
        pending = set(waiting)
        try:
            while waiting:
                while not waiting[0].done():
                    # A later result may already be ready. Waiting on it again would spin.
                    done, pending = wait(pending, timeout=0.4, return_when=FIRST_COMPLETED)
                    for future in done:
                        if future.exception():
                            future.result()
                    tick(gate.fraction)
                first = waiting.pop(0)
                pending.discard(first)
                yield first.result()
        except BaseException:
            gate.stop.set()
            for f in waiting:
                f.cancel()
            raise


def prefetch(source, depth=2):
    """Read ahead in a second thread, so disk access and computation overlap. Order is kept."""
    if threads() < 2:
        yield from source
        return
    ready = queue.Queue(depth)
    ended = threading.Event()
    end = object()

    def put(value):
        while not ended.is_set():
            try:
                ready.put(value, timeout=0.2)
                return True
            except queue.Full:
                pass
        return False

    def read():
        try:
            for item in source:
                if not put((item, None)):
                    return
            put((end, None))
        except BaseException as error:
            put((end, error))

    reader = threading.Thread(target=read, name='lidar-read', daemon=True)
    reader.start()
    try:
        while True:
            item, error = ready.get()
            if error is not None:
                raise error
            if item is end:
                return
            yield item
    finally:
        ended.set()
        reader.join()
