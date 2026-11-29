"""BUGFIX-08 冻会消缺 · 红测乙（假绿）。

本测盯：提案页把冻结会投票当成合法公示的假绿。
冻会拦截不能只改页角标点缀，但读侧必须跨表带出议事会态，让冻结会的票案
在提案页/投票快照页被明确标成「冻结·禁公示」，禁止渲染成普通绿色 voting 假绿。

假绿跨服务安置：
  - 提案服务（proposals_svc）读接口须联表 councils 带出 council_status/council_code；
  - 快照服务（snapshots_svc）读接口须带出 council_status；
  - 前端提案页 proposals_view.js 须按 council_status 渲染冻结态，且冻会草案不给公示入口；
  - 前端议事会页 councils_view.js 须对 frozen 明示「冻结·禁公示」。
本测只核冻会公示证据，不并入截止仍投票、引用作废、撤单仍撮等他题。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))
FRONT = ROOT / "frontend" / "js" / "views"

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "test_bug08_fake.db"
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


def _seed(client, h):
    stamp = int(time.time() * 1000)
    cid = client.post(
        "/api/councils",
        headers=h,
        json={"code": f"GOV-FG-{stamp}", "title": "假绿冻会-红乙", "note": "bugfix08"},
    ).json()["id"]
    sid = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": f"SNAP-FG-{stamp}", "council_id": cid, "block_label": "b-fg"},
    ).json()["id"]
    pid = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": f"PROP-FG-{stamp}",
            "council_id": cid,
            "title": "假绿票案",
            "body": "红乙",
            "calldata_digest": "cd_fg_08",
        },
    ).json()["id"]
    client.post(f"/api/snapshots/{sid}/freeze", headers=h)
    client.post(f"/api/councils/{cid}/freeze", headers=h)
    return cid, sid, pid


def test_proposal_payload_carries_council_status(client):
    """提案读接口必须联表带出议事会态，读侧不得对冻结会失明。"""
    h = _headers(client)
    cid, sid, pid = _seed(client, h)

    detail = client.get(f"/api/proposals/{pid}", headers=h).json()
    assert detail.get("council_status") == "frozen", "提案详情须带 council_status=frozen"
    assert detail.get("council_id") == cid

    rows = client.get("/api/proposals", headers=h).json()
    hit = next(r for r in rows if r["id"] == pid)
    assert hit.get("council_status") == "frozen", "提案列表须带 council_status=frozen"


def test_snapshot_payload_carries_council_status(client):
    """投票快照读接口须带出议事会态，冻会快照不得呈现为普通可用绿。"""
    h = _headers(client)
    cid, sid, pid = _seed(client, h)

    detail = client.get(f"/api/snapshots/{sid}", headers=h).json()
    assert detail.get("council_status") == "frozen"

    rows = client.get("/api/snapshots", headers=h).json()
    hit = next(r for r in rows if r["id"] == sid)
    assert hit.get("council_status") == "frozen"


def test_proposal_view_marks_frozen_and_blocks_publish_entry():
    """提案页须对冻会票案显冻结标记，且冻会草案不渲染公示投票入口（杜绝假绿按钮）。"""
    view = (FRONT / "proposals_view.js").read_text(encoding="utf-8")
    assert "council_status" in view, "提案页须读取 council_status"
    assert "frozen" in view, "提案页须有 frozen 分支"
    # 公示按钮须受议事会态门禁，不能只凭 draft 就给公示入口
    assert "council_status==='active'" in view or 'council_status==="active"' in view, (
        "公示投票按钮须加 council_status active 门禁"
    )


def test_council_view_declares_frozen_publish_ban():
    """议事会页须对 frozen 明示禁公示，而非仅一个无色 status 角标。"""
    view = (FRONT / "councils_view.js").read_text(encoding="utf-8")
    assert "禁公示" in view, "议事会页须明示冻结·禁公示"


def test_no_frozen_council_proposal_rendered_as_plain_voting_green(client):
    """端到端：冻结会议案即便存在，也不得在提案接口被当成无标记的普通 voting 票案。"""
    h = _headers(client)
    cid, sid, pid = _seed(client, h)
    # 冻会公示写口已封（与红测甲同源），尝试公示必被拒
    r = client.post(
        f"/api/proposals/{pid}/publish",
        headers=h,
        json={"snapshot_id": sid, "voting_secs": 60},
    )
    assert r.status_code == 409
    prop = client.get(f"/api/proposals/{pid}", headers=h).json()
    assert prop["status"] == "draft"
    assert prop.get("council_status") == "frozen", "冻会票案须可被读侧识别为冻结，禁止假绿"
