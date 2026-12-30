"""Widget kit for the workstation's native Windows path chooser."""

from pathlib import Path
import os
import sys
import ctypes
from PySide6 import QtCore as C, QtGui as G, QtWidgets as W, QtSvg
from PySide6.QtCore import Qt
from project_ui import UI, HOME, STATE, KNOWN, DEFAULTS, clean

INK = '#152e3b'
TEAL = '#087b70'
MUTED = '#67808b'
GLYPH = {
    'folder': '<path d="M3 6a2 2 0 0 1 2-2h5l2 3h7a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><path d="M3 10h18"/>',
    'file': '<path d="M6 3h8l5 5v13H6z M14 3v6h5 M9 13h7 M9 16h5"/>',
    'out': '<path d="M3 12v7a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7 M12 3v13 M7 11l5 5 5-5"/>',
    'pos': '<path d="M20 10c0 5-8 12-8 12S4 15 4 10a8 8 0 0 1 16 0z"/><circle cx="12" cy="10" r="2.8"/>',
    'check': '<path stroke-width="2.8" d="m5 12 5 5L20 6"/>',
    'down': '<path stroke-width="2.2" d="m6 9 6 6 6-6"/>',
    'arrow': '<path d="M4 12h15m-6-6 6 6-6 6"/>',
    'back': '<path d="M20 12H4m6-6-6 6 6 6"/>',
    'history': '<path d="M3 5v5h5 M3.5 10a9 9 0 1 1 1.5 7 M12 7v5l4 2"/>',
    'scan': '<path d="M3 9V5a2 2 0 0 1 2-2h4 M15 3h4a2 2 0 0 1 2 2v4 M21 15v4a2 2 0 0 1-2 2h-4 M9 21H5a2 2 0 0 1-2-2v-4 M3 12h18"/>',
    'plane': '<path d="m3 9 7 1 1-6q1-3 2 0l1 6 7-1v3l-7 2-1 4 3 2v1l-4-1-4 1v-1l3-2-1-4-7-2z"/>',
    'alert': '<path d="M12 4 2 21h20z M12 10v4 M12 17h.05"/>',
    'list': '<path d="M8 6h13M8 12h13M8 18h13M3 6h.6M3 12h.6M3 18h.6"/>',
    'go': '<path fill="currentColor" stroke="none" d="M6 4a1 1 0 0 1 1.5-.87l13 8a1 1 0 0 1 0 1.74l-13 8A1 1 0 0 1 6 20Z"/>',
    'layers': '<path d="m3 8 9-5 9 5-9 5zM3 12l9 5 9-5 M3 16l9 5 9-5"/>',
    'cube': '<path d="m12 2 9 5v10l-9 5-9-5V7z M3 7l9 5 9-5 M12 12v10"/>',
    'info': '<circle cx="12" cy="12" r="9"/><path d="M12 11v6 M12 7h.01"/>',
    'open': '<path d="M13 3h8v8 M21 3l-10 10 M9 5H5a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4"/>',
    'close': '<path d="M6 6l12 12M18 6 6 18"/>',
    'restore': '<path d="M3 4v6h6 M3 10a9 9 0 1 1 2 8"/>',
    'data': '<path d="M4 7 12 3l8 4v10l-8 4-8-4zM4 7l8 4 8-4M12 11v10M8 5l8 4v4"/>',
    'settings': '<path d="M3 6h18M3 18h18M3 12h18"/><circle cx="9" cy="6" r="2.2" fill="white"/><circle cx="15" cy="12" r="2.2" fill="white"/><circle cx="8" cy="18" r="2.2" fill="white"/>',
}
MARK = '''<svg width="128" height="128" viewBox="0 0 128 128" xmlns="http://www.w3.org/2000/svg">
<rect x="1" y="1" width="126" height="126" rx="32" fill="#0C877A"/>
<path d="M18 78 64 54 110 78 64 102Z" fill="#076057"/>
<path fill="none" stroke-linecap="round" stroke-linejoin="round" stroke="#78E5CA" stroke-width="5" d="M18 84 64 108 110 84 M18 70 64 94 110 70"/>
<path fill="#F4FFFC" d="M24 62 55 22 43 55ZM104 62 73 22 85 55Z"/>
<circle cx="64" cy="26" r="8" fill="#F4FFFC"/>
<g fill="#C5FFF0"><circle cx="64" cy="49" r="4"/><circle cx="52" cy="61" r="4"/><circle cx="76" cy="61" r="4"/><circle cx="38" cy="70" r="4"/><circle cx="64" cy="72" r="5"/><circle cx="90" cy="70" r="4"/></g></svg>'''


