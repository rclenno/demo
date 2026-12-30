# -*- coding: utf-8 -*-
"""
统一时间工具 —— 全系统记录操作时间（出入库、操作日志等）的唯一入口。

背景
----
PythonAnywhere 等云服务器的系统时区默认是 UTC，datetime.now() 会比北京时间
晚 8 小时，导致出入库时间、操作日志、排班日期全部对不上。

设计原则
--------
1. **幂等**：基于「UTC 时间 + 8 小时」计算，而不是「本地时间 + 8 小时」。
   无论服务器时区被设成 UTC 还是已经被设为 Asia/Shanghai，结果都精确等于
   北京时间，永远不会出现重复加 8 小时（变成 +16）的情况。
2. **返回 naive datetime**：SQLite 里存的是不带时区的 datetime，保持与历史
   数据格式一致，避免比较/排序出错。
3. **单一入口**：所有时间写入都走这里，杜绝各处的 datetime.now() 混用。

用法
----
    from timeutil import now_cn, today_cn
    t.transaction_date = now_cn()
    d = today_cn()          # 北京日期（date 对象）
    s = now_cn().strftime('%Y%m%d%H%M%S')
"""

from datetime import datetime, timedelta, timezone

# 目标时区偏移：北京时间 UTC+8
CN_OFFSET = timedelta(hours=8)


def now_cn():
    """当前北京时间（naive datetime）。

    等价于「UTC 现在 + 8 小时」。不依赖服务器本地时区，可重复调用不叠加偏移。
    """
    return (datetime.now(timezone.utc) + CN_OFFSET).replace(tzinfo=None)


def today_cn():
    """当前北京日期（date 对象），用于排班、每日统计等按天判断的场景。"""
    return now_cn().date()


def now_cn_str(fmt='%Y-%m-%d %H:%M:%S'):
    """当前北京时间字符串，默认 'YYYY-MM-DD HH:MM:SS'。"""
    return now_cn().strftime(fmt)


def to_cn(dt):
    """把一个 naive datetime 按北京时间语义解释后返回（保持原值，仅做空值保护）。

    用于历史数据读取时的兼容处理；若传入 None 则返回 None。
    """
    return dt


__all__ = ['now_cn', 'today_cn', 'now_cn_str', 'to_cn', 'CN_OFFSET']
