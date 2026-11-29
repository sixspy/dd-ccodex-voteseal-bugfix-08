"""BUGFIX-08 冻会消缺 · 红测丙（争用）。

本测盯：两路「冻结公示互斥」无锁双成。
双会话（freeze / publish）并发打同一议事会 gate 锁，败方不得双成，
争用段物理分开（终态无僵锁），并覆盖确定性 gate 占用与败方留痕。

压锁脚本调用 duel_pub_frozen（scripts/duel_pub_frozen.py）。
本测只谈冻会仍公示互斥，不并入引用作废、截止仍投票、撤单仍撮等他题。
"""
from __future__ import annotations

import importlib.util
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "test_bug08_race.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from app import app  # noqa: E402


def _load_duel():
    spec = importlib.util.spec_from_file_location(
        "duel_pub_frozen", ROOT / "scripts" / "duel_pub_frozen.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


duel = _load_duel()


@pytest.fixture(scope="module")
def client():
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _headers(client, username="admin", password="admin123"):
    r = client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _seed(client, h):
    stamp = int(time.time() * 1000)
    cid = client.post(
        "/api/councils",
        headers=h,
        json={"code": f"GOV-RC-{stamp}", "title": "争用冻会-红丙", "note": "bugfix08"},
    ).json()["id"]
    sid = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": f"SNAP-RC-{stamp}", "council_id": cid, "block_label": "b-rc"},
    ).json()["id"]
    pid = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": f"PROP-RC-{stamp}",
            "council_id": cid,
            "title": "争用提案",
            "body": "红丙",
            "calldata_digest": "cd_rc_08",
        },
    ).json()["id"]
    client.post(f"/api/snapshots/{sid}/freeze", headers=h)
    return cid, sid, pid


def test_concurrent_freeze_publish_never_double_success(client):
    """多轮双会话争用：freeze 与 publish 绝不双成，无僵锁（压锁脚本 duel_pub_frozen）。"""
    summary = duel.duel_pub_frozen(rounds=15)
    assert summary["double_success"] == []
    assert summary["stale_gate_locks"] == []
    assert summary["rounds"] == 15


def test_held_gate_lock_blocks_publish_and_only_leaves_trace(client):
    """确定性争用：gate 锁被他人占用时 publish 必须 409，提案零改，仅留拒绝痕。"""
    h_admin = _headers(client, "admin", "admin123")
    h_holder = _headers(client, "delegate", "delegate123")
    cid, sid, pid = _seed(client, h_admin)

    # 他人显式占用该议事会 gate 锁（争用段物理分开的确定性证据）
    r = client.post(
        "/api/locks/acquire",
        headers=h_holder,
        json={"resource_key": f"council-gate:{cid}", "reason": "red-race-hold"},
    )
    assert r.status_code == 200, r.text

    r = client.post(
        f"/api/proposals/{pid}/publish",
        headers=h_admin,
        json={"snapshot_id": sid, "voting_secs": 60},
    )
    assert r.status_code == 409, r.text
    prop = client.get(f"/api/proposals/{pid}", headers=h_admin).json()
    assert prop["status"] == "draft"
    assert prop["snapshot_id"] is None

    # 持锁人释放后恢复可公示（锁是争用段而非永久封禁）
    r = client.post(
        "/api/locks/release",
        headers=h_holder,
        json={"resource_key": f"council-gate:{cid}"},
    )
    assert r.status_code == 200
    r = client.post(
        f"/api/proposals/{pid}/publish",
        headers=h_admin,
        json={"snapshot_id": sid, "voting_secs": 60},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "voting"


def test_freeze_winner_blocks_subsequent_publish(client):
    """争用败方留痕口径：冻结先成后，同会后续公示一律拒写。"""
    h = _headers(client)
    stamp = int(time.time() * 1000)
    cid = client.post(
        "/api/councils",
        headers=h,
        json={"code": f"GOV-RW-{stamp}", "title": "冻胜-红丙", "note": "bugfix08"},
    ).json()["id"]
    sid = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": f"SNAP-RW-{stamp}", "council_id": cid, "block_label": "b-rw"},
    ).json()["id"]
    pid = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": f"PROP-RW-{stamp}",
            "council_id": cid,
            "title": "冻后公示",
            "body": "x",
            "calldata_digest": "cd_rw",
        },
    ).json()["id"]
    client.post(f"/api/snapshots/{sid}/freeze", headers=h)
    assert client.post(f"/api/councils/{cid}/freeze", headers=h).status_code == 200

    r = client.post(
        f"/api/proposals/{pid}/publish",
        headers=h,
        json={"snapshot_id": sid, "voting_secs": 60},
    )
    assert r.status_code == 409
    assert client.get(f"/api/proposals/{pid}", headers=h).json()["status"] == "draft"
    # 终态无残留 gate 锁
    locks = client.get("/api/locks", headers=h).json()
    assert [lk for lk in locks if lk["resource_key"] == f"council-gate:{cid}"] == []
