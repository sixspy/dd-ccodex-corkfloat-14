"""cf_f14 侧一 · 粒数出库与托盘台账同笔对齐（count_align）。

覆盖题面主链路「出库粒数与托盘台账必须同笔对齐」：

* 联单边：先生成对齐意图联单，确认前托盘扣减列保持原值、两侧均不落账；
* 确认时粒数单与托盘扣减流水在同一次提交写入，任一侧报错则两侧全部撤销；
* 联单上粒数单号与托盘流水号必须对上同一业务日，错日不算收口；
* HTTP 登录 / 角色门禁与 API 形态。

种子基线：SK-001（id=1）总粒 4800、余粒 4300；种子已含一条同日对齐的
SH-001 ↔ PT-SEED-001 ↔ AL-F14-SEED-001（业务日 2024-08-10）。
"""
from __future__ import annotations

import re

import pytest

from backend import align_flow, ship_flow, stack_flow
from backend.rules import RuleError

BIZ_DAY = "2026-12-06"
STACK_ID = 1
SEED_REMAIN = 4300


def _create_intent(conn, *, order_code: str, grains: int = 120, biz_date: str = BIZ_DAY,
                   manifest_code: str | None = None, operator: str = "corker",
                   customer: str = "抽盘客户") -> dict:
    return align_flow.create_intent(
        conn,
        order_code=order_code,
        stack_id=STACK_ID,
        grains_out=grains,
        customer=customer,
        operator=operator,
        biz_date=biz_date,
        manifest_code=manifest_code,
    )


def _confirm(conn, manifest_code: str, operator: str = "corker") -> dict:
    return align_flow.confirm_manifest(conn, manifest_code, operator)


def _manifest_item(report: dict, manifest_code: str) -> dict:
    return next(i for i in report["items"] if i["manifest_code"] == manifest_code)


# ---------------------------------------------------------------------------
# 联单边：意图先行，确认前两侧不动
# ---------------------------------------------------------------------------

def test_intent_manifest_leaves_count_order_and_pallet_untouched(cf_conn):
    before = cf_conn.execute(
        "SELECT grain_remain FROM finish_stacks WHERE id=?", (STACK_ID,)
    ).fetchone()["grain_remain"]

    m = _create_intent(cf_conn, order_code="SH-F14-INTENT", grains=100)

    assert m["status"] == align_flow.MANIFEST_INTENT
    assert re.fullmatch(r"AL-F14-\d{8}-[0-9A-F]{6}", m["manifest_code"])
    assert m["biz_date"] == BIZ_DAY

    # 出库粒数单尚未生成
    assert cf_conn.execute(
        "SELECT COUNT(*) AS c FROM ship_orders WHERE order_code=?", ("SH-F14-INTENT",)
    ).fetchone()["c"] == 0
    # 托盘扣减流水尚未生成
    assert cf_conn.execute(
        "SELECT COUNT(*) AS c FROM pallet_ledger_flows WHERE manifest_code=?",
        (m["manifest_code"],),
    ).fetchone()["c"] == 0
    # 托盘台账余粒保持原值
    after = cf_conn.execute(
        "SELECT grain_remain FROM finish_stacks WHERE id=?", (STACK_ID,)
    ).fetchone()["grain_remain"]
    assert after == before == SEED_REMAIN

    got = align_flow.get_manifest(cf_conn, m["manifest_code"])
    assert got is not None and got["order_code"] == "SH-F14-INTENT"


def test_default_biz_date_is_cst_today(cf_conn):
    m = align_flow.create_intent(
        cf_conn,
        order_code="SH-F14-DAY",
        stack_id=STACK_ID,
        grains_out=10,
        customer="x",
        operator="corker",
    )
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", m["biz_date"])
    assert m["biz_date"] == align_flow.today_biz_date()


def test_invalid_biz_date_rejected(cf_conn):
    with pytest.raises(RuleError):
        _create_intent(cf_conn, order_code="SH-F14-BADDY", biz_date="2026/12/06")


def test_duplicate_order_code_rejected_at_intent(cf_conn):
    _create_intent(cf_conn, order_code="SH-F14-DUP", grains=10)
    with pytest.raises(RuleError, match="出库单"):
        _create_intent(cf_conn, order_code="SH-F14-DUP", grains=11)
    # 种子单号同样不可再开联单
    with pytest.raises(RuleError):
        _create_intent(cf_conn, order_code="SH-001", grains=1)


# ---------------------------------------------------------------------------
# 确认：两边同一次提交落账，联单对上同一业务日
# ---------------------------------------------------------------------------

