"""cf_f14（corkfloat-14）测试共用夹具。

主链路：出库粒数单（ship_orders）与托盘台账扣减流水（pallet_ledger_flows）
必须经「对齐联单」同笔对齐、同一业务日收口；并发由出库托盘对齐锁仲裁。

每个用例使用独立临时 SQLite 文件，绝不触碰 data/corkfloat.db。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.db import bootstrap  # noqa: E402


@pytest.fixture()
def cf_db(tmp_path: Path):
    """引导一份带种子的独立库，返回 (connection, db_path)。"""
    db_path = tmp_path / "cf_f14.db"
    conn = bootstrap(db_path)
    try:
        yield conn, db_path
    finally:
        conn.close()


@pytest.fixture()
def cf_conn(cf_db):
    conn, _ = cf_db
    return conn


@pytest.fixture()
def cf_client(cf_db, monkeypatch):
    """FastAPI TestClient，把 app 的全局连接替换为本用例库连接。"""
    from fastapi.testclient import TestClient

    import app as app_mod

    conn, _ = cf_db
    monkeypatch.setattr(app_mod, "conn", lambda: conn)
    with TestClient(app_mod.app) as client:
        yield client


def _login(client, username: str, password: str) -> dict[str, str]:
    r = client.post("/api/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"X-Token": r.json()["token"]}


@pytest.fixture()
def corker_headers(cf_client):
    return _login(cf_client, "corker", "float-demo")


@pytest.fixture()
def viewer_headers(cf_client):
    return _login(cf_client, "viewer", "float-demo")
