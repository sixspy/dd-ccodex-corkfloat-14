"""cf_f14 侧二 · 三种「假象」分测（mirage_align）。

题面要求把三类假象分开测，不得把假象当成收口：

1. 已出库假象（测侧一：出库成功托盘悬空，只落出库半笔）——
   出库粒数单存在，托盘扣减流水缺失、垛余未扣；
2. 已扣托假象——托盘扣减流水已落，却没有对应的出库粒数单；
3. 联单已齐假象（测侧二：出库页自称对齐但托盘未动）——
   联单状态被标成「已对齐」，但两侧单据缺失或数量/业务日对不上。

对账扫描 align_flow.scan_mirages / reconcile_report 必须逐类点名，
且正规联单确认路径永远不产生这些假象。
"""
from __future__ import annotations

import pytest

from backend import align_flow, ship_flow, stack_flow

BIZ_DAY = "2026-12-06"
STACK_ID = 1
SEED_REMAIN = 4300


def _half_outbound(conn, order_code: str, grains: int = 88, *,
                   manifest_code: str = "", status: str = "已出库") -> None:
    """模拟历史/缺陷写路径：只落出库粒数单这半边，不写托盘扣减。"""
    ship_flow.create_count_order(
        conn,
        order_code=order_code,
        stack_id=STACK_ID,
        grains_out=grains,
        customer="半笔客户",
        operator="corker",
        biz_date=BIZ_DAY,
        manifest_code=manifest_code,
        status=status,
    )
    conn.commit()


def _pallet_only(conn, flow_code: str, grains: int = 66, *,
                 ref_order_code: str = "SH-F14-NO-ORDER") -> None:
    """模拟托盘侧已扣、粒数单缺失的半边（托盘台账真实扣减）。"""
    stack_flow.record_pallet_deduction(
        conn,
        stack_id=STACK_ID,
        grains=grains,
        flow_code=flow_code,
        biz_date=BIZ_DAY,
        ref_order_code=ref_order_code,
        manifest_code="",
        operator="corker",
    )
    conn.commit()


def _finding_kinds(scan: dict) -> list[str]:
    return [f["kind"] for f in scan["findings"]]


# ---------------------------------------------------------------------------
# 假象一：已出库假象 —— 出库成功托盘悬空（测侧一）
# ---------------------------------------------------------------------------

def test_outbound_mirage_half_write_detected(cf_conn):
    _half_outbound(cf_conn, "SH-F14-HALF", grains=88)

    # 托盘确实没动
    assert cf_conn.execute(
        "SELECT grain_remain FROM finish_stacks WHERE id=?", (STACK_ID,)
    ).fetchone()["grain_remain"] == SEED_REMAIN

    report = align_flow.reconcile_report(cf_conn)
    orphan = next(o for o in report["orphan_outbound"] if o["order_code"] == "SH-F14-HALF")
    assert orphan["grains_out"] == 88
    assert "托盘" in orphan["reason"]

    scan = align_flow.scan_mirages(cf_conn)
    kinds = _finding_kinds(scan)
    assert "已出库假象" in kinds
    hit = next(f for f in scan["findings"] if f["kind"] == "已出库假象"
               and f["ref"] == "SH-F14-HALF")
    assert hit["side"] == "count"
    assert scan["summary"]["outbound_mirage"] >= 1


# ---------------------------------------------------------------------------
# 假象二：已扣托假象 —— 托盘已扣、粒数单不存在
# ---------------------------------------------------------------------------

def test_pallet_deducted_mirage_detected(cf_conn):
    _pallet_only(cf_conn, "PT-F14-GHOST", grains=66)

    report = align_flow.reconcile_report(cf_conn)
    orphan = next(o for o in report["orphan_pallet"] if o["flow_code"] == "PT-F14-GHOST")
    assert orphan["grains"] == 66
    assert orphan["ref_order_code"] == "SH-F14-NO-ORDER"

    scan = align_flow.scan_mirages(cf_conn)
    assert "已扣托假象" in _finding_kinds(scan)
    hit = next(f for f in scan["findings"] if f["kind"] == "已扣托假象"
               and f["ref"] == "PT-F14-GHOST")
    assert hit["side"] == "pallet"
    assert scan["summary"]["pallet_mirage"] >= 1


# ---------------------------------------------------------------------------
# 假象三：联单已齐假象 —— 页面/联单自称对齐，托盘未动（测侧二）
# ---------------------------------------------------------------------------

