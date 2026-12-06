"""多人共票 + 代垫办理领域服务与序列化。

本项目在主任务「净额结清 net_offset」之外，为「一张原票、多人公务归属、一人刷卡垫付」
选择并唯一实现 **分部占用协议（partial_occupation）**：

  1. 一张原票（receipts 行）只对应一张 shared_tickets：票号/票面/实付凭证/实际垫款人唯一；
  2. 每个参与员工按其「已批准公务行程」形成一份 shared_shares，各自部门成本与合规结论独立；
  3. 员工确认后份额即占用票额；财务跨单核查采用（adopt）后形成正式费用与清算应付；
     已正式采用的份额不可由本人直接改数，改分必须发起 reallocation 并经受影响相关人同意、
     财务批准，已付部分走 shared_adjustments 差分链，原转账与分录不删；
  4. 票额剩余 = 票面 − 已确认退款 − 各有效份额当前归属合计，所有改分用单条条件 UPDATE
     原子守卫 + 票据乐观版本号，两人并发修改也不可能把总额改成超过票面；
  5. 公司实际收款人只由两类事实决定：真实垫款人（ticket.payer_user_id）与
     财务已确认的员工间已偿（shared_colleague_repayments.status='confirmed'）；
     未知/未核转账绝不改变收款人；员工间事实与公司付款（payment_orders）分别留链；
  6. 退款只能退给原刷卡人（refund_to_user_id 服务端强制=payer）；
  7. 垫款人本人份额若挂有已到账基础借款，按主任务 net-offset 口径在共票结算时抵扣一次
     （shared_loan_offsets 去重，loan_dict 余额同步扣除），不与任何普通报销结算重复冲借款。
"""
from __future__ import annotations

import secrets
import sqlite3
from typing import Any

from . import ledger as L
from .audit import audit
from .errors import ApiError, ConflictError, NotFoundError, PermissionError_, ValidationError_
from .money import cents_to_yuan
from .timeutil import iso
from .services import gen_code, get_user, payout_label


# ---------------------------------------------------------------- 基础查询

def get_ticket(conn: sqlite3.Connection, ticket_id: int) -> sqlite3.Row:
    t = conn.execute("SELECT * FROM shared_tickets WHERE id=?", (ticket_id,)).fetchone()
    if not t:
        raise NotFoundError("共票单")
    return t


def get_share(conn: sqlite3.Connection, share_id: int) -> sqlite3.Row:
    s = conn.execute("SELECT * FROM shared_shares WHERE id=?", (share_id,)).fetchone()
    if not s:
        raise NotFoundError("共票份额")
    return s


def get_repayment(conn: sqlite3.Connection, rid: int) -> sqlite3.Row:
    r = conn.execute("SELECT * FROM shared_colleague_repayments WHERE id=?", (rid,)).fetchone()
    if not r:
        raise NotFoundError("同事已偿凭证")
    return r


def get_realloc(conn: sqlite3.Connection, rid: int) -> sqlite3.Row:
    r = conn.execute("SELECT * FROM shared_reallocations WHERE id=?", (rid,)).fetchone()
    if not r:
        raise NotFoundError("重分申请")
    return r


def visible_ticket_ids(conn: sqlite3.Connection, user: sqlite3.Row) -> set[int] | None:
    """None=全部（财务/出纳/管理员）；经理=本人+直属团队相关票；员工=本人垫款或有份额。"""
    role = user["role"]
    if role in ("finance", "cashier", "admin"):
        return None
    if role == "manager":
        team = {r["id"] for r in conn.execute("SELECT id FROM users WHERE manager_id=?", (user["id"],)).fetchall()}
        team.add(user["id"])
        rows = conn.execute(
            """SELECT DISTINCT t.id FROM shared_tickets t
               WHERE t.payer_user_id IN (%s)
                  OR EXISTS (SELECT 1 FROM shared_shares s WHERE s.ticket_id=t.id AND s.employee_id IN (%s))"""
            % (",".join("?" * len(team)), ",".join("?" * len(team))),
            tuple(team) * 2,
        ).fetchall()
        return {r["id"] for r in rows}
    rows = conn.execute(
        """SELECT DISTINCT t.id FROM shared_tickets t
           WHERE t.payer_user_id=?
              OR EXISTS (SELECT 1 FROM shared_shares s WHERE s.ticket_id=t.id AND s.employee_id=?)""",
        (user["id"], user["id"]),
    ).fetchall()
    return {r["id"] for r in rows}


def ensure_ticket_visible(conn, user, ticket_id) -> sqlite3.Row:
    t = get_ticket(conn, ticket_id)
    ids = visible_ticket_ids(conn, user)
    if ids is not None and ticket_id not in ids:
        raise NotFoundError("共票单")
    return t


def _require_finance(user: sqlite3.Row) -> None:
    if user["role"] not in ("finance", "admin"):
        raise PermissionError_("只有财务复核/管理员可以执行共票跨单核查与采用")


def _require_cashier_or_finance(user: sqlite3.Row) -> None:
    if user["role"] not in ("cashier", "finance", "admin"):
        raise PermissionError_("只有出纳/财务可以查询渠道")


# ---------------------------------------------------------------- 票额余额与应收计划

ACTIVE_QUOTA_STATES = ("draft", "confirmed", "returned", "adopted")
RELEASED_STATES = ("withdrawn", "rejected")


def confirmed_refund_total(conn: sqlite3.Connection, ticket_id: int) -> int:
    return int(conn.execute(
        "SELECT COALESCE(SUM(amount_cents),0) s FROM shared_refunds WHERE ticket_id=? AND status='confirmed'",
        (ticket_id,),
    ).fetchone()["s"])


def active_allocated_total(conn: sqlite3.Connection, ticket_id: int, exclude_share_id: int | None = None) -> int:
    sql = ("SELECT COALESCE(SUM(allocated_cents),0) s FROM shared_shares "
           "WHERE ticket_id=? AND status IN ('draft','confirmed','returned','adopted')")
    args: list[Any] = [ticket_id]
    if exclude_share_id is not None:
        sql += " AND id<>?"
        args.append(exclude_share_id)
    return int(conn.execute(sql, tuple(args)).fetchone()["s"])


def ticket_balance(conn: sqlite3.Connection, t: sqlite3.Row) -> dict[str, int]:
    face = int(t["face_cents"])
    refunded = confirmed_refund_total(conn, t["id"])
    allocated = active_allocated_total(conn, t["id"])
    adopted = int(conn.execute(
        "SELECT COALESCE(SUM(recognized_cents),0) s FROM shared_shares WHERE ticket_id=? AND status='adopted'",
        (t["id"],),
    ).fetchone()["s"])
    confirmed_pending = int(conn.execute(
        "SELECT COALESCE(SUM(allocated_cents),0) s FROM shared_shares "
        "WHERE ticket_id=? AND status IN ('confirmed','returned')", (t["id"],),
    ).fetchone()["s"])
    draft = int(conn.execute(
        "SELECT COALESCE(SUM(allocated_cents),0) s FROM shared_shares WHERE ticket_id=? AND status='draft'",
        (t["id"],),
    ).fetchone()["s"])
    return {
        "face_cents": face,
        "refunded_cents": refunded,
        "net_quota_cents": face - refunded,
        "allocated_active_cents": allocated,
        "remaining_cents": face - refunded - allocated,
        "adopted_recognized_cents": adopted,
        "confirmed_pending_cents": confirmed_pending,
        "draft_cents": draft,
        "occupied_locked_cents": adopted,  # 已正式采用、后人不得侵占的部分
    }


def _loan_balance_for_trip(conn: sqlite3.Connection, trip_id: int, employee_id: int) -> tuple[int, sqlite3.Row | None]:
    loan = conn.execute(
        "SELECT * FROM loans WHERE trip_id=? AND employee_id=? AND status NOT IN ('rejected','cancelled') "
        "ORDER BY id DESC LIMIT 1", (trip_id, employee_id),
    ).fetchone()
    if not loan:
        return 0, None
    disb = int(conn.execute(
        "SELECT COALESCE(SUM(amount_cents),0) s FROM payment_orders WHERE loan_id=? AND kind='loan_disbursement' AND status='succeeded'",
        (loan["id"],)).fetchone()["s"])
    rep = int(conn.execute(
        "SELECT COALESCE(SUM(amount_cents),0) s FROM payment_orders WHERE loan_id=? AND kind='repayment' AND status='succeeded'",
        (loan["id"],)).fetchone()["s"])
    off_settle = int(conn.execute("SELECT COALESCE(SUM(offset_cents),0) s FROM settlements WHERE loan_id=?",
                                   (loan["id"],)).fetchone()["s"])
    off_shared = int(conn.execute("SELECT COALESCE(SUM(amount_cents),0) s FROM shared_loan_offsets WHERE loan_id=?",
                                   (loan["id"],)).fetchone()["s"])
    return max(0, disb - rep - off_settle - off_shared), loan


