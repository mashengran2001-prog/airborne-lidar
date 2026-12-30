"""Colours, icons, fonts and small widget factories of the window."""

import sys
from string import Template

from PySide6 import QtCore, QtGui, QtSvg, QtWidgets
from PySide6.QtCore import Qt

from runtime_portable import UI

COLORS = dict(
    navy='#102D3A',  # header
    ink='#18323C',  # text
    soft='#4B6670',  # secondary text
    faint='#6B838C',  # hints
    teal='#087B70',  # the next step, accepted flights
    deep='#06645B',
    mist='#E4F2EF',  # selected rows
    ground='#F2F5F6',
    line='#DBE4E7',
    amber='#9A5412',  # needs attention
    amber_mist='#FBF2E3',
    red='#B23C2C',  # failed
    red_mist='#FBECE9',
    slate='#276780',  # every second flight line
    mint='#7FE3CB',  # on navy
)
FONT = 'Microsoft YaHei UI'
GLYPHS = {
    'folder': '<path d="M3 6a2 2 0 0 1 2-2h5l2 3h7a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><path d="M3 10h18"/>',
    'file': '<path d="M6 3h8l5 5v13H6z M14 3v6h5 M9 13h7 M9 16h5"/>',
    'out': '<path d="M3 12v7a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7 M12 3v13 M7 11l5 5 5-5"/>',
    'pos': '<path d="M20 10c0 5-8 12-8 12S4 15 4 10a8 8 0 0 1 16 0z"/><circle cx="12" cy="10" r="2.8"/>',
    'check': '<path stroke-width="2.6" d="m5 12 5 5L20 6"/>',
    'cross': '<path stroke-width="2.4" d="M6 6l12 12M18 6 6 18"/>',
    'scan': '<path d="M3 9V5a2 2 0 0 1 2-2h4 M15 3h4a2 2 0 0 1 2 2v4 M21 15v4a2 2 0 0 1-2 2h-4 M9 21H5a2 2 0 0 1-2-2v-4 M3 12h18"/>',
    'alert': '<path d="M12 4 2 21h20z M12 10v4.5 M12 17.6h.05"/>',
    'go': '<path fill="currentColor" stroke="none" d="M6 4a1 1 0 0 1 1.5-.87l13 8a1 1 0 0 1 0 1.74l-13 8A1 1 0 0 1 6 20Z"/>',
    'layers': '<path d="m3 8 9-5 9 5-9 5zM3 12l9 5 9-5 M3 16l9 5 9-5"/>',
    'cube': '<path d="m12 2 9 5v10l-9 5-9-5V7z M3 7l9 5 9-5 M12 12v10"/>',
    'restore': '<path d="M3 4v6h6 M3 10a9 9 0 1 1 2 8"/>',
    'stop': '<rect x="6" y="6" width="12" height="12" rx="1.5"/>',
    'copy': '<path d="M9 8h10a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1H9a1 1 0 0 1-1-1V9a1 1 0 0 1 1-1z M16 8V4a1 1 0 0 0-1-1H5a1 1 0 0 0-1 1v11a1 1 0 0 0 1 1h3"/>',
    'disk': '<path d="M4 13 7 5h10l3 8v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1z M4 13h16 M16.5 16h.05"/>',
}
MARK = '''<svg width="128" height="128" viewBox="0 0 128 128" xmlns="http://www.w3.org/2000/svg">
<rect x="1" y="1" width="126" height="126" rx="32" fill="#0C877A"/>
<path d="M18 78 64 54 110 78 64 102Z" fill="#076057"/>
<path fill="none" stroke-linecap="round" stroke-linejoin="round" stroke="#78E5CA" stroke-width="5" d="M18 84 64 108 110 84 M18 70 64 94 110 70"/>
<path fill="#F4FFFC" d="M24 62 55 22 43 55ZM104 62 73 22 85 55Z"/>
<circle cx="64" cy="26" r="8" fill="#F4FFFC"/>
<g fill="#C5FFF0"><circle cx="64" cy="49" r="4"/><circle cx="52" cy="61" r="4"/><circle cx="76" cy="61" r="4"/><circle cx="38" cy="70" r="4"/><circle cx="64" cy="72" r="5"/><circle cx="90" cy="70" r="4"/></g></svg>'''


def color(name):
    return QtGui.QColor(COLORS[name])


def svg(name, shade):
    if name == 'logo':
        return MARK
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" '
        f'stroke="{shade}" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round">'
        + GLYPHS[name].replace('currentColor', shade)
        + '</svg>'
    )