def test_manifest_complete_mirage_when_pallet_untouched(cf_conn):
    m = align_flow.create_intent(
        cf_conn,
        order_code="SH-F14-CLAIM",
        stack_id=STACK_ID,
        grains_out=100,
        customer="自称已对齐客户",
        operator="corker",
        biz_date=BIZ_DAY,
    )
    code = m["manifest_code"]

    # 出库页这一侧确实落了粒数单（页面据此提示“对齐成功”）
    _half_outbound(cf_conn, "SH-F14-CLAIM", grains=100, manifest_code=code,
                   status=align_flow.ORDER_ALIGNED_STATUS)
    ship_id = cf_conn.execute(
        "SELECT id FROM ship_orders WHERE order_code=?", ("SH-F14-CLAIM",)
    ).fetchone()["id"]

    # 缺陷路径直接把联单标成已对齐，但托盘扣减列原封不动
    cf_conn.execute(
        """
        UPDATE align_manifests
           SET status=?, ship_id=?, aligned_at=?
         WHERE manifest_code=?
        """,
        (align_flow.MANIFEST_ALIGNED, ship_id, "2026-12-06T10:00:00Z", code),
    )
    cf_conn.commit()
    assert cf_conn.execute(
        "SELECT COUNT(*) AS c FROM pallet_ledger_flows WHERE manifest_code=?", (code,)
    ).fetchone()["c"] == 0
    assert cf_conn.execute(
        "SELECT grain_remain FROM finish_stacks WHERE id=?", (STACK_ID,)
    ).fetchone()["grain_remain"] == SEED_REMAIN

    report = align_flow.reconcile_report(cf_conn)
    item = next(i for i in report["items"] if i["manifest_code"] == code)
    assert item["status"] == "已对齐"  # 纸面状态
    assert item["has_ship"] is True
    assert item["has_flow"] is False   # 托盘未动
    assert item["aligned_ok"] is False
    assert item["mirage"] == "联单已齐假象"

    scan = align_flow.scan_mirages(cf_conn)
    hit = next(f for f in scan["findings"] if f["kind"] == "联单已齐假象"
               and f["ref"] == code)
    assert "托盘" in hit["reason"] or "流水" in hit["reason"]
    assert scan["summary"]["false_complete"] >= 1


def test_manifest_complete_mirage_when_counts_mismatch(cf_conn):
    """联单声称已齐，但两侧粒数对不上，同样是联单已齐假象。"""
    m = align_flow.create_intent(
        cf_conn, order_code="SH-F14-MISMATCH", stack_id=STACK_ID,
        grains_out=100, customer="x", operator="corker", biz_date=BIZ_DAY,
    )
    code = m["manifest_code"]
    # 正规确认写出 100 的两侧
    align_flow.confirm_manifest(cf_conn, code, "corker")
    # 事后篡改托盘流水粒数，造成两侧数字不一致
    cf_conn.execute(
        "UPDATE pallet_ledger_flows SET grains=? WHERE manifest_code=?",
        (99, code),
    )
    cf_conn.commit()

    report = align_flow.reconcile_report(cf_conn)
    item = next(i for i in report["items"] if i["manifest_code"] == code)
    assert item["count_match"] is False
    assert item["aligned_ok"] is False
    assert item["mirage"] == "联单已齐假象"


# ---------------------------------------------------------------------------
# 三类同库分测 + 正规路径零假象
# ---------------------------------------------------------------------------

def test_three_mirages_coexist_and_are_all_named(cf_conn):
    _half_outbound(cf_conn, "SH-F14-M1", grains=11)
    _pallet_only(cf_conn, "PT-F14-M2", grains=22, ref_order_code="SH-F14-M2-NO")

    m = align_flow.create_intent(
        cf_conn, order_code="SH-F14-M3", stack_id=STACK_ID, grains_out=33,
        customer="x", operator="corker", biz_date=BIZ_DAY,
    )
    code3 = m["manifest_code"]
    _half_outbound(cf_conn, "SH-F14-M3", grains=33, manifest_code=code3)
    cf_conn.execute(
        "UPDATE align_manifests SET status=? WHERE manifest_code=?",
        (align_flow.MANIFEST_ALIGNED, code3),
    )
    cf_conn.commit()

    scan = align_flow.scan_mirages(cf_conn)
    summary = scan["summary"]
    assert summary["outbound_mirage"] >= 1
    assert summary["pallet_mirage"] >= 1
    assert summary["false_complete"] >= 1
    kinds = _finding_kinds(scan)
    assert {"已出库假象", "已扣托假象", "联单已齐假象"} <= set(kinds)

    # 正规对齐的一单不得被误报
    good = align_flow.create_intent(
        cf_conn, order_code="SH-F14-CLEAN", stack_id=STACK_ID, grains_out=10,
        customer="干净单", operator="corker", biz_date=BIZ_DAY,
    )
    align_flow.confirm_manifest(cf_conn, good["manifest_code"], "corker")
    scan2 = align_flow.scan_mirages(cf_conn)
    assert not any(f["ref"] in ("SH-F14-CLEAN", good["manifest_code"])
                   for f in scan2["findings"])


def test_fresh_seed_baseline_has_no_mirage(cf_conn):
    """种子里的 SH-001 同日对齐对应当作健康基线：扫描零假象。"""
    scan = align_flow.scan_mirages(cf_conn)
    assert scan["findings"] == []
    assert scan["summary"]["outbound_mirage"] == 0
    assert scan["summary"]["pallet_mirage"] == 0
    assert scan["summary"]["false_complete"] == 0
    assert scan["summary"]["cross_day"] == 0


def test_mirage_api_endpoint_lists_findings(cf_client, corker_headers, cf_conn):
    _half_outbound(cf_conn, "SH-F14-API-MIRAGE", grains=5)
    r = cf_client.get("/api/align/mirages", headers=corker_headers)
    assert r.status_code == 200, r.text
    data = r.json()
    assert "items" in data and "summary" in data
    assert any(f["ref"] == "SH-F14-API-MIRAGE" and f["kind"] == "已出库假象"
               for f in data["items"])

    r2 = cf_client.get("/api/align/reconcile?biz_date=2026-12-06",
                       headers=corker_headers)
    assert r2.status_code == 200
    assert r2.json()["data"]["summary"]["outbound_mirage"] >= 1