def receivable_plan(conn: sqlite3.Connection, t: sqlite3.Row) -> dict[str, Any]:
    """从事实实时计算「公司最终应向谁付多少」。

    输入事实：已采用份额认定额 r_i；财务确认的同事已偿 a_j（全部指向原刷卡人）；
    垫款人本人份额对应基础借款的净额抵扣（仅首次结算落账后体现）。
    """
    tid = t["id"]
    shares = conn.execute("SELECT * FROM shared_shares WHERE ticket_id=? ORDER BY seq,id", (tid,)).fetchall()
    recognized_by_user: dict[int, int] = {}
    recognized_total = 0
    for s in shares:
        if s["status"] == "adopted" and s["recognized_cents"] is not None:
            r = int(s["recognized_cents"])
            recognized_by_user[s["employee_id"]] = recognized_by_user.get(s["employee_id"], 0) + r
            recognized_total += r

    reps = conn.execute(
        "SELECT * FROM shared_colleague_repayments WHERE ticket_id=? AND status='confirmed' ORDER BY id", (tid,)
    ).fetchall()
    repay_by_from: dict[int, int] = {}
    repay_total = 0
    repay_facts = []
    for r in reps:
        cap = recognized_by_user.get(r["from_user_id"], 0)
        counted = min(int(r["amount_cents"]), cap)
        repay_by_from[r["from_user_id"]] = repay_by_from.get(r["from_user_id"], 0) + counted
        repay_total += counted
        repay_facts.append({"repayment_id": r["id"], "code": r["code"],
                            "from_user_id": r["from_user_id"], "amount_cents": int(r["amount_cents"]),
                            "counted_cents": counted, "receipt_ref": r["receipt_ref"]})

    payer_id = t["payer_user_id"]
    payer_gross = recognized_total - repay_total  # 公司对原刷卡人的垫付补偿口径

    # 垫款人本人份额的借款抵扣（已落账的 shared_loan_offsets）
    existing_offset = conn.execute(
        "SELECT COALESCE(SUM(amount_cents),0) s FROM shared_loan_offsets WHERE ticket_id=?", (tid,)
    ).fetchone()["s"]
    offset_cents = int(existing_offset)
    payer_share = next((s for s in shares if s["employee_id"] == payer_id), None)
    loan_candidate = None
    if payer_share is not None and payer_share["status"] == "adopted" and not existing_offset:
        bal, loan = _loan_balance_for_trip(conn, payer_share["trip_id"], payer_id)
        if loan is not None and bal > 0:
            loan_candidate = {"loan_id": loan["id"], "code": loan["code"], "balance_cents": bal,
                              "own_recognized_cents": int(payer_share["recognized_cents"] or 0),
                              "proposed_offset_cents": min(int(payer_share["recognized_cents"] or 0), bal)}

    payees: list[dict[str, Any]] = []
    payer_due = max(0, payer_gross - offset_cents)
    payer_user = get_user(conn, payer_id)
    payees.append({
        "user_id": payer_id, "name": payer_user["name"], "role_kind": "card_payer",
        "due_cents": payer_due,
        "gross_cents": max(0, payer_gross), "loan_offset_cents": offset_cents,
        "account_label": payout_label(payer_user),
    })
    for uid, amt in sorted(repay_by_from.items()):
        if amt <= 0:
            continue
        u = get_user(conn, uid)
        payees.append({"user_id": uid, "name": u["name"], "role_kind": "colleague_repayer",
                       "due_cents": amt, "gross_cents": amt, "loan_offset_cents": 0,
                       "account_label": payout_label(u)})

    # 已生成的共票付款指令（未失败）按收款人汇总
    instructed: dict[int, int] = {}
    paid_ok: dict[int, int] = {}
    for p in conn.execute(
        "SELECT * FROM payment_orders WHERE shared_ticket_id=? AND kind='shared_reimbursement' ORDER BY id", (tid,)
    ).fetchall():
        if p["status"] != "failed":
            instructed[p["employee_id"]] = instructed.get(p["employee_id"], 0) + int(p["amount_cents"])
        if p["status"] == "succeeded":
            paid_ok[p["employee_id"]] = paid_ok.get(p["employee_id"], 0) + int(p["amount_cents"])
    for pe in payees:
        pe["instructed_cents"] = instructed.get(pe["user_id"], 0)
        pe["paid_cents"] = paid_ok.get(pe["user_id"], 0)
        pe["pending_delta_cents"] = max(0, pe["due_cents"] - instructed.get(pe["user_id"], 0))

    return {
        "recognized_total_cents": recognized_total,
        "confirmed_repayment_total_cents": repay_total,
        "payer_gross_cents": max(0, payer_gross),
        "loan_offset_cents": offset_cents,
        "loan_candidate": loan_candidate,
        "payees": payees,
        "repay_facts": repay_facts,
        "company_paid_total_cents": sum(paid_ok.values()),
        "company_instructed_total_cents": sum(instructed.values()),
    }


def completion_status(conn: sqlite3.Connection, t: sqlite3.Row) -> dict[str, Any]:
    blockers: list[dict[str, str]] = []
    shares = conn.execute("SELECT status, COUNT(*) c FROM shared_shares WHERE ticket_id=? GROUP BY status",
                          (t["id"],)).fetchall()
    counts = {r["status"]: r["c"] for r in shares}
    open_states = counts.get("draft", 0) + counts.get("confirmed", 0) + counts.get("returned", 0)
    if open_states:
        blockers.append({"code": "shares_open", "message": f"还有 {open_states} 份份额未完成员工确认/财务采用（一人单据完成不等于整票完成）"})
    pending_adv = t["advance_status"] != "verified"
    if pending_adv:
        blockers.append({"code": "advance_unverified", "message": "实际垫款凭证尚未经财务核查确认"})
    plan = receivable_plan(conn, t)
    for pe in plan["payees"]:
        if pe["pending_delta_cents"] > 0 or pe["due_cents"] > pe["instructed_cents"]:
            blockers.append({"code": "payment_pending",
                             "message": f"应付 {pe['name']} {cents_to_yuan(pe['due_cents'])} 元尚有付款指令未生成/未执行"})
    for p in conn.execute(
        "SELECT code,status FROM payment_orders WHERE shared_ticket_id=? AND kind='shared_reimbursement' AND status IN ('pending','unknown')",
        (t["id"],),
    ).fetchall():
        blockers.append({"code": "payment_in_flight", "message": f"共票付款 {p['code']} 状态 {p['status']}，需出纳执行/查询到账"})
    for r in conn.execute("SELECT code,status FROM shared_refunds WHERE ticket_id=? AND status IN ('pending')", (t["id"],)).fetchall():
        blockers.append({"code": "refund_pending", "message": f"退款 {r['code']} 尚未经模拟渠道退回原刷卡人"})
    for a in conn.execute("SELECT code,status FROM shared_adjustments WHERE ticket_id=? AND status='open'", (t["id"],)).fetchall():
        blockers.append({"code": "adjustment_open", "message": f"共票调整 {a['code']} 尚未结清"})
    return {"can_complete": len(blockers) == 0, "blockers": blockers, "counts": counts}


# ---------------------------------------------------------------- 序列化

def _user_brief(conn, uid):
    u = get_user(conn, uid) if uid else None
    if not u:
        return None
    return {"id": u["id"], "username": u["username"], "name": u["name"],
            "role": u["role"], "department": u["department"]}


def repayment_dict(conn, r: sqlite3.Row) -> dict:
    d = dict(r)
    d["amount_yuan"] = cents_to_yuan(r["amount_cents"])
    d["from_user"] = _user_brief(conn, r["from_user_id"])
    d["to_user"] = _user_brief(conn, r["to_user_id"])
    d["verified_by_name"] = (get_user(conn, r["verified_by"])["name"] if r["verified_by"] else None)
    return d


def refund_dict(conn, r: sqlite3.Row) -> dict:
    d = dict(r)
    d["amount_yuan"] = cents_to_yuan(r["amount_cents"])
    d["refund_to_user"] = _user_brief(conn, r["refund_to_user_id"])
    p = conn.execute("SELECT * FROM payment_orders WHERE id=?", (r["payment_id"],)).fetchone() if r["payment_id"] else None
    d["payment"] = _payment_brief(conn, p) if p else None
    return d


def _payment_brief(conn: sqlite3.Connection, p: sqlite3.Row) -> dict:
    emp = get_user(conn, p["employee_id"]) if p["employee_id"] else None
    return {"id": p["id"], "code": p["code"], "kind": p["kind"], "status": p["status"],
            "direction": p["direction"], "employee_id": p["employee_id"],
            "employee_name": emp["name"] if emp else "",
            "amount_cents": p["amount_cents"],
            "amount_yuan": cents_to_yuan(p["amount_cents"]), "account_label": p["account_label"],
            "receipt_ref": p["receipt_ref"], "gateway_ref": p["gateway_ref"],
            "query_count": p["query_count"], "sim_script": p["sim_script"],
            "settled_at": p["settled_at"]}


def share_dict(conn, s: sqlite3.Row) -> dict:
    d = dict(s)
    for k in ("allocated_cents", "recognized_cents"):
        d[k.replace("_cents", "_yuan")] = cents_to_yuan(s[k]) if s[k] is not None else None
    d["employee"] = _user_brief(conn, s["employee_id"])
    trip = conn.execute("SELECT id,code,purpose,start_date,end_date,status,scope_note FROM trips WHERE id=?",
                        (s["trip_id"],)).fetchone()
    d["trip"] = dict(trip) if trip else None
    reps = conn.execute("SELECT * FROM shared_colleague_repayments WHERE share_id=? ORDER BY id", (s["id"],)).fetchall()
    d["repayments"] = [repayment_dict(conn, r) for r in reps]
    adj = conn.execute("SELECT * FROM shared_adjustments WHERE share_id=? ORDER BY id", (s["id"],)).fetchall()
    d["adjustments"] = [adjustment_dict(conn, a) for a in adj]
    return d


