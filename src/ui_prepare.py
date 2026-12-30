"""Page 1: choose the raw data, tick the flights and start a job."""

from pathlib import Path

from PySide6 import QtCore, QtWidgets
from PySide6.QtCore import Qt, Signal

import jobs
import space
import ui_theme as ui
from runtime_portable import DEFAULTS, HOME, PROJECT
from store import load, save
from ui_text import STEPS, about, duration
from ui_widgets import Elided, FlightTable, PathField, ThinBar, remaining_text, start_folder, tell

POSITION = ('.fmnav', '.fmcompb')
DEVICE = ('.xml', '.fmp')
RECORDS = ('.lvx', '.imr')


def check_output(settings, returns):
    """Whether the result folder can be used and has room. Runs in the background."""
    root = jobs.checked_output(settings)
    if not returns:
        return dict(text=f'{space.disk(root)} 可用 {space.size_text(space.free(root))}', short='')
    work, results = space.needed(returns, settings['mode'])
    text = f'成果约 {space.size_text(results)}，{space.disk(root)} 可用 {space.size_text(space.free(root))}'
    if not space.same_disk(root, HOME):
        text += f'；中间结果约 {space.size_text(work)}，{space.disk(HOME)} 可用 {space.size_text(space.free(HOME))}'
    return dict(text=text, short=space.shortage(work, results, HOME, root))