def pixmap(name, shade='teal', size=18):
    scale = 3
    image = QtGui.QPixmap(size * scale, size * scale)
    image.fill(Qt.transparent)
    painter = QtGui.QPainter(image)
    QtSvg.QSvgRenderer(QtCore.QByteArray(svg(name, COLORS.get(shade, shade)).encode())).render(painter)
    painter.end()
    image.setDevicePixelRatio(scale)
    return image


def icon(name, shade='teal', size=18, disabled='#9FB1B7'):
    result = QtGui.QIcon(pixmap(name, shade, size))
    result.addPixmap(pixmap(name, disabled, size), QtGui.QIcon.Mode.Disabled)
    return result


def stack(parent=None, vertical=True, margins=(0, 0, 0, 0), gap=0):
    """A box layout with explicit margins, on `parent` if given."""
    kind = QtWidgets.QVBoxLayout if vertical else QtWidgets.QHBoxLayout
    result = kind(parent) if parent is not None else kind()
    result.setContentsMargins(*margins)
    result.setSpacing(gap)
    return result


def row(gap=8, margins=(0, 0, 0, 0)):
    """A widget with a horizontal layout."""
    holder = QtWidgets.QWidget()
    return holder, stack(holder, False, margins, gap)


def band(name):
    """A full-width section of a page. Its look comes from the style sheet."""
    frame = QtWidgets.QFrame()
    frame.setObjectName(name)
    return frame


def label(text='', kind='body', wrap=False):
    result = QtWidgets.QLabel(text)
    result.setObjectName(kind)
    result.setWordWrap(wrap)
    result.setTextFormat(Qt.TextFormat.PlainText)
    return result


def restyle(widget, kind):
    """Give a widget another style sheet class."""
    if widget.objectName() != kind:
        widget.setObjectName(kind)
        widget.style().unpolish(widget)
        widget.style().polish(widget)


def button(text, kind='plain', symbol=None, action=None, tip=''):
    result = QtWidgets.QPushButton(' ' + text if symbol else text)
    result.setAccessibleName(text)
    result.setObjectName(kind)
    result.setCursor(Qt.CursorShape.PointingHandCursor)
    # Only the keyboard moves the focus to a button, so a mouse click leaves no ring behind.
    result.setFocusPolicy(Qt.FocusPolicy.TabFocus)
    result.setAutoDefault(False)
    if symbol:
        set_icon(result, symbol)
    if action:
        result.clicked.connect(lambda _=False: action())
    if tip:
        result.setToolTip(tip)
    return result


def set_icon(target, symbol):
    shade, off = (
        ('#FFFFFF', '#FFFFFF') if target.objectName() in ('primary', 'action', 'onNavy') else ('teal', '#9FB1B7')
    )
    target.setIcon(icon(symbol, shade, disabled=off))
    target.setIconSize(QtCore.QSize(16, 16))


def configure():
    """Create the application with the style of this program, also on systems in dark mode."""
    QtWidgets.QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    app.setApplicationName('机载激光点云处理')
    app.setStyle('Fusion')
    # The style sheet has fixed light colours. A dark system palette would put dark text on dark dialogs.
    app.styleHints().setColorScheme(Qt.ColorScheme.Light)
    palette = QtGui.QPalette(color('ground'))
    role = QtGui.QPalette.ColorRole
    for part, shade in (
        (role.Base, '#FFFFFF'),
        (role.Window, COLORS['ground']),
        (role.Text, COLORS['ink']),
        (role.WindowText, COLORS['ink']),
        (role.ButtonText, COLORS['ink']),
        (role.PlaceholderText, '#8499A0'),
        (role.Highlight, COLORS['teal']),
        (role.HighlightedText, '#FFFFFF'),
        (role.ToolTipBase, COLORS['navy']),
        (role.ToolTipText, '#FFFFFF'),
    ):
        palette.setColor(part, QtGui.QColor(shade))
    app.setPalette(palette)
    font = QtGui.QFont(FONT)
    font.setPixelSize(14)
    app.setFont(font)
    symbol = QtGui.QIcon()
    for size in (16, 24, 32, 48, 96, 128):
        symbol.addPixmap(pixmap('logo', size=size))
    app.setWindowIcon(symbol)
    sheet = Template((UI / 'window.qss').read_text(encoding='utf-8'))
    app.setStyleSheet(sheet.substitute(COLORS, assets=UI.as_posix()))
    return app