def adjustment_dict(conn, a: sqlite3.Row) -> dict:
    d = dict(a)
    d["amount_yuan"] = cents_to_yuan(a["amount_cents"])
    d["delta_yuan"] = cents_to_yuan(a["delta_cents"])
    d["employee"] = _user_brief(conn, a["employee_id"])
    p = conn.execute("SELECT * FROM payment_orders WHERE id=?", (a["payment_id"],)).fetchone() if a["payment_id"] else None
    d["payment"] = _payment_brief(conn, p) if p else None
    return d


def reallocation_dict(conn, r: sqlite3.Row) -> dict:
    import json
    d = dict(r)
    d["payload"] = json.loads(r["payload_json"] or "{}")
    d["requested_by"] = _user_brief(conn, r["requested_by"])
    d["decided_by_name"] = get_user(conn, r["decided_by"])["name"] if r["decided_by"] else None
    consents = conn.execute("SELECT * FROM shared_realloc_consents WHERE reallocation_id=? ORDER BY id", (r["id"],)).fetchall()
    d["consents"] = []
    for c in consents:
        cd = dict(c)
        cd["user"] = _user_brief(conn, c["user_id"])
        sh = conn.execute("SELECT employee_id, allocated_cents FROM shared_shares WHERE id=?", (c["share_id"],)).fetchone()
        cd["share_employee"] = _user_brief(conn, sh["employee_id"]) if sh else None
        d["consents"].append(cd)
    return d


def ticket_dict(conn: sqlite3.Connection, t: sqlite3.Row, *, with_detail: bool = True) -> dict[str, Any]:
    d = dict(t)
    d["face_yuan"] = cents_to_yuan(t["face_cents"])
    d["paid_yuan"] = cents_to_yuan(t["paid_cents"])
    d["payer"] = _user_brief(conn, t["payer_user_id"])
    payer = get_user(conn, t["payer_user_id"])
    d["payer_account_label"] = payout_label(payer)
    reg = get_user(conn, t["created_by"])
    d["created_by_name"] = reg["name"] if reg else ""
    rcpt = conn.execute("SELECT * FROM receipts WHERE id=?", (t["receipt_id"],)).fetchone()
    d["receipt"] = dict(rcpt) if rcpt else None
    if d["receipt"]:
        d["receipt"]["total_yuan"] = cents_to_yuan(rcpt["total_cents"])
    d["balance"] = ticket_balance(conn, t)
    d["balance"]["face_yuan"] = cents_to_yuan(d["balance"]["face_cents"])
    d["balance"]["remaining_yuan"] = cents_to_yuan(d["balance"]["remaining_cents"])
    if with_detail:
        shares = conn.execute("SELECT * FROM shared_shares WHERE ticket_id=? ORDER BY seq,id", (t["id"],)).fetchall()
        d["shares"] = [share_dict(conn, s) for s in shares]
        reps = conn.execute("SELECT * FROM shared_colleague_repayments WHERE ticket_id=? ORDER BY id", (t["id"],)).fetchall()
        d["colleague_repayments"] = [repayment_dict(conn, r) for r in reps]
        refs = conn.execute("SELECT * FROM shared_refunds WHERE ticket_id=? ORDER BY id", (t["id"],)).fetchall()
        d["refunds"] = [refund_dict(conn, r) for r in refs]
        ras = conn.execute("SELECT * FROM shared_reallocations WHERE ticket_id=? ORDER BY id", (t["id"],)).fetchall()
        d["reallocations"] = [reallocation_dict(conn, r) for r in ras]
        adjs = conn.execute("SELECT * FROM shared_adjustments WHERE ticket_id=? ORDER BY id", (t["id"],)).fetchall()
        d["adjustments"] = [adjustment_dict(conn, a) for a in adjs]
        pays = conn.execute(
            "SELECT * FROM payment_orders WHERE shared_ticket_id=? AND kind IN ('shared_reimbursement','shared_refund') ORDER BY id",
            (t["id"],),
        ).fetchall()
        d["payments"] = [_payment_brief(conn, p) for p in pays]
        d["plan"] = receivable_plan(conn, t)
        d["completion"] = completion_status(conn, t)
    else:
        d["share_count"] = conn.execute("SELECT COUNT(*) c FROM shared_shares WHERE ticket_id=?", (t["id"],)).fetchone()["c"]
        d["plan"] = receivable_plan(conn, t)
    return d


def shared_queue(conn: sqlite3.Connection) -> dict[str, Any]:
    tickets = conn.execute("SELECT * FROM shared_tickets WHERE status!='cancelled' ORDER BY id DESC").fetchall()
    out = []
    for t in tickets:
        d = ticket_dict(conn, t, with_detail=False)
        flags = []
        if t["advance_status"] != "verified":
            flags.append("advance_verify")
        n = conn.execute(
            "SELECT COUNT(*) c FROM shared_shares WHERE ticket_id=? AND status IN ('confirmed','returned')", (t["id"],)
        ).fetchone()["c"]
        if n:
            flags.append("share_adopt")
        nr = conn.execute(
            "SELECT COUNT(*) c FROM shared_colleague_repayments WHERE ticket_id=? AND status IN ('submitted','unknown')",
            (t["id"],),
        ).fetchone()["c"]
        if nr:
            flags.append("repayment_verify")
        nra = conn.execute(
            "SELECT COUNT(*) c FROM shared_reallocations WHERE ticket_id=? AND status='pending_consent'", (t["id"],)
        ).fetchone()["c"]
        if nra:
            flags.append("realloc_decide")
        d["action_flags"] = flags
        out.append(d)
    return {"tickets": out}


def receivables_overview(conn: sqlite3.Connection, user: sqlite3.Row) -> dict[str, Any]:
    """实际应收查询：按当前用户汇总其作为刷卡垫款人/已偿同事的应收与已付。"""
    ids = visible_ticket_ids(conn, user)
    if ids is None:
        trows = conn.execute("SELECT * FROM shared_tickets ORDER BY id DESC").fetchall()
    else:
        if not ids:
            return {"items": []}
        q = ",".join("?" * len(ids))
        trows = conn.execute(f"SELECT * FROM shared_tickets WHERE id IN ({q}) ORDER BY id DESC", tuple(ids)).fetchall()
    items = []
    for t in trows:
        plan = receivable_plan(conn, t)
        for pe in plan["payees"]:
            if pe["user_id"] != user["id"] and user["role"] == "employee":
                continue
            items.append({
                "ticket_id": t["id"], "ticket_code": t["code"], "title": t["title"],
                "receipt_no": conn.execute("SELECT receipt_no FROM receipts WHERE id=?", (t["receipt_id"],)).fetchone()["receipt_no"],
                "role_kind": pe["role_kind"], "payee_user_id": pe["user_id"], "payee_name": pe["name"],
                "due_cents": pe["due_cents"], "due_yuan": cents_to_yuan(pe["due_cents"]),
                "paid_cents": pe["paid_cents"], "paid_yuan": cents_to_yuan(pe["paid_cents"]),
                "pending_cents": pe["pending_delta_cents"], "pending_yuan": cents_to_yuan(pe["pending_delta_cents"]),
                "loan_offset_cents": pe["loan_offset_cents"],
                "ticket_status": t["status"], "version": t["version"],
            })
    return {"items": items}


# ---------------------------------------------------------------- 命令：发起共票

def _validate_trip_for_share(conn, employee_id: int, trip_id: int, service_start: str | None,
                             service_end: str | None) -> sqlite3.Row:
    trip = conn.execute("SELECT * FROM trips WHERE id=?", (trip_id,)).fetchone()
    if not trip:
        raise NotFoundError("行程")
    if trip["employee_id"] != employee_id:
        raise ValidationError_("份额必须绑定该员工本人的已批准公务行程", code="trip_not_owned")
    if trip["status"] != "approved":
        raise ConflictError(f"行程 {trip['code']} 状态为 {trip['status']}，只有经理批准后的行程可形成共票份额",
                            code="trip_not_approved")
    if service_start and service_end and trip["start_date"] and trip["end_date"]:
        if trip["start_date"] > service_end or trip["end_date"] < service_start:
            raise ValidationError_(
                f"行程 {trip['code']} 期间 {trip['start_date']}~{trip['end_date']} 与票据服务期间 "
                f"{service_start}~{service_end} 不重叠，不能把该票费用归入此行程份额",
                code="trip_period_mismatch")
    return trip


