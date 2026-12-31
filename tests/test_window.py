"""The window is driven like a user would do it, on Qt's off-screen platform."""

import time

import pytest
from PySide6 import QtCore, QtGui
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

import jobs
import ui_jobs
import ui_text
import ui_theme
import ui_window
from store import load, save


@pytest.fixture(scope='session')
def app():
    return ui_theme.configure()


@pytest.fixture
def window(app, state, monkeypatch):
    opened = []
    monkeypatch.setattr(ui_window.winapi, 'open_folder', lambda p: opened.append(str(p)))
    monkeypatch.setattr(QtGui.QDesktopServices, 'openUrl', lambda url: opened.append(url.toLocalFile()) or True)
    monkeypatch.setattr(ui_jobs, 'ask', lambda *a, **k: True)
    w = ui_window.Window(state, auto_scan=False)
    w.opened = opened
    w.show()
    yield w
    if w.jobs.running:
        jobs.force_stop(w.jobs.running)
    w.close()


def wait(app, condition, limit=60):
    end = time.time() + limit
    while not condition():
        app.processEvents()
        time.sleep(0.01)
        assert time.time() < end, 'the window did not get there in time'


def click(widget):
    QTest.mouseClick(widget, Qt.MouseButton.LeftButton)


def scanned(app, window, folder, output):
    page = window.prepare
    page.put('output', output)
    page.put('raw', folder / 'raw')
    wait(app, lambda: page.report or page.failure)
    return page


def test_first_step_is_to_choose_the_data(window):
    page = window.prepare
    assert page.main.accessibleName() == '选择原始数据' and page.main.isEnabled()
    assert page.source.currentIndex() == 0 and not page.report


def test_dropped_folder_is_scanned_and_inputs_fold_away(app, window, survey_folder, tmp_path):
    page = window.prepare
    page.put('output', tmp_path / 'out')
    assert page.accept(survey_folder / 'raw')
    wait(app, lambda: page.report)
    assert page.source.currentIndex() == 1 and '自动找到' not in page.brief['raw'].text()
    assert page.table.model().rowCount() == 2 and page.main.accessibleName() == '开始处理'
    wait(app, lambda: '成果约' in page.output['text'])
    assert page.main.isEnabled()


def test_dropped_files_go_to_their_field(app, window, survey_folder):
    page = window.prepare
    assert page.accept(survey_folder / 'device.xml') and page.fields['device'].value().endswith('device.xml')
    page.stop_scan()
    assert page.accept(next((survey_folder / 'raw').rglob('*.lvx')))
    assert page.fields['raw'].value().endswith('DATA')
    page.stop_scan()
    assert not page.accept(survey_folder / 'truth.json')


def test_ticks_follow_mouse_and_keyboard(app, window, survey_folder, tmp_path):
    page = scanned(app, window, survey_folder, tmp_path / 'out')
    table = page.table
    click_at = table.visualRect(table.model().index(1, 2)).center()
    QTest.mouseClick(table.viewport(), Qt.MouseButton.LeftButton, pos=click_at)
    assert len(table.flights.chosen) == 1 and table.all.checkState() == Qt.CheckState.PartiallyChecked
    table.setFocus()
    table.setCurrentIndex(table.model().index(0, 0))
    QTest.keyClick(table, Qt.Key.Key_Space)
    assert not table.flights.chosen and not page.main.isEnabled()
    click(table.all)
    assert len(table.flights.chosen) == 2 and page.main.isEnabled()


def test_problem_is_shown_in_the_table(app, window, raw_copy, tmp_path):
    next((raw_copy / 'raw').rglob('*.imr')).unlink()
    page = scanned(app, window, raw_copy, tmp_path / 'out')
    model = page.table.model()
    texts = [model.data(model.index(1, c)) for c in range(model.columnCount())]
    assert 'IMR' in ''.join(texts) and texts[-1] == '不可用' and '1 个不可用' in page.count.text()


def test_missing_folder_is_reported_at_its_field(app, window, tmp_path):
    page = window.prepare
    page.fields['raw'].set_value(str(tmp_path / 'nothing'))
    page.scan()
    wait(app, lambda: page.failure)
    assert '不存在' in page.fields['raw'].note.text() and page.main.accessibleName() == '重新扫描'


def test_scan_can_be_abandoned(app, window, survey_folder):
    page = window.prepare
    page.fields['raw'].set_value(str(survey_folder / 'raw'))
    page.scan()
    assert page.scanner and not page.main.isEnabled()
    click(page.abort)
    assert not page.scanner and page.main.accessibleName() == '扫描架次'
    QTest.qWait(300)
    assert not page.report


def test_bad_output_folder_blocks_the_start(app, window, survey_folder, tmp_path):
    page = scanned(app, window, survey_folder, survey_folder / 'raw' / 'out')
    wait(app, lambda: page.output['problem'])
    assert not page.main.isEnabled() and '原始数据' in page.sub.text()
    page.put('output', tmp_path / 'out')
    wait(app, lambda: page.output['text'])
    assert page.main.isEnabled()


