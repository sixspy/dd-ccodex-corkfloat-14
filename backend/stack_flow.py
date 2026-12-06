"""成品垛位入垛与托盘台账扣减（托盘台账服务）。"""
from __future__ import annotations

import secrets
import sqlite3
from datetime import datetime, timezone
from typing import Any

from backend.policy import audit, require_stack_entry
from backend.rules import RuleError


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_pallet_flow_code(biz_date: str) -> str:
    """生成托盘扣减流水号：PT-F14-YYYYMMDD-XXXX（cf_f14）。"""
    day = (biz_date or _now()[:10]).replace("-", "")
    return f"PT-F14-{day}-{secrets.token_hex(2).upper()}"


def list_stacks(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM finish_stacks ORDER BY stack_code").fetchall()]


def list_pallet_flows(
    conn: sqlite3.Connection, stack_id: int | None = None
) -> list[dict[str, Any]]:
    """托盘扣减流水（托盘扣减单台账），附垛号便于页面/对账展示。"""
    sql = """
        SELECT f.*, s.stack_code AS stack_code, s.bay_code AS bay_code
          FROM pallet_ledger_flows f
          LEFT JOIN finish_stacks s ON s.id = f.stack_id
    """
    args: list[Any] = []
    if stack_id is not None:
        sql += " WHERE f.stack_id=?"
        args.append(stack_id)
    sql += " ORDER BY f.id DESC"
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def record_pallet_deduction(
    conn: sqlite3.Connection,
    *,
    stack_id: int,
    grains: int,
    flow_code: str,
    biz_date: str,
    ref_order_code: str = "",
    manifest_code: str = "",
    operator: str = "",
    status: str = "已扣",
) -> dict[str, Any]:
    """托盘台账扣减单侧写入：条件扣减垛余 + 落托盘扣减流水。

    不提交事务——cf_f14 对齐确认 / 出库同笔链路把它与出库粒数单放进
    同一事务，任一侧报错由调用方整体回滚，杜绝半边成功。
    """
    if int(grains) <= 0:
        raise RuleError("托盘扣减粒数须大于零")
    stack = conn.execute("SELECT * FROM finish_stacks WHERE id=?", (stack_id,)).fetchone()
    if not stack:
        raise RuleError("成品垛位不存在")

    # 条件更新：SQL 层兜底防超卖 / 防并发丢失更新
    cur = conn.execute(
        "UPDATE finish_stacks SET grain_remain = grain_remain - ? "
        "WHERE id=? AND grain_remain >= ?",
        (int(grains), stack_id, int(grains)),
    )
    if cur.rowcount != 1:
        raise RuleError("托盘台账余粒不足，托盘扣减已撤销")

    remain = int(
        conn.execute("SELECT grain_remain FROM finish_stacks WHERE id=?", (stack_id,)).fetchone()[
            "grain_remain"
        ]
    )
    new_status = "在垛" if remain > 0 else "已空"
    conn.execute("UPDATE finish_stacks SET status=? WHERE id=?", (new_status, stack_id))
    if remain == 0:
        conn.execute(
            "UPDATE cork_blanks SET status='已发运' WHERE id=?",
            (stack["blank_id"],),
        )

    conn.execute(
        """
        INSERT INTO pallet_ledger_flows(
            flow_code, stack_id, direction, grains, biz_date,
            ref_order_code, manifest_code, status, operator, created_at
        ) VALUES(?, ?, '扣减', ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            flow_code,
            stack_id,
            int(grains),
            biz_date,
            ref_order_code,
            manifest_code,
            status,
            operator,
            _now(),
        ),
    )
    return dict(
        conn.execute(
            "SELECT * FROM pallet_ledger_flows WHERE flow_code=?", (flow_code,)
        ).fetchone()
    )


def place_stack(
    conn: sqlite3.Connection,
    *,
    stack_code: str,
    blank_id: int,
    steam_batch_id: int,
    bay_code: str,
    grain_total: int,
    operator: str,
) -> dict[str, Any]:
    require_stack_entry(conn, blank_id)
    steam = conn.execute("SELECT * FROM steam_batches WHERE id=?", (steam_batch_id,)).fetchone()
    if not steam or not steam["closed"]:
        raise RuleError("消毒批次未结批")
    if int(steam["blank_id"]) != blank_id:
        raise RuleError("消毒批次与冲坯不一致")
    blank = conn.execute("SELECT * FROM cork_blanks WHERE id=?", (blank_id,)).fetchone()
    if grain_total > int(blank["grain_count"]):
        raise RuleError("入垛粒数超过冲坯登记粒数")
    dup = conn.execute("SELECT id FROM finish_stacks WHERE stack_code=?", (stack_code,)).fetchone()
    if dup:
        raise RuleError("垛号重复")
    conn.execute(
        """
        INSERT INTO finish_stacks(stack_code, blank_id, steam_batch_id, bay_code,
          grain_total, grain_remain, status, created_at)
        VALUES(?,?,?,?,?,?, '在垛', ?)
        """,
        (stack_code, blank_id, steam_batch_id, bay_code, grain_total, grain_total, _now()),
    )
    conn.execute("UPDATE cork_blanks SET status='在垛' WHERE id=?", (blank_id,))
    conn.commit()
    audit(conn, operator, "stack_place", stack_code, bay_code)
    return dict(conn.execute("SELECT * FROM finish_stacks WHERE stack_code=?", (stack_code,)).fetchone())


def adjust_stack_note(conn: sqlite3.Connection, stack_id: int, bay_code: str, operator: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM finish_stacks WHERE id=?", (stack_id,)).fetchone()
    if not row:
        raise RuleError("垛位不存在")
    conn.execute("UPDATE finish_stacks SET bay_code=? WHERE id=?", (bay_code, stack_id))
    conn.commit()
    audit(conn, operator, "stack_bay", row["stack_code"], bay_code)
    return dict(conn.execute("SELECT * FROM finish_stacks WHERE id=?", (stack_id,)).fetchone())