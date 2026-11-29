"""审计查询。"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from auth import current_user
from db import connect, rows_to_list

router = APIRouter(prefix="/api/audit", tags=["audit"])


@router.get("")
def list_audit(limit: int = 100, action: str | None = None, user=Depends(current_user)):
    limit = max(1, min(limit, 500))
    with connect() as conn:
        # BUGFIX-08：支持按 action 过滤拒绝痕（如 proposal.publish.denied）
        if action:
            rows = conn.execute(
                "SELECT * FROM audit_logs WHERE action=? ORDER BY id DESC LIMIT ?",
                (action, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return rows_to_list(rows)
