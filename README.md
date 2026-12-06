# 31-corkfloat · 软木塞浮选分选台

**所属领域**：其它垂类  
**子方向**：软木·密度浮选封存与成品垛发出

## 主链路

冲坯批次登记 → 密度浮选封存 → 孔径/外观检选 → 蒸煮消毒结批 → 成品垛位 → 出库扣垛粒数

## 技术栈

- FastAPI + Vue 3（CDN）+ SQLite
- 环境变量 `CORKFLOAT_DB`（默认 `data/corkfloat.db`，容器内 `/data/corkfloat.db`）
- 本机端口 **13540**

## 账号

| 账号 | 口令 | 角色 |
| --- | --- | --- |
| corker | float-demo | 可写 |
| viewer | float-demo | 只读 |

## 一键起栈（交付）

```bash
cd projects/31-corkfloat
docker compose up -d --build
```

浏览器访问：http://127.0.0.1:13524/

## 开发 / 冒烟

```bash
pip install -r requirements.txt
set CORKFLOAT_DB=data/corkfloat.db
pytest
uvicorn app:app --host 127.0.0.1 --port 13540
```

## 骨架一句话（出题用）

浮选密度封存与孔径检选升正、消毒结批与出库扣垛之间的不变量，可迫模型在「整批事务封存」与「分段影子封存」等写路径上择一。

## cf_f14（corkfloat-14）· 出库粒数与托盘台账同笔对齐

抽盘口径：出库粒数单（`ship_orders`）与托盘扣减流水（`pallet_ledger_flows`）必须在同一张**对齐联单**（`align_manifests`）上对上**同一业务日、同一粒数**才计收口；错日对齐不算收口。

落库架构选边 —— **联单边（对齐意图联单 + 确认同笔写入）**：

1. `POST /api/align/manifests` 只生成「对齐意图联单」（状态 `意向`）：此阶段不写粒数单、不写托盘流水、不动垛余，托盘扣减列保持原值。
2. `POST /api/align/manifests/{code}/confirm` 在 `align:stack:{stack_id}` 出库托盘对齐锁（`flow_locks` 唯一锁行）与 `BEGIN IMMEDIATE` 即时事务内，把粒数单与托盘扣减流水放进**同一次提交**：任何一侧报错两侧全部撤销，不留半边成功；垛余用 `UPDATE ... WHERE grain_remain >= ?` 条件扣减防超卖。
3. `GET /api/align/reconcile` 做联单三方核对（单据齐全 / 粒数相等 / 业务日相同）；`GET /api/align/mirages` 分测点名三类假象：**已出库假象**（粒数单成功托盘悬空）、**已扣托假象**（托盘已扣无粒数单）、**联单已齐假象**（联单/页面自称对齐但两侧缺账或数量不符），以及**错日对齐**。
4. 并发：同一联单两人同时确认恰一人成功（另一人 400 且不重复落账）；同一垛不同联单并发由锁串行化、合计正确。服务端按工作线程持有 SQLite 连接（`app.conn()` 线程本地），配合 `busy_timeout`。

页面走访：出库页（联单生成 / 确认 / 撤销 + 粒数单）、托盘页（垛场台账 + 托盘扣减流水）、新增**对账对齐页**（假象点名 + 三方核对明细）、总览页（对齐联单/异常指标）、登录页（corker 可写 / viewer 只读维持不变）。

测试与竞赛脚本（先红后改）：

```bash
pytest tests/cf_f14_count_align.py   # 同笔对齐 / 同日收口 / 回滚 / 登录权限 / 旧库迁移
pytest tests/cf_f14_mirage_align.py  # 三类假象分测
pytest tests/cf_f14_race_align.py    # 锁争用 + 线程并发 + HTTP 双击 + 脚本端到端
python scripts/race_cf_f14_align.py  # 自启 uvicorn 并发 HTTP 演练，末行 RACE_CF_F14_ALIGN PASS
```

## 空桩

- `backend/density_stub.py` — 外置密度计
- `backend/optic_stub.py` — 孔径光学仪
