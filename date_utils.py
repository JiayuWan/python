"""日期工具：列表页翻页、采集过滤、详情兜底都用这一份，别各写一套正则。

日期文本的来源很杂：2026-11-18 / 2026/11/18 / 2026年11月18日 / 2026.11.18
统一解析成 date，解析不出来就返回 None（调用方自己决定放行还是跳过）。
"""

import re
from datetime import date

_DATE_RE = re.compile(r"(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})")


def parse_day(text):
    """把日期文本解析成 date；解析不出来返回 None。"""
    match = _DATE_RE.search(str(text or ""))
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _as_day(value):
    """区间边界既可能传 date，也可能传 "2026-11-14" 这样的字符串，统一成 date。"""
    if isinstance(value, date):
        return value
    return parse_day(value)


def in_period(publish_date, date_from=None, date_to=None):
    """这条公告的发布时间是否落在区间内。

    没有日期的返回 True：列表页常常不写日期，先放行，等详情页解析出来再判。
    """
    day = parse_day(publish_date)
    if day is None:
        return True
    date_from, date_to = _as_day(date_from), _as_day(date_to)
    if date_from and day < date_from:
        return False
    if date_to and day > date_to:
        return False
    return True


def page_is_older(items, date_from):
    """整页公告都早于 date_from 时返回 True。

    列表页基本都是按发布时间倒序，一旦整页都比起始日期早，
    后面的页只会更早，没必要再翻——这就是「翻到九月份」的原因所在。
    """
    date_from = _as_day(date_from)
    if not date_from:
        return False
    days = [d for d in (parse_day(x.get("publish_date")) for x in items) if d]
    if not days:
        return False      # 整页没有日期，判断不了，继续翻
    if max(days) >= date_from:
        return False
    # 万一碰到按「旧→新」排的站，第一页就会全是老日期，照规则会直接停掉、把整个范围漏掉。
    # 只有页内确实是从新到旧（第一条就是最新的）才敢停。
    return days[0] == max(days)
