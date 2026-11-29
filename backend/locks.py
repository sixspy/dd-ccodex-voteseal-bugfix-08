"""资源争用锁。"""
from __future__ import annotations

import threading
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user
from db import audit, connect, row_to_dict, rows_to_list

router = APIRouter(prefix="/api/locks", tags=["locks"])

# BUGFIX-08：同进程多线程（uvicorn worker / TestClient）下，SQLite 跨连接事务交错
# 会让 DB 行锁无法提供可靠临界区。gate 锁以进程内 RLock 为权威互斥，
# resource_locks 表保留为争用留痕与手动占用入口。
_GATE_LOCKS: dict[str, threading.RLock] = {}
_GATE_LOCKS_GUARD = threading.Lock()


def _gate_lock(resource_key: str) -> threading.RLock:
    with _GATE_LOCKS_GUARD:
        lk = _GATE_LOCKS.get(resource_key)
        if lk is None:
            lk = threading.RLock()
            _GATE_LOCKS[resource_key] = lk
        return lk


class LockBody(BaseModel):
    resource_key: str
    reason: str = ""


def try_acquire(conn, resource_key: str, holder: str, reason: str = "") -> bool:
    # 给连接设忙等，SQLite 写锁冲突时排队而不是立即抛 database is locked
    conn.execute("PRAGMA busy_timeout=5000")
    gate = _gate_lock(resource_key)
    # 非阻塞抢 gate：拿到进程锁者才进入临界区，败方立即返回 False（败方不得双成）
    if not gate.acquire(blocking=False):
        return False
    existing = conn.execute(
        "SELECT * FROM resource_locks WHERE resource_key=?", (resource_key,)
    ).fetchone()
    if existing and existing["holder"] != holder:
        # 手动占用（/api/locks/acquire）等外部持锁：释放本线程刚拿到的 gate 并判败
        gate.release()
        return False
    if existing:
        # 同持锁人重入：gate 已持有，直接成功
        return True
    conn.execute(
        "INSERT OR IGNORE INTO resource_locks(resource_key,holder,reason,created_at) "
        "VALUES(?,?,?,?)",
        (resource_key, holder, reason, time.time()),
    )
    return True


def release(conn, resource_key: str, holder: str | None = None) -> None:
    gate = _gate_lock(resource_key)
    if holder:
        conn.execute(
            "DELETE FROM resource_locks WHERE resource_key=? AND holder=?",
            (resource_key, holder),
        )
    else:
        conn.execute("DELETE FROM resource_locks WHERE resource_key=?", (resource_key,))
    try:
        gate.release()
    except RuntimeError:
        # 未持有（如手动 DELETE 清理）：幂等放行
        pass


@router.get("")
def list_locks(user=Depends(current_user)):
    with connect() as conn:
        return rows_to_list(conn.execute("SELECT * FROM resource_locks ORDER BY id DESC").fetchall())


@router.post("/acquire")
def acquire_lock(body: LockBody, user=Depends(current_user)):
    with connect() as conn:
        ok = try_acquire(conn, body.resource_key, user["username"], body.reason)
        if not ok:
            row = conn.execute(
                "SELECT * FROM resource_locks WHERE resource_key=?", (body.resource_key,)
            ).fetchone()
            raise HTTPException(409, f"资源已被占用：{row['holder']}")
        audit(conn, user["username"], "lock.acquire", body.resource_key, body.reason)
        conn.commit()
        return {"ok": True, "resource_key": body.resource_key}


@router.post("/release")
def release_lock(body: LockBody, user=Depends(current_user)):
    with connect() as conn:
        release(conn, body.resource_key, user["username"])
        audit(conn, user["username"], "lock.release", body.resource_key, body.reason)
        conn.commit()
        return {"ok": True}
