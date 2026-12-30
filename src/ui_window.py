"""The main window: header, the two pages and what connects them."""

import sys
import threading
import traceback
from pathlib import Path

from PySide6 import QtCore, QtGui, QtWidgets
from PySide6.QtCore import Qt

import jobs
import results
import storage
import ui_theme as ui
import winapi
from background import Background
from problems import explain
from runtime_portable import MISSING_WORKSPACE, PROJECT, STATE
from store import now
from ui_jobs import JobsPage
from ui_prepare import PreparePage
from ui_storage import StorageDialog
from ui_widgets import Dialog, Header, dropped_path, start_folder, tell

TITLE = '机载激光点云处理'
VIEWABLE = ('.html', '.txt', '.log', '.csv')


class Notice(QtWidgets.QFrame):
    """One line under the header for something that has happened, with the action it calls for."""

    def __init__(self):
        super().__init__()
        line = ui.stack(self, False, (17, 7, 12, 7), 12)
        self.text = ui.label('', 'body', True)
        line.addWidget(self.text, 1)
        self.act = ui.button('')
        self.act.clicked.connect(self._run)
        line.addWidget(self.act)
        self.away = ui.button('关闭', 'link', action=self.hide)
        line.addWidget(self.away)
        self.action = None
        self.hide()

    def show_text(self, text, kind='attention', name='', action=None):
        ui.restyle(self, kind)
        self.text.setText(text)
        self.act.setText(name)
        self.act.setVisible(bool(name))
        self.action = action
        self.show()

    def _run(self):
        self.hide()
        if self.action:
            self.action()


