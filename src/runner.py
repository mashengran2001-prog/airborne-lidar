"""A single scan or processing request. Never runs a directory watcher."""

import os

# The numerical libraries read these when they are first imported. The program shares work between its own
# threads, so each library call keeps to one processor.
for name in ('OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'OMP_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[name] = '1'

import winapi
from jobs import checked_output
from progress import Reporter
from store import load, save


class Batch:
    def __init__(self, folder):
        self.folder = folder
        self.state = folder.parent.parent
        self.req = load(folder / 'request.json', {})
        self.settings = self.req.get('settings', {})
        kind = 'scan' if self.req.get('action') == 'scan' else self.settings.get('mode', 'smooth')
        if kind not in ('scan', 'raw', 'smooth'):
            raise ValueError('请选择处理方式')
        self.log = Reporter(folder, kind)

    def run(self):
        req, log = self.req, self.log
        if (self.folder / 'progress.json').exists():
            raise ValueError('同一任务不可重复启动')
        if req.get('id') != self.folder.name or req.get('action') not in ('scan', 'run'):
            raise ValueError('任务信息不完整，请重新选择路径')
        winapi.quiet_worker()
        log('正在扫描原始数据')
        from pairing import scan

        only = set(req['selected']) if req['action'] == 'run' else None
        report, flights = scan(self.settings, log, only)
        save(self.folder / 'scan.json', report)
        if req['action'] == 'scan':
            log.finish(f'找到 {len(flights)} 个可处理架次', 'completed')
            return
        if not only or {x['name']: x['token'] for x in report['rows']} != req['selected']:
            detail = '  '.join(report['issues'][:2])
            raise ValueError('所选架次或输入文件已有变化，请重新扫描。' + detail)
        # The scan has resolved the paths and found the calibration file if none was selected.
        self.settings.update(raw=report['raw'], device=report['device'])
        root = checked_output(self.settings)
        # The process of a job that has just ended can hold the lock for another moment.
        with winapi.single_instance(self.state / 'processor.lock', wait=5) as acquired:
            if not acquired:
                raise RuntimeError('已有点云任务正在运行，请在任务记录中查看进度')
            winapi.keep_awake()
            import production

            log('配套完成，开始处理', step='solve', total=len(flights))
            result = production.execute(self, flights, root)
            save(self.folder / 'result.json', result)
            log.finish(result['message'], 'completed', step='done', done=len(flights), result=result)
