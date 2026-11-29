"""BUGFIX-08 压锁：冻结 vs 公示 争用双会话（冻结公示互斥）。

口径：双会话修「冻结公示互斥」，败方不得双成；争用段物理分开。
同议事会 gate 锁（council-gate:{cid}）上，freeze 与 publish 两路并发：
  - 同一轮里两路不得都成功（败方必须 409 拒写）；
  - 公示成功只可能发生在议事会仍 active 的窗口，且正式提案确为 voting；
  - 冻结成功后该会任何公示都必须被拒；
  - 每轮结束锁必须释放干净，不留僵锁。

可独立运行：  .venv/bin/python scripts/duel_pub_frozen.py
也可被红测丙 import 调用 duel_pub_frozen(...)。
仅服务本枪冻会仍公示，不涉他题。
"""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import db as dbmod  # noqa: E402

# 独立运行时使用专属压测库；被测试 import 时由测试侧先定 DB_PATH
if "duel" not in dbmod.DB_PATH.name:
    dbmod.DB_PATH = ROOT / "data" / "test_bug08_duel.db"
    if dbmod.DB_PATH.exists():
        dbmod.DB_PATH.unlink()

from fastapi.testclient import TestClient  # noqa: E402

from app import app  # noqa: E402


def _login(client: TestClient, username: str = "admin", password: str = "admin123") -> dict:
    r = client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _fresh_council_draft_snapshot(client: TestClient, h: dict) -> tuple[int, int, int]:
    """每轮造一个全新 active 议事会 + frozen 快照 + draft 提案。"""
    stamp = int(time.time() * 1000)
    cid = client.post(
        "/api/councils",
        headers=h,
        json={"code": f"GOV-DUEL-{stamp}", "title": "争用议事会", "note": "duel08"},
    ).json()["id"]
    sid = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": f"SNAP-DUEL-{stamp}", "council_id": cid, "block_label": "b-duel"},
    ).json()["id"]
    pid = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": f"PROP-DUEL-{stamp}",
            "council_id": cid,
            "title": "争用公示提案",
            "body": "duel",
            "calldata_digest": "cd_duel_08",
        },
    ).json()["id"]
    client.post(f"/api/snapshots/{sid}/freeze", headers=h).raise_for_status()
    return cid, sid, pid


def _call(fn, bucket: dict, key: str) -> None:
    try:
        resp = fn()
        bucket[key] = {"ok": resp.status_code in (200, 201), "status": resp.status_code, "body": _safe_json(resp)}
    except Exception as exc:  # 连接级失败也算败，绝不允许静默双成
        bucket[key] = {"ok": False, "status": 0, "body": {"error": repr(exc)}}


def _safe_json(resp):
    try:
        return resp.json()
    except Exception:
        return {"text": getattr(resp, "text", "")}


def duel_once(client: TestClient, h: dict) -> dict[str, Any]:
    """单轮双会话争用，返回两路结果与终态。"""
    cid, sid, pid = _fresh_council_draft_snapshot(client, h)
    barrier = threading.Barrier(2)
    out: dict[str, Any] = {}

    def freeze_call():
        barrier.wait()
        return client.post(f"/api/councils/{cid}/freeze", headers=h)

    def publish_call():
        barrier.wait()
        return client.post(
            f"/api/proposals/{pid}/publish",
            headers=h,
            json={"snapshot_id": sid, "voting_secs": 60},
        )

    t_f = threading.Thread(target=_call, args=(freeze_call, out, "freeze"))
    t_p = threading.Thread(target=_call, args=(publish_call, out, "publish"))
    t_f.start()
    t_p.start()
    t_f.join(timeout=30)
    t_p.join(timeout=30)

    council = client.get(f"/api/councils/{cid}", headers=h).json()
    proposal = client.get(f"/api/proposals/{pid}", headers=h).json()
    locks = client.get("/api/locks", headers=h).json()
    gate_left = [lk for lk in locks if lk["resource_key"] == f"council-gate:{cid}"]
    return {
        "cid": cid,
        "sid": sid,
        "pid": pid,
        "freeze": out["freeze"],
        "publish": out["publish"],
        "council_status": council["status"],
        "proposal_status": proposal["status"],
        "gate_lock_left": gate_left,
    }


def assert_round_invariants(round_result: dict) -> None:
    """每轮硬不变量：禁止双成、终态自洽、争用段不留僵锁。"""
    f_ok = round_result["freeze"]["ok"]
    p_ok = round_result["publish"]["ok"]

    # 败方不得双成：同轮 freeze 与 publish 不允许都 2xx
    assert not (f_ok and p_ok), (
        f"冻结公示互斥被破坏，两路双成：{round_result}"
    )
    # 公示若成功，议事会终态必须仍 active 且提案确为 voting
    if p_ok:
        assert round_result["council_status"] == "active", round_result
        assert round_result["proposal_status"] == "voting", round_result
        assert f_ok is False, round_result
    # 冻结若成功，提案必须仍是 draft（公示被拒），终态 frozen
    if f_ok:
        assert round_result["council_status"] == "frozen", round_result
        assert round_result["proposal_status"] == "draft", round_result
        assert p_ok is False, round_result
    # 争用段物理分开：每轮结束 gate 锁必须释放，禁止僵锁
    assert round_result["gate_lock_left"] == [], round_result


def duel_pub_frozen(rounds: int = 20) -> dict[str, Any]:
    """跑 rounds 轮争用，逐轮校验不变量，返回汇总。"""
    dbmod.init_db()
    results: list[dict] = []
    with TestClient(app) as client:
        h = _login(client)
        for _ in range(rounds):
            r = duel_once(client, h)
            assert_round_invariants(r)
            results.append(r)

    summary = {
        "rounds": rounds,
        "freeze_wins": sum(1 for r in results if r["freeze"]["ok"]),
        "publish_wins": sum(1 for r in results if r["publish"]["ok"]),
        "double_success": [r for r in results if r["freeze"]["ok"] and r["publish"]["ok"]],
        "stale_gate_locks": [r for r in results if r["gate_lock_left"]],
    }
    assert summary["double_success"] == [], "存在双成轮，冻结公示互斥失败"
    assert summary["stale_gate_locks"] == [], "存在未释放 gate 僵锁"
    return summary


if __name__ == "__main__":
    n = int(os.environ.get("DUEL_ROUNDS", "20"))
    print(f"[duel_pub_frozen] rounds={n} db={dbmod.DB_PATH}")
    summary = duel_pub_frozen(rounds=n)
    print("[duel_pub_frozen] OK", summary)
