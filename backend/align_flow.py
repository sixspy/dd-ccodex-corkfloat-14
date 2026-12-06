"""cf_f14（corkfloat-14）· 出库粒数 ↔ 托盘台账 对齐联单服务。

主链路不变量：**出库粒数与托盘台账必须同笔对齐**，且粒数单号与托盘流水
必须落在联单上的同一业务日，错日对齐不算收口。

落库架构选边 —— **联单边（对齐意图联单 + 确认同笔写入）**：

1. :func:`create_intent` 只生成「对齐意图联单」（状态 ``意向``）。此阶段
   不写 ``ship_orders``、不写 ``pallet_ledger_flows``、不改
   ``finish_stacks.grain_remain`` —— 托盘扣减列在联单确认前保持原值；
2. :func:`confirm_manifest` 先占「出库托盘对齐锁」（``flow_locks`` 中
   ``align:stack:{stack_id}`` 唯一锁行 + ``BEGIN IMMEDIATE`` 即时事务），
   随后在**同一次提交**内写出库粒数单与托盘扣减流水（垛余条件扣减），
   任一侧报错整体回滚，绝不留下半边成功；
3. :func:`reconcile_report` / :func:`scan_mirages` 对三方单据做同笔、同量、
   同日核对，点名三类假象（已出库 / 已扣托 / 联单已齐）与错日对齐。

注：``backend.ship_flow``（粒数服务）与 ``backend.stack_flow``（托盘台账
服务）的单侧写入原语均不在内部提交，由本服务统一事务控制 —— 两侧联改。
"""
from __future__ import annotations

import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from backend import mutex, ship_flow, stack_flow
from backend.policy import audit, require_ship_from_stack
from backend.rules import RuleError

_CST = timezone(timedelta(hours=8))

# 联单状态
MANIFEST_INTENT = "意向"
MANIFEST_ALIGNED = "已对齐"
MANIFEST_CANCELLED = "已撤销"

# 粒数单经联单确认后的状态
ORDER_ALIGNED_STATUS = "已对齐"

# 假象 / 收口异常类别
MIRAGE_OUTBOUND = "已出库假象"
MIRAGE_PALLET = "已扣托假象"
MIRAGE_FALSE_COMPLETE = "联单已齐假象"
MIRAGE_CROSS_DAY = "错日对齐"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today_biz_date() -> str:
    """抽盘业务日按北京时间（UTC+8）取日。"""
    return datetime.now(_CST).strftime("%Y-%m-%d")


def normalize_biz_date(value: str | None) -> str:
    if value is None or str(value).strip() == "":
        return today_biz_date()
    value = str(value).strip()
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as e:
        raise RuleError(f"业务日格式须为 YYYY-MM-DD：{value!r}") from e
    return value


def new_manifest_code(biz_date: str) -> str:
    return f"AL-F14-{biz_date.replace('-', '')}-{secrets.token_hex(3).upper()}"


def align_lock_key(stack_id: int) -> str:
    return f"align:stack:{int(stack_id)}"


# ---------------------------------------------------------------------------
# 联单读写
# ---------------------------------------------------------------------------

def get_manifest(conn: sqlite3.Connection, manifest_code: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM align_manifests WHERE manifest_code=?", (manifest_code,)
    ).fetchone()
    return dict(row) if row else None