def create_shared_ticket(conn: sqlite3.Connection, actor: sqlite3.Row, data: dict[str, Any]) -> sqlite3.Row:
    if actor["role"] not in ("employee", "finance", "admin"):
        raise PermissionError_("只有员工/财务可以发起共票")
    # 1) 原票身份：引用已有票据或内联登记（登记本身带去重）
    receipt = None
    if data.get("receipt_id"):
        receipt = conn.execute("SELECT * FROM receipts WHERE id=?", (int(data["receipt_id"]),)).fetchone()
        if not receipt:
            raise NotFoundError("票据")
    elif data.get("receipt"):
        receipt, _created, _reason = _register_inline(conn, actor, data["receipt"])
    else:
        raise ValidationError_("必须提供 receipt_id 或内联 receipt 票据信息")

    # 2) 同票只能有一张共票主单（原票身份唯一）
    exist = conn.execute("SELECT * FROM shared_tickets WHERE receipt_id=?", (receipt["id"],)).fetchone()
    if exist:
        raise ConflictError(
            f"票据 {receipt['receipt_no']} 已发起共票单 {exist['code']}（垫款人 "
            f"{get_user(conn, exist['payer_user_id'])['name']}）；同一原票只能有一份共票，"
            f"请在该共票单中加入份额，不能再次发起或另开路径",
            code="shared_ticket_exists", details={"ticket_id": exist["id"], "ticket_code": exist["code"]})
    # 3) 也不能与普通报销的有效占用冲突（两条路径互斥）
    from .serializers import find_occupancy
    occ = find_occupancy(conn, receipt["id"])
    if occ:
        raise ConflictError(
            f"票据 {receipt['receipt_no']} 已被普通报销单 {occ['report_code']}（{occ['employee_name']}）有效占用；"
            f"共票与单人报销是两条互斥协议，不能同票并行",
            code="receipt_occupied", details={"occupancy": occ})

    # 4) 实际垫款人（唯一）：员工发起时强制为本人；财务/管理员可代指定
    payer_id = actor["id"]
    if actor["role"] in ("finance", "admin") and data.get("payer_user_id"):
        pu = get_user(conn, int(data["payer_user_id"]))
        if pu["role"] not in ("employee", "manager"):
            raise ValidationError_("实际垫款人必须是员工")
        payer_id = pu["id"]
    payer = get_user(conn, payer_id)

    shares_in = data.get("shares") or []
    if not shares_in:
        raise ValidationError_("共票至少需要一个个人份额")
    seen_emp: set[int] = set()
    total_alloc = 0
    norm_shares = []
    for i, sh in enumerate(shares_in, start=1):
        emp_id = int(sh["employee_id"])
        if emp_id in seen_emp:
            raise ValidationError_("同一员工在一张共票中只能有一份份额")
        seen_emp.add(emp_id)
        emp = get_user(conn, emp_id)
        if emp["active"] != 1:
            raise ValidationError_(f"员工 {emp['name']} 已停用")
        alloc = int(sh["allocated_cents"])
        if alloc <= 0:
            raise ValidationError_("份额金额必须大于 0")
        _validate_trip_for_share(conn, emp_id, int(sh["trip_id"]),
                                 data.get("service_start") or receipt["service_start"],
                                 data.get("service_end") or receipt["service_end"])
        total_alloc += alloc
        norm_shares.append((i, emp, int(sh["trip_id"]), alloc,
                            (sh.get("cost_center") or emp["department"] or "").strip()))
    if total_alloc > int(receipt["total_cents"]):
        raise ValidationError_(
            f"各份额归属合计 {cents_to_yuan(total_alloc)} 元超过票面 {cents_to_yuan(receipt['total_cents'])} 元，"
            f"票额必须守恒（不得总额超过原票）", code="allocation_over_face")

    paid_cents = int(data.get("paid_cents") or receipt["total_cents"])
    if paid_cents <= 0:
        raise ValidationError_("实际垫付金额必须大于 0")

    ts = iso()
    code = gen_code("SHR")
    cur = conn.execute(
        """INSERT INTO shared_tickets (code,receipt_id,title,kind,face_cents,currency,service_start,service_end,
              payer_user_id,paid_cents,payment_evidence_ref,advance_status,protocol,status,version,
              created_by,created_at,updated_at)
           VALUES (?,?,?,?,?, 'CNY',?,?,?,?,?, 'pending','partial_occupation','open',1,?,?,?)""",
        (code, receipt["id"], data.get("title") or receipt["title"] or f"{receipt['issuer']}多人共票",
         receipt["kind"] or data.get("kind") or "other", int(receipt["total_cents"]),
         data.get("service_start") or receipt["service_start"],
         data.get("service_end") or receipt["service_end"],
         payer_id, paid_cents, (data.get("payment_evidence_ref") or "").strip(),
         actor["id"], ts, ts),
    )
    tid = cur.lastrowid
    for seq, emp, trip_id, alloc, cost_center in norm_shares:
        conn.execute(
            """INSERT INTO shared_shares (ticket_id,employee_id,trip_id,seq,department,cost_center,
                  allocated_cents,status,version,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?, 'draft',1,?,?)""",
            (tid, emp["id"], trip_id, seq, emp["department"], cost_center, alloc, ts, ts),
        )
    audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.ticket.create",
          entity_type="shared_ticket", entity_id=tid,
          detail={"code": code, "receipt_no": receipt["receipt_no"], "face_cents": receipt["total_cents"],
                  "payer": payer["name"], "shares": [(e["name"], a) for _, e, _, a, _ in norm_shares]})
    return get_ticket(conn, tid)


def _register_inline(conn, actor, receipt_data: dict[str, Any]) -> tuple[sqlite3.Row, bool, str]:
    """内联票据登记：复用主票据去重/身份规则；若命中已被共票占用的票由上层判定。"""
    from . import services as svc
    return svc.register_receipt(conn, actor, receipt_data)


# ---------------------------------------------------------------- 命令：份额编辑/确认/撤回

def _bump_ticket_version(conn, tid: int, ts: str) -> None:
    conn.execute("UPDATE shared_tickets SET version=version+1, updated_at=? WHERE id=?", (ts, tid))


def update_share_allocation(conn: sqlite3.Connection, actor: sqlite3.Row, share_id: int,
                             new_amount: int, expected_version: int | None = None) -> sqlite3.Row:
    """归属编辑：原子守卫票额剩余 + 乐观版本。已 adopted 份额禁止本人直接改（走重分）。"""
    s = get_share(conn, share_id)
    t = get_ticket(conn, s["ticket_id"])
    if s["employee_id"] != actor["id"] and actor["role"] != "admin":
        raise PermissionError_("只能编辑本人的共票份额")
    if s["status"] == "adopted":
        raise ConflictError("该份额已被财务正式采用并占用票额，不能自行改数；请发起重分并经相关人同意，已付部分走调整",
                            code="share_adopted_locked")
    if s["status"] in ("withdrawn", "rejected"):
        raise ConflictError(f"份额已处于 {s['status']} 终态，不能编辑", code="share_terminal")
    if new_amount < 0:
        raise ValidationError_("份额金额不能为负")
    if expected_version is not None and int(expected_version) != int(t["version"]):
        raise ConflictError(
            f"共票单已被他人修改（当前版本 v{t['version']}，你基于 v{expected_version}）；请刷新后重试",
            code="shared_version_conflict", details={"current_version": t["version"], "ticket_id": t["id"]})
    ts = iso()
    # 单条条件 UPDATE：把「自身新额 + 其他有效份额 ≤ 票面−已确认退款」与可选版本守卫合并，原子生效
    version_guard = "AND (SELECT version FROM shared_tickets WHERE id=?) = ?" if expected_version is not None else ""
    args: list[Any] = [new_amount, ts, share_id, t["id"]]
    if expected_version is not None:
        args += [t["id"], int(expected_version)]
    args += [new_amount, t["id"], share_id, t["id"]]
    sql = f"""UPDATE shared_shares SET allocated_cents=?, version=version+1, updated_at=?
              WHERE id=? AND ticket_id=? {version_guard}
                AND ? + (SELECT COALESCE(SUM(allocated_cents),0) FROM shared_shares
                         WHERE ticket_id=? AND id<>?
                           AND status IN ('draft','confirmed','returned','adopted'))
                    <= (SELECT t2.face_cents - COALESCE((SELECT SUM(amount_cents) FROM shared_refunds
                          WHERE ticket_id=t2.id AND status='confirmed'),0)
                        FROM shared_tickets t2 WHERE t2.id=?)"""
    cur = conn.execute(sql, args)
    if cur.rowcount != 1:
        fresh_t = get_ticket(conn, t["id"])
        if expected_version is not None and int(expected_version) != int(fresh_t["version"]):
            raise ConflictError("共票单已被并发修改，请刷新后重试", code="shared_version_conflict",
                                details={"current_version": fresh_t["version"]})
        bal = ticket_balance(conn, fresh_t)
        other = active_allocated_total(conn, t["id"], exclude_share_id=share_id)
        remaining_for_share = bal["net_quota_cents"] - other
        raise ConflictError(
            f"归属金额超出票额剩余：本份额最多可分 {cents_to_yuan(max(0, remaining_for_share))} 元"
            f"（票面 {cents_to_yuan(bal['face_cents'])} − 已退 {cents_to_yuan(bal['refunded_cents'])} "
            f"− 其他份额已占 {cents_to_yuan(other)}）；各份合计不得超过票面",
            code="allocation_exceeds_remaining",
            details={"remaining_cents": max(0, remaining_for_share), "requested_cents": new_amount,
                     "balance": bal})
    _bump_ticket_version(conn, t["id"], ts)
    audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.share.edit",
          entity_type="shared_share", entity_id=share_id,
          detail={"ticket": t["code"], "old_cents": s["allocated_cents"], "new_cents": new_amount})
    return get_share(conn, share_id)