def svg(k, color):
    if k == 'logo':
        return MARK
    body = GLYPH[k].replace('currentColor', color)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="'
        + color
        + '" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round">'
        + body
        + '</svg>'
    )


def pix(k, color=TEAL, size=18):
    scale = 3
    img = G.QPixmap(size * scale, size * scale)
    img.fill(Qt.transparent)
    painter = G.QPainter(img)
    QtSvg.QSvgRenderer(C.QByteArray(svg(k, color).encode())).render(painter)
    painter.end()
    img.setDevicePixelRatio(scale)
    return img


def icon(k, color=TEAL, size=18):
    return G.QIcon(pix(k, color, size))


def layout(parent, vertical=True, margins=(0, 0, 0, 0), gap=0):
    t = W.QVBoxLayout(parent) if vertical else W.QHBoxLayout(parent)
    t.setContentsMargins(*margins)
    t.setSpacing(gap)
    return t


def block(parent=None, name=''):
    x = W.QFrame(parent)
    x.setObjectName(name)
    return x


def label(txt='', kind='', wrap=False):
    t = W.QLabel(txt)
    t.setObjectName(kind)
    t.setWordWrap(wrap)
    t.setTextFormat(Qt.PlainText)
    return t


def btn(text, kind='', symbol=None, action=None):
    b = W.QPushButton(text)
    b.setObjectName(kind)
    b.setCursor(Qt.PointingHandCursor)
    b.setAutoDefault(False)
    if symbol:
        b.setIcon(icon(symbol, '#ffffff' if kind in ('go', 'topBtn', 'topActive') else TEAL))
        b.setIconSize(C.QSize(17, 17))
    if action:
        b.clicked.connect(action)
    return b


def section(title, symbol):
    bar = W.QWidget()
    row = layout(bar, False, gap=9)
    mark = label()
    mark.setPixmap(pix(symbol, TEAL, 20))
    row.addWidget(mark)
    row.addWidget(label(title, 'heading'))
    row.addStretch(1)
    return bar, row


