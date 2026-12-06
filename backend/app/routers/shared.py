"""多人共票与代垫 API：发起、份额编辑/确认、垫付核查、财务跨单采用、
同事已偿核验、退款（原路）、重分同意、结算应收与整票完成、实际应收查询。

所有端点都经过既有会话/角色/可见范围依赖；员工无法经由本路由之外的
普通报销/票据路径绕过共票协议（services.add_line 与 create_shared_ticket 双向互斥）。
"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends

from ..db import get_db
from ..deps import current_user, require_roles
from ..serializers import payment_dict
from .. import shared as svc
from ..schemas import (
    SharedTicketIn, ShareAmountIn, ShareConfirmIn, ShareSupplementIn, ShareVerifyIn,
    ShareReturnIn, AdvanceVerifyIn, ColleagueRepayIn, ColleagueVerifyIn, SharedRefundIn,
    ReallocIn, ConsentIn, ReallocDecideIn,
)

router = APIRouter(prefix="/api/shared", tags=["shared-tickets"])

FINANCE = require_roles("finance", "admin")


@router.get("/tickets")
def list_tickets(user: sqlite3.Row = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    ids = svc.visible_ticket_ids(conn, user)
    if ids is None:
        rows = conn.execute("SELECT * FROM shared_tickets ORDER BY id DESC").fetchall()
    else:
        if not ids:
            return {"tickets": []}
        q = ",".join("?" * len(ids))
        rows = conn.execute(f"SELECT * FROM shared_tickets WHERE id IN ({q}) ORDER BY id DESC", tuple(ids)).fetchall()
    return {"tickets": [svc.ticket_dict(conn, r, with_detail=False) for r in rows]}


@router.post("/tickets")
def create_ticket(body: SharedTicketIn, user: sqlite3.Row = Depends(current_user),
                   conn: sqlite3.Connection = Depends(get_db)):
    t = svc.create_shared_ticket(conn, user, body.model_dump())
    return {"ticket": svc.ticket_dict(conn, t)}


@router.get("/queue")
def queue(user: sqlite3.Row = Depends(FINANCE), conn: sqlite3.Connection = Depends(get_db)):
    return svc.shared_queue(conn)


@router.get("/receivables")
def receivables(user: sqlite3.Row = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    return svc.receivables_overview(conn, user)


@router.get("/employees")
def employees(user: sqlite3.Row = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    """共票发起时选择参与同事（虚构演示系统，仅返回姓名/部门等协作所需公开字段）。"""
    rows = conn.execute(
        "SELECT id, username, name, role, department, manager_id FROM users "
        "WHERE active=1 AND role IN ('employee','manager') ORDER BY id"
    ).fetchall()
    return {"employees": [dict(r) for r in rows]}


@router.get("/employee-trips")
def employee_trips(employee_id: int, user: sqlite3.Row = Depends(current_user),
                   conn: sqlite3.Connection = Depends(get_db)):
    """返回某员工已批准（或已提交）的行程，供共票份额绑定各自公务行程。"""
    rows = conn.execute(
        "SELECT id, code, purpose, destinations, start_date, end_date, status, scope_note "
        "FROM trips WHERE employee_id=? AND status IN ('approved','completed','submitted') "
        "ORDER BY id DESC", (employee_id,)).fetchall()
    import json
    return {"trips": [dict(r, destinations=json.loads(r["destinations"] or "[]")) for r in rows]}


@router.get("/tickets/{ticket_id}")
def get_ticket(ticket_id: int, user: sqlite3.Row = Depends(current_user),
               conn: sqlite3.Connection = Depends(get_db)):
    t = svc.ensure_ticket_visible(conn, user, ticket_id)
    return {"ticket": svc.ticket_dict(conn, t)}


@router.get("/tickets/{ticket_id}/receivable")
def get_receivable(ticket_id: int, user: sqlite3.Row = Depends(current_user),
                   conn: sqlite3.Connection = Depends(get_db)):
    t = svc.ensure_ticket_visible(conn, user, ticket_id)
    return {"ticket_code": t["code"], "plan": svc.receivable_plan(conn, t),
            "balance": svc.ticket_balance(conn, t)}


@router.post("/tickets/{ticket_id}/verify-advance")
def verify_advance(ticket_id: int, body: AdvanceVerifyIn,
                   user: sqlite3.Row = Depends(FINANCE), conn: sqlite3.Connection = Depends(get_db)):
    t = svc.verify_advance(conn, user, ticket_id, body.verified, body.note)
    return {"ticket": svc.ticket_dict(conn, t)}


@router.post("/tickets/{ticket_id}/settle")
def settle(ticket_id: int, user: sqlite3.Row = Depends(FINANCE),
           conn: sqlite3.Connection = Depends(get_db)):
    res = svc.settle_ticket(conn, user, ticket_id)
    return {"ticket": svc.ticket_dict(conn, res["ticket"]), "plan": res["plan"],
            "loan_offset_cents": res["loan_offset_cents"],
            "payments": [payment_dict(conn, p) for p in res["payments"]]}


@router.post("/tickets/{ticket_id}/complete")
def complete(ticket_id: int, user: sqlite3.Row = Depends(FINANCE),
             conn: sqlite3.Connection = Depends(get_db)):
    return svc.complete_ticket(conn, user, ticket_id)


# ---- 份额：归属编辑 / 确认 / 补证 / 撤回 ----

@router.post("/shares/{share_id}/edit")
def edit_share(share_id: int, body: ShareAmountIn, user: sqlite3.Row = Depends(current_user),
               conn: sqlite3.Connection = Depends(get_db)):
    s = svc.update_share_allocation(conn, user, share_id, body.allocated_cents, body.expected_version)
    t = svc.get_ticket(conn, s["ticket_id"])
    return {"share": svc.share_dict(conn, s), "ticket": svc.ticket_dict(conn, t, with_detail=False)}


@router.post("/shares/{share_id}/confirm")
def confirm_share(share_id: int, body: ShareConfirmIn, user: sqlite3.Row = Depends(current_user),
                  conn: sqlite3.Connection = Depends(get_db)):
    s = svc.confirm_share(conn, user, share_id, body.note)
    return {"share": svc.share_dict(conn, s)}


@router.post("/shares/{share_id}/supplement")
def supplement_share(share_id: int, body: ShareSupplementIn, user: sqlite3.Row = Depends(current_user),
                     conn: sqlite3.Connection = Depends(get_db)):
    s = svc.supplement_share(conn, user, share_id, body.evidence)
    return {"share": svc.share_dict(conn, s)}


@router.post("/shares/{share_id}/withdraw")
def withdraw_share(share_id: int, body: ShareConfirmIn, user: sqlite3.Row = Depends(current_user),
                   conn: sqlite3.Connection = Depends(get_db)):
    s = svc.withdraw_share(conn, user, share_id, body.note or "员工撤回份额")
    return {"share": svc.share_dict(conn, s)}


# ---- 财务跨单核查采用 ----

@router.post("/shares/{share_id}/adopt")
def adopt_share(share_id: int, body: ShareVerifyIn, user: sqlite3.Row = Depends(FINANCE),
                conn: sqlite3.Connection = Depends(get_db)):
    s = svc.adopt_share(conn, user, share_id, body.recognized_cents, body.note)
    return {"share": svc.share_dict(conn, s)}


@router.post("/shares/{share_id}/return")
def return_share(share_id: int, body: ShareReturnIn, user: sqlite3.Row = Depends(FINANCE),
                conn: sqlite3.Connection = Depends(get_db)):
    s = svc.return_share(conn, user, share_id, body.reason)
    return {"share": svc.share_dict(conn, s)}


@router.post("/shares/{share_id}/reject")
def reject_share(share_id: int, body: ShareReturnIn, user: sqlite3.Row = Depends(FINANCE),
                 conn: sqlite3.Connection = Depends(get_db)):
    s = svc.reject_share(conn, user, share_id, body.reason)
    return {"share": svc.share_dict(conn, s)}


# ---- 同事间已偿事实链 ----

@router.post("/tickets/{ticket_id}/repayments")
def register_repayment(ticket_id: int, body: ColleagueRepayIn,
                       user: sqlite3.Row = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    r = svc.register_colleague_repayment(
        conn, user, ticket_id, body.share_id, body.amount_cents,
        body.receipt_ref, body.note, body.sim_script)
    return {"repayment": svc.repayment_dict(conn, r)}


@router.post("/repayments/{rid}/verify")
def verify_repayment(rid: int, body: ColleagueVerifyIn, user: sqlite3.Row = Depends(FINANCE),
                    conn: sqlite3.Connection = Depends(get_db)):
    r = svc.verify_colleague_repayment(conn, user, rid, body.confirmed, body.note)
    return {"repayment": svc.repayment_dict(conn, r)}


@router.post("/repayments/{rid}/query")
def query_repayment(rid: int, user: sqlite3.Row = Depends(require_roles("cashier", "finance", "admin")),
                    conn: sqlite3.Connection = Depends(get_db)):
    r = svc.query_colleague_repayment(conn, user, rid)
    return {"repayment": svc.repayment_dict(conn, r)}


# ---- 退款（服务端强制只退原刷卡人；通道执行复用 /api/cashier/payments/{id}/execute|query）----

@router.post("/tickets/{ticket_id}/refunds")
def create_refund(ticket_id: int, body: SharedRefundIn, user: sqlite3.Row = Depends(current_user),
                 conn: sqlite3.Connection = Depends(get_db)):
    r = svc.create_refund(conn, user, ticket_id, body.amount_cents, body.reason,
                          body.receipt_ref, body.sim_script)
    return {"refund": svc.refund_dict(conn, r)}


# ---- 重分：申请 / 相关人同意 / 财务批准 ----

@router.post("/tickets/{ticket_id}/reallocations")
def create_reallocation(ticket_id: int, body: ReallocIn, user: sqlite3.Row = Depends(current_user),
                        conn: sqlite3.Connection = Depends(get_db)):
    ra = svc.create_reallocation(conn, user, ticket_id,
                                 [it.model_dump() for it in body.splits], body.reason)
    return {"reallocation": svc.reallocation_dict(conn, ra)}


@router.post("/reallocations/{rid}/consent")
def consent_reallocation(rid: int, body: ConsentIn, user: sqlite3.Row = Depends(current_user),
                         conn: sqlite3.Connection = Depends(get_db)):
    ra = svc.consent_reallocation(conn, user, rid, body.decision, body.note)
    return {"reallocation": svc.reallocation_dict(conn, ra)}


@router.post("/reallocations/{rid}/decide")
def decide_reallocation(rid: int, body: ReallocDecideIn, user: sqlite3.Row = Depends(FINANCE),
                        conn: sqlite3.Connection = Depends(get_db)):
    ra = svc.decide_reallocation(conn, user, rid, body.approve, body.note)
    return {"reallocation": svc.reallocation_dict(conn, ra)}
