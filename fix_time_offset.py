#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
历史时间偏移校正工具（默认只演练，不会改数据）

用途
----
如果项目部署在 UTC 时区的服务器（如 PythonAnywhere）上运行过一段时间，
那么已经写入数据库的出入库时间、操作日志会比北京时间**慢 8 小时**。
本脚本把这些历史记录整体加上指定小时数，使其与北京时间对齐。

⚠️ 重要前提
-----------
只有当历史数据确实是**按 UTC 记录**时才需要校正。如果数据是在本机（已是
北京时间）产生的，再加 8 小时反而会错。请先运行不带参数的演练模式，
仔细查看「样本对比」是否符合你的预期。

用法
----
    # 1) 演练：只打印诊断和样本，不修改任何数据
    python fix_time_offset.py

    # 2) 确认无误后实际执行（会自动先备份数据库）
    python fix_time_offset.py --apply

    # 3) 只校正某个日期之后的数据
    python fix_time_offset.py --apply --since 2026-10-01

    # 4) 指定小时数（默认 8）
    python fix_time_offset.py --apply --hours 8

    # 5) 反向回滚（如果发现加错了）
    python fix_time_offset.py --apply --hours -8
"""

import argparse
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).parent.absolute()
DEFAULT_DB = Path(os.environ.get('WAREHOUSE_DB_PATH') or (BASE_DIR / 'instance' / 'warehouse.db'))

# 需要校正的表与字段
TARGETS = [
    ('transactions', 'transaction_date', '出入库流水'),
    ('operation_logs', 'created_at', '操作日志'),
]


def detect_offset(conn):
    """启发式诊断：用最新记录时间与当前时间比较，粗略判断是否偏移。"""
    out = []
    for table, col, label in TARGETS:
        try:
            row = conn.execute(
                f"SELECT MAX({col}) FROM {table}"  # noqa: S608 - 表名/列名来自固定白名单
            ).fetchone()
        except sqlite3.Error:
            continue
        latest = row[0] if row else None
        if not latest:
            out.append((label, table, None, None))
            continue
        try:
            latest_dt = datetime.fromisoformat(str(latest).replace(' ', 'T'))
        except ValueError:
            latest_dt = datetime.strptime(str(latest)[:19], '%Y-%m-%d %H:%M:%S')
        delta_h = (datetime.now() - latest_dt).total_seconds() / 3600
        out.append((label, table, latest_dt, delta_h))
    return out


def show_samples(conn, hours):
    """打印校正前后的样本对比。"""
    for table, col, label in TARGETS:
        try:
            rows = conn.execute(
                f"SELECT id, {col} FROM {table} ORDER BY id DESC LIMIT 5"  # noqa: S608
            ).fetchall()
        except sqlite3.Error as e:
            print(f"  {label}({table}): 跳过 — {e}")
            continue
        print(f"\n  【{label}】{table}.{col} — 最近 5 条")
        if not rows:
            print("    (无数据)")
            continue
        for rid, val in rows:
            if not val:
                continue
            try:
                old = datetime.fromisoformat(str(val).replace(' ', 'T'))
            except ValueError:
                old = datetime.strptime(str(val)[:19], '%Y-%m-%d %H:%M:%S')
            new = old + timedelta(hours=hours)
            print(f"    id={rid:<8} {old:%Y-%m-%d %H:%M:%S}  ->  {new:%Y-%m-%d %H:%M:%S}")


def backup_db(db_path):
    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    dest = db_path.parent / f"{db_path.stem}_before_timefix_{ts}{db_path.suffix}"
    shutil.copy2(db_path, dest)
    # 同时复制 WAL/SHM，避免备份不一致
    for suffix in ('-wal', '-shm'):
        side = Path(str(db_path) + suffix)
        if side.exists():
            shutil.copy2(side, Path(str(dest) + suffix))
    return dest


def main():
    ap = argparse.ArgumentParser(description='校正历史时间的时区偏移（默认演练）')
    ap.add_argument('--apply', action='store_true', help='实际写入数据库（默认只演练）')
    ap.add_argument('--hours', type=float, default=8.0, help='偏移小时数，默认 8')
    ap.add_argument('--db', default=str(DEFAULT_DB), help=f'数据库路径，默认 {DEFAULT_DB}')
    ap.add_argument('--since', default=None, help='只校正该日期(含)之后的记录，如 2026-10-01')
    args = ap.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"❌ 数据库不存在: {db_path}")
        sys.exit(1)

    print("=" * 66)
    print(f"数据库: {db_path}")
    print(f"偏移:   {args.hours:+} 小时")
    print(f"模式:   {'实际执行' if args.apply else '演练（不会修改任何数据）'}")
    print("=" * 66)

    conn = sqlite3.connect(str(db_path))

    print("\n【诊断】当前时间 vs 最新记录")
    print(f"  本机当前时间: {datetime.now():%Y-%m-%d %H:%M:%S}")
    for label, table, latest, delta_h in detect_offset(conn):
        if latest is None:
            print(f"  {label}: 无数据")
            continue
        flag = ''
        if delta_h is not None and 6.5 <= delta_h <= 9.5:
            flag = '  ⚠️ 看起来比当前时间晚约 8 小时，很可能需要校正'
        elif delta_h is not None and -1.5 <= delta_h <= 1.5:
            flag = '  ✅ 与当前时间基本一致，可能无需校正'
        print(f"  {label} 最新: {latest:%Y-%m-%d %H:%M:%S}  (距今 {delta_h:.1f} 小时){flag}")

    print("\n【样本对比】校正前 -> 校正后")
    show_samples(conn, args.hours)

    if not args.apply:
        print("\n" + "=" * 66)
        print("演练结束，未修改任何数据。")
        print("确认上面的时间正确后，加 --apply 实际执行。")
        print("=" * 66)
        conn.close()
        return

    confirm = input("\n⚠️ 确认要写入数据库吗？输入 yes 继续: ").strip().lower()
    if confirm != 'yes':
        print("已取消。")
        conn.close()
        return

    bk = backup_db(db_path)
    print(f"\n✅ 已备份到: {bk}")

    total = 0
    for table, col, label in TARGETS:
        where = ''
        params: list = []
        if args.since:
            where = f" WHERE {col} >= ?"
            params.append(args.since)
        sql = f"UPDATE {table} SET {col} = datetime({col}, '{args.hours:+g} hours'){where}"  # noqa: S608
        try:
            cur = conn.execute(sql, params)
            print(f"  {label}({table}.{col}): 已更新 {cur.rowcount} 行")
            total += cur.rowcount
        except sqlite3.Error as e:
            print(f"  {label}({table}.{col}): 失败 — {e}")

    conn.commit()
    print(f"\n共更新 {total} 行")

    print("\n【校正后抽样】")
    show_samples(conn, 0)
    conn.close()
    print("\n完成。如发现加错，可用 --hours -8 回滚，或从备份恢复。")


if __name__ == '__main__':
    main()