def test_confirm_writes_count_order_and_pallet_flow_together(cf_conn):
    m = _create_intent(cf_conn, order_code="SH-F14-OK", grains=120)
    result = _confirm(cf_conn, m["manifest_code"])

    manifest = result["manifest"]
    assert manifest["status"] == align_flow.MANIFEST_ALIGNED
    assert manifest["aligned_at"]

    ship = cf_conn.execute(
        "SELECT * FROM ship_orders WHERE order_code=?", ("SH-F14-OK",)
    ).fetchone()
    assert ship is not None
    assert ship["grains_out"] == 120
    assert ship["biz_date"] == BIZ_DAY
    assert ship["manifest_code"] == m["manifest_code"]
    assert ship["status"] == align_flow.ORDER_ALIGNED_STATUS

    flow = cf_conn.execute(
        "SELECT * FROM pallet_ledger_flows WHERE manifest_code=?", (m["manifest_code"],)
    ).fetchone()
    assert flow is not None
    assert re.fullmatch(r"PT-F14-\d{8}-[0-9A-F]{4}", flow["flow_code"])
    assert flow["grains"] == 120
    assert flow["biz_date"] == BIZ_DAY
    assert flow["ref_order_code"] == "SH-F14-OK"
    assert flow["direction"] == "扣减"

    stack = cf_conn.execute(
        "SELECT grain_remain, status FROM finish_stacks WHERE id=?", (STACK_ID,)
    ).fetchone()
    assert stack["grain_remain"] == SEED_REMAIN - 120
    assert stack["status"] == "在垛"

    report = align_flow.reconcile_report(cf_conn)
    item = _manifest_item(report, m["manifest_code"])
    assert item["has_ship"] and item["has_flow"]
    assert item["count_match"] is True
    assert item["same_day"] is True
    assert item["aligned_ok"] is True
    assert item["mirage"] is None
    assert item["ship_grains"] == item["flow_grains"] == 120


def test_seed_pair_is_already_same_day_aligned(cf_conn):
    report = align_flow.reconcile_report(cf_conn)
    item = _manifest_item(report, "AL-F14-SEED-001")
    assert item["aligned_ok"] is True
    assert item["same_day"] is True
    assert item["order_code"] == "SH-001"
    assert item["flow_code"] == "PT-F14-SEED-001"


def test_confirm_failure_oversell_rolls_back_everything(cf_conn):
    m = _create_intent(cf_conn, order_code="SH-F14-OVER", grains=999_999)

    with pytest.raises(RuleError):
        _confirm(cf_conn, m["manifest_code"])

    # 不许留下半边成功：粒数单、托盘流水都不存在，余额不变，联单仍是意向
    assert cf_conn.execute(
        "SELECT COUNT(*) AS c FROM ship_orders WHERE order_code=?", ("SH-F14-OVER",)
    ).fetchone()["c"] == 0
    assert cf_conn.execute(
        "SELECT COUNT(*) AS c FROM pallet_ledger_flows WHERE manifest_code=?",
        (m["manifest_code"],),
    ).fetchone()["c"] == 0
    assert cf_conn.execute(
        "SELECT grain_remain FROM finish_stacks WHERE id=?", (STACK_ID,)
    ).fetchone()["grain_remain"] == SEED_REMAIN
    still = align_flow.get_manifest(cf_conn, m["manifest_code"])
    assert still["status"] == align_flow.MANIFEST_INTENT


def test_confirm_failure_on_pallet_side_rolls_back_count_side(cf_conn, monkeypatch):
    """任何一侧报错则两侧全部撤销：注入托盘台账写失败，粒数单不得残留。"""
    m = _create_intent(cf_conn, order_code="SH-F14-FAULT", grains=50)
    real = stack_flow.record_pallet_deduction

    def boom(*args, **kwargs):
        raise RuntimeError("托盘台账写入故障（注入）")

    monkeypatch.setattr(stack_flow, "record_pallet_deduction", boom)
    # align_flow 通过模块属性调用托盘台账服务
    assert align_flow.stack_flow.record_pallet_deduction is boom

    with pytest.raises(RuleError, match="全部撤销"):
        _confirm(cf_conn, m["manifest_code"])

    monkeypatch.undo()
    assert cf_conn.execute(
        "SELECT COUNT(*) AS c FROM ship_orders WHERE order_code=?", ("SH-F14-FAULT",)
    ).fetchone()["c"] == 0
    assert cf_conn.execute(
        "SELECT COUNT(*) AS c FROM pallet_ledger_flows WHERE manifest_code=?",
        (m["manifest_code"],),
    ).fetchone()["c"] == 0
    assert cf_conn.execute(
        "SELECT grain_remain FROM finish_stacks WHERE id=?", (STACK_ID,)
    ).fetchone()["grain_remain"] == SEED_REMAIN
    assert align_flow.get_manifest(cf_conn, m["manifest_code"])["status"] == \
        align_flow.MANIFEST_INTENT
    # monkeypatch 撤销后托盘服务恢复为真实实现
    assert stack_flow.record_pallet_deduction is real


