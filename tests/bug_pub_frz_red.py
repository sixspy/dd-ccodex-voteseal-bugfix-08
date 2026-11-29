"""BUGFIX-08 冻会消缺 · 红测甲（拒写）。

复现打底：冻结议事会 publish 成功。
本测盯：冻结会下正式提案整笔拒写，正式提案不得变 voting（甲路径）。

口径：冻结会公示必须拦截写口——POST /api/proposals/{id}/publish
对 frozen 议事会必须 409，proposals 正式表零改：
  - status 仍为 draft，不得变 voting；
  - snapshot_id 仍为 NULL、published_at / voting_ends_at 仍为 NULL；
  - 不产生 proposal.publish 成功审计。
仅本枪有效：本文件只谈冻会仍公示，不并入引用作废、截止仍投票等他题。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "test_bug08_red.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from app import app  # noqa: E402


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


def _seed_active_then_freeze(client, h) -> tuple[int, int, int]:
    """active 期建会/快照/草案并冻快照，随后冻会，返回 (cid, sid, pid)。"""
    stamp = int(time.time() * 1000)
    cid = client.post(
        "/api/councils",
        headers=h,
        json={"code": f"GOV-AF-{stamp}", "title": "先活后冻-红甲", "note": "bugfix08"},
    ).json()["id"]
    sid = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": f"SNAP-AF-{stamp}", "council_id": cid, "block_label": "b-af"},
    ).json()["id"]
    pid = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": f"PROP-AF-{stamp}",
            "council_id": cid,
            "title": "冻会下待公示提案",
            "body": "红甲复现",
            "calldata_digest": "cd_frz_08",
        },
    ).json()["id"]
    client.post(f"/api/snapshots/{sid}/freeze", headers=h)
    r = client.post(f"/api/councils/{cid}/freeze", headers=h)
    assert r.status_code == 200
    return cid, sid, pid


def test_publish_on_frozen_council_is_rejected(client):
    """冻结议事会公示必须整笔拒写（甲路径），返回 409。"""
    h = _headers(client)
    cid, sid, pid = _seed_active_then_freeze(client, h)

    r = client.post(
        f"/api/proposals/{pid}/publish",
        headers=h,
        json={"snapshot_id": sid, "voting_secs": 60},
    )
    assert r.status_code == 409, r.text
    # 报错须点名议事会未激活/冻结，而非其它无关错误
    assert "议事会" in r.json()["detail"]


def test_formal_proposal_never_becomes_voting_under_frozen_council(client):
    """拒写后正式提案零改：仍 draft，快照/公示/截止时间均不得落库。"""
    h = _headers(client)
    cid, sid, pid = _seed_active_then_freeze(client, h)

    before = client.get(f"/api/proposals/{pid}", headers=h).json()
    assert before["status"] == "draft"
    assert before["snapshot_id"] is None

    r = client.post(
        f"/api/proposals/{pid}/publish",
        headers=h,
        json={"snapshot_id": sid, "voting_secs": 60},
    )
    assert r.status_code == 409

    after = client.get(f"/api/proposals/{pid}", headers=h).json()
    assert after["status"] == "draft", "冻结会拒写后正式提案不得变 voting"
    assert after["snapshot_id"] is None, "拒写不得回写公示快照"
    assert after["published_at"] is None, "拒写不得落 published_at"
    assert after["voting_ends_at"] is None, "拒写不得落 voting_ends_at"


def test_frozen_council_block_leaves_no_success_publish_audit(client):
    """拒写不得留下 proposal.publish 成功审计（拦截只留拒绝痕，不留升正痕）。"""
    h = _headers(client)
    cid, sid, pid = _seed_active_then_freeze(client, h)
    prop_code = client.get(f"/api/proposals/{pid}", headers=h).json()["code"]

    r = client.post(
        f"/api/proposals/{pid}/publish",
        headers=h,
        json={"snapshot_id": sid, "voting_secs": 60},
    )
    assert r.status_code == 409

    logs = client.get("/api/audit?limit=500", headers=h).json()
    success_pub = [
        x for x in logs if x["action"] == "proposal.publish" and x["target"] == prop_code
    ]
    assert success_pub == [], "冻结会拒写不得产生 proposal.publish 成功审计"


def test_frozen_council_block_leaves_denied_trace(client):
    """拒写须留拒绝痕（抢败只留痕）：proposal.publish.denied 可经审计 action 过滤查到。"""
    h = _headers(client)
    cid, sid, pid = _seed_active_then_freeze(client, h)
    prop_code = client.get(f"/api/proposals/{pid}", headers=h).json()["code"]

    r = client.post(
        f"/api/proposals/{pid}/publish",
        headers=h,
        json={"snapshot_id": sid, "voting_secs": 60},
    )
    assert r.status_code == 409

    denied = client.get(
        "/api/audit?limit=500&action=proposal.publish.denied", headers=h
    ).json()
    hit = [x for x in denied if x["target"] == prop_code]
    assert hit, "冻结会拒写须留 proposal.publish.denied 拒绝痕"
    assert all(x["action"] == "proposal.publish.denied" for x in denied)


def test_publish_succeeds_after_reactivate(client):
    """终修态：冻结会须激活后方可公示；激活后同草案可正常升 voting。"""
    h = _headers(client)
    cid, sid, pid = _seed_active_then_freeze(client, h)

    # 冻结态先确认被拦
    r = client.post(
        f"/api/proposals/{pid}/publish",
        headers=h,
        json={"snapshot_id": sid, "voting_secs": 60},
    )
    assert r.status_code == 409

    # 激活后放行
    r = client.post(f"/api/councils/{cid}/activate", headers=h)
    assert r.status_code == 200
    assert r.json()["status"] == "active"
    r = client.post(
        f"/api/proposals/{pid}/publish",
        headers=h,
        json={"snapshot_id": sid, "voting_secs": 60},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "voting"
    assert r.json()["snapshot_id"] == sid


def test_seeded_frozen_council_blocks_publish(client):
    """种子冻结议事会 GOV-FROZEN（id=3）同样封死公示写口。"""
    h = _headers(client)
    councils = {c["code"]: c for c in client.get("/api/councils", headers=h).json()}
    frozen = councils["GOV-FROZEN"]
    assert frozen["status"] == "frozen"
    cid = frozen["id"]

    stamp = int(time.time() * 1000)
    # 直接走库造一个同会 draft 与 frozen 快照（API 在 frozen 会禁止新建，绕过建草案仅为构造现场）
    with dbmod.connect() as conn:
        now = time.time()
        sid = conn.execute(
            "INSERT INTO power_snapshots(code,council_id,block_label,status,total_power,created_at,frozen_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (f"SNAP-SEED-{stamp}", cid, "b-seed", "frozen", 100.0, now, now),
        ).lastrowid
        pid = conn.execute(
            "INSERT INTO proposals(code,council_id,snapshot_id,title,body,calldata_digest,status,author,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                f"PROP-SEED-{stamp}", cid, None, "种子冻会草案", "x", "cd_seed",
                "draft", "admin", now,
            ),
        ).lastrowid
        conn.commit()

    r = client.post(
        f"/api/proposals/{pid}/publish",
        headers=h,
        json={"snapshot_id": sid, "voting_secs": 60},
    )
    assert r.status_code == 409
    assert client.get(f"/api/proposals/{pid}", headers=h).json()["status"] == "draft"