def confirm_share(conn: sqlite3.Connection, actor: sqlite3.Row, share_id: int, note: str = "") -> sqlite3.Row:
    s = get_share(conn, share_id)
    if s["employee_id"] != actor["id"]:
        raise PermissionError_("只有份额归属员工本人可以确认")
    if s["status"] == "returned":
        raise ConflictError("份额被财务退回补证，请先提交补证材料再确认", code="share_needs_supplement")
    if s["status"] == "adopted":
        return s
    if s["status"] in ("withdrawn", "rejected"):
        raise ConflictError(f"份额已 {s['status']}，不能确认", code="share_terminal")
    if int(s["allocated_cents"]) <= 0:
        raise ValidationError_("份额金额为 0，不能确认")
    t = get_ticket(conn, s["ticket_id"])
    _validate_trip_for_share(conn, s["employee_id"], s["trip_id"], t["service_start"], t["service_end"])
    ts = iso()
    conn.execute(
        "UPDATE shared_shares SET status='confirmed', confirmed_at=COALESCE(confirmed_at,?), confirm_note=?, updated_at=? WHERE id=?",
        (ts, note or s["confirm_note"], ts, share_id))
    _bump_ticket_version(conn, t["id"], ts)
    audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.share.confirm",
          entity_type="shared_share", entity_id=share_id,
          detail={"ticket": t["code"], "allocated_cents": s["allocated_cents"]})
    return get_share(conn, share_id)


def supplement_share(conn: sqlite3.Connection, actor: sqlite3.Row, share_id: int, evidence: str) -> sqlite3.Row:
    s = get_share(conn, share_id)
    if s["employee_id"] != actor["id"]:
        raise PermissionError_("只有份额归属员工本人可以补证")
    if s["status"] != "returned":
        raise ConflictError(f"份额状态为 {s['status']}，只有退回补证的份额可以补充材料")
    if not evidence or len(evidence.strip()) < 2:
        raise ValidationError_("补证说明至少 2 个字符")
    ts = iso()
    conn.execute(
        "UPDATE shared_shares SET status='confirmed', supplement_evidence=?, return_count=return_count+1, "
        "updated_at=? WHERE id=?", (evidence.strip(), ts, share_id))
    _bump_ticket_version(conn, s["ticket_id"], ts)
    audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.share.supplement",
          entity_type="shared_share", entity_id=share_id, detail={"evidence": evidence[:120]})
    return get_share(conn, share_id)


def withdraw_share(conn: sqlite3.Connection, actor: sqlite3.Row, share_id: int, reason: str) -> sqlite3.Row:
    """A 撤回自己尚未被财务正式采用的份额；B 已采用/已付的链不受影响。"""
    s = get_share(conn, share_id)
    if s["employee_id"] != actor["id"] and actor["role"] != "admin":
        raise PermissionError_("只能撤回本人的份额")
    if s["status"] == "adopted":
        raise ConflictError("该份额已财务采用（可能已进入公司付款），不能直接撤回；请发起重分或由财务走已付调整",
                            code="share_adopted_locked")
    if s["status"] in ("withdrawn", "rejected"):
        raise ConflictError("份额已是终态")
    active_rep = conn.execute(
        "SELECT COUNT(*) c FROM shared_colleague_repayments WHERE share_id=? AND status IN ('submitted','unknown','confirmed')",
        (share_id,)).fetchone()["c"]
    if active_rep:
        raise ConflictError("该份额存在同事已偿凭证链，请先由财务核验/处理后再撤回", code="share_has_repayment")
    ts = iso()
    conn.execute(
        "UPDATE shared_shares SET status='withdrawn', withdraw_reason=?, withdrawn_at=?, updated_at=? WHERE id=?",
        (reason or "员工撤回该共票份额", ts, ts, share_id))
    _bump_ticket_version(conn, s["ticket_id"], ts)
    audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.share.withdraw",
          entity_type="shared_share", entity_id=share_id, detail={"reason": reason, "allocated_cents": s["allocated_cents"]})
    return get_share(conn, share_id)


# ---------------------------------------------------------------- 命令：财务垫付核查与跨单采用

def verify_advance(conn: sqlite3.Connection, actor: sqlite3.Row, ticket_id: int,
                   verified: bool, note: str) -> sqlite3.Row:
    _require_finance(actor)
    t = get_ticket(conn, ticket_id)
    ts = iso()
    if verified:
        conn.execute(
            "UPDATE shared_tickets SET advance_status='verified', advance_verified_by=?, advance_verified_at=?, "
            "advance_note=?, updated_at=? WHERE id=?", (actor["id"], ts, note, ts, ticket_id))
        action = "shared.advance.verify"
    else:
        conn.execute(
            "UPDATE shared_tickets SET advance_status='disputed', advance_verified_by=?, advance_verified_at=?, "
            "advance_note=?, updated_at=? WHERE id=?", (actor["id"], ts, note, ts, ticket_id))
        action = "shared.advance.dispute"
    audit(conn, actor_id=actor["id"], actor_name=actor["name"], action=action,
          entity_type="shared_ticket", entity_id=ticket_id,
          detail={"payer": t["payer_user_id"], "paid_cents": t["paid_cents"], "evidence": t["payment_evidence_ref"], "note": note})
    return get_ticket(conn, ticket_id)


def adopt_share(conn: sqlite3.Connection, actor: sqlite3.Row, share_id: int,
                recognized_cents: int, note: str) -> sqlite3.Row:
    """财务跨单核查后采用份额：认定额 ≤ 归属额；写共票费用/清算分录。"""
    _require_finance(actor)
    s = get_share(conn, share_id)
    t = get_ticket(conn, s["ticket_id"])
    if s["status"] != "confirmed":
        raise ConflictError(f"份额状态为 {s['status']}，只有员工已确认的份额可以采用（退回补证后需重新确认）",
                            code="share_not_confirmed")
    if t["advance_status"] != "verified":
        raise ConflictError("实际垫款凭证尚未核查确认，不能采用份额（先完成垫付核查）", code="advance_not_verified")
    if recognized_cents < 0 or recognized_cents > int(s["allocated_cents"]):
        raise ValidationError_(f"认定金额须在 0 与归属份额 {s['allocated_cents']} 分之间")
    ts = iso()
    conn.execute(
        "UPDATE shared_shares SET status='adopted', recognized_cents=?, verify_note=?, verified_by=?, verified_at=?, "
        "updated_at=? WHERE id=?", (recognized_cents, note, actor["id"], ts, ts, share_id))
    if recognized_cents > 0:
        emp = get_user(conn, s["employee_id"])
        trip = conn.execute("SELECT code FROM trips WHERE id=?", (s["trip_id"],)).fetchone()
        L.post_entries(conn, [
            (L.ACCOUNT_SHARED_EXPENSE, "debit", recognized_cents, "shared_ticket", t["id"],
             f"共票费用认定 {t['code']}：{emp['name']} 份额 {cents_to_yuan(recognized_cents)}"
             f"（{s['department']}/{s['cost_center']}，行程 {trip['code'] if trip else s['trip_id']}）"),
            (L.sub(L.ACCOUNT_SHARED_CLEARING, t["id"]), "credit", recognized_cents, "shared_ticket", t["id"],
             f"共票清算应付 {t['code']}：{emp['name']} 份额采用"),
        ], occurred_at=ts, event_key=f"SHARE-ADOPT-{share_id}-{secrets.token_hex(3)}")
    if t["status"] == "open":
        conn.execute("UPDATE shared_tickets SET status='adopting', updated_at=? WHERE id=?", (ts, t["id"]))
    audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.share.adopt",
          entity_type="shared_share", entity_id=share_id,
          detail={"ticket": t["code"], "allocated_cents": s["allocated_cents"], "recognized_cents": recognized_cents, "note": note})
    return get_share(conn, share_id)


def return_share(conn: sqlite3.Connection, actor: sqlite3.Row, share_id: int, reason: str) -> sqlite3.Row:
    _require_finance(actor)
    s = get_share(conn, share_id)
    if s["status"] != "confirmed":
        raise ConflictError(f"份额状态为 {s['status']}，不能退回")
    ts = iso()
    conn.execute("UPDATE shared_shares SET status='returned', returned_reason=?, updated_at=? WHERE id=?",
                 (reason, ts, share_id))
    audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.share.return",
          entity_type="shared_share", entity_id=share_id, detail={"reason": reason})
    return get_share(conn, share_id)


def reject_share(conn: sqlite3.Connection, actor: sqlite3.Row, share_id: int, reason: str) -> sqlite3.Row:
    """驳回/认定全部私人或不合规：该份额由员工自行负担，票额配额释放，但不自动转给他人凑票。"""
    _require_finance(actor)
    s = get_share(conn, share_id)
    if s["status"] != "confirmed":
        raise ConflictError(f"份额状态为 {s['status']}，不能驳回")
    ts = iso()
    conn.execute(
        "UPDATE shared_shares SET status='rejected', recognized_cents=0, verify_note=?, verified_by=?, verified_at=?, "
        "updated_at=? WHERE id=?", (reason, actor["id"], ts, ts, share_id))
    audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.share.reject",
          entity_type="shared_share", entity_id=share_id, detail={"reason": reason, "allocated_cents": s["allocated_cents"]})
    return get_share(conn, share_id)


