"""Slow work outside the window thread. Sleeping disks and network drives must not freeze the window."""

import threading

from PySide6.QtCore import QObject, Signal


class Background(QObject):
    """Runs functions in threads and hands each result to a callback in the window thread.

    Calls are grouped by name. Only the latest call of a name reports back, so an outdated answer never
    replaces a newer one.
    """

    finished = Signal(str, int, object, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.calls = {}
        self.finished.connect(self._deliver)

    def run(self, name, work, then):
        """Call `then(value, error)` when `work()` has returned or raised."""
        number = self.calls.get(name, (0, None))[0] + 1
        self.calls[name] = (number, then)

        def execute():
            value = error = None
            try:
                value = work()
            except Exception as e:
                error = e
            try:
                self.finished.emit(name, number, value, error)
            except RuntimeError:
                pass  # the window has been closed

        threading.Thread(target=execute, name='window-' + name, daemon=True).start()

    def drop(self, name):
        """Ignore the answer of a running call."""
        number, _ = self.calls.get(name, (0, None))
        self.calls[name] = (number + 1, None)

    def _deliver(self, name, number, value, error):
        latest, then = self.calls.get(name, (0, None))
        if number == latest and then:
            self.calls[name] = (latest, None)
            then(value, error)