class PreparePage(QtWidgets.QWidget):
    """Emits `start` with the settings and the ticked flights, and `watch` to follow the running job."""

    start = Signal(dict, dict)
    watch = Signal()

    def __init__(self, state, background):
        super().__init__()
        self.setObjectName('page')
        self.state = state
        self.background = background
        self.report = None  # last successful scan
        self.failure = ''  # why the last scan failed
        self.scanner = None
        self.submitting = False
        self.job = None  # progress record of the running job
        self.output = dict(text='', short='', problem='')
        self.speed = None

        page = ui.stack(self)
        page.addWidget(self._build_source())
        page.addWidget(self._build_flights(), 1)
        page.addWidget(self._build_options())
        page.addWidget(self._build_foot())
        self.output_timer = self._timer(350, self.check_output)
        self.scan_timer = self._timer(250, self.scan)
        self.message_timer = QtCore.QTimer(self, interval=250)
        self.message_timer.timeout.connect(self._show_scan_message)

        saved = {**DEFAULTS, **load(state / 'preferences.json', {})}
        for key, field in self.fields.items():
            field.set_value(saved.get(key, ''))
        self.whole.setChecked(saved.get('mode') != 'raw')
        self.single.setChecked(saved.get('mode') == 'raw')
        self.reuse.setChecked(bool(saved.get('reuse', True)))
        self.setAcceptDrops(True)
        self.refresh()
        self.output_timer.start()

    def _timer(self, wait, action):
        timer = QtCore.QTimer(self, singleShot=True, interval=wait)
        timer.timeout.connect(action)
        return timer

    # ------------------------------------------------------------ layout

    def _build_source(self):
        """The three inputs, reduced to one line once the flights are known."""
        self.fields = {}
        band = ui.band('band')
        self.source = QtWidgets.QStackedLayout(band)
        self.source.setContentsMargins(0, 0, 0, 0)
        form = QtWidgets.QWidget()
        grid = QtWidgets.QGridLayout(form)
        grid.setContentsMargins(20, 14, 20, 12)
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(10)
        raw = PathField(
            '原始数据',
            '包含 LVX 航带和 IMR 惯导文件的文件夹',
            {'选择文件夹': lambda: self._pick_folder('raw', '选择原始数据文件夹')},
        )
        pos = PathField(
            '定位数据（可选）',
            '留空时在原始数据文件夹中查找',
            {
                '文件夹': lambda: self._pick_folder('pos', '选择包含 .fmnav 和 .fmcompb 的文件夹'),
                '文件': self._pick_position,
            },
        )
        device = PathField('设备检校（可选）', '留空时在原始数据文件夹中查找', {'选择文件': self._pick_device})
        self.fields.update(raw=raw, pos=pos, device=device)
        raw.heading.addWidget(ui.button('恢复默认', 'link', action=self.restore_defaults))
        grid.addWidget(raw, 0, 0, 1, 2)
        grid.addWidget(pos, 1, 0)
        grid.addWidget(device, 1, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        for key, field in self.fields.items():
            field.edited.connect(self._input_changed)
            field.entered.connect(self.scan)
            field.picked.connect(lambda path, k=key: self.put(k, path))
        self.source.addWidget(form)
        line, row = ui.row(8, (20, 9, 16, 9))
        self.brief = {}
        for key, name, share in (('raw', '原始数据', 6), ('pos', '定位数据', 3), ('device', '设备检校', 3)):
            row.addWidget(ui.label(name, 'field'))
            self.brief[key] = Elided(middle=True)
            row.addWidget(self.brief[key], share)
            row.addSpacing(10)
        row.addWidget(ui.button('更改', 'link', action=lambda: self.expand(True)))
        self.source.addWidget(line)
        self.source_band = band
        return band

    def _build_flights(self):
        holder = ui.band('flights')
        box = ui.stack(holder)
        head, row = ui.row(12, (20, 12, 20, 8))
        row.addWidget(ui.label('航测架次', 'title'))
        self.count = ui.label('', 'soft')
        row.addWidget(self.count)
        row.addStretch(1)
        self.details = ui.button('配套详情', 'link', action=self.show_details, tip='每个架次使用的文件和时间范围')
        self.rescan = ui.button('重新扫描', 'link', 'scan', self.scan, '重新读取文件夹（F5）')
        self.rescan.setShortcut('F5')
        row.addWidget(self.details)
        row.addWidget(self.rescan)
        box.addWidget(head)
        self.view = QtWidgets.QStackedWidget()
        self.table = FlightTable()
        self.table.ticked.connect(self._selection_changed)
        self.view.addWidget(self.table)
        empty = QtWidgets.QWidget()
        lines = ui.stack(empty, margins=(40, 0, 40, 24), gap=8)
        lines.addStretch(2)
        self.empty_icon = ui.label()
        self.empty_title = ui.label('', 'title')
        self.empty_note = ui.label('', 'soft', True)
        for widget in (self.empty_icon, self.empty_title, self.empty_note):
            widget.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            lines.addWidget(widget)
        self.abort = ui.button('取消扫描', 'link', action=self.stop_scan)
        lines.addWidget(self.abort, 0, Qt.AlignmentFlag.AlignHCenter)
        lines.addStretch(3)
        self.view.addWidget(empty)
        self.empty = empty
        box.addWidget(self.view, 1)
        self.skipped = ui.button('', 'link', action=self.show_details)
        note, row = ui.row(0, (20, 4, 20, 8))
        row.addWidget(self.skipped)
        row.addStretch(1)
        self.skipped_line = note
        box.addWidget(note)
        return holder

    def _build_options(self):
        band = ui.band('options')
        box = ui.stack(band, margins=(20, 12, 20, 12), gap=10)
        modes = ui.stack(vertical=False, gap=8)
        title = ui.label('处理内容', 'field')
        title.setFixedWidth(62)
        modes.addWidget(title)
        self.whole = self._mode('完整处理', '分类点云、地形图、等高线和智点云分带', modes)
        modes.addSpacing(20)
        self.single = self._mode('仅解算原值', '保留全部重叠回波，不分类', modes)
        modes.addStretch(1)
        box.addLayout(modes)
        row = ui.stack(vertical=False, gap=20)
        output = PathField(
            '成果目录', '', {'选择文件夹': lambda: self._pick_folder('output', '选择保存成果的文件夹')}, vertical=False
        )
        output.edited.connect(self._output_changed)
        output.entered.connect(self.check_output)
        output.picked.connect(lambda path: self.put('output', path))
        self.fields['output'] = output
        row.addWidget(output, 1)
        self.reuse = QtWidgets.QCheckBox('复用已核验的中间结果')
        self.reuse.setToolTip('相同文件不再重复解算。取消勾选后从原始回波重新计算')
        row.addWidget(self.reuse)
        box.addLayout(row)
        self.options = band
        return band

    def _mode(self, text, note, line):
        choice = QtWidgets.QRadioButton(text)
        choice.setObjectName('mode')
        choice.toggled.connect(self._mode_changed)
        line.addWidget(choice)
        line.addWidget(ui.label(note, 'hint'))
        return choice

    def _build_foot(self):
        foot = ui.band('foot')
        box = ui.stack(foot)
        self.bar = ThinBar()
        box.addWidget(self.bar)
        row = ui.stack(vertical=False, margins=(20, 13, 20, 14), gap=16)
        texts = ui.stack(gap=3)
        self.lead = Elided(kind='lead')
        self.sub = Elided(kind='hint')
        texts.addWidget(self.lead)
        texts.addWidget(self.sub)
        row.addLayout(texts, 1)
        self.main = ui.button('', 'primary', action=self._main_action)
        row.addWidget(self.main)
        box.addLayout(row)
        return foot

    # ------------------------------------------------------------ inputs

    def settings(self):
        values = {key: field.value() for key, field in self.fields.items()}
        return dict(values, mode='raw' if self.single.isChecked() else 'smooth', reuse=self.reuse.isChecked())

    def remember(self):
        save(self.state / 'preferences.json', self.settings())

    def put(self, key, path):
        """Use a chosen or dropped path. New inputs are scanned at once."""
        self.fields[key].set_value(str(Path(path)))
        if key == 'output':
            self._output_changed()
        else:
            self._input_changed()
            self.scan_timer.start()

    def accept(self, path):
        """Use something dropped on the window for the input it belongs to. Returns False if it fits none."""
        path = Path(path)
        kind = path.suffix.lower()
        if path.is_dir():
            self.put('raw', path)
        elif kind in RECORDS:
            self.put('raw', path.parent)
        elif kind in POSITION:
            self.put('pos', path)
        elif kind in DEVICE:
            self.put('device', path)
        else:
            return False
        return True

    def _pick_folder(self, key, title):
        first = self.fields[key].value() or (self.fields['raw'].value() if key == 'pos' else '')
        return QtWidgets.QFileDialog.getExistingDirectory(self, title, start_folder(first, PROJECT))

    def _pick_file(self, key, title, pattern):
        first = self.fields[key].value() or self.fields['raw'].value()
        return QtWidgets.QFileDialog.getOpenFileName(self, title, start_folder(first, PROJECT), pattern)[0]

    def _pick_position(self):
        return self._pick_file('pos', '选择定位或观测文件，自动匹配同名文件', '定位与观测 (*.fmnav *.fmcompb)')

    def _pick_device(self):
        return self._pick_file('device', '选择设备检校文件', '设备参数 (*.xml *.fmp)')

    def _input_changed(self):
        self.stop_scan()
        self.report, self.failure = None, ''
        self.table.show_flights([], [])
        self.expand(True)
        self.refresh()

    def _output_changed(self):
        self.output = dict(text='', short='', problem='')
        self.output_timer.start()
        self.refresh()

    def _mode_changed(self, on):
        if on:
            self.speed = None
            self.output_timer.start()
            self.refresh()

    def _selection_changed(self):
        self.output_timer.start()
        self.refresh()

    def expand(self, on):
        """Show the three inputs, or only a line that names them."""
        self.source.setCurrentIndex(0 if on else 1)
        page = self.source.currentWidget()
        self.source_band.setFixedHeight(page.sizeHint().height() + 1)

    def _collapse(self):
        r = self.report
        self.brief['raw'].setText(r['raw'])
        self.brief['pos'].setText(r['pos'] or '同一文件夹')
        self.brief['device'].setText(Path(r['device']).name + ('' if self.fields['device'].value() else '（自动找到）'))
        self.expand(False)

    # ------------------------------------------------------------ scan

    def scan(self):
        self.scan_timer.stop()
        self.stop_scan()
        if not self.fields['raw'].value():
            self.fields['raw'].explain('请先选择原始数据文件夹')
            self.refresh()
            return
        self.report, self.failure = None, ''
        self.table.show_flights([], [])
        self.scanner = jobs.Scan(self.state, self.settings())
        self.background.run('scan', self.scanner.run, self._scanned)
        self.message_timer.start()
        self.refresh()

    def stop_scan(self):
        if self.scanner:
            self.background.drop('scan')
            self.background.run('stop-scan', self.scanner.stop, lambda *_: None)
            self._scan_ended()
            self.refresh()

    def _scan_ended(self):
        self.scanner = None
        self.message_timer.stop()

    def _scanned(self, report, error):
        self._scan_ended()
        if error:
            self.report, self.failure = None, str(error)
            field = getattr(error, 'field', '')
            if field in self.fields:
                self.fields[field].explain(self.failure)
            self.expand(True)
            self.refresh()
            return
        self.report = report
        self.table.show_flights(report['rows'], report['problems'])
        if report['rows']:
            self._collapse()
            self.remember()
            tokens = {r['name']: r['token'] for r in report['rows']}
            self.background.run('earlier', lambda: jobs.earlier_results(self.state, tokens), self._earlier_found)
        self.refresh()

    def _earlier_found(self, found, error):
        if not error:
            self.table.flights.set_finished(found)

    def _show_scan_message(self):
        if self.scanner:
            self.empty_note.setText(self.scanner.message() or '正在读取文件夹')

    # ------------------------------------------------------------ output folder and space

    def returns(self):
        return {r['name']: r['returns'] for r in self.table.flights.selected()}

    def check_output(self):
        settings, returns = self.settings(), self.returns()
        if not settings['output'] or not settings['raw']:
            return

        def work():
            answer = check_output(settings, returns)
            answer['speed'] = jobs.seconds_per_return(self.state, settings['mode'])
            return answer

        self.background.run('output', work, self._output_checked)

    def _output_checked(self, answer, error):
        if error:
            self.output = dict(text='', short='', problem=str(error))
        else:
            self.output = dict(answer, problem='')
            self.speed = answer['speed']
        self.fields['output'].explain(self.output['problem'])
        self.refresh()

    # ------------------------------------------------------------ state

    def show_job(self, record, request=None):
        """Follow a running job in the foot line. `None` returns to the selection."""
        self.job = dict(record, flights=len((request or {}).get('selected', {}))) if record else None
        self.refresh()

    def refresh(self):
        """Bring every part of the page in line with the current state."""
        busy = bool(self.job) or self.submitting
        rows = self.report['rows'] if self.report else []
        listed = bool(self.report and (rows or self.report['problems']))
        self.view.setCurrentWidget(self.table if listed else self.empty)
        self.count.setText(self._count_text())
        self.details.setVisible(bool(self.report))
        self.rescan.setVisible(bool(self.report or self.failure))
        skipped = self.report['skipped'] if self.report else []
        self.skipped_line.setVisible(bool(skipped) and listed)
        self.skipped.setText(f'另有 {len(skipped)} 个架次未确认为 80 米航测，已跳过')
        self.options.setEnabled(not busy)
        if not listed:
            self._show_empty(skipped)
        self._show_foot()

    def _count_text(self):
        if not self.report:
            return ''
        flights = self.table.flights
        parts = [f'{len(flights.rows)} 个可处理'] if flights.rows else ['没有可处理的架次']
        bad = len(flights.problems)
        return '，'.join(parts + ([f'{bad} 个不可用'] if bad else []))

    def _show_empty(self, skipped):
        self.abort.setVisible(bool(self.scanner))
        symbol, shade = 'layers', 'teal'
        if self.scanner:
            symbol, title, note = 'scan', '正在扫描', self.scanner.message() or '正在读取文件夹'
        elif self.failure:
            symbol, shade, title, note = 'alert', 'red', '未能完成扫描', self.failure
        elif skipped:
            symbol, shade, title = 'alert', 'amber', '没有确认为 80 米的架次'
            note = f'找到 {len(skipped)} 个架次，但上级文件夹名称没有标明 80 米。请在文件夹名中写明航高，例如 80m，然后重新扫描。'
        elif self.fields['raw'].value():
            title, note = '还没有扫描', '按回车或点击右下角的按钮，读取文件夹中的架次。'
        else:
            title = '把原始数据文件夹拖到这里'
            note = '选好后自动扫描，列出其中的 80 米架次。'
        self.empty_icon.setPixmap(ui.pixmap(symbol, shade, 40))
        self.empty_title.setText(title)
        self.empty_note.setText(note)

    def _show_foot(self):
        text, symbol, enabled, _ = self._next()
        self.main.setText(' ' + text)
        self.main.setAccessibleName(text)
        self.main.setEnabled(enabled)
        ui.set_icon(self.main, symbol)
        self.bar.setVisible(bool(self.job))
        lead, sub, tone = self._foot_text()
        self.lead.setText(lead)
        self.sub.setText(sub)
        ui.restyle(self.sub, tone)

    def _next(self):
        """The one step that is due now: text, icon, whether it can be done, and its action."""
        if self.job:
            return '查看进度', 'layers', True, self.watch.emit
        if self.submitting:
            return '正在提交', 'go', False, None
        if self.scanner:
            return '正在扫描', 'scan', False, None
        if not self.fields['raw'].value():
            return '选择原始数据', 'folder', True, self._choose_raw
        if not self.report:
            return ('重新扫描' if self.failure else '扫描架次'), 'scan', True, self.scan
        ready = bool(self.table.flights.chosen) and not self.output['problem'] and bool(self.fields['output'].value())
        return '开始处理', 'go', ready, self._start

    def _main_action(self):
        action = self._next()[3]
        if action:
            action()

    def _choose_raw(self):
        path = self._pick_folder('raw', '选择原始数据文件夹')
        if path:
            self.put('raw', path)

    def _foot_text(self):
        """Lead, second line and its style."""
        if self.job:
            j = self.job
            fraction = j.get('fraction', 0.0)
            self.bar.set_fraction(fraction)
            rest = remaining_text(fraction, j.get('seconds', 0))
            notes = [STEPS.get(j.get('step'), '准备'), rest, '关闭窗口后处理会继续']
            return f"正在处理 {j['flights']} 架次，已完成 {fraction:.0%}", '。'.join(filter(None, notes)), 'hint'
        if self.submitting:
            return '正在提交', '正在启动后台处理', 'hint'
        if not self.report:
            return '选择数据，勾选架次，然后开始处理', '只读取原始文件，不会修改', 'hint'
        chosen = self.table.flights.selected()
        if not self.report['rows']:
            return '没有可以处理的架次', '请按表中的原因补齐文件后重新扫描', 'warn'
        if not chosen:
            return '还没有勾选架次', '点击一行即可勾选', 'hint'
        strips, span = sum(r['strips'] for r in chosen), sum(r['span'] for r in chosen)
        lead = f'已选 {len(chosen)} 架次，{strips} 条航带，扫描 {duration(span)}'
        if not self.fields['output'].value():
            return lead, '请选择成果目录', 'bad'
        if self.output['problem']:
            return lead, self.output['problem'], 'bad'
        if self.output['short']:
            return lead, self.output['short'], 'warn'
        parts = [self.output['text']] if self.output['text'] else []
        if self.speed:
            parts.insert(0, '按上次速度' + about(self.speed * sum(r['returns'] for r in chosen)))
        return lead, '。'.join(parts), 'hint'

    # ------------------------------------------------------------ actions

    def _start(self):
        settings = self.settings()
        # Use the calibration file that the scan has checked, also if it was found automatically.
        settings['device'] = self.report['device']
        self.submitting = True
        self.refresh()
        self.remember()
        self.start.emit(settings, {r['name']: r['token'] for r in self.table.flights.selected()})

    def submitted(self):
        """The window has handled the last start request."""
        self.submitting = False
        self.refresh()

    def restore_defaults(self):
        for key, field in self.fields.items():
            field.set_value(DEFAULTS[key])
        self.whole.setChecked(True)
        self.reuse.setChecked(True)
        self._input_changed()
        self._output_changed()

    def show_details(self):
        r = self.report
        lines = [
            f"原始数据    {r['raw']}",
            f"定位数据    {r['pos'] or '在原始数据文件夹中查找'}",
            f"设备检校    {r['device']}",
            '',
        ]
        for x in r['rows']:
            lines += [
                f"{x['name']}    {x['strips']} 条航带    {x['fixed']:,} 条固定解    约 {x['returns']:,} 个回波",
                f"    GPS 周 {x['week']}    扫描时段 {duration(x['span'])}    设备 {x['device']}    扫描头 {x['serial']}",
                f"    激光    {x['raw']}",
                f"    惯导    {x['imr']}",
                f"    定位    {x['pos']}",
                f"    观测    {x['obs']}",
                '    ' + ('使用同名的本地基站观测' if x['station'] else '使用机载固定解，没有同名的本地基站观测'),
                '',
            ]
        if r['issues']:
            lines += ['不可用', *('    ' + v for v in r['issues']), '']
        if r['skipped']:
            lines += ['未确认为 80 米', *('    ' + v['flight'] for v in r['skipped'])]
        tell(self, '配套详情', '', '\n'.join(lines))