# ---------------------------------------------------------------- 命令：同事间已偿事实链

def register_colleague_repayment(conn: sqlite3.Connection, actor: sqlite3.Row, ticket_id: int,
                                 share_id: int | None, amount: int, receipt_ref: str, note: str,
                                 sim_script: str = "normal") -> sqlite3.Row:
    t = ensure_ticket_visible(conn, actor, ticket_id)
    if actor["role"] != "employee":
        # 财务/管理员可代登记，但 from 必须由 share_id 指定
        if not share_id:
            raise ValidationError_("代登记同事还款必须指定 share_id")
        s = get_share(conn, share_id)
    else:
        s = conn.execute("SELECT * FROM shared_shares WHERE ticket_id=? AND employee_id=?",
                         (ticket_id, actor["id"])).fetchone()
        if not s:
            raise PermissionError_("你不是该共票的份额参与人，不能登记同事已偿")
        if share_id and int(share_id) != s["id"]:
            raise ValidationError_("只能就本人份额登记已偿")
    if s["ticket_id"] != ticket_id:
        raise ValidationError_("份额不属于该共票单")
    if amount <= 0:
        raise ValidationError_("转账金额必须大于 0")
    if s["employee_id"] == t["payer_user_id"]:
        raise ValidationError_("原刷卡垫款人不能作为「同事已偿」的转出方（该票垫款人唯一）")
    used = int(conn.execute(
        "SELECT COALESCE(SUM(amount_cents),0) s FROM shared_colleague_repayments "
        "WHERE share_id=? AND status IN ('submitted','unknown','confirmed')", (s["id"],)).fetchone()["s"])
    if used + amount > int(s["allocated_cents"]):
        raise ValidationError_(
            f"同事已偿累计不能超过本人份额归属 {cents_to_yuan(s['allocated_cents'])} 元（已登记 {cents_to_yuan(used)}）",
            code="repayment_over_share")
    script = sim_script or "normal"
    status = "unknown" if script in ("unknown_then_ok", "unknown_always") else "submitted"
    ts = iso()
    code = gen_code("SCR")
    cur = conn.execute(
        """INSERT INTO shared_colleague_repayments (code,ticket_id,share_id,from_user_id,to_user_id,amount_cents,
              receipt_ref,note,status,sim_script,sim_step,query_count,gateway_ref,created_by,created_at,updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,0,0,'',?,?,?)""",
        (code, ticket_id, s["id"], s["employee_id"], t["payer_user_id"], amount,
         (receipt_ref or "").strip(), note or "", status, script, actor["id"], ts, ts),
    )
    rid = cur.lastrowid
    audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.repayment.register",
          entity_type="shared_colleague_repayment", entity_id=rid,
          detail={"code": code, "amount_cents": amount, "receipt_ref": receipt_ref, "status": status})
    return get_repayment(conn, rid)


def verify_colleague_repayment(conn: sqlite3.Connection, actor: sqlite3.Row, rid: int,
                               confirmed: bool, note: str) -> sqlite3.Row:
    """财务确认同事转账事实；unknown（渠道无流水）必须先 query 到账，不能直接确认改收款人。"""
    _require_finance(actor)
    r = get_repayment(conn, rid)
    if r["status"] == "confirmed":
        return r
    if r["status"] == "rejected":
        raise ConflictError("该转账凭证已被驳回")
    if r["status"] == "unknown":
        raise ConflictError("该转账渠道结果未知/查无流水，不能凭回执直接认定；请先查询原凭证至渠道确认",
                            code="repayment_channel_unknown")
    ts = iso()
    if confirmed:
        conn.execute(
            "UPDATE shared_colleague_repayments SET status='confirmed', verified_by=?, verified_at=?, note=CASE WHEN ?='' THEN note ELSE ? END, updated_at=? WHERE id=?",
            (actor["id"], ts, note or "", note or "", ts, rid))
        action = "shared.repayment.confirm"
    else:
        conn.execute(
            "UPDATE shared_colleague_repayments SET status='rejected', reject_reason=?, verified_by=?, verified_at=?, updated_at=? WHERE id=?",
            (note or "凭证与渠道流水不符", actor["id"], ts, ts, rid))
        action = "shared.repayment.reject"
    audit(conn, actor_id=actor["id"], actor_name=actor["name"], action=action,
          entity_type="shared_colleague_repayment", entity_id=rid,
          detail={"amount_cents": r["amount_cents"], "receipt_ref": r["receipt_ref"], "note": note})
    return get_repayment(conn, rid)


def query_colleague_repayment(conn: sqlite3.Connection, actor: sqlite3.Row, rid: int) -> sqlite3.Row:
    _require_cashier_or_finance(actor)
    r = get_repayment(conn, rid)
    ts = iso()
    qc = int(r["query_count"]) + 1
    conn.execute("UPDATE shared_colleague_repayments SET query_count=?, updated_at=? WHERE id=?", (qc, ts, rid))
    r = get_repayment(conn, rid)
    if r["status"] in ("confirmed", "rejected"):
        return r
    if r["status"] == "unknown" or r["sim_script"] == "unknown_then_ok":
        step = int(r["sim_step"]) + 1
        conn.execute("UPDATE shared_colleague_repayments SET sim_step=? WHERE id=?", (step, rid))
        r = get_repayment(conn, rid)
        if r["sim_script"] == "unknown_always":
            audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.repayment.query_unknown",
                  entity_type="shared_colleague_repayment", entity_id=rid, detail={"query_count": qc})
            return r
        if step >= 2:
            ref = f"GW-SCR-{secrets.token_hex(4).upper()}"
            conn.execute(
                "UPDATE shared_colleague_repayments SET status='confirmed', gateway_ref=?, verified_by=?, verified_at=?, updated_at=? WHERE id=?",
                (ref, actor["id"], ts, ts, rid))
            audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.repayment.channel_confirmed",
                  entity_type="shared_colleague_repayment", entity_id=rid, detail={"gateway_ref": ref, "query_count": qc})
            return get_repayment(conn, rid)
        audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.repayment.query_still_unknown",
              entity_type="shared_colleague_repayment", entity_id=rid, detail={"query_count": qc, "step": step})
        return get_repayment(conn, rid)
    # submitted + normal：渠道查询即确认
    ref = f"GW-SCR-{secrets.token_hex(4).upper()}"
    conn.execute(
        "UPDATE shared_colleague_repayments SET status='confirmed', gateway_ref=?, verified_by=?, verified_at=?, updated_at=? WHERE id=?",
        (ref, actor["id"], ts, ts, rid))
    audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.repayment.channel_confirmed",
          entity_type="shared_colleague_repayment", entity_id=rid, detail={"gateway_ref": ref})
    return get_repayment(conn, rid)


# ---------------------------------------------------------------- 命令：退款（只退原刷卡人）

def create_refund(conn: sqlite3.Connection, actor: sqlite3.Row, ticket_id: int, amount: int,
                  reason: str, receipt_ref: str, sim_script: str = "normal") -> sqlite3.Row:
    t = ensure_ticket_visible(conn, actor, ticket_id)
    if actor["role"] == "employee" and actor["id"] != t["payer_user_id"]:
        raise PermissionError_("只有原刷卡垫款人（或财务/管理员）可以发起该票退款")
    if amount <= 0:
        raise ValidationError_("退款金额必须大于 0")
    used = int(conn.execute(
        "SELECT COALESCE(SUM(amount_cents),0) s FROM shared_refunds WHERE ticket_id=? AND status!='failed'",
        (ticket_id,)).fetchone()["s"])
    if used + amount > int(t["face_cents"]):
        raise ValidationError_(f"退款累计不能超过票面 {cents_to_yuan(t['face_cents'])} 元（已退/在途 {cents_to_yuan(used)}）",
                               code="refund_over_face")
    ts = iso()
    code = gen_code("SRF")
    pay_code = gen_code("PAY")
    payer = get_user(conn, t["payer_user_id"])
    cur = conn.execute(
        """INSERT INTO payment_orders (code,direction,kind,employee_id,amount_cents,status,account_label,
              receipt_ref,sim_script,sim_step,query_count,gateway_ref,fail_reason,
              shared_ticket_id,created_by,created_at,updated_at)
           VALUES (?, 'out','shared_refund',?,?,'pending',?,?,?,0,0,'','',?,?,?,?)""",
        (pay_code, t["payer_user_id"], amount, payout_label(payer) + "（退款原路退回）",
         receipt_ref or f"REFUND-{code}", sim_script or "normal", ticket_id, actor["id"], ts, ts),
    )
    pay_id = cur.lastrowid
    rcur = conn.execute(
        """INSERT INTO shared_refunds (code,ticket_id,amount_cents,reason,receipt_ref,refund_to_user_id,
              payment_id,status,created_by,created_at,updated_at)
           VALUES (?,?,?,?,?,?,?, 'pending',?,?,?)""",
        (code, ticket_id, amount, reason or "票据部分退款（虚构模拟）", receipt_ref or "",
         t["payer_user_id"], pay_id, actor["id"], ts, ts),
    )
    rid = rcur.lastrowid
    audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.refund.create",
          entity_type="shared_refund", entity_id=rid,
          detail={"code": code, "amount_cents": amount, "refund_to": payer["name"], "payment_code": pay_code})
    return get_refund(conn, rid)