class Header(W.QFrame):
    def __init__(self):
        super().__init__()
        self.setObjectName('header')
        self.setFixedHeight(84)
        self.photo = G.QPixmap(str(UI / 'terrain.png'))
        r = layout(self, False, (25, 0, 24, 0), 10)
        logo = label()
        logo.setPixmap(pix('logo', size=46))
        r.addWidget(logo)
        r.addSpacing(2)
        stack = W.QWidget()
        stack.setFixedHeight(55)
        s = layout(stack, True, gap=2)
        s.addWidget(label('机载激光点云处理', 'heroTitle'))
        s.addWidget(label('D-LiDAR2000    /    80 米航测    /    离线版 1.0', 'heroSub'))
        r.addWidget(stack)
        r.addStretch(1)
        self.load = btn(' 打开已有成果', 'topBtn', 'folder')
        self.history = btn(' 任务记录', 'topBtn', 'history')
        r.addWidget(self.load)
        r.addWidget(self.history)
        self.history.setMinimumWidth(114)

    def paintEvent(self, ev):
        p = G.QPainter(self)
        p.setRenderHint(G.QPainter.SmoothPixmapTransform)
        p.fillRect(self.rect(), G.QColor('#102D3A'))
        w = min(575, self.width() - 538)
        if w > 0:
            p.setOpacity(0.86)
            p.drawPixmap(C.QRect((self.width() - w) // 2 - 3, 0, w, self.height()), self.photo)
        p.end()


class Edit(W.QLineEdit):
    dropped = C.Signal(str)

    def __init__(self, key):
        super().__init__()
        self.key = key
        self.setClearButtonEnabled(True)
        self.setAcceptDrops(True)
        self.setObjectName('edit_' + key)
        self.setMinimumWidth(90)
        self.addAction(
            icon(dict(raw='folder', pos='pos', device='file', output='out')[key], '#67838A', 16),
            W.QLineEdit.ActionPosition.LeadingPosition,
        )
        self.setMinimumHeight(42)
        self.textChanged.connect(self.setToolTip)

    def paintEvent(self, event):
        available = self.width() - 64
        if self.hasFocus() or not self.text() or self.fontMetrics().horizontalAdvance(self.text()) <= available:
            super().paintEvent(event)
            return
        opt = W.QStyleOptionFrame()
        self.initStyleOption(opt)
        painter = G.QPainter(self)
        self.style().drawPrimitive(W.QStyle.PE_PanelLineEdit, opt, painter, self)
        painter.setPen(G.QColor('#193945' if self.isEnabled() else '#74868d'))
        painter.drawText(
            C.QRect(34, 0, max(1, available), self.height()),
            Qt.AlignLeft | Qt.AlignVCenter,
            self.fontMetrics().elidedText(self.text(), Qt.ElideMiddle, max(1, available)),
        )
        painter.end()

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dropEvent(self, event):
        if event.mimeData().hasUrls():
            paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
            if len(paths) == 1:
                p = Path(paths[0])
                if self.key in ('raw', 'output') and p.is_file():
                    p = p.parent
                self.dropped.emit(str(p))
                event.acceptProposedAction()
            else:
                event.ignore()
        else:
            super().dropEvent(event)


def configure():
    if hasattr(C.Qt, 'HighDpiScaleFactorRoundingPolicy'):
        W.QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = W.QApplication.instance() or W.QApplication(sys.argv)
    app.setApplicationName('机载激光点云处理')
    app.setStyle('Fusion')
    app.setFont(G.QFont('Microsoft YaHei UI', 10))
    ico = G.QIcon()
    for n in (16, 24, 32, 48, 96, 128):
        ico.addPixmap(pix('logo', size=n))
    app.setWindowIcon(ico)
    app.setStyleSheet((UI / 'window.qss').read_text(encoding='utf-8').replace('__ASSETS__', UI.as_posix()))
    return app


class Track(W.QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumHeight(96)
        self.setSizePolicy(W.QSizePolicy.Expanding, W.QSizePolicy.Expanding)
        self.lines = []
        self.caption = ''
        self.setToolTip('扫描时段的机载固定解，按航带绘制。只用于配套预览。')

    def set_track(self, record):
        self.lines = record.get('track', [])
        self.caption = record.get('name', '')[-5:]
        self.update()

    def paintEvent(self, event):
        if not self.lines:
            return
        p = G.QPainter(self)
        p.setRenderHint(G.QPainter.Antialiasing)
        w, h = self.width(), self.height()
        p.setBrush(G.QColor('#f6f9fa'))
        p.setPen(G.QPen(G.QColor('#e0ebed')))
        p.drawRoundedRect(C.QRectF(0.6, 0.6, w - 1.2, h - 1.2), 8, 8)
        p.setPen(G.QPen(G.QColor('#e4edef'), 0.65))
        for x in range(w // 2 % 18 + 9, w - 5, 18):
            p.drawLine(x, 7, x, h - 7)
        for y in range(h // 2 % 18 + 9, h - 5, 18):
            p.drawLine(7, y, w - 7, y)
        ps = [v for line in self.lines for v in line]
        X, Y = zip(*ps)
        x0, x1, y0, y1 = min(X), max(X), min(Y), max(Y)
        scale = min((w - 143) / max(1, x1 - x0), (h - 23) / max(1, y1 - y0))

        def pt(v):
            return C.QPointF((w + 39) / 2 + scale * (v[0] - (x0 + x1) / 2), h / 2 - scale * (v[1] - (y0 + y1) / 2))

        p.setPen(G.QColor('#506d78'))
        f = G.QFont('Microsoft YaHei UI')
        f.setPixelSize(12)
        p.setFont(f)
        p.drawText(11, 20, '航迹预览')
        p.drawText(11, 38, self.caption)
        p.drawText(w - 24, 20, 'N')
        p.setPen(G.QPen(G.QColor('#416873'), 1.35))
        p.drawLine(w - 20, 25, w - 20, 40)
        p.drawLine(w - 20, 25, w - 23, 31)
        p.drawLine(w - 20, 25, w - 17, 31)
        for i, path in enumerate(self.lines):
            pen = G.QPen(
                G.QColor('#158b7c' if i % 2 == 0 else '#276780'), 1.65, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin
            )
            p.setPen(pen)
            p.drawPolyline(G.QPolygonF([pt(v) for v in path]))
        p.setPen(G.QPen(G.QColor('white'), 1.2))
        p.setBrush(G.QColor('#f69d45'))
        p.drawEllipse(pt(ps[0]), 3.7, 3.7)
        p.end()