def test_stop_retry_and_open(app, window, survey_folder, tmp_path):
    """One complete round: start, watch from both pages, stop, start again, finish and open the result."""
    page, board = scanned(app, window, survey_folder, tmp_path / 'out'), window.jobs
    click(page.main)
    wait(app, lambda: board.running)
    assert window.pages.currentIndex() == 1
    wait(app, lambda: board.running and board.record(board.running).get('fraction', 0) > 0.1)
    window.show_page(0)
    wait(app, lambda: '已完成' in page.lead.text())
    assert page.main.accessibleName() == '查看进度' and not page.options.isEnabled()
    click(page.main)
    assert board.stop.isVisible() and '%' in window.windowTitle()
    click(board.stop)
    wait(app, lambda: not board.running, 20)
    assert '已停止' in board.state_text.text() and board.again.isEnabled() and not list(tmp_path.glob('out/*'))

    click(board.again)
    wait(app, lambda: board.running)
    window.show_page(0)
    wait(app, lambda: not board.running, 120)
    assert window.notice.isVisible() and '处理完成' in window.notice.text.text()
    click(window.notice.act)
    assert window.pages.currentIndex() == 1 and board.links.isVisible() and board.figure_grid.count() >= 6
    for button in (board.open_folder, board.open_map, board.open_cloud):
        count = len(window.opened)
        click(button)
        wait(app, lambda n=count: len(window.opened) > n)
    assert window.opened[2].endswith('cloud.html')
    assert '已通过回读核验' in board.log.toPlainText()


def finished_job(state, name, **progress):
    folder = state / 'tasks' / name
    request = dict(id=name, action='run', created='2026-07-20T10:00:00', selected={'20260715-093000_00011': 'x'})
    save(folder / 'request.json', dict(request, settings=dict(mode='smooth', raw='a', output='b')))
    record = dict(state='failed', step='build', fraction=0.5, message='D: 空间不足', stages={'solve': 1, 'build': 60})
    save(folder / 'progress.json', dict(record, elapsed_s=100, **progress))
    return folder


def test_reason_of_a_failure_is_in_the_window(app, window, state):
    folder = finished_job(state, '20260720-100000-0123abcd')
    window.watch(folder)
    board = window.jobs
    assert board.problem.isVisible() and '空间不足' in board.reason.text() and board.again.isVisible()
    window.show_page(0)
    window.job_ended(folder, load(folder / 'progress.json'))
    assert window.notice.isVisible() and '空间不足' in window.notice.text.text()


def test_many_jobs_are_read_only_once(app, window, state, monkeypatch):
    for i in range(30):
        finished_job(state, f'202607{i % 28 + 1:02d}-100000-{i:08x}')
    window.jobs.reload()
    reads = []
    real = jobs.status
    monkeypatch.setattr(jobs, 'status', lambda folder: reads.append(folder) or real(folder))
    window.jobs.reload()
    window.prepare.refresh()
    assert len(window.jobs.folders) == 30 and not reads


def test_repeated_error_opens_one_dialog(app, window, monkeypatch):
    shown = []
    monkeypatch.setattr(ui_window.Dialog, 'exec', lambda self: shown.append(self.windowTitle()))
    monkeypatch.setattr(ui_window.sys, 'excepthook', None)
    ui_window.report_errors(app)
    for _ in range(5):
        try:
            raise KeyError('cells')
        except KeyError as error:
            ui_window.sys.excepthook(type(error), error, error.__traceback__)
    app.processEvents()
    app.processEvents()
    assert shown == ['操作没有完成']


def test_preferences_survive_a_restart(app, window, state, survey_folder, tmp_path):
    page = scanned(app, window, survey_folder, tmp_path / 'out')
    page.single.setChecked(True)
    window.close()
    again = ui_window.Window(state, auto_scan=False)
    values = again.prepare.settings()
    assert values['raw'] == str(survey_folder / 'raw') and values['mode'] == 'raw'
    again.close()


@pytest.mark.parametrize('size', [(940, 600), (1180, 800), (1800, 1000)])
def test_nothing_is_cut_off(app, window, survey_folder, tmp_path, size):
    page = scanned(app, window, survey_folder, tmp_path / 'out')
    window.resize(*size)
    app.processEvents()
    for widget in (page.main, page.fields['output'], page.reuse, page.rescan, window.header.open):
        corner = widget.mapTo(window, QtCore.QPoint(widget.width(), widget.height()))
        assert corner.x() <= size[0] and corner.y() <= size[1] and widget.width() >= widget.minimumSizeHint().width()
    assert page.view.height() > 150


def test_words_for_times():
    assert ui_text.duration(59.6) == '1 分 00 秒' and ui_text.duration(3725) == '1 小时 02 分'
    assert ui_text.about(20) == '不到 1 分钟' and ui_text.about(4200) == '约 1 小时 10 分'
    names = ['20260715-093000_00011', '20260715-103000_00012', '20260716-083000_00013']
    assert ui_text.flights_text(names) == '2026-07-15 00011、00012；2026-07-16 00013'
    assert ui_text.job_title(dict(selected=names)) == '2026-07-15 至 07-16，3 架次'


def test_orphaned_history_releases_the_window(app, window, state):
    # A damaged worker record must not leave the start button following an old job.
    folder = finished_job(state, '20260720-100000-0123abcd')
    save(folder / 'progress.json', {'state': 'running', 'fraction': 0.3})
    save(folder / 'status.json', [])
    window.jobs.reload(folder)
    app.processEvents()
    assert window.jobs.running is None
    assert window.jobs.record(folder)['state'] == 'failed'
    assert window.jobs.again.isEnabled()
    assert window.jobs.stop.isHidden()