def get_refund(conn, rid):
    r = conn.execute("SELECT * FROM shared_refunds WHERE id=?", (rid,)).fetchone()
    if not r:
        raise NotFoundError("退款单")
    return r


def handle_refund_payment_succeeded(conn: sqlite3.Connection, pay: sqlite3.Row) -> None:
    """shared_refund 通道单成功回调：退款事实确认（退款本身是商户→原刷卡人，不进公司复式账）。"""
    r = conn.execute("SELECT * FROM shared_refunds WHERE payment_id=?", (pay["id"],)).fetchone()
    if not r:
        return
    ts = iso()
    conn.execute("UPDATE shared_refunds SET status='confirmed', confirmed_at=?, updated_at=? WHERE id=?",
                 (ts, ts, r["id"]))
    audit(conn, actor_id=pay["executed_by"], actor_name="出纳/渠道模拟", action="shared.refund.confirmed",
          entity_type="shared_refund", entity_id=r["id"],
          detail={"code": r["code"], "payment_code": pay["code"], "refund_to_user_id": r["refund_to_user_id"],
                  "gateway_ref": pay["gateway_ref"]}, at=pay["settled_at"] or ts)


# ---------------------------------------------------------------- 命令：重分申请与同意

def create_reallocation(conn: sqlite3.Connection, actor: sqlite3.Row, ticket_id: int,
                        splits: list[dict[str, Any]], reason: str) -> sqlite3.Row:
    t = ensure_ticket_visible(conn, actor, ticket_id)
    participant = conn.execute("SELECT 1 FROM shared_shares WHERE ticket_id=? AND employee_id=?",
                              (ticket_id, actor["id"],)).fetchone()
    if not participant and actor["role"] not in ("finance", "admin"):
        raise PermissionError_("只有共票参与人可以发起重分")
    if not reason or len(reason.strip()) < 2:
        raise ValidationError_("请说明重分原因（例如 C 实际入住/费用变化）")
    shares = conn.execute("SELECT * FROM shared_shares WHERE ticket_id=?", (ticket_id,)).fetchall()
    smap = {s["id"]: s for s in shares}
    payload = []
    for item in splits:
        sid = int(item["share_id"])
        if sid not in smap:
            raise ValidationError_("重分 payload 含不属于该票的份额")
        amt = int(item["allocated_cents"])
        if amt < 0:
            raise ValidationError_("重分金额不能为负")
        payload.append({"share_id": sid, "allocated_cents": amt})
    if not payload:
        raise ValidationError_("重分申请必须包含新的份额拆分")
    new_sum = sum(p["allocated_cents"] for p in payload)
    bal = ticket_balance(conn, t)
    if new_sum > bal["net_quota_cents"]:
        raise ValidationError_(
            f"重分后归属合计 {cents_to_yuan(new_sum)} 超过票内净额度 {cents_to_yuan(bal['net_quota_cents'])}"
            f"（票面−已确认退款）", code="realloc_over_quota")
    # 受影响且已正式采用的份额必须征得相关人同意
    required = [p for p in payload
                if smap[p["share_id"]]["status"] == "adopted"
                and p["allocated_cents"] != int(smap[p["share_id"]]["allocated_cents"])]
    ts = iso()
    code = gen_code("SRA")
    cur = conn.execute(
        "INSERT INTO shared_reallocations (code,ticket_id,requested_by,reason,payload_json,status,created_at,updated_at)"
        " VALUES (?,?,?,?,?, 'pending_consent',?,?)",
        (code, ticket_id, actor["id"], reason.strip(),
         __import__("json").dumps(payload, ensure_ascii=False), ts, ts),
    )
    rid = cur.lastrowid
    audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.realloc.create",
          entity_type="shared_reallocation", entity_id=rid,
          detail={"code": code, "required_consent_shares": [p["share_id"] for p in required], "payload": payload})
    return get_realloc(conn, rid)


def consent_reallocation(conn: sqlite3.Connection, actor: sqlite3.Row, rid: int,
                         decision: str, note: str) -> sqlite3.Row:
    ra = get_realloc(conn, rid)
    if ra["status"] != "pending_consent":
        raise ConflictError(f"重分申请状态为 {ra['status']}，不能再表态")
    if decision not in ("consent", "reject"):
        raise ValidationError_("decision 必须是 consent/reject")
    import json
    payload = json.loads(ra["payload_json"] or "[]")
    share_ids = {p["share_id"] for p in payload}
    target = conn.execute(
        "SELECT * FROM shared_shares WHERE id IN (%s) AND ticket_id=?" % ",".join("?" * len(share_ids)),
        tuple(share_ids) + (ra["ticket_id"],),
    ).fetchall() if share_ids else []
    mine = [s for s in target if s["employee_id"] == actor["id"]]
    if not mine and actor["role"] != "admin":
        raise PermissionError_("只有受影响份额的归属员工本人可以同意/拒绝")
    ts = iso()
    # 每个该用户名下、金额发生变化的已采用/已确认份额都留一条同意记录
    for s in mine:
        new_amt = next(p["allocated_cents"] for p in payload if p["share_id"] == s["id"])
        if new_amt == int(s["allocated_cents"]):
            continue
        conn.execute(
            """INSERT INTO shared_realloc_consents (reallocation_id,share_id,user_id,decision,note,created_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(reallocation_id,share_id) DO UPDATE SET decision=excluded.decision,
                 note=excluded.note, created_at=excluded.created_at""",
            (rid, s["id"], actor["id"], decision, note or "", ts),
        )
    if decision == "reject":
        conn.execute("UPDATE shared_reallocations SET status='rejected', decided_by=?, decided_at=?, decision_note=?, updated_at=? WHERE id=?",
                     (actor["id"], ts, note or "相关人拒绝重分", ts, rid))
    audit(conn, actor_id=actor["id"], actor_name=actor["name"], action=f"shared.realloc.{decision}",
          entity_type="shared_reallocation", entity_id=rid, detail={"note": note})
    return get_realloc(conn, rid)


def decide_reallocation(conn: sqlite3.Connection, actor: sqlite3.Row, rid: int,
                        approve: bool, note: str) -> sqlite3.Row:
    """财务批准重分：校验全部受影响已采用份额均已同意；批准后落新拆分 + 已付调整差分链。"""
    _require_finance(actor)
    ra = get_realloc(conn, rid)
    if ra["status"] != "pending_consent":
        raise ConflictError(f"重分申请状态为 {ra['status']}")
    ts = iso()
    if not approve:
        conn.execute("UPDATE shared_reallocations SET status='rejected', decided_by=?, decided_at=?, decision_note=?, updated_at=? WHERE id=?",
                     (actor["id"], ts, note or "财务驳回重分", ts, rid))
        audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.realloc.reject",
              entity_type="shared_reallocation", entity_id=rid, detail={"note": note})
        return get_realloc(conn, rid)

    import json
    payload = json.loads(ra["payload_json"] or "[]")
    # 需要同意的 = 金额变化的已采用份额
    required = []
    for p in payload:
        s = get_share(conn, p["share_id"])
        if s["ticket_id"] != ra["ticket_id"]:
            raise ValidationError_("payload 份额不属于该票")
        if s["status"] == "adopted" and p["allocated_cents"] != int(s["allocated_cents"]):
            required.append((s, p["allocated_cents"]))
    missing = []
    for s, _new in required:
        c = conn.execute(
            "SELECT decision FROM shared_realloc_consents WHERE reallocation_id=? AND share_id=?",
            (rid, s["id"])).fetchone()
        if not c or c["decision"] != "consent":
            missing.append(get_user(conn, s["employee_id"])["name"])
    if missing:
        raise ConflictError("重分尚缺相关人同意：" + "、".join(missing), code="reallocation_consent_incomplete",
                            details={"missing_consent_users": missing})
    # 任何一条拒绝都不能批准
    rejected = conn.execute(
        "SELECT user_id FROM shared_realloc_consents WHERE reallocation_id=? AND decision='reject'", (rid,)).fetchall()
    if rejected:
        raise ConflictError("有相关人已拒绝重分，不能批准", code="reallocation_consent_rejected")

    t = get_ticket(conn, ra["ticket_id"])
    # 应用新拆分；对已采用份额按差额写调整与纠正分录（原分录/转账保留）
    for p in payload:
        s = get_share(conn, p["share_id"])
        new_alloc = int(p["allocated_cents"])
        old_alloc = int(s["allocated_cents"])
        conn.execute("UPDATE shared_shares SET allocated_cents=?, version=version+1, updated_at=? WHERE id=?",
                     (new_alloc, ts, s["id"]))
        if s["status"] == "adopted" and s["recognized_cents"] is not None:
            old_rec = int(s["recognized_cents"])
            # 重分后该份额的认定额跟随新归属（全合规情形）；不得超过新归属
            new_rec = min(old_rec, new_alloc) if new_alloc < old_rec else new_alloc
            # 若新归属上调，财务批准重分即对上调部分一并采用
            if new_rec != old_rec:
                delta = new_rec - old_rec  # 负=核减，正=追加采用
                adj_code = gen_code("SADJ")
                cur = conn.execute(
                    """INSERT INTO shared_adjustments (code,ticket_id,share_id,employee_id,amount_cents,delta_cents,
                          kind,reason,status,created_by,created_at)
                       VALUES (?,?,?,?,?,?, 'realloc',?, 'applied',?,?)""",
                    (adj_code, t["id"], s["id"], s["employee_id"], abs(delta), delta,
                     f"重分申请 {ra['code']}：份额归属 {cents_to_yuan(old_alloc)}→{cents_to_yuan(new_alloc)}，"
                     f"认定 {cents_to_yuan(old_rec)}→{cents_to_yuan(new_rec)}（已付部分走调整，原转账保留）",
                     actor["id"], ts),
                )
                adj_id = cur.lastrowid
                if delta < 0:
                    L.post_entries(conn, [
                        (L.sub(L.ACCOUNT_SHARED_CLEARING, t["id"]), "debit", -delta, "shared_ticket", t["id"],
                         f"重分核减纠正 {adj_code}：{get_user(conn, s['employee_id'])['name']} 份额"),
                        (L.ACCOUNT_SHARED_EXPENSE, "credit", -delta, "shared_ticket", t["id"],
                         f"冲回重分核减费用 {adj_code}"),
                    ], occurred_at=ts, event_key=f"SHARED-REALLOC-ADJ-{adj_id}")
                else:
                    L.post_entries(conn, [
                        (L.ACCOUNT_SHARED_EXPENSE, "debit", delta, "shared_ticket", t["id"],
                         f"重分追加费用 {adj_code}：{get_user(conn, s['employee_id'])['name']} 份额"),
                        (L.sub(L.ACCOUNT_SHARED_CLEARING, t["id"]), "credit", delta, "shared_ticket", t["id"],
                         f"重分追加清算应付 {adj_code}"),
                    ], occurred_at=ts, event_key=f"SHARED-REALLOC-ADJ-{adj_id}")
            conn.execute("UPDATE shared_shares SET recognized_cents=? WHERE id=?", (new_rec, s["id"]))
    _bump_ticket_version(conn, t["id"], ts)
    conn.execute("UPDATE shared_reallocations SET status='approved', decided_by=?, decided_at=?, decision_note=?, updated_at=? WHERE id=?",
                 (actor["id"], ts, note or "相关人同意齐全，财务批准重分", ts, rid))
    audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.realloc.approve",
          entity_type="shared_reallocation", entity_id=rid, detail={"payload": payload})
    return get_realloc(conn, rid)


