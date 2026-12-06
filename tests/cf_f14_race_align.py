"""cf_f14 侧三 · 出库托盘对齐锁与并发（race_align）。

测侧三：两人同时点「对齐」，不允许两边都成功、不允许重复扣托。

覆盖：
* 锁争用服务 backend.mutex 的原子占用 / 他人拒占 / 释放；
* 同一对齐联单并发确认（多连接 + 屏障 + 放大临界区）：恰一单成功，
  粒数单 / 托盘流水各一条，垛余只扣一次，对齐锁行不留残；
* 同一垛不同联单并发：锁串行化，两单都成、合计扣减正确；
* 并发超额：条件扣减 + 即时事务保证只成一单、无半边；
* HTTP 重复确认第二次被拒；
* 端到端脚本 scripts/race_cf_f14_align.py（真实 uvicorn + 并发 HTTP）退出码 0。
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from backend import align_flow, mutex, stack_flow
from backend.db import connect
from backend.rules import RuleError

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "race_cf_f14_align.py"

STACK_ID = 1
SEED_REMAIN = 4300
BIZ_DAY = "2026-12-06"


# ---------------------------------------------------------------------------
# 锁争用服务本身
# ---------------------------------------------------------------------------

def test_mutex_lock_contention_and_release(cf_conn):
    key = "align:stack:1"
    row = mutex.acquire(cf_conn, key, "corker", "出库托盘对齐临界")
    assert row["holder"] == "corker"

    with pytest.raises(RuleError, match="占用"):
        mutex.acquire(cf_conn, key, "viewer")

    # 持有人可续租、可释放；释放后他人可占
    mutex.touch(cf_conn, key, "corker")
    mutex.release(cf_conn, key, "corker")
    assert mutex.list_locks(cf_conn) == [] or all(
        lk["lock_key"] != key for lk in mutex.list_locks(cf_conn)
    )
    row2 = mutex.acquire(cf_conn, key, "viewer")
    assert row2["holder"] == "viewer"
    mutex.release(cf_conn, key, "viewer")

    # 无权释放他人锁
    mutex.acquire(cf_conn, key, "corker")
    with pytest.raises(RuleError, match="无权释放"):
        mutex.release(cf_conn, key, "viewer")
    mutex.release(cf_conn, key, "corker")


# ---------------------------------------------------------------------------
# 同一联单：两人同时点对齐 —— 只许一个成功
# ---------------------------------------------------------------------------

def test_two_clicks_same_manifest_exactly_one_wins(cf_db, monkeypatch):
    conn, db_path = cf_db
    m = align_flow.create_intent(
        conn,
        order_code="SH-F14-RACE-SAME",
        stack_id=STACK_ID,
        grains_out=120,
        customer="并发同单",
        operator="corker",
        biz_date=BIZ_DAY,
    )
    code = m["manifest_code"]

    # 放大确认临界区，确保两个线程真正交叠在锁/事务内
    real_deduct = stack_flow.record_pallet_deduction

    def slow_deduct(*args, **kwargs):
        time.sleep(0.05)
        return real_deduct(*args, **kwargs)

    monkeypatch.setattr(stack_flow, "record_pallet_deduction", slow_deduct)

    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, str]] = []
    outcome_lock = threading.Lock()

    def worker(idx: int) -> None:
        wconn = connect(db_path)  # 每线程独立连接
        try:
            barrier.wait(timeout=10)
            try:
                align_flow.confirm_manifest(wconn, code, f"operator-{idx}")
                with outcome_lock:
                    outcomes.append(("ok", f"operator-{idx}"))
            except Exception as exc:  # 争用失败必须是明确拒绝而非半边
                with outcome_lock:
                    outcomes.append(("err", f"{type(exc).__name__}:{exc}"))
        finally:
            wconn.close()

    threads = [threading.Thread(target=worker, args=(i,), name=f"race-{i}")
               for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
        assert not t.is_alive(), "并发确认线程超时未结束"

    oks = [o for o in outcomes if o[0] == "ok"]
    errs = [o for o in outcomes if o[0] == "err"]
    assert len(oks) == 1, f"必须恰有一人对齐成功，实际 outcomes={outcomes}"
    assert len(errs) == 1, f"另一人必须被拒绝，实际 outcomes={outcomes}"
    assert "RuleError" in errs[0][1], outcomes

    # 账实核对：两侧各一条、垛余只扣一次、联单已对齐、锁行释放
    assert conn.execute(
        "SELECT COUNT(*) AS c FROM ship_orders WHERE order_code=?",
        ("SH-F14-RACE-SAME",),
    ).fetchone()["c"] == 1
    assert conn.execute(
        "SELECT COUNT(*) AS c FROM pallet_ledger_flows WHERE manifest_code=?",
        (code,),
    ).fetchone()["c"] == 1
    assert conn.execute(
        "SELECT grain_remain FROM finish_stacks WHERE id=?", (STACK_ID,)
    ).fetchone()["grain_remain"] == SEED_REMAIN - 120
    assert conn.execute(
        "SELECT status FROM align_manifests WHERE manifest_code=?", (code,)
    ).fetchone()["status"] == align_flow.MANIFEST_ALIGNED
    assert conn.execute(
        "SELECT COUNT(*) AS c FROM flow_locks WHERE lock_key LIKE 'align:%'"
    ).fetchone()["c"] == 0


# ---------------------------------------------------------------------------
# 同一垛不同联单并发：锁串行，两单都成且合计正确
# ---------------------------------------------------------------------------

def test_concurrent_distinct_manifests_same_stack_serialized(cf_db):
    conn, db_path = cf_db
    m1 = align_flow.create_intent(
        conn, order_code="SH-F14-RACE-B1", stack_id=STACK_ID, grains_out=150,
        customer="并发B1", operator="corker", biz_date=BIZ_DAY,
    )
    m2 = align_flow.create_intent(
        conn, order_code="SH-F14-RACE-B2", stack_id=STACK_ID, grains_out=150,
        customer="并发B2", operator="corker", biz_date=BIZ_DAY,
    )

    barrier = threading.Barrier(2)
    results: dict[str, str] = {}
    rlock = threading.Lock()

    def worker(code: str, tag: str) -> None:
        wconn = connect(db_path)
        try:
            barrier.wait(timeout=10)
            try:
                align_flow.confirm_manifest(wconn, code, "corker")
                with rlock:
                    results[tag] = "ok"
            except Exception as exc:
                with rlock:
                    results[tag] = f"err:{type(exc).__name__}:{exc}"
        finally:
            wconn.close()

    threads = [
        threading.Thread(target=worker, args=(m1["manifest_code"], "B1")),
        threading.Thread(target=worker, args=(m2["manifest_code"], "B2")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
        assert not t.is_alive()

    assert results == {"B1": "ok", "B2": "ok"}, results
    assert conn.execute(
        "SELECT grain_remain FROM finish_stacks WHERE id=?", (STACK_ID,)
    ).fetchone()["grain_remain"] == SEED_REMAIN - 300
    assert conn.execute(
        "SELECT COUNT(*) AS c FROM pallet_ledger_flows "
        "WHERE manifest_code IN (?, ?)",
        (m1["manifest_code"], m2["manifest_code"]),
    ).fetchone()["c"] == 2
    assert conn.execute(
        "SELECT COUNT(*) AS c FROM flow_locks WHERE lock_key LIKE 'align:%'"
    ).fetchone()["c"] == 0


# ---------------------------------------------------------------------------
# 并发超额：条件扣减 + 即时事务，只成一单且无半边
# ---------------------------------------------------------------------------

def test_concurrent_oversell_only_one_commits(cf_db):
    conn, db_path = cf_db
    conn.execute("UPDATE finish_stacks SET grain_remain=100 WHERE id=?", (STACK_ID,))
    conn.commit()

    m1 = align_flow.create_intent(
        conn, order_code="SH-F14-OVER1", stack_id=STACK_ID, grains_out=80,
        customer="超额1", operator="corker", biz_date=BIZ_DAY,
    )
    m2 = align_flow.create_intent(
        conn, order_code="SH-F14-OVER2", stack_id=STACK_ID, grains_out=80,
        customer="超额2", operator="corker", biz_date=BIZ_DAY,
    )

    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    olock = threading.Lock()

    def worker(code: str) -> None:
        wconn = connect(db_path)
        try:
            barrier.wait(timeout=10)
            try:
                align_flow.confirm_manifest(wconn, code, "corker")
                with olock:
                    outcomes.append("ok")
            except RuleError as exc:
                with olock:
                    outcomes.append(f"reject:{exc}")
            except Exception as exc:  # noqa: BLE001
                with olock:
                    outcomes.append(f"other:{type(exc).__name__}:{exc}")
        finally:
            wconn.close()

    threads = [
        threading.Thread(target=worker, args=(m1["manifest_code"],)),
        threading.Thread(target=worker, args=(m2["manifest_code"],)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
        assert not t.is_alive()

    assert sorted(o.split(":")[0] for o in outcomes) == ["ok", "reject"], outcomes
    assert all("不足" in o or "撤销" in o or "锁" in o for o in outcomes if o.startswith("reject")), outcomes
    assert conn.execute(
        "SELECT grain_remain FROM finish_stacks WHERE id=?", (STACK_ID,)
    ).fetchone()["grain_remain"] == 20
    # 失败单两侧皆无
    ok_codes = [m1["manifest_code"], m2["manifest_code"]]
    aligned = conn.execute(
        "SELECT manifest_code FROM align_manifests WHERE status=?",
        (align_flow.MANIFEST_ALIGNED,),
    ).fetchall()
    aligned_codes = {r["manifest_code"] for r in aligned}
    assert len(aligned_codes & set(ok_codes)) == 1
    for code in ok_codes:
        n_ship = conn.execute(
            "SELECT COUNT(*) AS c FROM ship_orders WHERE manifest_code=?", (code,)
        ).fetchone()["c"]
        n_flow = conn.execute(
            "SELECT COUNT(*) AS c FROM pallet_ledger_flows WHERE manifest_code=?",
            (code,),
        ).fetchone()["c"]
        if code not in aligned_codes:
            assert n_ship == 0 and n_flow == 0


# ---------------------------------------------------------------------------
# HTTP 层重复点击：第二次 400，不重复落账
# ---------------------------------------------------------------------------

def test_http_double_confirm_second_rejected(cf_client, corker_headers, cf_conn):
    r = cf_client.post(
        "/api/align/manifests",
        headers=corker_headers,
        json={
            "order_code": "SH-F14-HTTP-2X",
            "stack_id": STACK_ID,
            "grains_out": 25,
            "customer": "HTTP 双击",
            "biz_date": BIZ_DAY,
        },
    )
    assert r.status_code == 200, r.text
    code = r.json()["item"]["manifest_code"]

    r1 = cf_client.post(f"/api/align/manifests/{code}/confirm", headers=corker_headers)
    r2 = cf_client.post(f"/api/align/manifests/{code}/confirm", headers=corker_headers)
    assert r1.status_code == 200, r1.text
    assert r2.status_code == 400
    assert cf_conn.execute(
        "SELECT COUNT(*) AS c FROM ship_orders WHERE order_code=?",
        ("SH-F14-HTTP-2X",),
    ).fetchone()["c"] == 1
    assert cf_conn.execute(
        "SELECT grain_remain FROM finish_stacks WHERE id=?", (STACK_ID,)
    ).fetchone()["grain_remain"] == SEED_REMAIN - 25


# ---------------------------------------------------------------------------
# 端到端竞赛脚本（真实 uvicorn 进程 + 并发 HTTP）
# ---------------------------------------------------------------------------

def test_race_script_runs_end_to_end():
    assert SCRIPT.is_file(), f"缺少竞赛脚本 {SCRIPT}"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert proc.returncode == 0, (
        f"race 脚本失败 rc={proc.returncode}\n--- stdout ---\n{proc.stdout}\n"
        f"--- stderr ---\n{proc.stderr}"
    )
    assert "RACE_CF_F14_ALIGN PASS" in proc.stdout, proc.stdout
