"""Native path selection, flight review and background job status."""

from __future__ import annotations
import sys, os, subprocess, threading, traceback, time, shutil
from pathlib import Path
from project_ui import (
    HOME,
    UI,
    STATE,
    PROJECT,
    KNOWN,
    DEFAULTS,
    cli,
    load,
    save,
    clean,
    checked_output,
    create_request,
    submit,
    status,
    environment,
    published_link,
)
from ui_skin import (
    W,
    G,
    C,
    Qt,
    layout,
    block,
    label,
    section,
    btn,
    icon,
    pix,
    configure,
    Header,
    Edit,
    TEAL,
    MUTED,
    Track,
)

STEPS = {
    'scan': '核对输入',
    'solve': '解算航带',
    'build': '接缝与分类',
    'export': '保存成果',
    'check': '回读核验',
    'done': '已完成',
}
STATE_WORDS = {
    'running': '处理中',
    'completed': '已完成',
    'failed': '未完成',
    'queued': '排队中',
    'cancelled': '已取消',
}
PATHS = [
    ('raw', '原始数据', '包含 LVX 航带和 IMR 的文件夹', '选择雷达原始数据目录'),
    ('pos', '定位数据', '可选，留空时在原始目录中查找', '同目录自动匹配，也可另选 POS 文件夹'),
    ('device', '设备检校', 'XML / FMP', '选择载荷检校文件'),
    ('output', '成果目录', '新任务单独建文件夹', '选择保存位置或粘贴新路径'),
]


def text_state(w, s, kind='body'):
    w.setText(s)
    if w.objectName() != kind:
        w.setObjectName(kind)
        w.style().unpolish(w)
        w.style().polish(w)
    w.setToolTip(s)


def row_widget(gap=8):
    b = W.QWidget()
    return b, layout(b, False, gap=gap)


def reveal(path, anchor=''):
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError('文件或目录不存在，请核实成果盘路径')
    if path.is_dir():
        os.startfile(str(path))
    else:
        if path.suffix.lower() not in ('.html', '.txt', '.log', '.csv'):
            raise ValueError('此入口仅支持本地查看页和文本记录')
        url = C.QUrl.fromLocalFile(str(path))
        if anchor:
            url.setFragment(anchor)
        if not G.QDesktopServices.openUrl(url):
            raise OSError('未能打开文件，请查看对应成果文件夹')


