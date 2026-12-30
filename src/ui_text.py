"""Words for times, flights and job states."""

import re
from datetime import datetime

STEPS = {
    'scan': '核对输入',
    'solve': '解算航带',
    'build': '接缝与分类',
    'export': '保存成果',
    'check': '回读核验',
}
STATES = {
    'queued': '正在启动',
    'running': '处理中',
    'stopping': '正在停止',
    'completed': '已完成',
    'failed': '未完成',
    'cancelled': '已停止',
}
FLIGHT = re.compile(r'(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})\d{2}_(\d{5})')


def day_and_number(name):
    """('2026-07-15', '00011') of a flight name, or (name, '')."""
    m = FLIGHT.fullmatch(name)
    return (f'{m[1]}-{m[2]}-{m[3]}', m[6]) if m else (name, '')


def flights_text(names):
    """'2026-07-15 00011、00012' for the flights of a job, grouped by day."""
    days = {}
    for name in sorted(names):
        day, number = day_and_number(name)
        days.setdefault(day, []).append(number)
    return '；'.join(' '.join([day, '、'.join(filter(None, numbers))]).strip() for day, numbers in days.items())


def duration(seconds):
    """'8 秒', '3 分 20 秒', '1 小时 05 分'."""
    seconds = max(0, int(round(seconds)))
    if seconds < 60:
        return f'{seconds} 秒'
    if seconds < 3600:
        return f'{seconds // 60} 分 {seconds % 60:02d} 秒'
    return f'{seconds // 3600} 小时 {seconds % 3600 // 60:02d} 分'


def about(seconds):
    """A rounded duration for estimates."""
    if seconds < 50:
        return '不到 1 分钟'
    minutes = round(seconds / 60)
    if minutes < 60:
        return f'约 {minutes} 分钟'
    # Five-minute steps, so that the text does not change all the time.
    minutes = 5 * round(minutes / 5)
    return f'约 {minutes // 60} 小时' + (f' {minutes % 60} 分' if minutes % 60 else '')


def moment(text):
    """'今天 14:03', '昨天 09:11', '07-15 16:20' or '2025-12-30' for an ISO time."""
    try:
        t = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return ''
    today = datetime.now()
    days = (today.date() - t.date()).days
    if days in (0, 1):
        return ('今天 ', '昨天 ')[days] + t.strftime('%H:%M')
    return t.strftime('%m-%d %H:%M' if t.year == today.year else '%Y-%m-%d')


def job_title(request):
    """'2026-07-15，2 架次' or '2026-07-15 至 07-17，6 架次'."""
    names = request.get('selected', {})
    days = sorted({day_and_number(name)[0] for name in names})
    if not days:
        return '没有架次'
    first, last = days[0], days[-1]
    if last != first:
        first += ' 至 ' + (last[5:] if last[:4] == first[:4] else last)
    return f'{first}，{len(names)} 架次'


def mode_text(request):
    return '仅解算原值' if request.get('settings', {}).get('mode') == 'raw' else '完整处理'
