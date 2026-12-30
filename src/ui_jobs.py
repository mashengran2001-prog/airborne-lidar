"""Page 2: the jobs, with progress, reasons of failures, key figures and links to the results."""

from datetime import datetime
from pathlib import Path

from PySide6 import QtCore, QtGui, QtWidgets
from PySide6.QtCore import Qt, Signal

import jobs
import space
import ui_theme as ui
from progress import STAGES
from runtime_portable import HOME
from store import load
from ui_text import STATES, duration, flights_text, job_title, mode_text, moment
from ui_widgets import Elided, JobPainter, LogColors, StageBar, ask, remaining_text

FORCE_AFTER = 20  # seconds a job may take to react to a stop request
LOG_LINES = 3000


def elapsed_seconds(record):
    """Run time so far. Between two progress records the clock of the window goes on."""
    seconds = record.get('elapsed_s')
    if seconds is not None and record.get('state') != 'running':
        return seconds
    try:
        started = datetime.fromisoformat(record['started'])
        # Version 1.0 noted only the times of the start and of the last change.
        until = datetime.now() if record.get('state') == 'running' else datetime.fromisoformat(record['updated'])
        return max(seconds or 0.0, (until - started).total_seconds())
    except (KeyError, ValueError):
        return seconds or 0.0


class JobsPage(QtWidgets.QWidget):
    """`changed` reports the record of the running job, or None once it has ended."""

    open_result = Signal(str, str)  # path, scene
    show_storage = Signal()
    changed = Signal(object, object)
    ended = Signal(object, object)

    def __init__(self, state, background):
        super().__init__()
        self.setObjectName('page')
        self.state = state
        self.background = background
        self.folders = []
        self.records = {}  # finished jobs never change, so each is read once
        self.requests = {}
        self.running = None
        self.shown = None
        self.log_at = 0
        page = ui.stack(self, False)
        page.addWidget(self._build_side())
        page.addWidget(self._build_detail(), 1)
        self.timer = QtCore.QTimer(self, interval=1000)
        self.timer.timeout.connect(self.poll)
        self.reload()

    # ------------------------------------------------------------ layout

    def _build_side(self):
        side = ui.band('side')
        side.setFixedWidth(276)
        box = ui.stack(side)
        self.list = QtWidgets.QListWidget()
        self.list.setAccessibleName('任务记录')
        self.list.setItemDelegate(JobPainter(self.list))
        self.list.setMouseTracking(True)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setVerticalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.list.currentRowChanged.connect(self._selected)
        box.addWidget(self.list, 1)
        foot = ui.band('sideFoot')
        line = ui.stack(foot, False, (16, 8, 10, 8), 6)
        self.cache = ui.label('中间结果', 'hint')
        line.addWidget(self.cache)
        line.addStretch(1)
        line.addWidget(ui.button('管理', 'link', action=self.show_storage.emit, tip='清理中间结果，或换到其他磁盘'))
        box.addWidget(foot)
        return side

    def _build_detail(self):
        holder = ui.band('band')
        self.pages = QtWidgets.QStackedLayout(holder)
        empty = QtWidgets.QWidget()
        box = ui.stack(empty, gap=8)
        box.addStretch(2)
        for widget in (ui.label('还没有任务', 'title'), ui.label('处理过的架次会列在这里，可以随时打开成果。', 'soft')):
            widget.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            box.addWidget(widget)
        box.addStretch(3)
        self.pages.addWidget(empty)
        detail = QtWidgets.QWidget()
        self.pages.addWidget(detail)
        box = ui.stack(detail, margins=(24, 18, 24, 16), gap=0)

        head = ui.stack(vertical=False, gap=8)
        self.title = ui.label('', 'title')
        self.state_text = ui.label('', 'soft')
        head.addWidget(self.title)
        head.addWidget(self.state_text)
        head.addStretch(1)
        self.stop = ui.button('停止处理', 'danger', action=self.stop_job)
        self.again = ui.button('重新处理', symbol='restore', action=self.retry_job, tip='用相同的架次和设置再次提交')
        head.addWidget(self.stop)
        head.addWidget(self.again)
        box.addLayout(head)
        box.addSpacing(6)
        facts = QtWidgets.QGridLayout()
        facts.setHorizontalSpacing(12)
        facts.setVerticalSpacing(3)
        facts.setColumnStretch(1, 1)
        self.paths = {}
        for i, (key, name) in enumerate((('flights', '架次'), ('raw', '数据'), ('output', '成果'))):
            facts.addWidget(ui.label(name, 'field'), i, 0)
            self.paths[key] = Elided(kind='soft', middle=key != 'flights')
            facts.addWidget(self.paths[key], i, 1)
        box.addLayout(facts)
        box.addSpacing(16)

        self.progress = QtWidgets.QWidget()
        lines = ui.stack(self.progress, False, gap=20)
        numbers = ui.stack(gap=0)
        self.percent = ui.label('', 'percent')
        self.percent.setMinimumWidth(104)
        self.percent.setFixedHeight(40)
        self.spent = ui.label('', 'hint')
        numbers.addWidget(self.percent)
        numbers.addWidget(self.spent)
        numbers.addStretch(1)
        lines.addLayout(numbers)
        right = ui.stack(gap=4)
        self.stages = StageBar()
        right.addWidget(self.stages)
        self.message = Elided(kind='body')
        self.rest = ui.label('', 'hint')
        now = ui.stack(vertical=False, gap=12)
        now.addWidget(self.message, 1)
        now.addWidget(self.rest)
        right.addLayout(now)
        lines.addLayout(right, 1)
        box.addWidget(self.progress)

        self.problem = ui.band('problem')
        inner = ui.stack(self.problem, margins=(14, 10, 14, 11), gap=0)
        self.reason = ui.label('', 'body', True)
        self.reason.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        inner.addWidget(self.reason)
        box.addWidget(self.problem)

        self.figures = QtWidgets.QWidget()
        self.figure_grid = QtWidgets.QGridLayout(self.figures)
        self.figure_grid.setContentsMargins(0, 14, 0, 0)
        self.figure_grid.setHorizontalSpacing(24)
        self.figure_grid.setVerticalSpacing(10)
        for column in range(4):
            self.figure_grid.setColumnStretch(column, 1)
        box.addWidget(self.figures)
        box.addSpacing(16)

        head = ui.stack(vertical=False, gap=14)
        head.addWidget(ui.label('处理日志', 'field'))
        head.addStretch(1)
        self.copy = ui.button('复制', 'link', action=self._copy_log)
        head.addWidget(self.copy)
        self.file = ui.button('打开日志文件夹', 'link', action=self._open_log)
        head.addWidget(self.file)
        box.addLayout(head)
        box.addSpacing(5)
        self.log = QtWidgets.QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(LOG_LINES)
        self.log.setAccessibleName('处理日志')
        self.colors = LogColors(self.log.document())
        box.addWidget(self.log, 1)

        self.links = QtWidgets.QWidget()
        line = ui.stack(self.links, False, (0, 14, 0, 0), 8)
        self.open_folder = ui.button('打开成果文件夹', symbol='folder', action=lambda: self._open('folder'))
        self.open_map = ui.button('地形与剖面', symbol='layers', action=lambda: self._open('index'))
        self.open_cloud = ui.button('查看点云', 'action', 'cube', lambda: self._open('cloud'))
        line.addWidget(self.open_folder)
        line.addStretch(1)
        line.addWidget(self.open_map)
        line.addWidget(self.open_cloud)
        box.addWidget(self.links)
        return holder

    # ------------------------------------------------------------ records

    def record(self, folder):
        """Progress record of a job. Reads finished jobs only once."""
        if folder not in self.records:
            record = jobs.status(folder)
            if record.get('state') not in jobs.FINAL:
                return record
            self.records[folder] = record
        return self.records[folder]

    def request(self, folder):
        if folder not in self.requests:
            self.requests[folder] = load(folder / 'request.json', {})
        return self.requests[folder]

    def reload(self, focus=None):
        """Read the list of jobs again and select `focus`, or keep the selection."""
        focus = focus or self.shown
        self.folders = jobs.all_jobs(self.state)
        self.running = next((f for f in self.folders if self.record(f).get('state') in jobs.ACTIVE), None)
        blocked = self.list.blockSignals(True)
        self.list.clear()
        for folder in self.folders:
            item = QtWidgets.QListWidgetItem()
            self.list.addItem(item)
            self._describe(item, folder)
        row = self.folders.index(focus) if focus in self.folders else 0 if self.folders else -1
        self.list.setCurrentRow(row)
        self.list.blockSignals(blocked)
        self._selected(row)
        if self.running:
            self.timer.start()
            self.poll()
        self.measure_cache()

    def _describe(self, item, folder):
        request, record = self.request(folder), self.record(folder)
        state = 'stopping' if self._stopping(folder, record) else record.get('state', 'queued')
        note = STATES.get(state, '')
        if state == 'running':
            note += f" {record.get('fraction', 0):.0%}"
        if request.get('settings', {}).get('mode') == 'raw':
            note += '（原值）'
        data = dict(title=job_title(request), note=note, state=state, time=moment(request.get('created')))
        if item.data(Qt.ItemDataRole.UserRole) != data:
            item.setData(Qt.ItemDataRole.UserRole, data)
            item.setData(Qt.ItemDataRole.AccessibleTextRole, '，'.join((data['title'], note, data['time'])))
            item.setToolTip(flights_text(request.get('selected', {})))

    def _stopping(self, folder, record):
        return record.get('state') in jobs.ACTIVE and jobs.cancel_requested(folder) is not None

    def poll(self):
        """Once a second while a job is running."""
        folder = self.running
        if not folder:
            self.timer.stop()
            return
        record = self.record(folder)
        over = record.get('state') in jobs.FINAL
        if over:
            self.running = None
            self.timer.stop()
        if folder in self.folders:
            self._describe(self.list.item(self.folders.index(folder)), folder)
        if self.shown == folder:
            self._render()
        if over:
            self.changed.emit(None, None)
            self.ended.emit(folder, record)
            self.measure_cache()
        else:
            self.changed.emit(dict(record, seconds=elapsed_seconds(record)), self.request(folder))

    def measure_cache(self):
        engine = self.state / 'engine'
        self.background.run('cache', lambda: space.folder_size(engine) if engine.is_dir() else 0, self._cache_measured)

    def _cache_measured(self, size, error):
        if not error:
            self.cache.setText(f'中间结果 {space.size_text(size)}（{space.disk(HOME)}）')

    # ------------------------------------------------------------ detail

    def _selected(self, row):
        self.shown = self.folders[row] if 0 <= row < len(self.folders) else None
        self.log.clear()
        self.log_at = 0
        self.pages.setCurrentIndex(1 if self.shown else 0)
        if self.shown:
            self._render()

    def _render(self):
        folder = self.shown
        request, record = self.request(folder), self.record(folder)
        state, result = record.get('state', 'queued'), record.get('result') or {}
        settings = request.get('settings', {})
        active = state in jobs.ACTIVE
        stopping = self._stopping(folder, record)
        self.title.setText(job_title(request))
        self.state_text.setText(mode_text(request) + '，' + STATES.get('stopping' if stopping else state, ''))
        self.stop.setVisible(active)
        if active:
            waited = jobs.cancel_requested(folder) or 0
            self.stop.setText('强制结束' if waited > FORCE_AFTER else '正在停止' if stopping else '停止处理')
            self.stop.setEnabled(not stopping or waited > FORCE_AFTER)
        self.again.setVisible(state in ('failed', 'cancelled'))
        self.again.setEnabled(not self.running)
        self.paths['flights'].setText(flights_text(request.get('selected', {})))
        self.paths['raw'].setText(settings.get('raw', ''))
        self.paths['output'].setText(result.get('folder') or record.get('destination') or settings.get('output', ''))
        self._render_progress(settings.get('mode', 'smooth'), record, state, result)
        self.problem.setVisible(state == 'failed')
        self.reason.setText(record.get('message', '') if state == 'failed' else '')
        self._render_figures(result.get('facts', []))
        self.links.setVisible(state == 'completed')
        self.open_map.setVisible(settings.get('mode') != 'raw' and bool(result.get('index')))
        self._read_log(folder)

    def _render_progress(self, mode, record, state, result):
        reused = bool(result.get('reused'))
        self.progress.setVisible(not reused)
        if reused:
            return
        elapsed, fraction = elapsed_seconds(record), record.get('fraction', 0.0)
        if state == 'completed':
            self.percent.setText(duration(elapsed))
            self.spent.setText('总用时')
        else:
            self.percent.setText(f'{fraction:.0%}')
            self.spent.setText('已用 ' + duration(elapsed) if elapsed else '')
        look = dict(completed='total', failed='percentBad', cancelled='percentOff')
        ui.restyle(self.percent, look.get(state, 'percent'))
        self.stages.show_job(STAGES[mode if mode in STAGES else 'smooth'], record, elapsed)
        message = record.get('message', '')
        self.message.setText('' if state == 'failed' else message)
        self.rest.setText(remaining_text(fraction, elapsed) if state == 'running' else '')

    def _render_figures(self, facts):
        if facts == self.figures.property('facts'):
            return
        self.figures.setProperty('facts', facts)
        while self.figure_grid.count():
            old = self.figure_grid.takeAt(0).widget()
            old.hide()
            old.deleteLater()
        for i, (name, value) in enumerate(facts):
            cell = QtWidgets.QWidget()
            box = ui.stack(cell, gap=1)
            box.addWidget(ui.label(name, 'hint'))
            number = ui.label(value, 'figure')
            # Lines with Chinese units are higher than lines with digits only.
            number.setFixedHeight(24)
            box.addWidget(number)
            self.figure_grid.addWidget(cell, i // 4, i % 4)
        self.figures.setVisible(bool(facts))

    def _read_log(self, folder):
        """Append what the job has written since the last look."""
        try:
            with (folder / 'output.log').open('rb') as f:
                size = f.seek(0, 2)
                if size <= self.log_at:
                    return
                f.seek(max(self.log_at, size - 400_000))
                text = f.read()
        except OSError:
            return
        # Keep a line that is still being written for the next look.
        whole = text[: text.rfind(b'\n') + 1]
        self.log_at = size - len(text) + len(whole)
        if whole:
            bar = self.log.verticalScrollBar()
            follow = bar.value() >= bar.maximum() - 24
            at = bar.value()
            cursor = QtGui.QTextCursor(self.log.document())
            cursor.movePosition(QtGui.QTextCursor.MoveOperation.End)
            shown = whole.decode('utf8', 'replace').replace('\r', '').rstrip('\n')
            cursor.insertText(('' if self.log.document().isEmpty() else '\n') + shown)
            bar.setValue(bar.maximum() if follow else at)

    # ------------------------------------------------------------ actions

    def stop_job(self):
        folder = self.running
        if not folder:
            return
        if jobs.cancel_requested(folder) is not None:
            if ask(
                self,
                '强制结束处理',
                '任务没有响应停止请求。强制结束后，未完成的临时文件会在下次处理时自动清理。',
                '强制结束',
                danger=True,
            ):
                self.background.run('force', lambda: jobs.force_stop(folder), lambda *_: self.poll())
            return
        text = '已经写了一部分的成果会删除，不会留下不完整的文件。解算完的架次会保留，下次处理时直接复用。'
        if ask(self, '停止处理', text, '停止处理', '继续处理', danger=True):
            jobs.request_cancel(folder)
            self.poll()

    def retry_job(self):
        folder = self.shown
        self.again.setEnabled(False)
        self.background.run('submit', lambda: jobs.retry(self.state, folder), self._retried)

    def _retried(self, folder, error):
        if error:
            self.again.setEnabled(True)
            self.problem.show()
            self.reason.setText(str(error))
        else:
            self.reload(folder)

    def _open(self, kind):
        result = self.record(self.shown).get('result', {})
        self.open_result.emit(result.get(kind, ''), result.get('anchor', '') if kind != 'folder' else '')

    def _copy_log(self):
        QtWidgets.QApplication.clipboard().setText(self.log.toPlainText())
        self.copy.setText('已复制')
        QtCore.QTimer.singleShot(1500, lambda: self.copy.setText('复制'))

    def _open_log(self):
        self.open_result.emit(str(Path(self.shown)), '')
