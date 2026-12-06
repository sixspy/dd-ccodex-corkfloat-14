#!/usr/bin/env python3
"""race_cf_f14_align · corkfloat-14 出库托盘对齐锁 端到端并发脚本。

用法：
    python scripts/race_cf_f14_align.py

脚本自举：在临时库上用 uvicorn 起真实 FastAPI 服务（登录与库维持原链路），
然后通过 HTTP 演练 cf_f14 的三个关键场面并做账实核对：

  A. 同一对齐联单两人同时点「对齐」——恰一人成功，另一人被拒，
     粒数单/托盘流水各一条、垛余只扣一次、align 锁行无残留；
  B. 同一垛两张不同联单并发确认——对齐锁串行化，两单都成、合计扣减正确；
  C. 构造「出库成功托盘悬空」半笔账，/api/align/mirages 必须点名
     「已出库假象」；viewer 写对齐必须 401（登录与角色门禁维持）。

全部断言通过时打印 `RACE_CF_F14_ALIGN PASS` 并以 0 退出；否则打印 FAIL
与服务日志并以 1 退出。仅依赖标准库 + 项目 requirements 中的 uvicorn。
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PASS = 0
FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS
    if condition:
        PASS += 1
        print(f"[PASS] {name} {('- ' + detail) if detail else ''}")
    else:
        FAILURES.append(f"{name} {detail}")
        print(f"[FAIL] {name} {detail}")


def today_biz_date() -> str:
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def http_request(base: str, method: str, path: str, token: str | None = None,
                 body: dict | None = None, timeout: float = 25.0) -> tuple[int, dict]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["X-Token"] = token
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return exc.code, payload
    except Exception as exc:  # 连接类错误也要可断言
        return 0, {"_transport_error": f"{type(exc).__name__}: {exc}"}


def wait_health(base: str, timeout_s: float = 45.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        status, _ = http_request(base, "GET", "/api/health", timeout=5)
        if status == 200:
            return True
        time.sleep(0.4)
    return False


def db_scalar(db_path: Path, sql: str, args: tuple = ()):
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(sql, args).fetchone()[0]
    finally:
        conn.close()


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="cf14-race-"))
    db_path = workdir / "race_cf_f14.db"
    log_path = workdir / "uvicorn.log"
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    biz = today_biz_date()
    stamp = datetime.now().strftime("%H%M%S")

    env = dict(os.environ)
    env["CORKFLOAT_DB"] = str(db_path)
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    log_f = open(log_path, "w", encoding="utf-8")
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(ROOT),
        env=env,
        stdout=log_f,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        print(f"[INFO] workdir={workdir}")
        print(f"[INFO] base={base} db={db_path}")
        if not wait_health(base):
            log_f.flush()
            print(log_path.read_text(encoding="utf-8", errors="replace"))
            check("服务健康检查", False, "uvicorn 未在超时内就绪")
            return _finish()
        check("服务健康检查", True, "/api/health=200")

        # --- 登录（登录与库维持） -----------------------------------------
        st, login = http_request(base, "POST", "/api/login",
                                 body={"username": "corker", "password": "float-demo"})
        check("corker 登录", st == 200 and bool(login.get("token")), f"status={st}")
        token = login.get("token", "")

        st, vlogin = http_request(base, "POST", "/api/login",
                                  body={"username": "viewer", "password": "float-demo"})
        vtoken = vlogin.get("token", "") if st == 200 else ""
        check("viewer 登录", st == 200 and bool(vtoken), f"status={st}")

        st, _ = http_request(base, "POST", "/api/align/manifests", token,
                             {"order_code": f"SH-RACE-AUTH-{stamp}", "stack_id": 1,
                              "grains_out": 1, "customer": "auth"})
        # viewer 只读：写对齐必须 401
        st_v, body_v = http_request(base, "POST", "/api/align/manifests", vtoken,
                                     {"order_code": f"SH-RACE-V-{stamp}", "stack_id": 1,
                                      "grains_out": 1, "customer": "v"})
        check("viewer 禁止写对齐联单", st_v == 401, f"status={st_v} body={body_v}")

        # --- 场面 A：同一联单两人同时点对齐 -------------------------------
        code_a = f"AL-F14-RACE-A-{stamp}"
        order_a = f"SH-RACE-A-{stamp}"
        st, created = http_request(base, "POST", "/api/align/manifests", token, {
            "manifest_code": code_a, "order_code": order_a, "stack_id": 1,
            "grains_out": 100, "customer": "并发同单", "biz_date": biz,
        })
        check("A 生成对齐意图联单", st == 200 and created.get("item", {}).get("status") == "意向",
              f"status={st} body={created}")

        barrier = threading.Barrier(2)

        def click_confirm(_idx: int) -> tuple[int, dict]:
            barrier.wait(timeout=15)
            return http_request(base, "POST", f"/api/align/manifests/{code_a}/confirm", token)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results_a = list(pool.map(click_confirm, range(2)))
        statuses_a = sorted(s for s, _ in results_a)
        check("A 两人同时点对齐恰一人成功", statuses_a.count(200) == 1,
              f"statuses={statuses_a} bodies={[b for _, b in results_a]}")
        check("A 另一人被明确拒绝(400)", statuses_a.count(400) == 1, f"statuses={statuses_a}")

        time.sleep(0.3)
        n_ship_a = db_scalar(db_path, "SELECT COUNT(*) FROM ship_orders WHERE order_code=?", (order_a,))
        n_flow_a = db_scalar(db_path, "SELECT COUNT(*) FROM pallet_ledger_flows WHERE manifest_code=?", (code_a,))
        remain_a = db_scalar(db_path, "SELECT grain_remain FROM finish_stacks WHERE id=1")
        status_a = db_scalar(db_path, "SELECT status FROM align_manifests WHERE manifest_code=?", (code_a,))
        n_lock_a = db_scalar(db_path, "SELECT COUNT(*) FROM flow_locks WHERE lock_key LIKE 'align:%'")
        check("A 粒数单仅一条", n_ship_a == 1, f"count={n_ship_a}")
        check("A 托盘流水仅一条", n_flow_a == 1, f"count={n_flow_a}")
        check("A 垛余只扣 100（4300→4200）", remain_a == 4200, f"remain={remain_a}")
        check("A 联单状态已对齐", status_a == "已对齐", f"status={status_a}")
        check("A 对齐锁行无残留", n_lock_a == 0, f"lock_rows={n_lock_a}")

        st, rec = http_request(base, "GET", f"/api/align/reconcile?biz_date={biz}", token)
        item_a = next((i for i in rec.get("data", {}).get("items", [])
                       if i["manifest_code"] == code_a), None)
        check("A 对账页判定同笔同日收口", bool(item_a and item_a["aligned_ok"]),
              f"item={item_a}")

        # --- 场面 B：同一垛两张不同联单并发 -------------------------------
        codes_b, orders_b = [], []
        for tag, grains in (("B1", 120), ("B2", 120)):
            code = f"AL-F14-RACE-{tag}-{stamp}"
            order = f"SH-RACE-{tag}-{stamp}"
            codes_b.append(code)
            orders_b.append(order)
            st, b = http_request(base, "POST", "/api/align/manifests", token, {
                "manifest_code": code, "order_code": order, "stack_id": 1,
                "grains_out": grains, "customer": f"并发{tag}", "biz_date": biz,
            })
            check(f"B {tag} 意图联单生成", st == 200, f"status={st} body={b}")

        barrier_b = threading.Barrier(2)

        def click_b(idx: int) -> tuple[int, dict]:
            barrier_b.wait(timeout=15)
            return http_request(base, "POST",
                                f"/api/align/manifests/{codes_b[idx]}/confirm", token)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results_b = list(pool.map(click_b, range(2)))
        statuses_b = [s for s, _ in results_b]
        check("B 同垛不同联单并发双双成功（锁串行）", statuses_b == [200, 200],
              f"statuses={statuses_b} bodies={[b for _, b in results_b]}")

        remain_b = db_scalar(db_path, "SELECT grain_remain FROM finish_stacks WHERE id=1")
        n_flow_b = db_scalar(
            db_path,
            "SELECT COUNT(*) FROM pallet_ledger_flows WHERE manifest_code IN (?,?)",
            tuple(codes_b),
        )
        check("B 合计扣减 240（4200→3960）", remain_b == 3960, f"remain={remain_b}")
        check("B 两条托盘流水", n_flow_b == 2, f"count={n_flow_b}")
        check("B 对齐锁行无残留",
              db_scalar(db_path, "SELECT COUNT(*) FROM flow_locks WHERE lock_key LIKE 'align:%'") == 0,
              "")

        # --- 场面 C：半笔假象经 API 被点名 --------------------------------
        mirage_order = f"SH-RACE-MIRAGE-{stamp}"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                """INSERT INTO ship_orders(order_code, stack_id, grains_out, customer,
                       status, created_at, operator, biz_date, manifest_code)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (mirage_order, 1, 77, "脚本注入半笔", "已出库", now_iso(),
                 "race-script", biz, ""),
            )
            conn.commit()
        finally:
            conn.close()

        st, mirages = http_request(base, "GET", "/api/align/mirages", token)
        hit = next((f for f in mirages.get("items", [])
                    if f.get("ref") == mirage_order and f.get("kind") == "已出库假象"), None)
        check("C 已出库假象（出库成功托盘悬空）被扫描点名", st == 200 and hit is not None,
              f"status={st} items={mirages.get('items')}")

        # 页面静态资源可访问（出库页 / 托盘页 / 对账页 / 总览页 / 登录页外壳）
        for path, needle in (
            ("/", "软木塞浮选分选"),
            ("/static/js/views/ship_desk.js", "ViewShipDesk"),
            ("/static/js/views/stack_desk.js", "ViewStackDesk"),
            ("/static/js/views/reconcile_desk.js", "ViewReconcileDesk"),
            ("/static/js/app.js", "对账对齐"),
        ):
            st, raw = http_request_raw(base, path)
            check(f"静态页面资源 {path}", st == 200 and needle in raw, f"status={st}")

        return _finish()
    finally:
        log_f.close()
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=10)


def http_request_raw(base: str, path: str, timeout: float = 15.0) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(base + path, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        return 0, f"{type(exc).__name__}: {exc}"


def _finish() -> int:
    print("-" * 64)
    if FAILURES:
        print(f"RACE_CF_F14_ALIGN FAIL：{len(FAILURES)} 项断言失败，通过 {PASS} 项")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print(f"RACE_CF_F14_ALIGN PASS（{PASS} 项断言全部通过）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
