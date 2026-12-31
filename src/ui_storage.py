"""Dialog for the intermediate results: how much there is, where, and how to get the space back."""

from PySide6 import QtWidgets
from PySide6.QtCore import Signal

import space
import storage
import ui_theme as ui
from runtime_portable import HOME, PROFILE, STATE
from ui_widgets import Dialog, ask


class StorageDialog(Dialog):
    moved = Signal()

    def __init__(self, parent, background, busy):
        super().__init__(
            parent,
            '中间结果',
            '解算过的架次保存在这里，再次处理相同数据时直接复用。清理或更换位置都不影响已经保存的成果。',
            accept='关闭',
        )
        self.background = background
        grid = QtWidgets.QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(1, 1)
        self.size = ui.label('正在统计', 'body')
        for i, (name, value) in enumerate(
            (('位置', ui.label(str(HOME), 'body', True)), ('占用', self.size), ('磁盘可用', ui.label('', 'body')))
        ):
            grid.addWidget(ui.label(name, 'field'), i, 0)
            grid.addWidget(value, i, 1)
        self.room = grid.itemAtPosition(2, 1).widget()
        self.body.insertLayout(2, grid)
        self.note = ui.label('', 'warn', True)
        self.note.setVisible(busy)
        if busy:
            self.note.setText('有任务正在处理，结束后才能清理或更换位置')
        self.body.insertWidget(3, self.note)
        self.clear = ui.button('清理中间结果', action=self._clear)
        self.place = ui.button('更换位置', action=self._move, tip='例如换到空间更大的磁盘')
        self.clear.setEnabled(not busy)
        self.place.setEnabled(not busy)
        # A workspace that is fixed in the local configuration file cannot be changed here.
        self.place.setVisible('workspace' not in PROFILE)
        self.line.insertWidget(0, self.clear)
        self.line.insertWidget(1, self.place)
        self._measure()

    def _measure(self):
        def work():
            engine = STATE / 'engine'
            return space.folder_size(engine) if engine.is_dir() else 0, space.free(HOME)

        self.background.run('storage', work, self._measured)

    def _measured(self, answer, error):
        if error:
            self._fail(str(error))
            return
        size, room = answer
        self.size.setText(space.size_text(size))
        self.room.setText(f'{space.size_text(room)}（{space.disk(HOME)}）')
        self.clear.setEnabled(self.clear.isEnabled() and size > 0)

    def _fail(self, text):
        self.note.setText(text)
        self.note.show()
        self.clear.setEnabled(True)
        self.place.setEnabled(True)

    def _wait(self, text):
        self.note.setText(text)
        self.note.show()
        self.clear.setEnabled(False)
        self.place.setEnabled(False)

    def _clear(self):
        text = '下次处理相同的架次时需要从原始回波重新解算。已保存的成果不受影响。'
        if ask(self, '清理中间结果', text, '清理', danger=True):
            self._wait('正在清理')
            self.background.run('storage-work', storage.clear, self._cleared)

    def _cleared(self, done, error):
        if error or not done:
            self._fail(str(error) if error else '有任务正在处理，结束后才能清理')
            return
        self.note.hide()
        self.place.setEnabled(True)
        self._measure()

    def _move(self):
        selected = QtWidgets.QFileDialog.getExistingDirectory(self, '选择存放中间结果的磁盘或文件夹', str(HOME.anchor))
        if not selected:
            return
        try:
            target = storage.new_workspace(selected)
        except (OSError, ValueError) as error:
            self._fail(str(error))
            return
        text = f'新位置：{target}\n任务记录、设置和配套影像会一起转移，原位置的中间结果会删除。完成后软件自动重新打开。'
        if ask(self, '更换中间结果的位置', text, '更换并重新打开'):
            self._wait('正在转移')
            self.background.run('storage-work', lambda: storage.move(target), self._has_moved)

    def _has_moved(self, _, error):
        if error:
            self._fail(str(error))
            return
        self.accept()
        self.moved.emit()