def list_manifests(
    conn: sqlite3.Connection, status: str | None = None
) -> list[dict[str, Any]]:
    if status:
        rows = conn.execute(
            "SELECT * FROM align_manifests WHERE status=? ORDER BY id DESC", (status,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM align_manifests ORDER BY id DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def create_intent(
    conn: sqlite3.Connection,
    *,
    order_code: str,
    stack_id: int,
    grains_out: int,
    customer: str,
    operator: str,
    biz_date: str | None = None,
    manifest_code: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    """生成对齐意图联单（不落任何一侧账）。"""
    if not order_code or not str(order_code).strip():
        raise RuleError("出库粒数单号不能为空")
    if int(grains_out) <= 0:
        raise RuleError("对齐粒数须大于零")
    stack = conn.execute(
        "SELECT id FROM finish_stacks WHERE id=?", (stack_id,)
    ).fetchone()
    if not stack:
        raise RuleError("成品垛位不存在")

    biz = normalize_biz_date(biz_date)
    code = manifest_code or new_manifest_code(biz)
    if get_manifest(conn, code):
        raise RuleError("对齐联单号重复")
    if conn.execute(
        "SELECT 1 FROM ship_orders WHERE order_code=?", (order_code,)
    ).fetchone():
        raise RuleError("出库单号已存在，不能重复开对齐联单")
    if conn.execute(
        "SELECT 1 FROM align_manifests WHERE order_code=? AND status=?",
        (order_code, MANIFEST_INTENT),
    ).fetchone():
        raise RuleError("该出库单已有待确认的对齐意图联单")

    conn.execute(
        """
        INSERT INTO align_manifests(
            manifest_code, order_code, stack_id, grains_out, customer,
            biz_date, status, ship_id, pallet_flow_id, aligned_at,
            operator, note, created_at
        ) VALUES(?,?,?,?,?,?,?,NULL,NULL,'',?,?,?)
        """,
        (
            code,
            order_code,
            int(stack_id),
            int(grains_out),
            customer or "",
            biz,
            MANIFEST_INTENT,
            operator or "",
            note or "",
            _now(),
        ),
    )
    conn.commit()
    audit(
        conn,
        operator or "system",
        "align_intent",
        code,
        f"意图对齐 {order_code} {int(grains_out)}粒 业务日{biz}",
    )
    return get_manifest(conn, code)  # type: ignore[return-value]


def cancel_intent(
    conn: sqlite3.Connection, manifest_code: str, operator: str
) -> dict[str, Any]:
    m = get_manifest(conn, manifest_code)
    if not m:
        raise RuleError(f"对齐联单不存在：{manifest_code}")
    if m["status"] != MANIFEST_INTENT:
        raise RuleError(f"仅意向状态联单可撤销，当前状态：{m['status']}")
    conn.execute(
        "UPDATE align_manifests SET status=? WHERE manifest_code=?",
        (MANIFEST_CANCELLED, manifest_code),
    )
    conn.commit()
    audit(conn, operator or "system", "align_cancel", manifest_code, "撤销对齐意图联单")
    return get_manifest(conn, manifest_code)  # type: ignore[return-value]


@contextmanager
def _immediate_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """立即取写锁的事务边界：异常回滚，正常提交。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def confirm_manifest(
    conn: sqlite3.Connection, manifest_code: str, operator: str
) -> dict[str, Any]:
    """确认对齐意图联单：锁内同笔写入粒数单 + 托盘流水。

    返回 ``{"manifest": ..., "ship_order": ..., "pallet_flow": ...}``。
    任何失败都回滚全部写入并抛 :class:`RuleError`。
    """
    manifest = get_manifest(conn, manifest_code)
    if not manifest:
        raise RuleError(f"对齐联单不存在：{manifest_code}")
    if manifest["status"] == MANIFEST_ALIGNED:
        raise RuleError("对齐联单已对齐，重复确认已拦截（两侧不得重复写入）")
    if manifest["status"] == MANIFEST_CANCELLED:
        raise RuleError("对齐联单已撤销，不能确认")

    stack_id = int(manifest["stack_id"])
    lock_key = align_lock_key(stack_id)
    flow_code = stack_flow.new_pallet_flow_code(manifest["biz_date"])
    actor = operator or manifest.get("operator") or "corker"

    try:
        with _immediate_transaction(conn):
            # 出库托盘对齐锁：同一垛的对齐临界区互斥（唯一锁行 + 即时事务）
            mutex.acquire_exclusive(
                conn, lock_key, actor, f"对齐联单 {manifest_code}"
            )

            # 事务内复读：挡掉两人同时点同一联单的并发重复确认
            cur = get_manifest(conn, manifest_code)
            if not cur:
                raise RuleError(f"对齐联单不存在：{manifest_code}")
            if cur["status"] == MANIFEST_ALIGNED:
                raise RuleError("对齐联单已对齐，重复确认已拦截（两侧不得重复写入）")
            if cur["status"] != MANIFEST_INTENT:
                raise RuleError(f"联单状态为 {cur['status']}，不可确认")

            grains = int(cur["grains_out"])
            biz = cur["biz_date"]
            # 业务门禁（检选/结批链路）+ 垛余校验；条件扣减再做 SQL 兜底
            require_ship_from_stack(conn, stack_id, grains)

            ship_order = ship_flow.create_count_order(
                conn,
                order_code=cur["order_code"],
                stack_id=stack_id,
                grains_out=grains,
                customer=cur["customer"],
                operator=actor,
                biz_date=biz,
                manifest_code=manifest_code,
                status=ORDER_ALIGNED_STATUS,
            )
            pallet_flow = stack_flow.record_pallet_deduction(
                conn,
                stack_id=stack_id,
                grains=grains,
                flow_code=flow_code,
                biz_date=biz,
                ref_order_code=cur["order_code"],
                manifest_code=manifest_code,
                operator=actor,
            )
            updated = conn.execute(
                """
                UPDATE align_manifests
                   SET status=?, ship_id=?, pallet_flow_id=?, aligned_at=?
                 WHERE manifest_code=? AND status=?
                """,
                (
                    MANIFEST_ALIGNED,
                    ship_order["id"],
                    pallet_flow["id"],
                    _now(),
                    manifest_code,
                    MANIFEST_INTENT,
                ),
            )
            if updated.rowcount != 1:
                raise RuleError("联单状态已变化，对齐确认中止")

            # 锁行随事务一起释放（DELETE 在提交时生效）
            mutex.release_lock_row(conn, lock_key)
    except RuleError:
        raise
    except Exception as e:  # noqa: BLE001 - 任何一侧故障都转成业务拒绝并保证回滚
        raise RuleError(
            f"对齐提交失败，粒数出库与托盘扣减已全部撤销：{type(e).__name__}: {e}"
        ) from e

    audit(
        conn,
        actor,
        "align_confirm",
        manifest_code,
        f"同笔对齐 {manifest['order_code']} ↔ {flow_code} "
        f"{grains}粒 业务日{biz}",
    )
    return {
        "manifest": get_manifest(conn, manifest_code),
        "ship_order": ship_order,
        "pallet_flow": pallet_flow,
    }


# ---------------------------------------------------------------------------
# 对账 / 假象扫描
# ---------------------------------------------------------------------------

def _linked_ship(conn: sqlite3.Connection, m: dict[str, Any]) -> dict[str, Any] | None:
    if m.get("ship_id"):
        row = conn.execute(
            "SELECT * FROM ship_orders WHERE id=?", (m["ship_id"],)
        ).fetchone()
        if row:
            return dict(row)
    row = conn.execute(
        "SELECT * FROM ship_orders WHERE order_code=?", (m["order_code"],)
    ).fetchone()
    return dict(row) if row else None


def _linked_flow(conn: sqlite3.Connection, m: dict[str, Any]) -> dict[str, Any] | None:
    if m.get("pallet_flow_id"):
        row = conn.execute(
            "SELECT * FROM pallet_ledger_flows WHERE id=?", (m["pallet_flow_id"],)
        ).fetchone()
        if row:
            return dict(row)
    row = conn.execute(
        """
        SELECT * FROM pallet_ledger_flows
         WHERE manifest_code=? OR ref_order_code=?
         ORDER BY id DESC LIMIT 1
        """,
        (m["manifest_code"], m["order_code"]),
    ).fetchone()
    return dict(row) if row else None


def reconcile_report(
    conn: sqlite3.Connection, biz_date: str | None = None
) -> dict[str, Any]:
    """逐联单核对三方：单据齐全、粒数相等、业务日相同；并扫两类孤儿半边账。"""
    manifests = list_manifests(conn)
    if biz_date:
        biz_date = normalize_biz_date(biz_date)

    items: list[dict[str, Any]] = []
    for m in manifests:
        if biz_date and m["biz_date"] != biz_date:
            continue
        ship = _linked_ship(conn, m)
        flow = _linked_flow(conn, m)
        has_ship = ship is not None
        has_flow = flow is not None
        ship_grains = int(ship["grains_out"]) if ship else None
        flow_grains = int(flow["grains"]) if flow else None
        manifest_grains = int(m["grains_out"])

        count_match = (
            has_ship
            and has_flow
            and ship_grains == flow_grains == manifest_grains
        )
        date_set = {m["biz_date"]}
        if ship and ship.get("biz_date"):
            date_set.add(ship["biz_date"])
        if flow and flow.get("biz_date"):
            date_set.add(flow["biz_date"])
        same_day = bool(m["biz_date"]) and len(date_set) == 1

        reasons: list[str] = []
        mirage: str | None = None
        if m["status"] == MANIFEST_ALIGNED:
            if not has_ship or not has_flow:
                mirage = MIRAGE_FALSE_COMPLETE
                missing = []
                if not has_ship:
                    missing.append("出库粒数单")
                if not has_flow:
                    missing.append("托盘扣减流水")
                reasons.append(f"联单纸面已对齐，但缺少{'、'.join(missing)}，托盘/粒数未同笔落账")
            elif not count_match:
                mirage = MIRAGE_FALSE_COMPLETE
                reasons.append(
                    f"两侧粒数对不上：联单 {manifest_grains} / 粒数单 {ship_grains} "
                    f"/ 托盘流水 {flow_grains}"
                )
            elif not same_day:
                mirage = MIRAGE_CROSS_DAY
                reasons.append(
                    f"业务日不一致（联单 {m['biz_date']} / 粒数单 {ship['biz_date']} / "
                    f"托盘流水 {flow['biz_date']}），错日对齐不算收口"
                )
        elif m["status"] == MANIFEST_INTENT:
            reasons.append("对齐意图联单待确认，两侧尚未同笔写入")
        elif m["status"] == MANIFEST_CANCELLED:
            reasons.append("联单已撤销")

        aligned_ok = (
            m["status"] == MANIFEST_ALIGNED
            and mirage is None
            and has_ship
            and has_flow
            and count_match
            and same_day
        )
        items.append(
            {
                "manifest_code": m["manifest_code"],
                "status": m["status"],
                "biz_date": m["biz_date"],
                "order_code": m["order_code"],
                "stack_id": int(m["stack_id"]),
                "manifest_grains": manifest_grains,
                "ship_id": m.get("ship_id"),
                "ship_biz_date": ship["biz_date"] if ship else "",
                "ship_grains": ship_grains,
                "has_ship": has_ship,
                "flow_id": m.get("pallet_flow_id"),
                "flow_code": flow["flow_code"] if flow else "",
                "flow_biz_date": flow["biz_date"] if flow else "",
                "flow_grains": flow_grains,
                "has_flow": has_flow,
                "count_match": count_match,
                "same_day": same_day,
                "aligned_ok": aligned_ok,
                "mirage": mirage,
                "reasons": reasons,
                "operator": m.get("operator", ""),
                "aligned_at": m.get("aligned_at", ""),
            }
        )

    manifest_order_codes = {m["order_code"] for m in manifests}
    manifest_codes = {m["manifest_code"] for m in manifests}

    # 孤儿出库粒数单：没有任何联单认领，且找不到同单号托盘流水（已出库假象）
    orphan_outbound: list[dict[str, Any]] = []
    for s in conn.execute("SELECT * FROM ship_orders ORDER BY id"):
        s = dict(s)
        if biz_date and s.get("biz_date") and s["biz_date"] != biz_date:
            continue
        if s["order_code"] in manifest_order_codes:
            continue
        matched_flow = conn.execute(
            "SELECT 1 FROM pallet_ledger_flows WHERE ref_order_code=?",
            (s["order_code"],),
        ).fetchone()
        if matched_flow:
            continue
        orphan_outbound.append(
            {
                "kind": MIRAGE_OUTBOUND,
                "ref": s["order_code"],
                "side": "count",
                "order_code": s["order_code"],
                "grains_out": int(s["grains_out"]),
                "biz_date": s.get("biz_date", ""),
                "status": s.get("status", ""),
                "reason": "出库粒数单已成功，但托盘扣减流水缺失、托盘台账悬空（出库成功托盘悬空）",
            }
        )

    # 孤儿托盘流水：没有联单认领，且引用不到出库粒数单（已扣托假象）
    orphan_pallet: list[dict[str, Any]] = []
    for f in conn.execute(
        "SELECT * FROM pallet_ledger_flows WHERE direction='扣减' ORDER BY id"
    ):
        f = dict(f)
        if biz_date and f.get("biz_date") and f["biz_date"] != biz_date:
            continue
        if f["manifest_code"] in manifest_codes:
            continue
        if f.get("ref_order_code"):
            ship = conn.execute(
                "SELECT 1 FROM ship_orders WHERE order_code=?",
                (f["ref_order_code"],),
            ).fetchone()
            if ship:
                continue
        orphan_pallet.append(
            {
                "kind": MIRAGE_PALLET,
                "ref": f["flow_code"],
                "side": "pallet",
                "flow_code": f["flow_code"],
                "grains": int(f["grains"]),
                "biz_date": f.get("biz_date", ""),
                "ref_order_code": f.get("ref_order_code", ""),
                "reason": "托盘扣减流水已落账，但找不到对应出库粒数单（已扣托假象）",
            }
        )

    summary = {
        "manifests": len(manifests),
        "items_in_scope": len(items),
        "closed_aligned": sum(1 for i in items if i["aligned_ok"]),
        "intent_pending": sum(1 for i in items if i["status"] == MANIFEST_INTENT),
        "cancelled": sum(1 for i in items if i["status"] == MANIFEST_CANCELLED),
        "outbound_mirage": len(orphan_outbound),
        "pallet_mirage": len(orphan_pallet),
        "false_complete": sum(1 for i in items if i["mirage"] == MIRAGE_FALSE_COMPLETE),
        "cross_day": sum(1 for i in items if i["mirage"] == MIRAGE_CROSS_DAY),
    }
    return {
        "biz_date": biz_date or "",
        "items": items,
        "orphan_outbound": orphan_outbound,
        "orphan_pallet": orphan_pallet,
        "summary": summary,
    }


def scan_mirages(conn: sqlite3.Connection, biz_date: str | None = None) -> dict[str, Any]:
    """三类假象 + 错日的扁平扫描结果，供对账页 / API / 脚本使用。"""
    report = reconcile_report(conn, biz_date=biz_date)
    findings: list[dict[str, Any]] = []
    findings.extend(report["orphan_outbound"])
    findings.extend(report["orphan_pallet"])
    for it in report["items"]:
        if it["mirage"] in (MIRAGE_FALSE_COMPLETE, MIRAGE_CROSS_DAY):
            findings.append(
                {
                    "kind": it["mirage"],
                    "ref": it["manifest_code"],
                    "side": "manifest",
                    "biz_date": it["biz_date"],
                    "reason": "；".join(it["reasons"]),
                }
            )
    return {"findings": findings, "summary": report["summary"], "report": report}