def test_cross_day_pair_does_not_close_alignment(cf_conn):
    """抽盘备注：粒数单号与托盘流水必须对上同一业务日，错日对齐不算收口。"""
    m = _create_intent(cf_conn, order_code="SH-F14-CROSS", grains=70, biz_date="2026-12-06")
    _confirm(cf_conn, m["manifest_code"])

    # 伪造托盘流水落在另一业务日（错日）
    cf_conn.execute(
        "UPDATE pallet_ledger_flows SET biz_date=? WHERE manifest_code=?",
        ("2026-12-05", m["manifest_code"]),
    )
    cf_conn.commit()

    report = align_flow.reconcile_report(cf_conn)
    item = _manifest_item(report, m["manifest_code"])
    assert item["same_day"] is False
    assert item["aligned_ok"] is False
    assert item["mirage"] == "错日对齐"
    assert report["summary"]["cross_day"] >= 1


def test_cancel_intent_blocks_confirm(cf_conn):
    m = _create_intent(cf_conn, order_code="SH-F14-CANCEL", grains=10)
    cancelled = align_flow.cancel_intent(cf_conn, m["manifest_code"], "corker")
    assert cancelled["status"] == align_flow.MANIFEST_CANCELLED
    with pytest.raises(RuleError, match="撤销"):
        _confirm(cf_conn, m["manifest_code"])


def test_duplicate_confirm_is_rejected_and_not_double_written(cf_conn):
    m = _create_intent(cf_conn, order_code="SH-F14-2X", grains=30)
    _confirm(cf_conn, m["manifest_code"])
    with pytest.raises(RuleError, match="已对齐"):
        _confirm(cf_conn, m["manifest_code"])
    assert cf_conn.execute(
        "SELECT COUNT(*) AS c FROM ship_orders WHERE order_code=?", ("SH-F14-2X",)
    ).fetchone()["c"] == 1
    assert cf_conn.execute(
        "SELECT COUNT(*) AS c FROM pallet_ledger_flows WHERE manifest_code=?",
        (m["manifest_code"],),
    ).fetchone()["c"] == 1
    assert cf_conn.execute(
        "SELECT grain_remain FROM finish_stacks WHERE id=?", (STACK_ID,)
    ).fetchone()["grain_remain"] == SEED_REMAIN - 30


# ---------------------------------------------------------------------------
# HTTP / 登录与权限
# ---------------------------------------------------------------------------

def test_api_align_full_flow_with_login(cf_client, corker_headers, cf_conn):
    # 未登录不可见
    r = cf_client.get("/api/align/manifests")
    assert r.status_code == 401

    body = {
        "manifest_code": "AL-F14-API-001",
        "order_code": "SH-F14-API",
        "stack_id": STACK_ID,
        "grains_out": 200,
        "customer": "API 抽盘客户",
        "biz_date": BIZ_DAY,
    }
    r = cf_client.post("/api/align/manifests", headers=corker_headers, json=body)
    assert r.status_code == 200, r.text
    code = r.json()["item"]["manifest_code"]
    assert code == "AL-F14-API-001"
    assert r.json()["item"]["status"] == "意向"

    r = cf_client.get("/api/align/manifests", headers=corker_headers)
    assert r.status_code == 200
    assert any(x["manifest_code"] == code for x in r.json()["items"])

    # 确认前托盘流水接口为空（针对本联单）
    r = cf_client.get("/api/stack/flows", headers=corker_headers)
    assert r.status_code == 200
    assert all(f["manifest_code"] != code for f in r.json()["items"])

    r = cf_client.post(f"/api/align/manifests/{code}/confirm", headers=corker_headers)
    assert r.status_code == 200, r.text
    assert r.json()["item"]["status"] == "已对齐"

    r = cf_client.get("/api/align/reconcile", headers=corker_headers)
    assert r.status_code == 200
    item = _manifest_item(r.json()["data"], code)
    assert item["aligned_ok"] is True

    r = cf_client.get("/api/align/mirages", headers=corker_headers)
    assert r.status_code == 200
    assert all(f.get("ref") != "SH-F14-API" for f in r.json()["items"])

    r = cf_client.get("/api/stack/flows", headers=corker_headers)
    flow = next(f for f in r.json()["items"] if f["manifest_code"] == code)
    assert flow["grains"] == 200 and flow["biz_date"] == BIZ_DAY


