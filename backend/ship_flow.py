"""出库发运扣垛粒数（出库粒数单服务）。

cf_f14 主链路「出库粒数与托盘台账必须同笔对齐」：

* ``create_count_order`` 只落出库粒数单（ship_orders）这一侧，**不提交**，
  由对齐联单服务 ``backend.align_flow`` 或本模块的 ``ship_deduct``
  在同一事务内联调 ``stack_flow.record_pallet_deduction`` 完成托盘扣减；
* 任一侧报错则整个事务回滚，不许留下「粒数单成功、托盘未扣」的半边账。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from backend import stack_flow
from backend.policy import audit, require_ship_from_stack
from backend.rules import RuleError

_CST = timezone(timedelta(hours=8))


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today_biz_date() -> str:
    """业务日按北京时间（抽盘口径的同一业务日）。"""
    return datetime.now(_CST).strftime("%Y-%m-%d")


def list_orders(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM ship_orders ORDER BY id DESC").fetchall()]


def create_count_order(
    conn: sqlite3.Connection,
    *,
    order_code: str,
    stack_id: int,
    grains_out: int,
    customer: str,
    operator: str,
    biz_date: str = "",
    manifest_code: str = "",
    status: str = "已对齐",
) -> dict[str, Any]:
    """落出库粒数单（单侧写入，不提交；调用方负责同事务托盘扣减与提交/回滚）。"""
    if not order_code or not str(order_code).strip():
        raise RuleError("出库单号不能为空")
    if int(grains_out) <= 0:
        raise RuleError("出库粒数须大于零")
    dup = conn.execute(
        "SELECT id FROM ship_orders WHERE order_code=?", (order_code,)
    ).fetchone()
    if dup:
        raise RuleError("出库单号重复")
    stack = conn.execute(
        "SELECT id FROM finish_stacks WHERE id=?", (stack_id,)
    ).fetchone()
    if not stack:
        raise RuleError("成品垛位不存在")

    biz_date = biz_date or today_biz_date()
    conn.execute(
        """
        INSERT INTO ship_orders(
            order_code, stack_id, grains_out, customer, status,
            created_at, operator, biz_date, manifest_code
        ) VALUES(?,?,?,?,?,?,?,?,?)
        """,
        (
            order_code,
            stack_id,
            int(grains_out),
            customer,
            status,
            _now(),
            operator,
            biz_date,
            manifest_code,
        ),
    )
    return dict(
        conn.execute(
            "SELECT * FROM ship_orders WHERE order_code=?", (order_code,)
        ).fetchone()
    )


def ship_deduct(
    conn: sqlite3.Connection,
    *,
    order_code: str,
    stack_id: int,
    grains_out: int,
    customer: str,
    operator: str,
) -> dict[str, Any]:
    """旧出库入口（共记账边语义）：粒数出库与托盘扣减放进同一次提交。

    业务门禁（合格检选 + 消毒结批 + 垛余充足）先校验；随后粒数单与
    托盘扣减流水在同一事务写入，任何一侧失败整体撤销。
    """
    if int(grains_out) <= 0:
        raise RuleError("出库粒数须大于零")
    require_ship_from_stack(conn, stack_id, grains_out)

    biz_date = today_biz_date()
    flow_code = stack_flow.new_pallet_flow_code(biz_date)
    try:
        order = create_count_order(
            conn,
            order_code=order_code,
            stack_id=stack_id,
            grains_out=grains_out,
            customer=customer,
            operator=operator,
            biz_date=biz_date,
            manifest_code="",
            status="已扣垛",
        )
        stack_flow.record_pallet_deduction(
            conn,
            stack_id=stack_id,
            grains=grains_out,
            flow_code=flow_code,
            biz_date=biz_date,
            ref_order_code=order_code,
            manifest_code="",
            operator=operator,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    audit(conn, operator, "ship_deduct", order_code, f"-{grains_out}粒→{customer}")
    return order
