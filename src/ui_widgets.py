"""Widgets that the pages share: header, path field, flight table, stage bar, job list and dialogs."""

from pathlib import Path

from PySide6 import QtCore, QtGui, QtWidgets
from PySide6.QtCore import Qt, Signal

import ui_theme as ui
from runtime_portable import UI, VERSION
from ui_text import STEPS, about, day_and_number, duration

Role = Qt.ItemDataRole


class Header(QtWidgets.QFrame):
    """Name of the program, the two pages and the entry to finished results."""

    def __init__(self):
        super().__init__()
        self.setFixedHeight(64)
        self.photo = QtGui.QPixmap(str(UI / 'terrain.png'))
        line = ui.stack(self, False, (20, 0, 20, 0), 0)
        logo = ui.label()
        logo.setPixmap(ui.pixmap('logo', size=36))
        line.addWidget(logo)
        line.addSpacing(11)
        names = ui.stack(gap=1)
        names.addStretch(1)
        names.addWidget(ui.label('机载激光点云处理', 'brand'))
        names.addWidget(ui.label(f'D-LiDAR2000  80 米航测  {VERSION.rsplit(".", 1)[0]} 版', 'brandNote'))
        names.addStretch(1)
        line.addLayout(names)
        line.addStretch(1)
        self.tabs = QtWidgets.QButtonGroup(self)
        self.prepare = self._tab('处理数据', 0, line)
        self.jobs = self._tab('任务记录', 1, line)
        self.prepare.setChecked(True)
        line.addSpacing(16)
        self.open = ui.button('打开已有成果', 'onNavy', 'folder', tip='选择以前保存的成果文件夹，直接打开查看页')
        line.addWidget(self.open)

    def _tab(self, text, number, line):
        tab = ui.button(text, 'tab')
        tab.setCheckable(True)
        self.tabs.addButton(tab, number)
        line.addWidget(tab)
        return tab

    def paintEvent(self, event):
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform)
        p.fillRect(self.rect(), ui.color('navy'))
        # The point cloud of the picture fills the gap between the name and the pages.
        left = 300
        width = min(620, self.prepare.x() - left - 10)
        if width > 120 and not self.photo.isNull():
            height = round(self.photo.height() * width / self.photo.width())
            p.setOpacity(0.8)
            p.drawPixmap(QtCore.QRect(left, (self.height() - height) // 2, width, height), self.photo)
        p.end()


class Elided(QtWidgets.QLabel):
    """A single line that is shortened to the available width. The full text is in its tool tip."""

    def __init__(self, text='', kind='body', middle=False):
        super().__init__()
        self.setObjectName(kind)
        self.mode = Qt.TextElideMode.ElideMiddle if middle else Qt.TextElideMode.ElideRight
        self.full = ''
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setText(text)

    def setText(self, text):
        self.full = text
        self._fit()

    def text(self):
        return self.full

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def _fit(self):
        shown = self.fontMetrics().elidedText(self.full.replace('\n', ' '), self.mode, max(20, self.width()))
        super().setText(shown)
        self.setToolTip(self.full if shown != self.full else '')


class PathEdit(QtWidgets.QLineEdit):
    """Text input for a path. Files and folders can be dropped on it."""

    dropped = Signal(str)

    def __init__(self):
        super().__init__()
        self.setClearButtonEnabled(True)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dropEvent(self, event):
        path = dropped_path(event)
        if path:
            self.dropped.emit(path)
            event.acceptProposedAction()
        else:
            super().dropEvent(event)

    def paintEvent(self, event):
        # Show both ends of a long path while it is not being edited.
        room = self.width() - 44
        if self.hasFocus() or self.fontMetrics().horizontalAdvance(self.text()) <= room:
            super().paintEvent(event)
            return
        option = QtWidgets.QStyleOptionFrame()
        self.initStyleOption(option)
        painter = QtGui.QPainter(self)
        self.style().drawPrimitive(QtWidgets.QStyle.PrimitiveElement.PE_PanelLineEdit, option, painter, self)
        painter.setPen(ui.color('ink') if self.isEnabled() else QtGui.QColor('#74868D'))
        text = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideMiddle, room)
        painter.drawText(QtCore.QRect(11, 0, room, self.height()), Qt.AlignmentFlag.AlignVCenter, text)
        painter.end()


def dropped_path(event):
    """The single local file or folder of a drop event, or an empty string."""
    paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
    return paths[0] if len(paths) == 1 else ''


class PathField(QtWidgets.QWidget):
    """A named path with its choose buttons and one line for advice or an error."""

    edited = Signal()
    entered = Signal()
    picked = Signal(str)

    def __init__(self, name, hint, buttons, vertical=True):
        """`buttons` maps button texts to functions that return a chosen path or an empty string."""
        super().__init__()
        self.hint = hint
        self.edit = PathEdit()
        self.edit.setAccessibleName(name)
        self.edit.textEdited.connect(self._typed)
        self.edit.textChanged.connect(lambda text: None if text else self._typed())
        self.edit.returnPressed.connect(self.entered)
        self.edit.dropped.connect(self.picked)
        self.title = ui.label(name, 'field')
        self.note = Elided(hint, 'hint')
        inputs = ui.stack(vertical=False, gap=6)
        inputs.addWidget(self.edit, 1)
        self.buttons = []
        for text, choose in buttons.items():
            b = ui.button(text, action=lambda c=choose: self._choose(c))
            b.setAccessibleName(text + ' ' + name)
            self.buttons.append(b)
            inputs.addWidget(b)
        if vertical:
            box = ui.stack(self, gap=4)
            self.heading = ui.stack(vertical=False)
            self.heading.addWidget(self.title)
            self.heading.addStretch(1)
            box.addLayout(self.heading)
            box.addLayout(inputs)
            box.addWidget(self.note)
        else:
            self.title.setFixedWidth(62)
            box = ui.stack(self, False, gap=8)
            box.addWidget(self.title)
            box.addLayout(inputs, 1)

    def _typed(self, _=''):
        self.explain('')
        self.edited.emit()

    def _choose(self, function):
        path = function()
        if path:
            self.picked.emit(path)

    def value(self):
        return self.edit.text().strip().strip('"').strip()

    def set_value(self, text):
        """Change the text without reporting it as typed."""
        blocked = self.edit.blockSignals(True)
        self.edit.setText(text)
        self.edit.blockSignals(blocked)
        self.explain('')

    def explain(self, problem):
        """Show a problem of this path, or the usual hint."""
        self.note.setText(problem or self.hint)
        ui.restyle(self.note, 'bad' if problem else 'hint')
        if bool(self.edit.property('wrong')) != bool(problem):
            self.edit.setProperty('wrong', bool(problem))
            self.edit.style().unpolish(self.edit)
            self.edit.style().polish(self.edit)


# ---------------------------------------------------------------- flights

CHECK, DAY, NUMBER, TRACK, STRIPS, SPAN, FIXED, SIZE, STATE = range(9)
HEADINGS = ('', '日期', '架次', '航迹', '航带', '扫描时段', '固定解', '数据量', '状态')
WIDTHS = (46, 118, 84, 124, 70, 128, 96, 108, 0)
RIGHT = (STRIPS, SPAN, FIXED, SIZE)
LOW, HIGH = 44, 80  # row heights: with many flights, and with a few that leave room for larger track maps
TRACK_ROLE = Role.UserRole + 1


class FlightModel(QtCore.QAbstractTableModel):
    """Usable flights with a tick, then the flights that cannot be processed with their reason."""

    ticked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = []
        self.problems = []
        self.chosen = set()
        self.finished = {}

    def show(self, rows, problems):
        self.beginResetModel()
        self.rows, self.problems = rows, problems
        self.chosen = {r['name'] for r in rows}
        self.finished = {}
        self.endResetModel()

    def set_finished(self, finished):
        """`finished` maps the names of flights with an existing result to its folder."""
        self.finished = finished
        if self.rows:
            self.dataChanged.emit(self.index(0, STATE), self.index(len(self.rows) - 1, STATE))

    def rowCount(self, parent=QtCore.QModelIndex()):
        return 0 if parent.isValid() else len(self.rows) + len(self.problems)

    def columnCount(self, parent=QtCore.QModelIndex()):
        return len(HEADINGS)

    def usable(self, row):
        return row < len(self.rows)

    def headerData(self, section, orientation, role=Role.DisplayRole):
        if orientation == Qt.Orientation.Horizontal:
            if role == Role.DisplayRole:
                return HEADINGS[section]
            if role == Role.TextAlignmentRole:
                side = Qt.AlignmentFlag.AlignRight if section in RIGHT else Qt.AlignmentFlag.AlignLeft
                return side | Qt.AlignmentFlag.AlignVCenter
            if role == Role.ToolTipRole and section == FIXED:
                return '扫描时段内的 RTK 固定解数量'
        return None

    def data(self, index, role=Role.DisplayRole):
        row, column = index.row(), index.column()
        if not self.usable(row):
            return self._problem(self.problems[row - len(self.rows)], column, role)
        r = self.rows[row]
        if role == Role.DisplayRole:
            day, number = day_and_number(r['name'])
            return (
                '',
                day,
                number,
                '',
                str(r['strips']),
                duration(r['span']),
                f"{r['fixed']:,}",
                f"{r['size'] / 1e9:.2f} GB",
                '已有成果' if r['name'] in self.finished else '可处理',
            )[column]
        if role == Role.CheckStateRole and column == CHECK:
            return Qt.CheckState.Checked if r['name'] in self.chosen else Qt.CheckState.Unchecked
        if role == TRACK_ROLE:
            return r.get('track')
        if role == Role.TextAlignmentRole:
            side = Qt.AlignmentFlag.AlignRight if column in RIGHT else Qt.AlignmentFlag.AlignLeft
            return side | Qt.AlignmentFlag.AlignVCenter
        if role == Role.ForegroundRole:
            return ui.color('teal' if column == STATE else 'ink')
        if role == Role.ToolTipRole and column == STATE and r['name'] in self.finished:
            return '上次成果保存在\n' + self.finished[r['name']]
        return None

    def _problem(self, problem, column, role):
        day, number = day_and_number(problem['flight'])
        if role in (Role.DisplayRole, Role.ToolTipRole):
            if column == TRACK:
                return problem['reason']
            if role == Role.DisplayRole:
                return {DAY: day or '—', NUMBER: number, STATE: '不可用'}.get(column, '')
        if role == Role.TextAlignmentRole:
            return Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        if role == Role.ForegroundRole:
            return ui.color('amber' if column in (TRACK, STATE) else 'faint')
        return None

    def flags(self, index):
        base = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if index.column() == CHECK and self.usable(index.row()):
            return base | Qt.ItemFlag.ItemIsUserCheckable
        return base

    def toggle(self, row):
        if self.usable(row):
            self.chosen ^= {self.rows[row]['name']}
            self._notify()

    def tick_all(self, on):
        self.chosen = {r['name'] for r in self.rows} if on else set()
        self._notify()

    def _notify(self):
        if self.rows:
            self.dataChanged.emit(self.index(0, CHECK), self.index(len(self.rows) - 1, CHECK))
        self.ticked.emit()

    def selected(self):
        return [r for r in self.rows if r['name'] in self.chosen]


class FlightPainter(QtWidgets.QStyledItemDelegate):
    """Draws ticks, small maps of the flight lines and quiet hover marks."""

    def paint(self, p, option, index):
        model, row, column = index.model(), index.row(), index.column()
        rect = option.rect
        p.save()
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        table = option.widget
        if row == table.hovered and model.usable(row) and table.isEnabled():
            p.fillRect(rect, QtGui.QColor('#F3F9F8'))
        p.setPen(ui.color('line'))
        p.drawLine(rect.left(), rect.bottom(), rect.right(), rect.bottom())
        if column == CHECK:
            if table.hasFocus() and row == table.currentIndex().row():
                p.fillRect(QtCore.QRect(rect.left(), rect.top(), 3, rect.height() - 1), ui.color('teal'))
            if model.usable(row):
                draw_tick(p, rect.center(), index.data(Role.CheckStateRole) == Qt.CheckState.Checked, table.isEnabled())
        elif column == TRACK and model.usable(row):
            margin = max(5, rect.height() // 7)
            draw_track(p, QtCore.QRectF(rect).adjusted(8, margin, -8, -margin - 1), index.data(TRACK_ROLE) or [])
        else:
            shade = index.data(Role.ForegroundRole)
            p.setPen(shade if table.isEnabled() else QtGui.QColor('#94A6AC'))
            font = QtGui.QFont(option.font)
            font.setPixelSize(13)
            p.setFont(font)
            room = rect.adjusted(8, 0, -8, 0)
            metrics = QtGui.QFontMetrics(font)
            text = metrics.elidedText(index.data() or '', Qt.TextElideMode.ElideRight, room.width())
            p.drawText(room, int(index.data(Role.TextAlignmentRole)), text)
        p.restore()

    def sizeHint(self, option, index):
        return QtCore.QSize(60, LOW)


def draw_tick(p, center, on, enabled=True):
    box = QtCore.QRectF(center.x() - 7.5, center.y() - 7.5, 16, 16)
    fill = ui.color('teal') if enabled else QtGui.QColor('#A9CBC6')
    p.setPen(QtGui.QPen(fill if on else QtGui.QColor('#9FB4BB'), 1))
    p.setBrush(fill if on else QtGui.QColor('#FFFFFF'))
    p.drawRoundedRect(box, 3, 3)
    if on:
        p.setPen(QtGui.QPen(QtGui.QColor('#FFFFFF'), 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        x, y = box.x(), box.y()
        points = [(4, 8.4), (7, 11.3), (12, 5)]
        p.drawPolyline(QtGui.QPolygonF([QtCore.QPointF(x + a, y + b) for a, b in points]))


def draw_track(p, area, lines):
    """Flight lines of one flight, north up."""
    points = [v for line in lines for v in line]
    if len(points) < 2:
        return
    xs, ys = zip(*points)
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    scale = min(area.width() / max(1.0, x1 - x0), area.height() / max(1.0, y1 - y0))
    top = area.center().y() - scale * (y1 - y0) / 2
    p.setBrush(Qt.BrushStyle.NoBrush)
    for i, line in enumerate(lines):
        shade = ui.color('teal' if i % 2 == 0 else 'slate')
        p.setPen(QtGui.QPen(shade, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        # Steps below two pixels only make the line look rough.
        path, last = QtGui.QPainterPath(), None
        for k, (x, y) in enumerate(line):
            at = QtCore.QPointF(area.left() + scale * (x - x0), top + scale * (y1 - y))
            if last is None:
                path.moveTo(at)
            elif (at - last).manhattanLength() < 2 and k < len(line) - 1:
                continue
            else:
                path.lineTo(at)
            last = at
        p.drawPath(path)


class FlightTable(QtWidgets.QTableView):
    """List of the flights found. A click or the space bar ticks a row."""

    ticked = Signal()

    def __init__(self):
        super().__init__()
        self.flights = FlightModel(self)
        self.setModel(self.flights)
        self.setItemDelegate(FlightPainter(self))
        self.setAccessibleName('航测架次')
        self.setShowGrid(False)
        self.setMouseTracking(True)
        self.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.NoSelection)
        self.setHorizontalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setVerticalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setTabKeyNavigation(False)
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(LOW)
        self.verticalHeader().setMinimumSectionSize(LOW)
        head = self.horizontalHeader()
        head.setSectionsClickable(False)
        head.setHighlightSections(False)
        head.setMinimumSectionSize(40)
        head.setFixedHeight(34)
        for column, width in enumerate(WIDTHS):
            if width:
                head.setSectionResizeMode(column, QtWidgets.QHeaderView.ResizeMode.Fixed)
                self.setColumnWidth(column, width)
        head.setSectionResizeMode(STATE, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.all = QtWidgets.QCheckBox(head)
        self.all.setAccessibleName('全选')
        self.all.setToolTip('全选或全不选')
        self.all.move(16, 8)
        self.all.clicked.connect(self._tick_all)
        self.hovered = -1
        self.flights.ticked.connect(self._ticked)

    def show_flights(self, rows, problems):
        self.clearSpans()
        self.flights.show(rows, problems)
        for i in range(len(problems)):
            self.setSpan(len(rows) + i, TRACK, 1, STATE - TRACK)
        self._fit_rows()
        self._ticked()

    def _fit_rows(self):
        """Use free height for the flights, so that their track maps are easy to read."""
        rows, others = len(self.flights.rows), len(self.flights.problems)
        if rows:
            height = min(HIGH, max(LOW, (self.viewport().height() - LOW * others) // rows))
            for i in range(rows):
                self.setRowHeight(i, height)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_rows()

    def _ticked(self):
        n, total = len(self.flights.chosen), len(self.flights.rows)
        state = (
            Qt.CheckState.Unchecked
            if not n
            else Qt.CheckState.Checked
            if n == total
            else Qt.CheckState.PartiallyChecked
        )
        self.all.setCheckState(state)
        self.all.setEnabled(bool(total))
        self.ticked.emit()

    def _tick_all(self):
        self.flights.tick_all(len(self.flights.chosen) < len(self.flights.rows))

    def mouseMoveEvent(self, event):
        row = self.rowAt(int(event.position().y()))
        usable = 0 <= row < len(self.flights.rows)
        self.viewport().setCursor(Qt.CursorShape.PointingHandCursor if usable else Qt.CursorShape.ArrowCursor)
        self._hover(row)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._hover(-1)
        super().leaveEvent(event)

    def _hover(self, row):
        if row != self.hovered:
            self.hovered = row
            self.viewport().update()

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self.flights.toggle(self.rowAt(int(event.position().y())))

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Space:
            self.flights.toggle(self.currentIndex().row())
        elif event.matches(QtGui.QKeySequence.StandardKey.SelectAll):
            self.flights.tick_all(True)
        else:
            super().keyPressEvent(event)

    def currentChanged(self, current, previous):
        super().currentChanged(current, previous)
        self.viewport().update()


# ---------------------------------------------------------------- progress


class StageBar(QtWidgets.QWidget):
    """The stages of a job side by side, each filled as far as it has come, with the time it took."""

    def __init__(self):
        super().__init__()
        self.setFixedHeight(58)
        self.segments = []

    def show_job(self, shares, record, elapsed):
        """`shares` maps stages to their usual share of the time, `record` is the progress record."""
        state, step, overall = record.get('state'), record.get('step'), record.get('fraction', 0.0)
        starts = record.get('stages', {})
        names = list(shares)
        self.segments = []
        before = 0.0
        for i, name in enumerate(names):
            share = shares[name]
            began = 0.0 if i == 0 else starts.get(name)
            ended = next((starts[n] for n in names[i + 1 :] if n in starts), None)
            if state == 'completed' or (began is not None and ended is not None):
                look, fill = 'done', 1.0
                took = (ended if ended is not None else elapsed) - began if began is not None else None
            elif name == step and state in ('failed', 'cancelled'):
                look, fill, took = state, max(0.04, (overall - before) / share), None
            elif name == step:
                look, fill = 'active', (overall - before) / share
                took = elapsed - began if began is not None else None
            else:
                look, fill, took = 'waiting', 0.0, None
            if not starts:
                took = None
            text = duration(took) if took is not None else '停在这里' if look in ('failed', 'cancelled') else ''
            self.segments.append((STEPS[name], share, look, min(1.0, max(0.0, fill)), text))
            before += share
        self.setAccessibleName('，'.join(f'{n} {t}' for n, _, look, _, t in self.segments if look != 'waiting'))
        self.update()

    def paintEvent(self, event):
        if not self.segments:
            return
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        gap, least = 4, 78
        # Widths follow the time that the stages usually take, but every name must fit.
        free = self.width() - gap * (len(self.segments) - 1) - least * len(self.segments)
        x = 0.0
        colors = dict(done='teal', active='teal', failed='red', cancelled='faint')
        for name, share, look, fill, text in self.segments:
            width = least + max(0, free) * share
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QtGui.QColor('#DCE8E9'))
            p.drawRoundedRect(QtCore.QRectF(x, 2, width, 8), 2, 2)
            if fill:
                p.setBrush(ui.color(colors[look]))
                p.drawRoundedRect(QtCore.QRectF(x, 2, max(3.0, width * fill), 8), 2, 2)
            font = QtGui.QFont(self.font())
            font.setPixelSize(13)
            font.setBold(look in ('active', 'failed', 'cancelled'))
            p.setFont(font)
            p.setPen(ui.color(dict(waiting='faint', failed='red').get(look, 'ink')))
            p.drawText(
                QtCore.QRectF(x, 16, width, 20), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, name
            )
            font.setPixelSize(12)
            font.setBold(False)
            p.setFont(font)
            p.setPen(ui.color('red' if look == 'failed' else 'soft'))
            p.drawText(
                QtCore.QRectF(x, 36, width, 18), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text
            )
            x += width + gap
        p.end()


class ThinBar(QtWidgets.QWidget):
    """A plain progress line for the main page."""

    def __init__(self):
        super().__init__()
        self.setFixedHeight(4)
        self.fraction = 0.0

    def set_fraction(self, fraction):
        self.fraction = fraction
        self.update()

    def paintEvent(self, event):
        p = QtGui.QPainter(self)
        p.fillRect(self.rect(), QtGui.QColor('#DCE8E9'))
        p.fillRect(QtCore.QRectF(0, 0, self.width() * self.fraction, self.height()), ui.color('teal'))
        p.end()


def remaining_text(fraction, elapsed):
    """An estimate from the time used so far, once it means something."""
    if fraction < 0.05 or elapsed < 15 or fraction >= 1:
        return ''
    return '预计还需' + about(elapsed * (1 - fraction) / fraction)


# ---------------------------------------------------------------- jobs


class JobPainter(QtWidgets.QStyledItemDelegate):
    """Two lines per job: what was processed, then its state and time."""

    COLORS = dict(running='teal', queued='teal', stopping='amber', completed='soft', failed='red', cancelled='faint')

    def paint(self, p, option, index):
        job = index.data(Role.UserRole)
        rect = option.rect
        p.save()
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        if option.state & QtWidgets.QStyle.StateFlag.State_Selected:
            p.fillRect(rect, ui.color('mist'))
            p.fillRect(QtCore.QRect(rect.left(), rect.top(), 3, rect.height()), ui.color('teal'))
        elif option.state & QtWidgets.QStyle.StateFlag.State_MouseOver:
            p.fillRect(rect, QtGui.QColor('#F3F9F8'))
        p.setPen(ui.color('line'))
        p.drawLine(rect.left() + 16, rect.bottom(), rect.right(), rect.bottom())
        inner = rect.adjusted(16, 9, -14, -10)
        font = QtGui.QFont(option.font)
        font.setPixelSize(14)
        font.setWeight(QtGui.QFont.Weight.DemiBold)
        p.setFont(font)
        p.setPen(ui.color('ink'))
        flags = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        width = inner.width()
        title = QtGui.QFontMetrics(font).elidedText(job['title'], Qt.TextElideMode.ElideRight, width)
        p.drawText(inner, flags, title)
        font.setPixelSize(12)
        font.setWeight(QtGui.QFont.Weight.Normal)
        p.setFont(font)
        metrics = QtGui.QFontMetrics(font)
        low = Qt.AlignmentFlag.AlignBottom
        p.setPen(ui.color('faint'))
        p.drawText(inner, low | Qt.AlignmentFlag.AlignRight, job['time'])
        p.setPen(ui.color(self.COLORS.get(job['state'], 'soft')))
        room = width - metrics.horizontalAdvance(job['time']) - 8
        p.drawText(
            inner, low | Qt.AlignmentFlag.AlignLeft, metrics.elidedText(job['note'], Qt.TextElideMode.ElideRight, room)
        )
        p.restore()

    def sizeHint(self, option, index):
        return QtCore.QSize(100, 62)


class LogColors(QtGui.QSyntaxHighlighter):
    """Times in grey, problems in red."""

    WORDS = ('Traceback', 'Error', '失败', '未能', '不足', '中断')

    def highlightBlock(self, text):
        if any(w in text for w in self.WORDS):
            style = QtGui.QTextCharFormat()
            style.setForeground(ui.color('red'))
            self.setFormat(0, len(text), style)
        elif text[2:3] == ':' and text[5:6] == ':':
            style = QtGui.QTextCharFormat()
            style.setForeground(ui.color('faint'))
            self.setFormat(0, 8, style)


# ---------------------------------------------------------------- dialogs


class Dialog(QtWidgets.QDialog):
    """A message in the style of the window. The buttons say what they do."""

    def __init__(self, parent, title, text='', details='', accept='知道了', reject='', danger=False):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(440)
        self.body = ui.stack(self, margins=(24, 20, 24, 18), gap=12)
        self.body.addWidget(ui.label(title, 'title'))
        if text:
            note = ui.label(text, 'body', True)
            note.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.body.addWidget(note)
        if details:
            view = QtWidgets.QPlainTextEdit(details)
            view.setReadOnly(True)
            view.setMinimumSize(620, 320)
            self.body.addWidget(view, 1)
        self.body.addSpacing(4)
        self.line = ui.stack(vertical=False, gap=8)
        if details:
            copy = ui.button('复制内容', symbol='copy')
            copy.clicked.connect(lambda: QtWidgets.QApplication.clipboard().setText(details))
            self.line.addWidget(copy)
        self.line.addStretch(1)
        if reject:
            self.line.addWidget(ui.button(reject, action=self.reject))
        self.main = ui.button(accept, 'dangerPrimary' if danger else 'plain', action=self.accept)
        self.main.setDefault(not danger)
        self.line.addWidget(self.main)
        self.body.addLayout(self.line)


def tell(parent, title, text='', details=''):
    Dialog(parent, title, text, details).exec()


def ask(parent, title, text, accept, reject='取消', danger=False):
    """True if the user chose the action named `accept`."""
    return Dialog(parent, title, text, '', accept, reject, danger).exec() == QtWidgets.QDialog.DialogCode.Accepted


def start_folder(text, fallback):
    """An existing folder to open a file dialog in."""
    path = Path(text) if text else Path(fallback)
    try:
        while path != path.parent and not path.is_dir():
            path = path.parent
        return str(path if path.is_dir() else Path.home())
    except OSError:
        return str(Path.home())