# ---------------------------------------------------------------- 命令：财务采用后生成实际应收付款（差额、幂等）

def settle_ticket(conn: sqlite3.Connection, actor: sqlite3.Row, ticket_id: int) -> dict[str, Any]:
    """按应收计划生成/补足公司付款指令；垫款人本人份额的基础借款按 net-offset 抵扣一次。

    可在部分份额采用后多次调用：只对「应付款 − 已在途/已成功指令」的正差额生成新付款单，
    不重复发起；借款抵扣通过 shared_loan_offsets 去重，绝不重复冲借款。
    """
    _require_finance(actor)
    t = get_ticket(conn, ticket_id)
    plan = receivable_plan(conn, t)
    if plan["recognized_total_cents"] <= 0:
        raise ConflictError("该票还没有任何已采用份额，不能结算")
    ts = iso()

    # 1) 垫款人本人份额的基础借款抵扣（仅一次）
    offset_cents = 0
    cand = plan.get("loan_candidate")
    if cand:
        off = int(cand["proposed_offset_cents"])
        if off > 0:
            pshare = conn.execute("SELECT * FROM shared_shares WHERE ticket_id=? AND employee_id=?",
                                  (ticket_id, t["payer_user_id"])).fetchone()
            key = f"SHARED-LOAN-OFF-{ticket_id}-{cand['loan_id']}"
            L.post_entries(conn, [
                (L.sub(L.ACCOUNT_SHARED_CLEARING, ticket_id), "debit", off, "shared_ticket", ticket_id,
                 f"共票净额抵扣：原刷卡人 {get_user(conn, t['payer_user_id'])['name']} 本人份额抵借款 {cand['code']}"),
                (L.sub(L.ACCOUNT_LOAN_RECV, t["payer_user_id"]), "credit", off, "loan", cand["loan_id"],
                 f"共票结算按净额协议抵扣基础借款 {cand['code']}（一次性，不重复冲）"),
            ], occurred_at=ts, event_key=key)
            conn.execute(
                "INSERT INTO shared_loan_offsets (ticket_id,share_id,loan_id,employee_id,amount_cents,ledger_event_key,created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (ticket_id, pshare["id"], cand["loan_id"], t["payer_user_id"], off, key, ts),
            )
            loan = conn.execute("SELECT * FROM loans WHERE id=?", (cand["loan_id"],)).fetchone()
            bal, _ = _loan_balance_for_trip(conn, loan["trip_id"], t["payer_user_id"])
            if bal <= 0 and loan["status"] in ("disbursed", "approved"):
                conn.execute("UPDATE loans SET status='settled', updated_at=? WHERE id=?", (ts, loan["id"]))
            offset_cents = off

    # 2) 重新计算计划（含本次抵扣），按收款人生成差额付款指令
    plan = receivable_plan(conn, t)
    created: list[sqlite3.Row] = []
    for pe in plan["payees"]:
        delta = int(pe["pending_delta_cents"])
        if delta <= 0:
            continue
        u = get_user(conn, pe["user_id"])
        pay_code = gen_code("PAY")
        cur = conn.execute(
            """INSERT INTO payment_orders (code,direction,kind,employee_id,amount_cents,status,account_label,
                  sim_script,shared_ticket_id,created_by,created_at,updated_at)
               VALUES (?, 'out','shared_reimbursement',?,?,'pending',?, 'normal',?,?,?,?)""",
            (pay_code, pe["user_id"], delta, pe["account_label"], ticket_id, actor["id"], ts, ts),
        )
        pid = cur.lastrowid
        created.append(conn.execute("SELECT * FROM payment_orders WHERE id=?", (pid,)).fetchone())
        audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.settlement.create",
              entity_type="shared_ticket", entity_id=ticket_id,
              detail={"payment_code": pay_code, "payee": pe["name"], "amount_cents": delta,
                      "role_kind": pe["role_kind"], "loan_offset_cents": pe["loan_offset_cents"]})
    if t["status"] == "open":
        conn.execute("UPDATE shared_tickets SET status='adopting', updated_at=? WHERE id=?", (ts, ticket_id))
    conn.execute("UPDATE shared_tickets SET updated_at=? WHERE id=?", (ts, ticket_id))
    return {"ticket": get_ticket(conn, ticket_id), "plan": receivable_plan(conn, get_ticket(conn, ticket_id)),
            "payments": created, "loan_offset_cents": offset_cents}


def complete_ticket(conn: sqlite3.Connection, actor: sqlite3.Row, ticket_id: int) -> dict[str, Any]:
    _require_finance(actor)
    t = get_ticket(conn, ticket_id)
    gate = completion_status(conn, t)
    if not gate["can_complete"]:
        raise ConflictError("整票完成条件未满足：" + "；".join(b["message"] for b in gate["blockers"]),
                            code="shared_complete_blocked", details=gate)
    ts = iso()
    conn.execute("UPDATE shared_tickets SET status='completed', closed_at=COALESCE(closed_at,?), updated_at=? WHERE id=?",
                 (ts, ts, ticket_id))
    audit(conn, actor_id=actor["id"], actor_name=actor["name"], action="shared.ticket.complete",
          entity_type="shared_ticket", entity_id=ticket_id, detail={"closed_at": ts})
    tb = L.trial_balance(conn)
    return {"ticket": get_ticket(conn, ticket_id), "completion": gate, "trial_balance": tb}


# ---------------------------------------------------------------- 付款成功回调（由 services.mark_payment_succeeded 分发）

def on_shared_payment_succeeded(conn: sqlite3.Connection, pay: sqlite3.Row) -> None:
    if pay["kind"] == "shared_refund":
        handle_refund_payment_succeeded(conn, pay)
        return
    if pay["kind"] == "shared_reimbursement" and pay["shared_ticket_id"]:
        tid = int(pay["shared_ticket_id"])
        ts = pay["settled_at"] or iso()
        L.post_entries(conn, [
            (L.sub(L.ACCOUNT_SHARED_CLEARING, tid), "debit", int(pay["amount_cents"]), "shared_ticket", tid,
             f"共票公司付款到账 {pay['code']}（收款人 {pay['employee_id']}，按真实垫付/已偿事实分配）"),
            (L.ACCOUNT_CASH, "credit", int(pay["amount_cents"]), "payment", pay["id"],
             f"模拟资金账户支付共票款 {pay['code']}"),
        ], occurred_at=ts, event_key=f"PAY-OK-{pay['code']}")
        audit(conn, actor_id=pay["executed_by"], actor_name="出纳/渠道模拟", action="payment.succeeded",
              entity_type="payment", entity_id=pay["id"],
              detail={"code": pay["code"], "gateway_ref": pay["gateway_ref"], "shared_ticket": tid}, at=ts)