def run_scan(folder):
    proc = subprocess.run(
        cli(folder, 'scan'),
        cwd=folder,
        env=environment(),
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    report = load(folder / 'scan.json')
    if proc.returncode or report is None:
        raise RuntimeError(
            load(folder / 'progress.json', {}).get('message')
            or proc.stderr.decode('utf8', 'replace')[-500:]
            or '未能完成扫描'
        )
    return report


class Window(W.QMainWindow):
    finished = C.Signal(str, int, object, str)

    def __init__(self, state=STATE, auto_scan=True):
        super().__init__()
        self.state = state
        self.state.mkdir(exist_ok=True, parents=True)
        self.settings = {**DEFAULTS, **load(self.state / 'preferences.json', {})}
        self.setWindowTitle('机载激光点云处理')
        self.setMinimumSize(895, 550)
        screen = W.QApplication.primaryScreen().availableGeometry()
        self.resize(min(1150, screen.width() - 42), min(800, screen.height() - 64))
        self.current = None
        self.report = {}
        self.busy = False
        self.generation = 0
        self.scanning = False
        self.starting = False
        self.last_task = ''
        self.row_data = []
        self._scan_later = C.QTimer(self)
        self._scan_later.setSingleShot(True)
        self._scan_later.timeout.connect(self.scan)
        self.finished.connect(self.worker_done)
        wrap = W.QWidget()
        wrap.setObjectName('shell')
        self.setCentralWidget(wrap)
        root = layout(wrap)
        self.header = Header()
        root.addWidget(self.header)
        self.header.history.clicked.connect(self.toggle_page)
        self.header.load.clicked.connect(self.choose_existing)
        self.pages = W.QStackedWidget()
        root.addWidget(self.pages, 1)
        self.edits = {}
        self.browse = {}
        self.build_form()
        self.build_history()
        self.foot = block(name='foot')
        bar = layout(self.foot, False, (25, 13, 24, 13), 11)
        self.note_icon = label()
        self.note_icon.setPixmap(pix('info', TEAL, 19))
        self.summary = label('选择路径后扫描架次', 'strong')
        self.summary.setMinimumWidth(0)
        self.summary.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Preferred)
        self.sub = label('只读取原始文件，计算在后台进行', 'hint')
        self.sub.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Preferred)
        left = W.QWidget()
        stack = layout(left, True, gap=3)
        stack.addWidget(self.summary)
        stack.addWidget(self.sub)
        left.setMinimumWidth(180)
        self.recent = btn(' 查看上次成果', 'minor', 'cube', self.recent_result)
        self.go = btn(' 开始处理', 'go', 'go', self.start)
        self.go.setMinimumWidth(152)
        self.go.setEnabled(False)
        bar.addWidget(self.note_icon)
        bar.addWidget(left, 1)
        bar.addWidget(self.recent)
        bar.addWidget(self.go)
        root.addWidget(self.foot)
        self.timer = C.QTimer(self)
        self.timer.timeout.connect(self.refresh_task)
        self.timer.start(1250)
        self.initialise()
        C.QTimer.singleShot(0, self.focus_background)
        if auto_scan and not self.busy and self.settings['raw']:
            self._scan_later.start(220)

    def focus_background(self):
        self.scan_btn.setFocus(Qt.OtherFocusReason)
        for entry in self.edits.values():
            entry.setCursorPosition(len(entry.text()))
            entry.deselect()

    def build_form(self):
        self.scroll = W.QScrollArea()
        self.scroll.setFrameShape(W.QFrame.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setObjectName('formScroll')
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.pages.addWidget(self.scroll)
        body = W.QWidget()
        body.setObjectName('form')
        self.scroll.setWidget(body)
        columns = layout(body, False, (22, 15, 22, 15), 17)
        columns.setSizeConstraint(W.QLayout.SetMinimumSize)
        form = block(name='card')
        columns.addWidget(form, 57)
        grid = layout(form, True, (22, 18, 22, 19), 0)
        heading, tools = section('文件路径', 'folder')
        self.reset = btn(' 恢复默认', 'link', 'restore', self.restore)
        tools.addWidget(self.reset)
        grid.addWidget(heading)
        grid.addSpacing(11)
        grid.addStretch(1)
        for key, title, hint, placeholder in PATHS:
            titlebar, line = row_widget(9)
            line.addWidget(label(title, 'field'))
            small = label(hint, 'hint')
            line.addWidget(small)
            line.addStretch(1)
            if key == 'pos':
                self.nav_file = btn('选择文件', 'link', action=lambda: self.browse_file('pos'))
                line.addWidget(self.nav_file)
            if key == 'output':
                self.free = small
            text = Edit(key)
            self.edits[key] = text
            text.setPlaceholderText(placeholder)
            text.setText(self.settings.get(key, ''))
            text.setAccessibleName(title)
            text.setToolTip(text.text())
            text.textChanged.connect(lambda s, k=key: self.edited(k))
            text.returnPressed.connect(lambda k=key: self.on_enter(k))
            text.dropped.connect(lambda path, k=key: self.put_path(k, path))
            inside, row = row_widget(8)
            b = btn(
                '选文件' if key == 'device' else '选目录', 'browse', action=lambda checked=False, k=key: self.choose(k)
            )
            b.setAccessibleName('选择' + title)
            self.browse[key] = b
            row.addWidget(text, 1)
            row.addWidget(b)
            grid.addWidget(titlebar)
            grid.addSpacing(6)
            grid.addWidget(inside)
            grid.addSpacing(10)
            grid.addStretch(1)
        line = block(name='line')
        line.setFixedHeight(1)
        grid.addWidget(line)
        grid.addSpacing(10)
        self.mode = W.QComboBox()
        self.mode.setCursor(Qt.PointingHandCursor)
        self.mode.setMinimumContentsLength(12)
        self.mode.setSizeAdjustPolicy(W.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.mode.addItem('完整处理  ·  原值、平差、接缝优化与分类', 'smooth')
        self.mode.addItem('仅解算原值  ·  保留全部重叠回波', 'raw')
        self.mode.setCurrentIndex(1 if self.settings.get('mode') == 'raw' else 0)
        self.mode.setAccessibleName('处理内容')
        self.mode.setToolTip('默认输出原值、平差版和优化分类点云，可切换为仅解算原值。')
        self.mode.currentIndexChanged.connect(self.mode_changed)
        grid.addWidget(label('处理内容', 'field'))
        grid.addSpacing(7)
        grid.addWidget(self.mode)
        self.reuse = W.QCheckBox('优先复用已核验的成果')
        self.reuse.setChecked(bool(self.settings.get('reuse', True)))
        self.reuse.setCursor(Qt.PointingHandCursor)
        self.reuse.setToolTip('输入和处理范围一致时跳过重复解算。取消勾选后，从原始回波重新计算，保留已有文件。')
        self.reuse.toggled.connect(self.mode_changed)
        grid.addSpacing(11)
        grid.addWidget(self.reuse)
        self.form_controls = [
            *self.edits.values(),
            *self.browse.values(),
            self.reset,
            self.mode,
            self.reuse,
            self.nav_file,
        ]
        right = block(name='card')
        right.setMinimumWidth(363)
        columns.addWidget(right, 43)
        r = layout(right, True, (20, 17, 20, 19), 0)
        heading, tools = section('航测架次', 'layers')
        self.scan_btn = btn(' 扫描架次', 'light', 'scan', self.scan)
        tools.addWidget(self.scan_btn)
        r.addWidget(heading)
        r.addSpacing(14)
        area, control = row_widget()
        self.all = W.QCheckBox('全选')
        self.all.setObjectName('all')
        self.all.setCursor(Qt.PointingHandCursor)
        self.all.clicked.connect(self.check_all)
        self.matched = label('等待扫描', 'hint')
        self.detail_btn = btn('配套详情', 'link', action=self.show_detail)
        control.addWidget(self.all)
        control.addWidget(self.matched)
        control.addStretch(1)
        control.addWidget(self.detail_btn)
        r.addWidget(area)
        r.addSpacing(8)
        self.view = W.QStackedWidget()
        self.view.setMinimumHeight(90)
        self.table = W.QTableWidget(0, 4)
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(['', '日期 / 编号', '航带', '固定解'])
        self.table.setSelectionBehavior(W.QTableView.SelectRows)
        self.table.setSelectionMode(W.QTableView.SingleSelection)
        self.table.setEditTriggers(W.QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(W.QHeaderView.Fixed)
        h.setSectionResizeMode(1, W.QHeaderView.Stretch)
        h.setMinimumSectionSize(20)
        h.setSectionsClickable(False)
        self.table.setColumnWidth(0, 33)
        self.table.setColumnWidth(2, 49)
        self.table.setColumnWidth(3, 79)
        self.table.verticalHeader().setDefaultSectionSize(42)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.table.setAlternatingRowColors(True)
        self.table.setCursor(Qt.PointingHandCursor)
        self.table.itemChanged.connect(self.selection_changed)
        self.table.cellClicked.connect(self.toggle_row)
        self.table.setToolTip('点击行可勾选或取消。固定解只统计扫描时段。')
        self.view.addWidget(self.table)
        self.empty = block()
        v = layout(self.empty, True, (8, 7, 8, 7), 6)
        v.addStretch(1)
        self.big_icon = label('', 'emptyIcon')
        self.big_icon.setFixedSize(56, 56)
        self.big_icon.setAlignment(Qt.AlignCenter)
        self.big_icon.setPixmap(pix('scan', TEAL, 28))
        v.addWidget(self.big_icon, 0, Qt.AlignHCenter)
        self.empty_title = label('等待扫描', 'head2')
        self.empty_title.setAlignment(Qt.AlignCenter)
        v.addWidget(self.empty_title)
        self.empty_note = label('选好原始数据目录后，点击扫描架次。', 'body', True)
        self.empty_note.setAlignment(Qt.AlignCenter)
        self.empty_note.setMinimumWidth(0)
        self.empty_note.setMaximumHeight(66)
        v.addWidget(self.empty_note)
        v.addStretch(1)
        self.view.addWidget(self.empty)
        r.addWidget(self.view, 1)
        self.track = Track()
        self.track.hide()
        r.addWidget(self.track, 1)
        self.table.currentCellChanged.connect(self.update_track)
        r.addSpacing(9)
        self.details_line = row_widget()[0]
        extra = self.details_line.layout()
        self.warning = btn('', 'orange', action=self.show_detail)
        extra.addWidget(self.warning)
        extra.addStretch(1)
        self.mini_note = label('仅列出已确认的 80 米架次', 'hint')
        extra.addWidget(self.mini_note)
        r.addWidget(self.details_line)
        r.addSpacing(13)
        report = block(name='stat')
        base = layout(report, True, (15, 12, 15, 13), 7)
        title, line = row_widget()
        line.addWidget(label('本次选择', 'strong'))
        line.addStretch(1)
        self.method_badge = label('接缝优化', 'badge')
        line.addWidget(self.method_badge)
        base.addWidget(title)
        box, numbers = row_widget(11)
        self.numbers = []
        for heading in ('架次', '航带', '扫描固定解'):
            one = W.QWidget()
            part = layout(one, True, gap=1)
            num = label('—', 'number')
            self.numbers.append(num)
            part.addWidget(num)
            part.addWidget(label(heading, 'hint'))
            numbers.addWidget(one, 1 if heading != '扫描固定解' else 2)
        base.addWidget(box)
        r.addWidget(report)
        r.addSpacing(10)
        self.explain = label('', 'body', True)
        self.explain.setMinimumHeight(40)
        r.addWidget(self.explain)
        self.view.setCurrentWidget(self.empty)
        self.mode_changed()
        self.selection_changed()

    def build_history(self):
        body = W.QWidget()
        body.setObjectName('history')
        self.pages.addWidget(body)
        row = layout(body, False, (22, 19, 22, 19), 17)
        left = block(name='card')
        left.setMinimumWidth(249)
        left.setMaximumWidth(345)
        ll = layout(left, True, (16, 17, 16, 17), 12)
        heading, line = section('任务记录', 'history')
        line.addWidget(btn('刷新', 'link', action=self.sync_history))
        ll.addWidget(heading)
        self.jobs = W.QListWidget()
        self.jobs.setSpacing(2)
        self.jobs.setAccessibleName('后台任务')
        self.jobs.currentRowChanged.connect(self.history_selected)
        ll.addWidget(self.jobs, 1)
        self.back = btn(' 返回处理', 'minor', 'back', self.toggle_page)
        ll.addWidget(self.back)
        row.addWidget(left, 3)
        right = block(name='card')
        r = layout(right, True, (21, 17, 21, 20), 10)
        row.addWidget(right, 7)
        title, head = row_widget()
        self.jobtitle = label('任务详情', 'heading')
        head.addWidget(self.jobtitle)
        head.addStretch(1)
        self.jobstate = label('无记录', 'badge')
        head.addWidget(self.jobstate)
        r.addWidget(title)
        self.jobpath = label('', 'body', True)
        self.jobpath.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.jobpath.setMaximumHeight(68)
        self.jobpath.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Preferred)
        r.addWidget(self.jobpath)
        self.jobtext = label('', 'strong', True)
        self.jobtext.setMaximumHeight(48)
        self.jobtext.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Preferred)
        r.addWidget(self.jobtext)
        self.progress = W.QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setMinimumHeight(7)
        r.addWidget(self.progress)
        bar, line = row_widget(7)
        line.addWidget(label('运行日志', 'strong'))
        line.addStretch(1)
        self.open_log = btn('完整日志', 'link', action=self.open_job_log)
        line.addWidget(self.open_log)
        r.addWidget(bar)
        self.logs = W.QPlainTextEdit()
        self.logs.setReadOnly(True)
        self.logs.setPlaceholderText('选择原始路径并开始处理后，这里会显示每个阶段的进度。')
        r.addWidget(self.logs, 1)
        bar, line = row_widget()
        self.out_btn = btn(' 成果目录', 'minor', 'folder', lambda: self.open_part('folder'))
        self.map_btn = btn(' 地形与剖面', 'minor', 'layers', lambda: self.open_part('index'))
        self.cloud_btn = btn(' 查看点云', 'go', 'cube', lambda: self.open_part('cloud'))
        line.addWidget(self.out_btn)
        line.addStretch(1)
        line.addWidget(self.map_btn)
        line.addWidget(self.cloud_btn)
        r.addWidget(bar)
        self.last_log = ''
        self.shown = None
        self.tasks = []

    def initialise(self):
        self.sync_history()
        for job in self.tasks:
            if status(job).get('state') in ('queued', 'running'):
                self.busy = True
                self.current = job
                self.view_history(job)
                break
        self.update_form()
        self.refresh_task()

    def sync_history(self, focus=None):
        if not isinstance(focus, Path):
            focus = self.shown
        self.tasks = [
            d
            for d in sorted((self.state / 'tasks').glob('*'), reverse=True)
            if d.is_dir() and (d / 'request.json').is_file()
        ]
        self.jobs.blockSignals(True)
        self.jobs.clear()
        for d in self.tasks:
            i = W.QListWidgetItem()
            self.jobs.addItem(i)
            self.job_label(d, i)
        self.jobs.blockSignals(False)
        self.shown = None
        self.last_log = ''
        if self.tasks:
            self.jobs.setCurrentRow(self.tasks.index(focus) if focus in self.tasks else 0)
        else:
            self.history_selected(-1)

    def job_label(self, d, item):
        req = load(d / 'request.json', {})
        s = status(d)
        name = '原值解算' if req.get('settings', {}).get('mode') == 'raw' else '接缝优化'
        label_text = (
            STATE_WORDS.get(s.get('state'), '待处理')
            + '   ·   '
            + name
            + '   ·   '
            + str(len(req.get('selected', {})))
            + ' 架次'
        )
        names = list(req.get('selected', {}))
        item.setText(label_text + '\n' + req.get('created', '').replace('T', '  '))
        item.setToolTip('\n'.join(names))
        item.setData(Qt.UserRole, str(d))

    def history_selected(self, row):
        self.shown = self.tasks[row] if 0 <= row < len(self.tasks) else None
        self.last_log = ''
        self.render_job()

    def toggle_page(self):
        if self.pages.currentIndex() == 1:
            self.pages.setCurrentIndex(0)
            self.foot.show()
            self.header.history.setText(' 任务记录')
            self.header.history.setIcon(icon('history', '#fff'))
            self.update_form()
        else:
            self.view_history(self.current)

    def view_history(self, focus=None):
        self.pages.setCurrentIndex(1)
        self.foot.hide()
        self.header.history.setText(' 返回处理')
        self.header.history.setIcon(icon('back', '#fff'))
        self.sync_history(focus)

    def render_job(self):
        folder = self.shown
        req = load(folder / 'request.json', {}) if folder else {}
        report = status(folder) if folder else {}
        state = report.get('state')
        result = report.get('result', {})
        self.open_log.setEnabled(bool(folder))
        self.jobtitle.setText(
            '任务详情'
            if not folder
            else ('原值解算' if req.get('settings', {}).get('mode') == 'raw' else '完整处理')
            + '  ·  '
            + str(len(req.get('selected', {})))
            + ' 架次'
        )
        self.jobstate.setText(STATE_WORDS.get(state, '暂无记录'))
        target = result.get('folder') or report.get('destination') or req.get('settings', {}).get('output', '')
        source = req.get('settings', {}).get('raw', '')
        self.jobpath.setText(('输入  ' + source + '\n成果  ' + target) if folder else '还没有在本窗口提交过任务。')
        self.jobpath.setToolTip(self.jobpath.text())
        running = state in ('running', 'queued')
        stage = STEPS.get(report.get('step'), '准备处理')
        msg = report.get('message', '点击返回处理，选择原始目录。')
        if running:
            msg = stage + '  ·  ' + msg
        if state == 'completed' and result:
            qty = '原值点' if req.get('settings', {}).get('mode') == 'raw' else '分类点'
            msg = (
                ('已复用核验结果' if result.get('reused') else '已完成并核验')
                + '   ·   '
                + format(result.get('points', 0), ',')
                + ' 个'
                + qty
            )
        text_state(self.jobtext, msg, 'err' if state == 'failed' else 'success' if state == 'completed' else 'strong')
        self.progress.setVisible(running or state == 'completed')
        if running:
            self.progress.setRange(0, 0)
        elif state == 'completed':
            self.progress.setRange(0, 1)
            self.progress.setValue(1)
        text = '\n'.join(report.get('events', []))
        if state == 'failed' and not text:
            text = msg
        if folder != getattr(self, 'log_folder', None) or text != self.last_log:
            changed = folder != getattr(self, 'log_folder', None)
            self.log_folder = folder
            self.last_log = text
            old = self.logs.verticalScrollBar()
            end = old.value() >= old.maximum() - 16
            pos = old.value()
            self.logs.setPlainText(text)
            old.setValue(old.maximum() if changed or end else pos)
            if changed:
                C.QTimer.singleShot(55, lambda: old.setValue(old.maximum()))
        self.out_btn.setEnabled(bool(result.get('folder')))
        self.map_btn.setVisible(req.get('settings', {}).get('mode') != 'raw')
        self.map_btn.setEnabled(bool(result.get('index')))
        self.cloud_btn.setEnabled(bool(result.get('cloud')))

    def refresh_task(self):
        if self.current:
            report = status(self.current)
            if self.current in self.tasks:
                self.job_label(self.current, self.jobs.item(self.tasks.index(self.current)))
            if report.get('state') not in ('queued', 'running'):
                self.current = None
                self.busy = False
                self.update_form()
                if self.pages.currentIndex() == 0 and not self.report:
                    self._scan_later.start(200)
            elif self.pages.currentIndex() == 0:
                self.footer(
                    '正在后台处理  ·  ' + STEPS.get(report.get('step'), '准备'),
                    '点击右侧查看进度。关闭窗口后任务仍会继续。',
                )
        if self.pages.currentIndex() == 1:
            self.render_job()

    def message(self, title, body):
        d = W.QDialog(self)
        d.setWindowTitle(title)
        d.resize(min(740, self.width() - 40), min(480, self.height() - 60))
        box = layout(d, True, (20, 20, 20, 18), 13)
        box.addWidget(label(title, 'heading'))
        m = W.QPlainTextEdit()
        m.setReadOnly(True)
        m.setPlainText(body)
        box.addWidget(m, 1)
        bar, line = row_widget()
        line.addWidget(btn('复制信息', 'minor', action=lambda: W.QApplication.clipboard().setText(body)))
        line.addStretch(1)
        line.addWidget(btn('关闭', 'go', action=d.accept))
        box.addWidget(bar)
        d.exec()

    def open_part(self, kind):
        if not self.shown:
            return
        out = status(self.shown).get('result', {})
        self.open_path(out.get(kind), out.get('anchor', '') if kind in ('index', 'cloud') else '')

    def open_path(self, path, anchor=''):
        if not path:
            return
        try:
            reveal(path, anchor)
        except Exception as exc:
            W.QMessageBox.warning(self, '无法打开', str(exc))

    def open_job_log(self):
        if not self.shown:
            return
        p = load(self.shown / 'job.json', {}).get('job_directory')
        source = Path(p) / 'output.log' if p else self.shown / 'error.log'
        fp = self.shown / 'error.log'
        text = '\n'.join(status(self.shown).get('events', []))
        if source.is_file():
            text = source.read_text(encoding='utf8', errors='replace')
        if fp.is_file() and fp != source:
            text += '\n' + fp.read_text(encoding='utf8', errors='replace')
        self.message('运行日志', text)

    def choose_existing(self):
        initial = clean(self.edits['output'].text()) or str(PROJECT)
        selected = W.QFileDialog.getExistingDirectory(self, '选择含查看页的成果目录或某一期文件夹', initial)
        if not selected:
            return
        result = published_link(selected)
        if not result:
            W.QMessageBox.information(
                self, '未找到成果', '请选择包含 cloud.html、index.html 或单架次 report.html 的成果文件夹。'
            )
            return
        where = Path(result['folder'])
        name = ''
        try:
            day = Path(selected).resolve().relative_to(where).parts[0]
            for row in load(where / 'current.json', {}).get('groups', []):
                if row.get('folder') == day:
                    meta = load(where / day / 'products/view/cloud/samples.json', {})
                    name = meta.get('samples', {}).get('all', {}).get('id', '')
                    break
        except (IndexError, ValueError, KeyError):
            pass
        self.open_path(result.get('cloud') or result.get('index'), name)

    def recent_job(self):
        return next((d for d in self.tasks if status(d).get('state') == 'completed'), None)

    def recent_result(self):
        recent = self.recent_job()
        if recent:
            self.view_history(recent)
        elif (KNOWN / 'cloud.html').is_file():
            self.open_path(KNOWN / 'cloud.html')
        else:
            self.choose_existing()

    def cfg(self):
        return {
            **{k: clean(e.text()) for k, e in self.edits.items()},
            'mode': self.mode.currentData(),
            'reuse': self.reuse.isChecked(),
        }

    def remember(self):
        save(self.state / 'preferences.json', self.cfg())

    def restore(self):
        if self.busy:
            return
        for k, v in self.edits.items():
            v.setText(DEFAULTS[k])
        self.mode.setCurrentIndex(0)
        self.reuse.setChecked(True)
        self._scan_later.start(120)

    def initial_dir(self, key):
        p = (
            Path(clean(self.edits[key].text()))
            if clean(self.edits[key].text())
            else Path(self.cfg().get('raw') or PROJECT)
        )
        if p.suffix.lower() in ('.fmp', '.xml', '.fmnav', '.fmcompb'):
            p = p.parent
        if not p.is_absolute() or not p.is_dir():
            p = Path.home()
        return str(p)

    def choose(self, key):
        if key == 'device':
            self.browse_file(key)
            return
        title = {
            'pos': '选择含配套 FMNAV 和 FMCOMPB 的目录',
            'output': '选择成果保存目录',
            'raw': '选择原始 LVX 与 IMR 所在目录',
        }[key]
        folder = W.QFileDialog.getExistingDirectory(self, title, self.initial_dir(key), W.QFileDialog.ShowDirsOnly)
        if folder:
            self.put_path(key, folder)

    def browse_file(self, key):
        if key == 'device':
            title, mask = '选择设备检校文件', '飞马设备参数 (*.xml *.fmp)'
        else:
            title, mask = '选择一份定位或观测文件，自动匹配同名文件', '飞马定位与观测 (*.fmnav *.fmcompb)'
        value, _ = W.QFileDialog.getOpenFileName(self, title, self.initial_dir(key), mask)
        if value:
            self.put_path(key, value)

    def on_enter(self, key):
        if key != 'output':
            self.scan()
        else:
            self.update_form()
            if self.report and self.output_ready():
                self.remember()

    def put_path(self, key, path):
        if self.busy:
            return
        self.edits[key].setText(str(Path(clean(path))))
        if key != 'output':
            self._scan_later.start(240)
        else:
            self.on_enter(key)

    def edited(self, key):
        if not hasattr(self, 'go'):
            return
        if key != 'output':
            self._scan_later.stop()
            self.generation += 1
            self.report = {}
            self.row_data = []
            self.view.setCurrentWidget(self.empty)
            self.empty_view('路径已更改', '点击扫描架次，重新核对原始文件。')
            self.matched.setText('尚未扫描')
            self.table.setRowCount(0)
        self.selection_changed()

    def mode_changed(self, *_):
        if not hasattr(self, 'method_badge'):
            return
        raw = self.mode.currentData() == 'raw'
        self.method_badge.setText('仅解算原值' if raw else '接缝优化')
        self.explain.setText(
            '保留重叠航带的全部回波，输出原值 LAS、轨迹和查看页。'
            if raw
            else '保留原值与轨迹，输出分类点云、地形图和智点云分带文件。'
        )
        if hasattr(self, 'go'):
            self.update_form()

    def empty_view(self, title, comment, kind='body'):
        self.empty_title.setText(title)
        text_state(self.empty_note, comment[:95], kind)
        self.empty_note.setToolTip(comment)
        self.view.setCurrentWidget(self.empty)
        self.big_icon.setPixmap(pix('alert' if kind == 'err' else 'scan', '#b04c32' if kind == 'err' else TEAL, 27))

    def async_task(self, which, token, func):
        def execute():
            value = None
            error = ''
            try:
                value = func()
            except Exception as ex:
                error = str(ex) or type(ex).__name__
            try:
                self.finished.emit(which, token, value, error)
            except RuntimeError:
                pass

        threading.Thread(target=execute, name='LiDAR-' + which, daemon=True).start()

    def scan(self):
        self._scan_later.stop()
        if self.busy or self.starting:
            return
        if self.scanning:
            self._scan_later.start(300)
            return
        cfg = self.cfg()
        self.generation += 1
        self.row_data = []
        self.report = {}
        self.table.setRowCount(0)
        if not cfg['raw'] or not cfg['device']:
            self.empty_view('请补齐输入路径', '原始数据目录和设备检校文件都需要选择。', 'err')
            self.selection_changed()
            return
        self.scanning = True
        self.empty_view('正在匹配架次', '核对航带、设备和固定解的时间范围…')
        self.matched.setText('扫描中')
        self.selection_changed()
        self.update_form()

        def work():
            folder = create_request(self.state, 'scan', cfg)
            return run_scan(folder)

        self.async_task('scan', self.generation, work)

    def worker_done(self, kind, token, value, error):
        if kind == 'scan':
            self.scanning = False
            if token != self.generation:
                self.update_form()
                return
            self.report = value or {}
            if error:
                self.report = dict(error=error, issues=[error], skipped=[], rows=[])
                self.empty_view('未能完成扫描', error, 'err')
            self.fill_table()
            if self.row_data and self.output_ready():
                self.remember()
        elif kind == 'start':
            self.starting = False
            if error:
                self.busy = False
                self.update_form()
                W.QMessageBox.warning(self, '任务未提交', error)
                return
            self.current = Path(value)
            self.busy = True
            self.remember()
            self.view_history(self.current)
            self.refresh_task()
        self.update_form()

    def fill_table(self):
        self.row_data = self.report.get('rows', [])
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.row_data))
        for i, r in enumerate(self.row_data):
            name = r['name']
            day = name[:8]
            mark = W.QTableWidgetItem()
            mark.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            mark.setCheckState(Qt.Checked)
            mark.setToolTip('勾选处理 ' + name)
            self.table.setItem(i, 0, mark)
            values = [
                day[:4] + '.' + day[4:6] + '.' + day[6:] + '   ' + name[-5:],
                str(r['strips']),
                format(r['fixed'], ','),
            ]
            for j, v in enumerate(values, 1):
                cell = W.QTableWidgetItem(v)
                cell.setTextAlignment(Qt.AlignCenter)
                cell.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
                cell.setToolTip(name + '\n' + r['pos'] + '\n扫描时段 ' + format(r['fixed'], ',') + ' 条固定解')
                if j == 3:
                    cell.setForeground(G.QColor(TEAL))
                self.table.setItem(i, j, cell)
        self.table.blockSignals(False)
        self.scan_btn.setText(' 重新扫描')
        if self.row_data:
            self.view.setCurrentWidget(self.table)
        elif not self.report.get('error'):
            note = (self.report.get('issues') or ['已按 80 米筛选，其他航高未纳入。'])[0]
            self.empty_view('未匹配到可处理的架次', note, 'body')
        self.matched.setText('可用 ' + str(len(self.row_data)) + ' 架次')
        self.selection_changed()

    def update_track(self, *args):
        row = self.table.currentRow()
        if self.row_data and len(self.row_data) <= 2 and self.row_data[0].get('track'):
            if row < 0 or row >= len(self.row_data):
                row = 0
            self.track.set_track(self.row_data[row])
            self.view.setMaximumHeight(55 + len(self.row_data) * 42)
            self.track.show()
        else:
            self.track.hide()
            self.view.setMaximumHeight(16777215)

    def check_all(self):
        # The header is tri-state on display, but clicking it is always binary.
        count = len(self.selected())
        checked = Qt.Unchecked if count == len(self.row_data) else Qt.Checked
        self.table.blockSignals(True)
        for i in range(self.table.rowCount()):
            self.table.item(i, 0).setCheckState(checked)
        self.table.blockSignals(False)
        self.selection_changed()

    def toggle_row(self, i, j):
        if j > 0 and not self.busy:
            cell = self.table.item(i, 0)
            cell.setCheckState(Qt.Unchecked if cell.checkState() == Qt.Checked else Qt.Checked)

    def selected(self):
        return [
            r
            for i, r in enumerate(self.row_data)
            if self.table.item(i, 0) and self.table.item(i, 0).checkState() == Qt.Checked
        ]

    def selection_changed(self, *args):
        self.update_track()
        selection = self.selected()
        n = len(selection)
        m = len(self.row_data)
        self.all.setCheckState(Qt.Unchecked if not n else Qt.Checked if n == m else Qt.PartiallyChecked)
        values = (n, sum(r['strips'] for r in selection), sum(r['fixed'] for r in selection))
        for t, v in zip(self.numbers, values):
            t.setText(format(v, ',') if m else '—')
        x = len(self.report.get('issues', []))
        y = len(self.report.get('skipped', []))
        self.warning.setVisible(bool(x or y))
        self.warning.setText(
            '  ·  '.join(q for q in [str(x) + ' 项待核对' if x else '', str(y) + ' 架次跳过' if y else ''] if q)
        )
        self.mini_note.setText('仅 80 米' if x or y else '仅列出已确认的 80 米架次')
        if hasattr(self, 'go'):
            self.update_form()

    def footer(self, title, desc, error=False):
        text_state(self.summary, title, 'err' if error else 'strong')
        self.sub.setText(desc)
        self.sub.setToolTip(desc)
        self.note_icon.setPixmap(
            pix('alert' if error else 'info' if not self.selected() else 'check', '#bb5a33' if error else TEAL, 21)
        )

    def output_ready(self):
        try:
            checked_output(self.cfg())
            return True
        except (OSError, ValueError):
            return False

    def update_form(self):
        if not hasattr(self, 'go'):
            return
        active = self.busy or self.starting
        for e in self.form_controls:
            e.setEnabled(not active)
        for w in [self.all, self.table]:
            w.setEnabled(not active and bool(self.row_data))
        self.scan_btn.setEnabled(not self.scanning and not active)
        self.detail_btn.setEnabled(bool(self.report))
        self.recent.setText(' 查看上次成果' if self.recent_job() else ' 查看已有成果')
        if self.busy:
            self.go.setText(' 查看进度')
            self.go.setEnabled(True)
            self.footer('后台处理中', '已提交的任务不受关闭窗口影响。')
            return
        self.go.setText(' 提交中…' if self.starting else ' 开始处理')
        self.go.setEnabled(False)
        if self.starting:
            self.footer('正在提交任务', '请等待后台启动。')
            return
        if self.scanning:
            self.footer('正在扫描架次', '核对完成后可勾选要处理的架次。')
            return
        if self.report.get('error'):
            self.footer('请核对输入路径', '点击配套详情查看原因。', True)
            return
        if not self.row_data:
            self.footer('等待选择可处理的架次', '支持直接粘贴路径或把文件夹拖到输入框。')
            return
        if not self.selected():
            self.footer('请至少勾选一个架次', '只会处理已勾选的内容。')
            return
        try:
            checked_output(self.cfg())
        except (ValueError, OSError) as exc:
            self.footer('请调整成果目录', str(exc), True)
            return
        self.go.setEnabled(True)
        self.footer(
            '路径核对完成，可开始处理' if self.reuse.isChecked() else '将从原始回波重新计算',
            '输入与已有成果均保留。关闭窗口后，后台任务继续运行。',
        )

    def show_detail(self):
        r = self.report
        lines = [
            '原始数据    ' + r.get('raw', self.edits['raw'].text()),
            '定位路径    ' + (r.get('pos') or '在原始目录内查找'),
            '检校文件    ' + r.get('device', self.edits['device'].text()),
            '',
        ]
        for x in self.row_data:
            lines.extend(
                [
                    x['name']
                    + '   ·   '
                    + str(x['strips'])
                    + ' 条航带   ·   '
                    + format(x['fixed'], ',')
                    + ' 条扫描固定解',
                    'GPS 周 ' + str(x['week']) + '    扫描跨度 ' + str(x['span']) + ' 秒    设备 ' + str(x['device']),
                    '激光    ' + x['raw'],
                    '惯导    ' + x['imr'],
                    '定位    ' + x['pos'],
                    '观测    ' + x['obs'],
                    '找到同名本地基站观测' if x['station'] else '使用机载固定解，未匹配同名本地基站',
                    '',
                ]
            )
        if r.get('issues'):
            lines += ['待核对', *r['issues'], '']
        if r.get('skipped'):
            lines += ['已跳过', *(v['flight'] + '  ' + v['reason'] for v in r['skipped'])]
        self.message('配套详情', '\n'.join(lines))

    def start(self):
        if self.busy:
            self.view_history(self.current)
            return
        if self.scanning or self.starting or not self.selected():
            return
        cfg = self.cfg()
        keys = {r['name']: r['token'] for r in self.selected()}
        self.starting = True
        self.update_form()

        def enqueue():
            folder = create_request(self.state, 'run', cfg, keys)
            try:
                submit(folder)
            except Exception as exc:
                if not (folder / 'progress.json').exists():
                    save(folder / 'progress.json', dict(state='failed', message=str(exc)))
                raise
            return str(folder)

        self.async_task('start', self.generation, enqueue)

    def closeEvent(self, ev):
        if self.starting:
            ev.ignore()
            self.footer('正在提交任务', '请等待任务启动后再关闭窗口。')
            return
        if self.row_data and self.output_ready():
            self.remember()
        self.timer.stop()
        self._scan_later.stop()
        ev.accept()


def main():
    app = configure()

    def failed(typ, val, tb):
        STATE.mkdir(parents=True, exist_ok=True)
        with (STATE / 'window.log').open('a', encoding='utf8') as stream:
            traceback.print_exception(typ, val, tb, file=stream)
        W.QMessageBox.critical(None, '窗口提示', '操作未完成，请检查路径。\n' + str(val))

    sys.excepthook = failed
    win = Window()
    win.show()
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
