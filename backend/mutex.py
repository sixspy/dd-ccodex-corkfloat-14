"""批次写锁：冲坯 / 浮选槽 / 垛位争用；cf_f14 出库托盘对齐锁复用 flow_locks。"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from backend.rules import RuleError


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def acquire(conn: sqlite3.Connection, lock_key: str, holder: str, note: str = "") -> dict:
    row = conn.execute("SELECT * FROM flow_locks WHERE lock_key=?", (lock_key,)).fetchone()
    if row and row["holder"] != holder:
        raise RuleError(f"锁已被 {row['holder']} 占用")
    conn.execute(
        """
        INSERT INTO flow_locks(lock_key, holder, note, since)
        VALUES(?,?,?,?)
        ON CONFLICT(lock_key) DO UPDATE SET holder=excluded.holder, note=excluded.note, since=excluded.since
        """,
        (lock_key, holder, note, _now()),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM flow_locks WHERE lock_key=?", (lock_key,)).fetchone())


def acquire_exclusive(
    conn: sqlite3.Connection, lock_key: str, holder: str, note: str = ""
) -> dict:
    """cf_f14 对齐锁：靠 lock_key 唯一约束原子抢占，他人持锁即拒绝。

    与 :func:`acquire` 不同，这里不做 ON CONFLICT 覆盖、也不自行提交，
    必须在调用方的 ``BEGIN IMMEDIATE`` 事务内使用，随事务一起提交/回滚，
    从而保证「锁保护的两侧写入」与锁的释放是同一笔。
    """
    try:
        conn.execute(
            "INSERT INTO flow_locks(lock_key, holder, note, since) VALUES(?,?,?,?)",
            (lock_key, holder, note, _now()),
        )
    except sqlite3.IntegrityError as e:
        row = conn.execute(
            "SELECT holder FROM flow_locks WHERE lock_key=?", (lock_key,)
        ).fetchone()
        who = row["holder"] if row else "未知"
        raise RuleError(f"出库托盘对齐锁争用：{lock_key} 已被 {who} 占用") from e
    return dict(
        conn.execute("SELECT * FROM flow_locks WHERE lock_key=?", (lock_key,)).fetchone()
    )


def release_lock_row(conn: sqlite3.Connection, lock_key: str) -> None:
    """删除对齐锁行（不提交，由调用方事务统一提交）。"""
    conn.execute("DELETE FROM flow_locks WHERE lock_key=?", (lock_key,))


def release(conn: sqlite3.Connection, lock_key: str, holder: str) -> None:
    row = conn.execute("SELECT * FROM flow_locks WHERE lock_key=?", (lock_key,)).fetchone()
    if not row:
        return
    if row["holder"] != holder:
        raise RuleError("无权释放他人持有的锁")
    conn.execute("DELETE FROM flow_locks WHERE lock_key=?", (lock_key,))
    conn.commit()


def list_locks(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM flow_locks ORDER BY lock_key")]


def touch(conn: sqlite3.Connection, lock_key: str, holder: str) -> None:
    """续租：仅持有人可刷新时间戳。"""
    row = conn.execute("SELECT * FROM flow_locks WHERE lock_key=?", (lock_key,)).fetchone()
    if not row:
        raise RuleError("锁不存在")
    if row["holder"] != holder:
        raise RuleError("非持有人无法续租")
    conn.execute("UPDATE flow_locks SET since=? WHERE lock_key=?", (_now(), lock_key))
    conn.commit()