class Window(QtWidgets.QMainWindow):
    def __init__(self, state=STATE, auto_scan=True):
        super().__init__()
        state.mkdir(exist_ok=True, parents=True)
        self.state = state
        self.background = Background(self)
        self.setWindowTitle(TITLE)
        self.setMinimumSize(940, 600)
        screen = QtWidgets.QApplication.primaryScreen().availableGeometry()
        self.resize(min(1180, screen.width() - 40), min(800, screen.height() - 60))
        self.setAcceptDrops(True)

        shell = QtWidgets.QWidget()
        shell.setObjectName('page')
        shell.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setCentralWidget(shell)
        box = ui.stack(shell)
        self.header = Header()
        box.addWidget(self.header)
        self.notice = Notice()
        box.addWidget(self.notice)
        self.pages = QtWidgets.QStackedWidget()
        box.addWidget(self.pages, 1)
        self.prepare = PreparePage(state, self.background)
        self.jobs = JobsPage(state, self.background)
        self.pages.addWidget(self.prepare)
        self.pages.addWidget(self.jobs)
        self.drop = ui.band('drop')
        self.drop.setParent(shell)
        hint = ui.stack(self.drop)
        self.drop_text = ui.label('松开后读取这个文件夹', 'title')
        self.drop_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hint.addWidget(self.drop_text)
        self.drop.hide()

        self.header.tabs.idClicked.connect(self.show_page)
        self.header.open.clicked.connect(self.open_existing)
        self.prepare.start.connect(self.submit)
        self.prepare.watch.connect(self.watch)
        self.jobs.changed.connect(self.job_changed)
        self.jobs.ended.connect(self.job_ended)
        self.jobs.open_result.connect(self.open_path)
        self.jobs.show_storage.connect(self.show_storage)
        shell.setFocus()
        if MISSING_WORKSPACE:
            self.notice.show_text(
                f'存放中间结果的 {MISSING_WORKSPACE} 不可用，暂时改用本机默认位置。接好该磁盘后重新打开软件，即可看到原来的任务记录。'
            )
        if self.jobs.running:
            self.watch()
        elif auto_scan and self.prepare.fields['raw'].value():
            QtCore.QTimer.singleShot(200, self.prepare.scan)

    # ------------------------------------------------------------ pages

    def show_page(self, number):
        self.pages.setCurrentIndex(number)
        self.header.tabs.button(number).setChecked(True)

    def watch(self, folder=None):
        """Show a job, by default the running one."""
        self.jobs.reload(folder or self.jobs.running)
        self.show_page(1)

    # ------------------------------------------------------------ jobs

    def submit(self, settings, selected):
        def work():
            folder = jobs.create_request(self.state, 'run', settings, selected)
            jobs.submit(folder)
            return folder

        self.notice.hide()
        self.background.run('submit', work, self._submitted)

    def _submitted(self, folder, error):
        self.prepare.submitted()
        if error:
            tell(self, '任务没有提交', explain(error))
        else:
            self.watch(folder)

    def job_changed(self, record, request):
        self.prepare.show_job(record, request)
        percent = f"{record.get('fraction', 0):.0%}" if record else ''
        self.header.jobs.setText(f'任务记录 {percent}'.strip())
        self.setWindowTitle(f'{percent} {TITLE}'.strip())

    def job_ended(self, folder, record):
        """Report the outcome on both pages and in the taskbar."""
        self.prepare.check_output()
        if not self.isActiveWindow():
            QtWidgets.QApplication.alert(self)
        if self.pages.currentIndex() == 1 and self.jobs.shown == folder:
            return
        state, message = record.get('state'), record.get('message', '')
        if state == 'completed':
            self.notice.show_text('处理完成。' + message, 'done', '查看结果', lambda: self.watch(folder))
        elif state == 'failed':
            self.notice.show_text('处理没有完成。' + message, 'problem', '查看详情', lambda: self.watch(folder))

    def show_storage(self):
        dialog = StorageDialog(self, self.background, bool(self.jobs.running))
        dialog.moved.connect(self.restart)
        dialog.exec()
        self.jobs.measure_cache()

    def restart(self):
        try:
            storage.restart()
        except OSError as error:
            tell(self, '请手动重新打开软件', explain(error))
        self.close()

    # ------------------------------------------------------------ results

    def open_existing(self):
        first = self.prepare.fields['output'].value()
        folder = QtWidgets.QFileDialog.getExistingDirectory(self, '选择成果文件夹', start_folder(first, PROJECT))
        if not folder:
            return
        found = results.find(folder)
        if not found:
            text = '所选文件夹中没有查看页。请选择名称以“点云_”开头的成果文件夹，或其中某个日期的文件夹。'
            tell(self, '没有找到成果', text)
            return
        self.open_path(found['cloud'] or found['index'], results.scene_of(folder, found['folder']))

    def open_path(self, path, scene=''):
        """Open a folder, or a page or text file in the default program."""

        def work():
            target = Path(path)
            if not path or not target.exists():
                raise FileNotFoundError(2, '找不到文件，成果可能已移动，或所在磁盘未连接', path)
            return target

        def then(target, error):
            if error:
                tell(self, '无法打开', f'{error.strerror or error}\n{path}')
            elif target.is_dir():
                winapi.open_folder(target)
            elif target.suffix.lower() in VIEWABLE:
                url = QtCore.QUrl.fromLocalFile(str(target))
                if scene:
                    url.setFragment(scene)
                if not QtGui.QDesktopServices.openUrl(url):
                    tell(self, '无法打开', f'没有可以打开此文件的程序，请设置默认浏览器\n{path}')

        self.background.run('open', work, then)

    # ------------------------------------------------------------ files dropped on the window

    def dragEnterEvent(self, event):
        path = dropped_path(event)
        if not path or self.jobs.running:
            return
        self.show_page(0)
        self.drop_text.setText('松开后读取这个文件夹' if Path(path).is_dir() else '松开后使用这个文件')
        self.drop.setGeometry(self.centralWidget().rect().adjusted(20, self.header.height() + 16, -20, -16))
        self.drop.raise_()
        self.drop.show()
        event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        self.drop.hide()

    def dropEvent(self, event):
        self.drop.hide()
        path = dropped_path(event)
        if path and self.prepare.accept(path):
            event.acceptProposedAction()
        elif path:
            tell(self, '不能使用这个文件', '请拖入原始数据文件夹，或 .lvx、.imr、.fmnav、.fmcompb、.xml、.fmp 文件。')

    def closeEvent(self, event):
        if self.prepare.submitting:
            # The job is being handed over. This takes a moment.
            event.ignore()
            return
        if self.prepare.report and self.prepare.report['rows']:
            self.prepare.remember()
        if self.prepare.scanner:
            self.prepare.scanner.stop()
        event.accept()


def report_errors(app):
    """Write unexpected errors to window.log and mention each kind once."""
    seen = set()

    def failed(kind, value, trace):
        text = ''.join(traceback.format_exception(kind, value, trace))
        try:
            STATE.mkdir(parents=True, exist_ok=True)
            with (STATE / 'window.log').open('a', encoding='utf8') as stream:
                stream.write(now() + '\n' + text)
        except OSError:
            pass
        where = traceback.extract_tb(trace)[-1:] if trace else []
        key = (kind, str(where))
        # A timer can raise the same error every second. One dialog is enough.
        if key in seen or threading.current_thread() is not threading.main_thread():
            return
        seen.add(key)
        QtCore.QTimer.singleShot(
            0, app, lambda: Dialog(app.activeWindow(), '操作没有完成', explain(value), text).exec()
        )

    sys.excepthook = failed


def main():
    app = ui.configure()
    report_errors(app)
    window = Window()
    window.show()
    return app.exec()