def test_viewer_cannot_create_alignment(cf_client, viewer_headers):
    r = cf_client.post(
        "/api/align/manifests",
        headers=viewer_headers,
        json={
            "order_code": "SH-F14-VIEWER",
            "stack_id": STACK_ID,
            "grains_out": 10,
            "customer": "x",
        },
    )
    assert r.status_code == 401
    r2 = cf_client.post(
        "/api/align/manifests/AL-X/confirm", headers=viewer_headers
    )
    assert r2.status_code == 401


def test_legacy_ship_endpoint_now_also_writes_pallet_flow(cf_client, corker_headers, cf_conn):
    """粒数服务与托盘台账必须联改：旧出库接口同笔写出托盘扣减流水。"""
    r = cf_client.post(
        "/api/ship/orders",
        headers=corker_headers,
        json={
            "order_code": "SH-F14-LEGACY",
            "stack_id": STACK_ID,
            "grains_out": 40,
            "customer": "旧链路客户",
        },
    )
    assert r.status_code == 200, r.text
    ship = cf_conn.execute(
        "SELECT biz_date, manifest_code FROM ship_orders WHERE order_code=?",
        ("SH-F14-LEGACY",),
    ).fetchone()
    assert ship["biz_date"] == align_flow.today_biz_date()
    flow = cf_conn.execute(
        "SELECT * FROM pallet_ledger_flows WHERE ref_order_code=?",
        ("SH-F14-LEGACY",),
    ).fetchone()
    assert flow is not None and flow["grains"] == 40
    assert cf_conn.execute(
        "SELECT grain_remain FROM finish_stacks WHERE id=?", (STACK_ID,)
    ).fetchone()["grain_remain"] == SEED_REMAIN - 40


def test_dashboard_exposes_alignment_stats(cf_client, corker_headers):
    r = cf_client.get("/api/dashboard", headers=corker_headers)
    assert r.status_code == 200
    data = r.json()["data"]
    assert "align_manifests" in data and "align_aligned" in data
    assert data["align_aligned"] >= 1  # 种子对齐联单


def test_bootstrap_migrates_pre_f14_ship_orders(tmp_path):
    """旧库（ship_orders 无 biz_date/manifest_code、无联单表）启动即迁移可用。

    复现走访真实 data/corkfloat.db 时发现的索引先于 ALTER 建列问题。
    """
    from backend.db import bootstrap, connect

    old_path = tmp_path / "old_corkfloat.db"
    raw = connect(old_path)
    raw.executescript(
        """
        CREATE TABLE ship_orders (
          id INTEGER PRIMARY KEY,
          order_code TEXT NOT NULL UNIQUE,
          stack_id INTEGER NOT NULL,
          grains_out INTEGER NOT NULL,
          customer TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT '已扣垛',
          created_at TEXT NOT NULL,
          operator TEXT DEFAULT ''
        );
        INSERT INTO ship_orders(order_code, stack_id, grains_out, customer,
                                status, created_at, operator)
        VALUES('SH-OLD-1', 1, 50, '老库客户', '已扣垛',
               '2024-08-10T16:00:00Z', 'corker');
        """
    )
    raw.commit()
    raw.close()

    conn = bootstrap(old_path)  # 不应抛 OperationalError
    cols = {r[1] for r in conn.execute("PRAGMA table_info(ship_orders)")}
    assert {"biz_date", "manifest_code"} <= cols
    old = conn.execute(
        "SELECT biz_date, manifest_code FROM ship_orders WHERE order_code='SH-OLD-1'"
    ).fetchone()
    assert old["biz_date"] == "2024-08-10"  # 按 created_at 回填业务日
    assert old["manifest_code"] == ""
    # 新表就位且种子链路可用：在迁移后的库上走一笔正规联单对齐
    m = align_flow.create_intent(
        conn, order_code="SH-F14-MIG", stack_id=1, grains_out=10,
        customer="迁移后客户", operator="corker", biz_date="2026-12-06",
    )
    res = align_flow.confirm_manifest(conn, m["manifest_code"], "corker")
    assert res["manifest"]["status"] == "已对齐"
    assert conn.execute(
        "SELECT COUNT(*) AS c FROM pallet_ledger_flows WHERE manifest_code=?",
        (m["manifest_code"],),
    ).fetchone()["c"] == 1
    conn.close()
