"""A single scan or processing request. Never runs a directory watcher."""

import os
import sys
import traceback
import ctypes
import time
import re
from pathlib import Path

from project_ui import HOME, UI, STATE, now, load, save, checked_output

for env in ('OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'OMP_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[env] = '1'
kernel = ctypes.windll.kernel32
kernel.SetErrorMode(1 | 2 | 32768)
kernel.SetPriorityClass(kernel.GetCurrentProcess(), 0x4000)


class Batch:
    def __init__(self, folder):
        self.folder = folder
        self.state = folder.parent.parent
        self.req = load(folder / 'request.json', {})
        self.settings = self.req.get('settings', {})
        self.out = folder / 'progress.json'
        self.info = dict(
            state='running', message='准备数据', step='scan', started=now(), pid=os.getpid(), events=[], done=0, total=0
        )

    def update(self, *args, **kwargs):
        msg = ' '.join(map(str, args))
        self.info.update(kwargs)
        self.info.update(updated=now(), message=msg)
        event = self.info['updated'][11:] + '   ' + msg
        self.info['events'] = (self.info['events'] + [event])[-50:]
        print(event, flush=True)
        save(self.out, self.info)

    def run(self):
        req = self.req
        if self.out.exists():
            raise ValueError('同一任务不可重复启动')
        if req.get('id') != self.folder.name or req.get('action') not in ('scan', 'run'):
            raise ValueError('任务信息不完整，请重新选择路径')
        self.update('正在扫描原始数据')
        from pairing import scan

        only = set(req['selected']) if req['action'] == 'run' else None
        report, flights = scan(self.settings, self.update, only)
        save(self.folder / 'scan.json', report)
        if req['action'] == 'scan':
            self.update('找到 ' + str(len(flights)) + ' 个可处理架次', state='completed')
            return
        if not only or {x['name']: x['token'] for x in report['rows']} != req['selected']:
            detail = '  '.join(report['issues'][:2])
            raise ValueError('所选架次或输入文件已有变化，请重新扫描。' + detail)
        root = checked_output(self.settings)
        if self.settings.get('mode') not in ('raw', 'smooth'):
            raise ValueError('请选择处理方式')
        from auto import single_instance

        with single_instance(self.state / 'processor.lock') as acquired:
            if not acquired:
                raise RuntimeError('已有点云任务正在运行，请在任务记录中查看进度')
            import production

            self.update('配套完成，开始处理', step='solve', total=len(flights))
            result = production.execute(self, flights, root)
            save(self.folder / 'result.json', result)
            self.update(result['message'], step='done', state='completed', done=len(flights), result=result)
