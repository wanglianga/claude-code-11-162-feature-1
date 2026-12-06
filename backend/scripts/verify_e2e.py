#!/usr/bin/env python3
"""端到端验证：对全新临时 SQLite 库启动 FastAPI（TestClient + 真实种子），
按题目约束逐条断言业务不变量与六大场景。运行：
    cd backend && .venv/bin/python scripts/verify_e2e.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

DB_FILE = Path(tempfile.gettempdir()) / "hj_travel_verify.db"
for suffix in ("", "-wal", "-shm"):
    p = Path(str(DB_FILE) + suffix)
    if p.exists():
        p.unlink()
os.environ["APP_DB_PATH"] = str(DB_FILE)

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

PASS, FAIL = 0, 0
FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        FAILURES.append(f"{name} :: {detail}")
        print(f"  ❌ {name} —— {detail}")


def section(title: str) -> None:
    print(f"\n==== {title} ====")


client = TestClient(app, raise_server_exceptions=False)

with client:
    # ---------------------------------------------------------------- 0. 基础
    section("0. 健康检查与登录")
    r = client.get("/api/health")
    check("健康检查 200", r.status_code == 200 and r.json()["ok"] is True, r.text)

    accounts = {
        "admin": ("admin", "秦观澜"), "zhou": ("manager", "周建国"), "li": ("manager", "李海涛"),
        "chen": ("finance", "陈静"), "wang": ("cashier", "王秀兰"), "lin": ("employee", "林晓"),
        "sun": ("employee", "孙鹏"), "he": ("employee", "何静"), "zheng": ("employee", "郑凯"),
        "wu": ("employee", "吴迪"),
    }
    token: dict[str, str] = {}
    for username, (role, name) in accounts.items():
        r = client.post("/api/auth/login", json={"username": username, "password": "demo1234"})
        ok = r.status_code == 200 and r.json()["user"]["role"] == role and r.json()["user"]["name"] == name
        check(f"登录 {username}（{name}/{role}）", ok, r.text[:200])
        if r.status_code == 200:
            token[username] = r.json()["token"]
    r = client.post("/api/auth/login", json={"username": "lin", "password": "wrong"})
    check("错误密码被拒 401", r.status_code == 401, str(r.status_code))

    def H(u: str) -> dict:
        return {"Authorization": f"Bearer {token[u]}"}

    def _id(username: str) -> int:
        r = client.get("/api/users", headers=H("admin"))
        return next(u["id"] for u in r.json()["users"] if u["username"] == username)

    def api(method: str, path: str, user: str = "lin", **kw):
        return client.request(method, path, headers=H(user), **kw)

    r = client.get("/api/meta/accounts")
    check("账号指南含 10 个虚构人员", len(r.json()["accounts"]) == 10, r.text[:200])
    r = client.get("/api/meta/policy")
    check("政策文档声明净额协议", r.json()["company"]["settlement_protocol"] == "net_offset"
          and len(r.json()["articles"]) >= 10)

    # ---------------------------------------------------------------- 1. 主案例 canonical
    section("1. 主案例 C1：500 借款 + A600(酒店800/私200) 第0日 + B200 第3日 → 净额 300")
    r = api("GET", "/api/reports", "lin")
    rb1 = next(x for x in r.json()["reports"] if x["code"] == "RB-2026-1101-XA")
    r = api("GET", f"/api/reports/{rb1['id']}", "lin")
    rep1 = r.json()["report"]
    check("C1 报销单状态 settled（净额已付待关单）", rep1["status"] == "settled", rep1["status"])
    t = rep1["totals"]
    check("核定合计 E=80000 分（600+200，不是上传总额1000）", t["recognized_total"] == 80000, str(t))
    check("票据实付合计保留 100000（800+200）", t["paid_total"] == 100000, str(t))
    check("私人负担合计 20000 保留", t["private_total"] == 20000, str(t))
    hotel = next(l for l in rep1["lines"] if l["category"] == "住宿费")
    taxi = next(l for l in rep1["lines"] if l["category"] == "市内交通")
    check("酒店原票 80000 保留", hotel["paid_cents"] == 80000 and hotel["receipt"]["total_cents"] == 80000)
    check("酒店公务申报 60000 / 私人 20000", hotel["business_cents"] == 60000 and hotel["private_cents"] == 20000)
    check("财务认定酒店可报仅 60000（非80000）", hotel["recognized_cents"] == 60000 and hotel["status"] == "approved",
          str(hotel.get("recognized_cents")))
    check("A 行核准时间为第0日 2026-11-16", hotel["verified_at"].startswith("2026-11-16T09:30"), hotel["verified_at"])
    check("B 行曾因缺期间依据退回（return_count=1）", taxi["return_count"] == 1 and taxi["status"] == "approved",
          str(taxi.get("return_count")))
    check("B 行补证后第3日 2026-11-19 14:00 核准 20000",
          taxi["recognized_cents"] == 20000 and taxi["verified_at"].startswith("2026-11-19T14:00"), taxi["verified_at"])
    stl1 = rep1["settlement"]
    check("结算：借款余额 L=50000", stl1["loan_balance_cents"] == 50000, str(stl1))
    check("结算：轧差 offset=50000", stl1["offset_cents"] == 50000)
    check("结算：净额 net_payable=30000（第3日一笔）", stl1["net_payable_cents"] == 30000
          and stl1["repayment_due_cents"] == 0 and stl1["status"] == "completed", str(stl1))
    r = api("GET", f"/api/loans/{stl1['loan_id']}", "lin")
    loan1 = r.json()["loan"]
    net_pay = next(p for p in rep1["payments"] if p["kind"] == "net_settlement")
    ln_pay = next(p for p in loan1["payments"] if p["kind"] == "loan_disbursement")
    check("净额付款一笔 30000 已成功，时间 2026-11-19 15:10",
          net_pay["amount_cents"] == 30000 and net_pay["status"] == "succeeded"
          and net_pay["settled_at"].startswith("2026-11-19T15:10"), net_pay.get("settled_at"))
    check("借款放款 50000 单独一笔且已到账", ln_pay["amount_cents"] == 50000 and ln_pay["status"] == "succeeded")
    check("借款三态分离：批准500/到账500/未清0（抵后）",
          loan1["approved_cents"] == 50000 and loan1["disbursed_cents"] == 50000
          and loan1["offset_cents"] == 50000 and loan1["outstanding_cents"] == 0
          and loan1["status"] == "settled", str({k: loan1[k] for k in ('approved_cents','disbursed_cents','offset_cents','outstanding_cents','status')}))

    # ---------------------------------------------------------------- 2. 权限隔离
    section("2. 角色与数据隔离")
    lin_id = _id("lin")
    r = api("GET", "/api/trips", "lin")
    check("员工只能看到本人行程", all(t["employee_id"] == lin_id for t in r.json()["trips"]))
    check("员工行程列表含本人主案例行程", any(t["code"] == "TRIP-2026-1101-XA" for t in r.json()["trips"]))
    r = api("GET", "/api/reports", "he")
    he_reports = r.json()["reports"]
    check("何静只能看到本人报销单", all(x["employee_id"] == _id("he") for x in he_reports))
    he_rb = next(x for x in he_reports if x["code"] == "RB-2026-1203-BJ")
    r = api("GET", f"/api/reports/{he_rb['id']}", "lin")
    check("林晓不能查看何静的报销单 → 404", r.status_code == 404, str(r.status_code))
    r = api("GET", "/api/finance/queue", "lin")
    check("员工不能访问财务队列 → 403", r.status_code == 403)
    r = api("GET", "/api/finance/queue", "wang")
    check("出纳不能访问财务核定队列 → 403", r.status_code == 403)
    r = api("POST", f"/api/finance/lines/{hotel['id']}/approve",
            "wang", json={"recognized_cents": 1, "note": "出纳试图改金额"})
    check("出纳不能核定/改可报金额 → 403", r.status_code == 403, str(r.status_code))
    r = api("POST", f"/api/cashier/payments/{net_pay['id']}/execute", "chen")
    check("财务不能执行出纳付款 → 403", r.status_code == 403)
    # 经理自批拦截
    r = api("GET", "/api/trips", "zhou")
    self_trip = next(t for t in r.json()["trips"] if t["code"] == "TRIP-2026-1207-GR")
    r = api("POST", f"/api/trips/{self_trip['id']}/approve", "zhou",
            json={"scope_note": "我自己批自己", "approved_scope": {}})
    check("经理批准本人行程 → 403 self_approval_blocked",
          r.status_code == 403 and r.json()["error"]["code"] == "self_approval_blocked", r.text[:200])
    # 经理只能看直属团队 + 本人
    zhou_trips = {t["code"] for t in api("GET", "/api/trips", "zhou").json()["trips"]}
    check("周建国可见林晓/何静行程与本人行程",
          {"TRIP-2026-1101-XA", "TRIP-2026-1203-BJ", "TRIP-2026-1206-XY", "TRIP-2026-1207-GR"} <= zhou_trips,
          str(zhou_trips))
    check("周建国看不到二部孙鹏/郑凯行程", "TRIP-2026-1202-WN" not in zhou_trips)

    # ---------------------------------------------------------------- 3. 台账事实
    section("3. 事实台账与试算平衡")
    r = api("GET", "/api/ledger/balances", "admin")
    bal = {b["account"]: b["debit_minus_credit_cents"] for b in r.json()["balances"]}
    tb = r.json()["trial_balance"]
    check("台账借贷合计相等", tb["balanced"] and tb["debit_total_cents"] == tb["credit_total_cents"], str(tb))
    check("何静借款账户未清 14000（未知还款未入账）", bal.get(f"LOAN_RECV:{_id('he')}") == 14000, str(bal))
    check("林晓借款账户已轧平 0", bal.get(f"LOAN_RECV:{lin_id}") == 0)
    check("所有员工报销应付账户为 0（已结算）",
          all(bal.get(f"PAYABLE_EMP:{uid}", 0) == 0 for uid in [lin_id, _id("sun"), _id("he"), _id("zheng")]))
    check("差旅费用累计 221000（6 条核定行）", bal.get("TRAVEL_EXPENSE") == 221000, str(bal.get("TRAVEL_EXPENSE")))

    # ---------------------------------------------------------------- 4. C3 回执丢失
    section("4. C3 应还差额 + 还款回执丢失：未知不计清偿，原单查询到账")
    r = api("GET", f"/api/reports/{he_rb['id']}", "he")
    he_rep = r.json()["report"]
    stl3 = he_rep["settlement"]
    check("C3 结算：E=260 < L=400，应还差额 14000",
          stl3["recognized_total_cents"] == 26000 and stl3["loan_balance_cents"] == 40000
          and stl3["offset_cents"] == 26000 and stl3["repayment_due_cents"] == 14000
          and stl3["net_payable_cents"] == 0 and stl3["status"] == "awaiting_repayment", str(stl3))
    rep3 = next(p for p in he_rep["payments"] if p["kind"] == "repayment")
    check("C3 还款单状态 unknown（回执丢失）", rep3["status"] == "unknown" and rep3["receipt_ref"] == "BANK-RCPT-20261205-7781",
          rep3["status"])
    r = api("GET", f"/api/loans/{stl3['loan_id']}", "he")
    check("未知还款下借款未清仍为 14000", r.json()["loan"]["outstanding_cents"] == 14000)
    # 在途时重复发起 → 拒绝
    r = api("POST", "/api/repayments", "he",
            json={"settlement_id": stl3["id"], "amount_cents": 14000, "receipt_ref": "DUP-REF"})
    check("已有在途未知还款时重复发起 → 409 repayment_in_flight（不能换号多付）",
          r.status_code == 409 and r.json()["error"]["code"] == "repayment_in_flight", r.text[:200])
    # 关单闸门拦截
    r = api("POST", f"/api/finance/reports/{he_rb['id']}/close", "chen")
    check("应还未到账时关单 → 409 close_blocked", r.status_code == 409 and r.json()["error"]["code"] == "close_blocked", r.text[:200])
    # 出纳查询原单（种子预置 step=1，本次查询第 2 次确认到账）
    r = api("POST", f"/api/cashier/payments/{rep3['id']}/query", "wang")
    qp = r.json()["payment"]
    check("原单查询后渠道确认到账 succeeded", qp["status"] == "succeeded" and bool(qp["gateway_ref"]), str(qp["status"]))
    r = api("GET", f"/api/loans/{stl3['loan_id']}", "he")
    check("到账后借款未清 = 0", r.json()["loan"]["outstanding_cents"] == 0, str(r.json()["loan"]["outstanding_cents"]))
    r = api("GET", f"/api/reports/{he_rb['id']}", "he")
    check("结算单 completed 且关单条件可满足",
          r.json()["report"]["settlement"]["status"] == "completed"
          and r.json()["report"]["closure"]["can_close"] is True, str(r.json()["report"]["closure"]))
    r = api("POST", f"/api/finance/reports/{he_rb['id']}/close", "chen")
    check("何静 C3 关单成功", r.status_code == 200 and r.json()["report"]["status"] == "closed", r.text[:200])

    # ---------------------------------------------------------------- 5. 争票 + 改名
    section("5. 两单争同票与改名去重")
    r = api("GET", "/api/receipts", "lin")
    hotel_receipt = next(x for x in r.json()["receipts"] if x["receipt_no"] == "HOTEL-XA-FOLIO-088")
    # 林晓新建一张行程并经周建国批准
    r = api("POST", "/api/trips", "lin", json={
        "purpose": "E2E 争票临时行程", "destinations": ["测试市"], "start_date": "2026-12-15",
        "end_date": "2026-12-16", "submit": True})
    t_conf = r.json()["trip"]
    r = api("POST", f"/api/trips/{t_conf['id']}/approve", "zhou",
            json={"scope_note": "E2E 批准", "approved_scope": {"city": "测试市"}})
    check("争票临时行程经理批准", r.status_code == 200, r.text[:200])
    r = api("POST", "/api/reports", "lin", json={"trip_id": t_conf["id"], "title": "E2E 争票另一单"})
    rb_conf = r.json()["report"]
    r = api("POST", f"/api/reports/{rb_conf['id']}/lines", "lin", json={
        "receipt_id": hotel_receipt["id"], "category": "住宿费", "description": "重复认领同票",
        "payer_type": "self", "paid_cents": 80000, "business_cents": 60000, "private_cents": 20000,
        "period_basis": "x"})
    check("另一单认领已占用票据 → 409 receipt_occupied",
          r.status_code == 409 and r.json()["error"]["code"] == "receipt_occupied", r.text[:250])
    check("冲突详情指出原报销单 RB-2026-1101-XA",
          "RB-2026-1101-XA" in r.json()["error"]["message"], r.json()["error"]["message"])
    # 改名不生成新票
    r = api("POST", "/api/receipts", "lin", json={
        "receipt_no": "E2E-RENAME-001", "issuer": "改名测试酒店", "kind": "hotel", "total_cents": 10000,
        "file_name": "原件.jpg", "file_content": "e2e-rename-content-ABC"})
    rc1 = r.json()
    check("首次登记新建票据", r.status_code == 200 and rc1["created"] is True, r.text[:200])
    r = api("POST", "/api/receipts", "lin", json={
        "receipt_no": "E2E-RENAME-001", "issuer": "改名测试酒店", "kind": "hotel", "total_cents": 10000,
        "file_name": "改名后_副本.png", "file_content": "e2e-rename-content-ABC"})
    rc2 = r.json()
    check("同内容改名再登记 → 同一票据且 created=false（内容哈希去重）",
          r.status_code == 200 and rc2["created"] is False and rc2["receipt"]["id"] == rc1["receipt"]["id"]
          and rc2["dedup_reason"] == "content_hash", r.text[:250])
    check("两个文件名别名都保留",
          set(["原件.jpg", "改名后_副本.png"]) <= set(rc2["receipt"]["file_aliases"] + [rc2["receipt"]["file_name"]]),
          str(rc2["receipt"]["file_aliases"]))

    # ---------------------------------------------------------------- 6. 全新 E2E 完整净额流程
    section("6. 全新单据端到端：申请→批准行程→借款批准→放款→逐行→补证→核定→结算→付款→关单")
    r = api("POST", "/api/trips", "lin", json={
        "purpose": "E2E 完整流程：城东项目验收", "destinations": ["城东"], "start_date": "2026-12-20",
        "end_date": "2026-12-22"})
    t_e2e = r.json()["trip"]
    check("员工提交行程（默认 submit）", t_e2e["status"] == "submitted")
    # 行程未批准时申请借款 → 拒绝
    r = api("POST", "/api/loans", "lin", json={"trip_id": t_e2e["id"], "requested_cents": 50000})
    check("行程未经理批准时借款申请被拒 409", r.status_code == 409, r.text[:200])
    r = api("POST", f"/api/trips/{t_e2e['id']}/approve", "zhou",
            json={"scope_note": "批准城东 3 天", "approved_scope": {"city": "城东", "hotel_nights": 2}})
    check("经理批准行程范围", r.status_code == 200 and r.json()["trip"]["status"] == "approved")
    r = api("POST", "/api/loans", "lin", json={"trip_id": t_e2e["id"], "requested_cents": 50000, "reason": "E2E 备用金"})
    ln_e2e = r.json()["loan"]
    check("借款申请提交（submitted）", ln_e2e["status"] == "submitted" and ln_e2e["requested_cents"] == 50000)
    r = api("POST", f"/api/finance/loans/{ln_e2e['id']}/approve", "chen",
            json={"approved_cents": 50000, "note": "同意"})
    ln_e2e = r.json()["loan"]
    disb_order = r.json()["payment"]
    check("财务批准借款但尚未到账（approved；生成待执行放款指令）",
          ln_e2e["status"] == "approved" and ln_e2e["approved_cents"] == 50000
          and disb_order["status"] == "pending" and disb_order["kind"] == "loan_disbursement", r.text[:200])
    r = api("POST", f"/api/cashier/payments/{disb_order['id']}/execute", "wang", json={})
    check("出纳执行放款 → succeeded，借款变为 disbursed",
          r.status_code == 200 and r.json()["payment"]["status"] == "succeeded", r.text[:200])
    r = api("GET", f"/api/loans/{ln_e2e['id']}", "lin")
    check("借款实际到账 50000", r.json()["loan"]["disbursed_cents"] == 50000 and r.json()["loan"]["status"] == "disbursed")
    # 票据与报销单
    r = api("POST", "/api/receipts", "lin", json={
        "receipt_no": "E2E-HOTEL-900", "issuer": "城东宾馆", "kind": "hotel", "title": "城东住宿2晚",
        "total_cents": 60000, "service_start": "2026-12-20", "service_end": "2026-12-22",
        "period_evidence": "账单两晚", "file_name": "e2e_hotel.pdf",
        "sample": {"nights": [{"date": "2026-12-20", "cents": 30000}, {"date": "2026-12-21", "cents": 30000}]}})
    rc_h = r.json()["receipt"]
    r = api("POST", "/api/receipts", "lin", json={
        "receipt_no": "E2E-TAXI-901", "issuer": "城东出租", "kind": "taxi", "title": "缺期间打车票",
        "total_cents": 20000, "file_name": "e2e_taxi.jpg"})
    rc_t = r.json()["receipt"]
    r = api("POST", "/api/reports", "lin", json={"trip_id": t_e2e["id"], "title": "E2E 城东报销"})
    rb_e2e = r.json()["report"]
    r = api("POST", f"/api/reports/{rb_e2e['id']}/lines", "lin", json={
        "receipt_id": rc_h["id"], "category": "住宿费", "description": "城东住宿（全公务）",
        "payer_type": "self", "paid_cents": 60000, "business_cents": 60000, "private_cents": 0,
        "service_start": "2026-12-20", "service_end": "2026-12-22", "period_basis": "两晚明细"})
    line_a = r.json()["line"]
    check("添加费用行 A（600）", r.status_code == 200 and line_a["status"] == "draft")
    r = api("POST", f"/api/reports/{rb_e2e['id']}/lines", "lin", json={
        "receipt_id": rc_t["id"], "category": "市内交通", "description": "打车（无期间依据）",
        "payer_type": "self", "paid_cents": 20000, "business_cents": 20000, "private_cents": 0,
        "period_basis": ""})
    line_b = r.json()["line"]
    # 拆分不平 → 400
    r = api("POST", f"/api/reports/{rb_e2e['id']}/lines", "lin", json={
        "receipt_id": rc_t["id"], "category": "其他", "paid_cents": 10000,
        "business_cents": 9000, "private_cents": 0})
    check("公务+私人≠实付 → 400", r.status_code == 400, r.text[:150])
    r = api("POST", f"/api/reports/{rb_e2e['id']}/submit", "lin")
    check("提交报销单", r.status_code == 200 and r.json()["report"]["status"] == "submitted")
    # 财务：A 核准 600；B 退回补证
    r = api("POST", f"/api/finance/lines/{line_a['id']}/approve", "chen",
            json={"recognized_cents": 60000, "note": "全部公务"})
    check("A 核定 600", r.status_code == 200 and r.json()["line"]["recognized_cents"] == 60000, r.text[:200])
    r = api("POST", f"/api/finance/lines/{line_b['id']}/return", "chen",
            json={"reason": "缺少服务期间依据：请补充行程单/支付时间"})
    check("B 退回补证", r.status_code == 200 and r.json()["line"]["status"] == "returned")
    r = api("GET", f"/api/reports/{rb_e2e['id']}", "lin")
    check("报销单变为 needs_supplement", r.json()["report"]["status"] == "needs_supplement")
    # 补证沿用原行
    r = api("POST", f"/api/lines/{line_b['id']}/supplement", "lin",
            json={"evidence": "网约车行程单 E2E-DIDI-1：2026-12-21 18:40 城东高铁站→项目部", "file_name": "e2e_didi.png"})
    lb2 = r.json()["line"]
    check("补证后原行重新 submitted，return_count=1，票据身份不变",
          lb2["status"] == "submitted" and lb2["return_count"] == 1 and lb2["receipt_id"] == rc_t["id"])
    r = api("POST", f"/api/finance/lines/{line_b['id']}/approve", "chen",
            json={"recognized_cents": 20000, "note": "期间已补齐"})
    check("B 补证后核定 200", r.status_code == 200 and r.json()["line"]["status"] == "approved")
    r = api("GET", f"/api/reports/{rb_e2e['id']}", "chen")
    rep_e2e = r.json()["report"]
    check("全部终态后报销单 verified", rep_e2e["status"] == "verified" and rep_e2e["totals"]["recognized_total"] == 80000)
    # 结算
    r = api("POST", f"/api/finance/reports/{rb_e2e['id']}/settle", "chen")
    stl_e2e = r.json()["settlement"]
    check("E2E 结算：E=800 L=500 → offset500 净额300 一笔",
          stl_e2e["offset_cents"] == 50000 and stl_e2e["net_payable_cents"] == 30000
          and stl_e2e["repayment_due_cents"] == 0 and stl_e2e["status"] == "awaiting_payment", str(stl_e2e))
    net_e2e = next(p for p in r.json()["report"]["payments"] if p["kind"] == "net_settlement")
    check("生成唯一净额付款指令 30000 pending", net_e2e["status"] == "pending" and net_e2e["amount_cents"] == 30000)
    # 付款前关单被拦
    r = api("POST", f"/api/finance/reports/{rb_e2e['id']}/close", "chen")
    check("净额未付时关单 → 409", r.status_code == 409 and r.json()["error"]["code"] == "close_blocked")
    r = api("POST", f"/api/cashier/payments/{net_e2e['id']}/execute", "wang", json={})
    check("出纳执行净额付款 → succeeded", r.status_code == 200 and r.json()["payment"]["status"] == "succeeded", r.text[:200])
    r = api("POST", f"/api/finance/reports/{rb_e2e['id']}/close", "chen")
    check("付款到账后关单成功", r.status_code == 200 and r.json()["report"]["status"] == "closed", r.text[:200])
    r = api("GET", f"/api/loans/{ln_e2e['id']}", "lin")
    check("E2E 借款最终 closed 且未清 0", r.json()["loan"]["status"] == "closed"
          and r.json()["loan"]["outstanding_cents"] == 0)

    # ---------------------------------------------------------------- 7. 未知对外付款协议
    section("7. 对外付款未知：保原操作、查询推进、禁止重复发起")
    r = api("POST", "/api/trips", "lin", json={
        "purpose": "E2E 未知放款测试", "destinations": ["测试"], "start_date": "2026-12-25", "end_date": "2026-12-26"})
    t_unk = r.json()["trip"]
    api("POST", f"/api/trips/{t_unk['id']}/approve", "zhou", json={"scope_note": "ok", "approved_scope": {}})
    r = api("POST", "/api/loans", "lin", json={"trip_id": t_unk["id"], "requested_cents": 10000})
    ln_unk = r.json()["loan"]
    r = api("POST", f"/api/finance/loans/{ln_unk['id']}/approve", "chen", json={"approved_cents": 10000})
    pay_unk = r.json()["payment"]
    r = api("POST", f"/api/cashier/payments/{pay_unk['id']}/execute", "wang", json={"sim_script": "unknown_then_ok"})
    check("执行后渠道超时 → unknown", r.json()["payment"]["status"] == "unknown", r.text[:200])
    r = api("POST", f"/api/cashier/payments/{pay_unk['id']}/execute", "wang", json={})
    check("对 unknown 单再次执行 → 409 payment_unknown（只能查询）",
          r.status_code == 409 and r.json()["error"]["code"] == "payment_unknown", r.text[:200])
    r = api("POST", f"/api/cashier/payments/{pay_unk['id']}/query", "wang")
    check("第 1 次查询仍 unknown", r.json()["payment"]["status"] == "unknown")
    r = api("POST", f"/api/cashier/payments/{pay_unk['id']}/query", "wang")
    check("第 2 次查询确认 succeeded", r.json()["payment"]["status"] == "succeeded" and bool(r.json()["payment"]["gateway_ref"]))
    r = api("GET", f"/api/loans/{ln_unk['id']}", "lin")
    check("未知放款最终到账，借款 disbursed", r.json()["loan"]["disbursed_cents"] == 10000 and r.json()["loan"]["status"] == "disbursed")

    # ---------------------------------------------------------------- 8. 经理更换
    section("8. 经理更换与新经理审批")
    he_id = _id("he")
    li_id = _id("li")
    zhou_id = _id("zhou")
    r = api("POST", "/api/admin/org-change", "admin",
            json={"employee_id": he_id, "new_manager_id": li_id, "reason": "E2E 组织调整"})
    check("管理员执行经理更换", r.status_code == 200 and any(u["id"] == he_id and u["manager_id"] == li_id for u in r.json()["users"]),
          r.text[:200])
    r = api("GET", "/api/org-changes", "admin")
    check("组织变更留痕", any(c["employee_id"] == he_id and c["old_manager_id"] == zhou_id
                              and c["new_manager_id"] == li_id for c in r.json()["changes"]))
    r = api("GET", "/api/trips", "li")
    t_xy = next(t for t in r.json()["trips"] if t["code"] == "TRIP-2026-1206-XY")
    check("新经理李海涛队列出现何静咸阳行程", t_xy is not None and t_xy["status"] == "submitted")
    r = api("POST", f"/api/trips/{t_xy['id']}/approve", "li",
            json={"scope_note": "更换后批准咸阳移交", "approved_scope": {"city": "咸阳"}})
    check("新经理批准该行程成功", r.status_code == 200 and r.json()["trip"]["status"] == "approved", r.text[:200])
    r = api("POST", "/api/admin/org-change", "he",
            json={"employee_id": he_id, "new_manager_id": zhou_id})
    check("员工不能执行组织变更 → 403", r.status_code == 403)

    # ---------------------------------------------------------------- 9. 事后否认追偿链（C6）
    section("9. C6 已付费用被后证据否认 → 追偿调整（不删转账）→ 还款 → 关单")
    r = api("GET", "/api/reports", "zheng")
    rb_z = next(x for x in r.json()["reports"] if x["code"] == "RB-2026-1120-TC")
    r = api("GET", f"/api/reports/{rb_z['id']}", "chen")
    rep_z = r.json()["report"]
    l_hotel_z = next(l for l in rep_z["lines"] if l["receipt"]["receipt_no"] == "HOTEL-TC-FOLIO-312")
    r = api("GET", f"/api/loans/{rep_z['settlement']['loan_id']}", "chen")
    loan_z = r.json()["loan"]
    original_pays = rep_z["payments"] + loan_z["payments"]
    original_codes = {p["code"]: p for p in original_pays}
    check("C6 基线已关单且两笔原转账存在",
          rep_z["status"] == "closed" and "PAY-LN-TC06" in original_codes and "PAY-2026-1120-NET" in original_codes)
    r = api("POST", f"/api/finance/lines/{l_hotel_z['id']}/deny", "chen", json={
        "reason": "协查回函证实该期间未入住，账单流水不存在，费用证据被否认",
        "evidence": "虚构协查回函 HC-2026-1205-09"})
    check("财务开追偿调整 50000", r.status_code == 200 and r.json()["adjustment"]["amount_cents"] == 50000
          and r.json()["adjustment"]["status"] == "open", r.text[:250])
    adj = r.json()["adjustment"]
    r = api("GET", f"/api/reports/{rb_z['id']}", "chen")
    check("否认后关单闸门出现追偿未清 blocker",
          any(b["code"] == "adjustment_open" for b in r.json()["report"]["closure"]["blockers"]))
    r = api("POST", f"/api/finance/reports/{rb_z['id']}/close", "chen")
    check("追偿未清关单 → 409", r.status_code == 409 and r.json()["error"]["code"] == "close_blocked")
    r = api("POST", "/api/repayments", "zheng", json={
        "adjustment_id": adj["id"], "amount_cents": 50000,
        "receipt_ref": "BANK-RCPT-20261206-RECOVERY", "sim_script": "normal"})
    rec_pay = r.json()["payment"]
    check("郑凯发起追偿还款", r.status_code == 200 and rec_pay["kind"] == "recovery_repayment" and rec_pay["status"] == "pending")
    r = api("POST", f"/api/cashier/payments/{rec_pay['id']}/query", "wang")
    check("出纳查询确认追偿款到账", r.json()["payment"]["status"] == "succeeded")
    r = api("GET", f"/api/reports/{rb_z['id']}", "chen")
    check("追偿调整状态 repaid", r.json()["report"]["adjustments"][0]["status"] == "repaid")
    r = api("POST", f"/api/finance/reports/{rb_z['id']}/close", "chen")
    check("追偿结清后重新关单成功", r.status_code == 200 and r.json()["report"]["status"] == "closed", r.text[:200])
    r = api("GET", f"/api/reports/{rb_z['id']}", "chen")
    final_rep = r.json()["report"]
    r = api("GET", f"/api/loans/{final_rep['settlement']['loan_id']}", "chen")
    final_loan = r.json()["loan"]
    codes_now = {p["code"]: p for p in final_rep["payments"] + final_loan["payments"]}
    check("原真实转账仍在且金额/状态不变（未删未改）",
          codes_now.get("PAY-LN-TC06", {}).get("status") == "succeeded"
          and codes_now["PAY-LN-TC06"]["amount_cents"] == 60000
          and codes_now["PAY-2026-1120-NET"]["status"] == "succeeded"
          and codes_now["PAY-2026-1120-NET"]["amount_cents"] == 20000)
    r = api("GET", "/api/ledger/balances", "admin")
    check("追偿后台账仍平衡", r.json()["trial_balance"]["balanced"], str(r.json()["trial_balance"]))
    bal2 = {b["account"]: b["debit_minus_credit_cents"] for b in r.json()["balances"]}
    check("郑凯追偿应收已收回（RECOVERY_RECV:zheng = 0）",
          bal2.get(f"RECOVERY_RECV:{_id('zheng')}", 0) == 0, str(bal2))

    # ---------------------------------------------------------------- 10. 审计（在重置前核对本轮 E2E 全部关键动作留痕）
    # ---------------------------------------------------------------- 10. 多人共票 + 代垫
    section("10. 多人共票与代垫协议（partial_occupation）：种子基线 + 全链路 + 重分/未知转账/退款/借款")

    def shared_ticket(code: str, user: str = "chen") -> dict:
        r = api("GET", "/api/shared/tickets", user)
        tid = next(t["id"] for t in r.json()["tickets"] if t["code"] == code)
        return api("GET", f"/api/shared/tickets/{tid}", user).json()["ticket"]

    def share_of(t: dict, username: str) -> dict:
        uid = _id(username)
        return next(s for s in t["shares"] if s["employee_id"] == uid)

    # ---- 10.1 种子 C7：900 票 A 全付，A/B 第0日、C 第3日，同事未偿 → 公司两笔合计付 A 900 ----
    t1 = shared_ticket("SHR-2026-1204-ZZ900", "lin")
    check("C7 共票单已完成", t1["status"] == "completed", t1["status"])
    b1 = t1["balance"]
    check("C7 票面 90000 / 已采用 90000 / 剩余 0（票额守恒）",
          b1["face_cents"] == 90000 and b1["adopted_recognized_cents"] == 90000
          and b1["remaining_cents"] == 0 and b1["allocated_active_cents"] == 90000, str(b1))
    check("C7 原票身份唯一（receipt 900）", t1["receipt"]["receipt_no"] == "HOTEL-ZZ-JOINT-900"
          and t1["receipt"]["total_cents"] == 90000 and t1["payer"]["username"] == "lin")
    sA1, sB1, sC1 = share_of(t1, "lin"), share_of(t1, "sun"), share_of(t1, "zheng")
    check("C7 三份各 300 且均 adopted/recognized 300",
          all(s["allocated_cents"] == 30000 and s["status"] == "adopted" and s["recognized_cents"] == 30000
              for s in (sA1, sB1, sC1)))
    check("C7 A/B 第0日 2026-12-04 确认、C 第3日 2026-12-06 确认",
          sA1["confirmed_at"].startswith("2026-12-04") and sB1["confirmed_at"].startswith("2026-12-04")
          and sC1["confirmed_at"].startswith("2026-12-06"),
          f"{sA1['confirmed_at']} / {sB1['confirmed_at']} / {sC1['confirmed_at']}")
    check("C7 三人绑定不同行程期间且跨两个部门",
          len({(s["trip"]["start_date"], s["trip"]["end_date"]) for s in t1["shares"]}) == 3
          and len({s["department"] for s in t1["shares"]}) >= 2)
    p1 = {x["name"]: x for x in t1["plan"]["payees"]}
    check("C7 应收仅原刷卡人林晓 900（不是三人各 300）",
          set(p1) == {"林晓"} and p1["林晓"]["role_kind"] == "card_payer"
          and p1["林晓"]["due_cents"] == 90000 and p1["林晓"]["paid_cents"] == 90000, str(p1))
    sh1_pays = [p for p in t1["payments"] if p["kind"] == "shared_reimbursement"]
    check("C7 第0日付 600 + 第3日补 300 两笔均 succeeded、收款人均林晓",
          len(sh1_pays) == 2 and {p["amount_cents"] for p in sh1_pays} == {60000, 30000}
          and all(p["status"] == "succeeded" and p["employee_id"] == _id("lin") for p in sh1_pays),
          str([(p["code"], p["amount_cents"], p["status"]) for p in sh1_pays]))
    check("C7 无同事已偿确认事实", t1["plan"]["confirmed_repayment_total_cents"] == 0)

    # ---- 10.2 种子 C8：B(吴迪) 已转 A(林晓) 100 经财务确认 → 付吴迪100 / 林晓800 ----
    t2 = shared_ticket("SHR-2026-1205-ZZ100", "chen")
    p2 = {x["name"]: x for x in t2["plan"]["payees"]}
    check("C8 已确认同事已偿 100 → 林晓应收 800、吴迪应收 100",
          t2["plan"]["confirmed_repayment_total_cents"] == 10000
          and p2["林晓"]["due_cents"] == 80000 and p2["林晓"]["paid_cents"] == 80000
          and p2["吴迪"]["role_kind"] == "colleague_repayer"
          and p2["吴迪"]["due_cents"] == 10000 and p2["吴迪"]["paid_cents"] == 10000, str(p2))
    scr2 = t2["colleague_repayments"][0]
    check("C8 同事转账链独立留痕且 confirmed（回执号）",
          scr2["code"] == "SCR-20261206-WU100" and scr2["status"] == "confirmed"
          and scr2["receipt_ref"] == "BANK-TRF-WU-LIN-20261206-100"
          and scr2["from_user"]["username"] == "wu" and scr2["to_user"]["username"] == "lin")
    r = api("GET", f"/api/shared/tickets/{t2['id']}", "sun")
    check("非共票参与员工查看 C8 → 404", r.status_code == 404, str(r.status_code))
    r = api("GET", f"/api/shared/tickets/{t2['id']}", "wu")
    check("参与人吴迪可查看 C8", r.status_code == 200 and r.json()["ticket"]["code"] == "SHR-2026-1205-ZZ100")
    r = api("GET", "/api/shared/queue", "lin")
    check("员工不能访问共票财务队列 → 403", r.status_code == 403)
    r = api("GET", "/api/shared/queue", "wang")
    check("出纳不能访问共票财务采用队列 → 403", r.status_code == 403)
    r = api("POST", f"/api/shared/tickets/{t1['id']}/settle", "lin")
    check("员工不能触发共票结算 → 403", r.status_code == 403)

    # ---- 10.3 同票被另一人再次导入 + 两条路径互斥 ----
    r = api("POST", "/api/receipts", "wu", json={
        "receipt_no": "HOTEL-ZZ-JOINT-900", "issuer": "郑州建业商务酒店（会展中心店）",
        "kind": "hotel", "total_cents": 90000, "file_name": "wu_again_900.jpg"})
    check("吴迪再次导入 C7 同票 → 去重返回同一票据 created=false",
          r.status_code == 200 and r.json()["created"] is False
          and r.json()["receipt"]["id"] == t1["receipt"]["id"], r.text[:200])
    r = api("POST", "/api/shared/tickets", "wu",
            json={"receipt_id": t1["receipt"]["id"], "shares": []})
    check("用同票再次发起共票 → 409 shared_ticket_exists 并指出原单",
          r.status_code == 409 and r.json()["error"]["code"] == "shared_ticket_exists"
          and r.json()["error"]["details"]["ticket_code"] == "SHR-2026-1204-ZZ900", r.text[:250])
    r = api("POST", "/api/trips", "wu", json={"purpose": "E2E 共票同票普通单", "destinations": ["郑州"],
                                              "start_date": "2026-12-20", "end_date": "2026-12-21"})
    tw = r.json()["trip"]
    api("POST", f"/api/trips/{tw['id']}/approve", "zhou", json={"scope_note": "ok", "approved_scope": {}})
    r = api("POST", "/api/reports", "wu", json={"trip_id": tw["id"], "title": "E2E 绕路普通单"})
    rw = r.json()["report"]
    r = api("POST", f"/api/reports/{rw['id']}/lines", "wu", json={
        "receipt_id": t1["receipt"]["id"], "category": "住宿费", "description": "绕开共票",
        "payer_type": "self", "paid_cents": 90000, "business_cents": 90000, "private_cents": 0})
    check("同票走普通报销认领 → 409 receipt_in_shared_ticket（不能另开路径）",
          r.status_code == 409 and r.json()["error"]["code"] == "receipt_in_shared_ticket", r.text[:250])

    # ---- 10.4 全新共票：分部占用协议第0日 A/B 600 先结算付 A，C 300 待 ----
    def approved_trip(user: str, manager: str, purpose: str, s: str, e: str) -> int:
        r = api("POST", "/api/trips", user, json={"purpose": purpose, "destinations": ["郑州"],
                                                  "start_date": s, "end_date": e})
        tid_ = r.json()["trip"]["id"]
        rr = api("POST", f"/api/trips/{tid_}/approve", manager,
                 json={"scope_note": "E2E 共票行程批准", "approved_scope": {"city": "郑州"}})
        assert rr.status_code == 200, rr.text
        return tid_

    tripA = approved_trip("lin", "zhou", "E2E共票A林晓郑州行程", "2026-12-22", "2026-12-23")
    tripB = approved_trip("wu", "zhou", "E2E共票B吴迪郑州行程", "2026-12-22", "2026-12-23")
    tripC = approved_trip("sun", "li", "E2E共票C孙鹏郑州行程", "2026-12-22", "2026-12-23")
    r = api("POST", "/api/shared/tickets", "lin", json={
        "title": "E2E 三人共票 900（分部协议）",
        "receipt": {"receipt_no": "E2E-SH-900-1", "issuer": "E2E郑州共票酒店", "kind": "hotel",
                    "title": "三人合住一晚 900", "total_cents": 90000,
                    "service_start": "2026-12-22", "service_end": "2026-12-23",
                    "period_evidence": "账单", "file_name": "e2e_sh900.pdf"},
        "payment_evidence_ref": "POS-E2E-SH900-LIN",
        "service_start": "2026-12-22", "service_end": "2026-12-23",
        "shares": [
            {"employee_id": _id("lin"), "trip_id": tripA, "allocated_cents": 30000, "cost_center": "工程一部·施工组"},
            {"employee_id": _id("wu"), "trip_id": tripB, "allocated_cents": 30000, "cost_center": "工程一部·安全组"},
            {"employee_id": _id("sun"), "trip_id": tripC, "allocated_cents": 30000, "cost_center": "工程二部·测量组"},
        ]})
    check("创建共票成功（三人各 300）", r.status_code == 200 and r.json()["ticket"]["status"] == "open", r.text[:300])
    t3 = r.json()["ticket"]
    sA = share_of(t3, "lin")["id"]
    sB = share_of(t3, "wu")["id"]
    sC = share_of(t3, "sun")["id"]
    r = api("POST", f"/api/shared/shares/{sA}/edit", "sun", json={"allocated_cents": 31000})
    check("非本人不能编辑他人份额 → 403", r.status_code == 403)
    check("员工确认 A 份额", api("POST", f"/api/shared/shares/{sA}/confirm", "lin", json={"note": "A 确认"}).status_code == 200)
    check("员工确认 B 份额", api("POST", f"/api/shared/shares/{sB}/confirm", "wu", json={"note": "B 确认"}).status_code == 200)
    r = api("POST", f"/api/shared/shares/{sC}/adopt", "chen",
            json={"recognized_cents": 30000, "note": "试图采用未确认 C"})
    check("采用未确认份额 → 409 share_not_confirmed",
          r.status_code == 409 and r.json()["error"]["code"] == "share_not_confirmed", r.text[:200])
    check("财务核查实际垫付凭证",
          api("POST", f"/api/shared/tickets/{t3['id']}/verify-advance", "chen",
              json={"verified": True, "note": "POS 凭证与卡扣款一致"}).status_code == 200)
    r = api("POST", f"/api/shared/shares/{sA}/adopt", "chen",
            json={"recognized_cents": 30000, "note": "A 行程合规"})
    check("财务采用 A 300", r.status_code == 200 and r.json()["share"]["status"] == "adopted", r.text[:200])
    r = api("POST", f"/api/shared/shares/{sB}/adopt", "chen",
            json={"recognized_cents": 30000, "note": "B 行程合规"})
    check("财务采用 B 300", r.status_code == 200)
    r = api("POST", f"/api/shared/tickets/{t3['id']}/settle", "chen", json={})
    st3 = r.json()
    check("第0日分部结算：仅 A/B 600 已采用 → 生成一笔 600 付款给垫款人林晓",
          len(st3["payments"]) == 1 and st3["payments"][0]["amount_cents"] == 60000
          and st3["payments"][0]["employee_id"] == _id("lin")
          and st3["payments"][0]["kind"] == "shared_reimbursement" and st3["loan_offset_cents"] == 0,
          r.text[:300])
    pay_d0 = st3["payments"][0]
    r = api("GET", f"/api/shared/tickets/{t3['id']}/receivable", "lin")
    plan3 = r.json()["plan"]
    check("应收视图：林晓应付 600（C 的 300 尚未采用），600 付款指令已生成待出纳执行",
          plan3["payees"][0]["user_id"] == _id("lin") and plan3["payees"][0]["due_cents"] == 60000
          and plan3["payees"][0]["instructed_cents"] == 60000 and plan3["payees"][0]["paid_cents"] == 0
          and plan3["payees"][0]["pending_delta_cents"] == 0, str(plan3["payees"]))
    r = api("POST", f"/api/cashier/payments/{pay_d0['id']}/execute", "wang", json={})
    check("出纳执行第0日 600 付款 → succeeded",
          r.status_code == 200 and r.json()["payment"]["status"] == "succeeded", r.text[:200])
    t3mid = api("GET", f"/api/shared/tickets/{t3['id']}", "chen").json()["ticket"]
    check("第0日 A/B 份额已采用且 600 已付、C 仍待确认：整票完成闸门不放行（一人单据完成≠整票其余份额完成）",
          t3mid["completion"]["can_complete"] is False
          and any(b["code"] == "shares_open" for b in t3mid["completion"]["blockers"]),
          str(t3mid["completion"]["blockers"]))

    # ---- 10.5 C 要求归 400：先前 600 已采用 → 票只余 300，不得总额 1000 ----
    r = api("POST", f"/api/shared/shares/{sC}/edit", "sun", json={"allocated_cents": 40000})
    check("C 自行把份额 300→400 被原子剩余守卫拒绝 → 409 allocation_exceeds_remaining（剩余 300）",
          r.status_code == 409 and r.json()["error"]["code"] == "allocation_exceeds_remaining"
          and r.json()["error"]["details"]["remaining_cents"] == 30000, r.text[:300])
    t3b = api("GET", f"/api/shared/tickets/{t3['id']}", "chen").json()["ticket"]
    check("被拒后 C 份额仍为 300、三份合计仍 900", share_of(t3b, "sun")["allocated_cents"] == 30000
          and t3b["balance"]["allocated_active_cents"] == 90000)
    ver = t3b["version"]
    r = api("POST", f"/api/shared/shares/{sC}/edit", "sun",
            json={"allocated_cents": 30000, "expected_version": ver - 1})
    check("基于过期版本的修改 → 409 shared_version_conflict（并发乐观锁）",
          r.status_code == 409 and r.json()["error"]["code"] == "shared_version_conflict", r.text[:200])

    # ---- 10.6 经相关人同意的重分 A250/B250/C400 + 已付调整 + 补差 300 ----
    r = api("POST", f"/api/shared/tickets/{t3['id']}/reallocations", "sun", json={
        "reason": "C（孙鹏）实际承担 400，A/B 各让 50，三方同意重分",
        "splits": [{"share_id": sA, "allocated_cents": 25000},
                   {"share_id": sB, "allocated_cents": 25000},
                   {"share_id": sC, "allocated_cents": 40000}]})
    check("C 发起重分申请", r.status_code == 200 and r.json()["reallocation"]["status"] == "pending_consent", r.text[:300])
    ra = r.json()["reallocation"]
    r = api("POST", f"/api/shared/reallocations/{ra['id']}/decide", "chen", json={"approve": True})
    check("同意未齐时财务批准 → 409 reallocation_consent_incomplete（缺林晓/吴迪）",
          r.status_code == 409 and r.json()["error"]["code"] == "reallocation_consent_incomplete"
          and set(r.json()["error"]["details"]["missing_consent_users"]) == {"林晓", "吴迪"}, r.text[:300])
    check("A 同意重分", api("POST", f"/api/shared/reallocations/{ra['id']}/consent", "lin",
                           json={"decision": "consent", "note": "同意各让 50"}).status_code == 200)
    check("B 同意重分", api("POST", f"/api/shared/reallocations/{ra['id']}/consent", "wu",
                           json={"decision": "consent", "note": "同意"}).status_code == 200)
    r = api("POST", f"/api/shared/reallocations/{ra['id']}/decide", "chen", json={"approve": True, "note": "同意齐全"})
    check("财务批准重分 → approved 并落新拆分", r.status_code == 200
          and r.json()["reallocation"]["status"] == "approved", r.text[:200])
    t3c = api("GET", f"/api/shared/tickets/{t3['id']}", "chen").json()["ticket"]
    sA2, sB2, sC2 = share_of(t3c, "lin"), share_of(t3c, "wu"), share_of(t3c, "sun")
    check("重分后 A/B=250 且认定跟随核减为 250；C=400",
          sA2["allocated_cents"] == 25000 and sA2["recognized_cents"] == 25000
          and sB2["allocated_cents"] == 25000 and sB2["recognized_cents"] == 25000
          and sC2["allocated_cents"] == 40000,
          str([(s["allocated_cents"], s["recognized_cents"]) for s in t3c["shares"]]))
    check("已付部分走调整：生成 2 条重分调整（各 delta -5000），原 600 付款保留",
          len(t3c["adjustments"]) == 2 and all(a["delta_cents"] == -5000 and a["status"] == "applied"
                                               for a in t3c["adjustments"])
          and any(p["code"] == pay_d0["code"] and p["amount_cents"] == 60000 and p["status"] == "succeeded"
                  for p in t3c["payments"]), str(t3c["adjustments"]))
    check("C 按新 400 确认并被财务采用",
          api("POST", f"/api/shared/shares/{sC}/confirm", "sun", json={"note": "确认 400"}).status_code == 200
          and api("POST", f"/api/shared/shares/{sC}/adopt", "chen",
                  json={"recognized_cents": 40000, "note": "重分后 C 合规 400"}).status_code == 200)
    r = api("POST", f"/api/shared/tickets/{t3['id']}/settle", "chen", json={})
    st3b = r.json()
    check("再次结算只补差额 300（900 − 已指令 600）给林晓，不重复发起",
          len(st3b["payments"]) == 1 and st3b["payments"][0]["amount_cents"] == 30000
          and st3b["payments"][0]["employee_id"] == _id("lin"), r.text[:300])
    pay_d3 = st3b["payments"][0]
    api("POST", f"/api/cashier/payments/{pay_d3['id']}/execute", "wang", json={})
    t3f = api("GET", f"/api/shared/tickets/{t3['id']}", "chen").json()["ticket"]
    pf = {x["name"]: x for x in t3f["plan"]["payees"]}
    check("重分闭环：公司最终付林晓 900（600+300 两笔真实转账），票额 900 守恒",
          pf["林晓"]["due_cents"] == 90000 and pf["林晓"]["paid_cents"] == 90000
          and t3f["balance"]["adopted_recognized_cents"] == 90000
          and t3f["balance"]["remaining_cents"] == 0, str(pf))
    r = api("POST", f"/api/shared/tickets/{t3['id']}/complete", "chen", json={})
    check("整票完成闸门通过 → completed（三份份额全部终态、付款结清）",
          r.status_code == 200 and r.json()["ticket"]["status"] == "completed", r.text[:250])

    # ---- 10.7 未知同事转账不改收款人；渠道查询确认后才进入应收 ----
    tripD_A = approved_trip("lin", "zhou", "E2E已偿A", "2026-12-26", "2026-12-27")
    tripD_B = approved_trip("wu", "zhou", "E2E已偿B", "2026-12-26", "2026-12-27")
    tripD_C = approved_trip("he", "li", "E2E已偿C何静", "2026-12-26", "2026-12-27")
    r = api("POST", "/api/shared/tickets", "lin", json={
        "title": "E2E 同事已偿未知→确认",
        "receipt": {"receipt_no": "E2E-SH-900-2", "issuer": "E2E转账演示酒店", "kind": "hotel",
                    "total_cents": 90000, "service_start": "2026-12-26", "service_end": "2026-12-27"},
        "payment_evidence_ref": "POS-E2E-2",
        "shares": [
            {"employee_id": _id("lin"), "trip_id": tripD_A, "allocated_cents": 30000},
            {"employee_id": _id("wu"), "trip_id": tripD_B, "allocated_cents": 30000},
            {"employee_id": _id("he"), "trip_id": tripD_C, "allocated_cents": 30000}]})
    t4 = r.json()["ticket"]
    api("POST", f"/api/shared/tickets/{t4['id']}/verify-advance", "chen", json={"verified": True})
    for uname, sid_ in [("lin", share_of(t4, "lin")["id"]), ("wu", share_of(t4, "wu")["id"]),
                        ("he", share_of(t4, "he")["id"])]:
        api("POST", f"/api/shared/shares/{sid_}/confirm", uname, json={})
        api("POST", f"/api/shared/shares/{sid_}/adopt", "chen", json={"recognized_cents": 30000})
    r = api("POST", f"/api/shared/tickets/{t4['id']}/repayments", "wu", json={
        "amount_cents": 10000, "receipt_ref": "E2E-TRF-WU-LIN-UNKNOWN", "sim_script": "unknown_then_ok"})
    scr_u = r.json()["repayment"]
    check("同事转账回执登记后渠道状态 unknown", scr_u["status"] == "unknown", scr_u["status"])
    plan_u = api("GET", f"/api/shared/tickets/{t4['id']}/receivable", "chen").json()["plan"]
    check("未知转账不计入已偿：林晓应收仍 900、吴迪无应收",
          plan_u["confirmed_repayment_total_cents"] == 0
          and {p["user_id"]: p["due_cents"] for p in plan_u["payees"]}.get(_id("lin")) == 90000
          and all(p["user_id"] != _id("wu") for p in plan_u["payees"]), str(plan_u["payees"]))
    r = api("POST", f"/api/shared/repayments/{scr_u['id']}/verify", "chen",
            json={"confirmed": True, "note": "财务想直接确认未知回执"})
    check("渠道未知时财务直接确认 → 409 repayment_channel_unknown",
          r.status_code == 409 and r.json()["error"]["code"] == "repayment_channel_unknown", r.text[:200])
    r = api("POST", f"/api/shared/repayments/{scr_u['id']}/query", "wang")
    check("第 1 次渠道查询仍 unknown", r.json()["repayment"]["status"] == "unknown")
    r = api("POST", f"/api/shared/repayments/{scr_u['id']}/query", "wang")
    check("第 2 次查询渠道确认 confirmed",
          r.json()["repayment"]["status"] == "confirmed" and bool(r.json()["repayment"]["gateway_ref"]))
    plan_c = api("GET", f"/api/shared/tickets/{t4['id']}/receivable", "chen").json()["plan"]
    dues = {p["user_id"]: p["due_cents"] for p in plan_c["payees"]}
    check("确认后应收改为林晓 800 / 吴迪 100（与种子 C8 同规则）",
          dues.get(_id("lin")) == 80000 and dues.get(_id("wu")) == 10000, str(dues))
    r = api("POST", f"/api/shared/tickets/{t4['id']}/settle", "chen", json={})
    settle4 = r.json()
    check("结算生成两笔付款（林晓800、吴迪100）",
          sorted((p["employee_id"], p["amount_cents"]) for p in settle4["payments"])
          == sorted([(_id("lin"), 80000), (_id("wu"), 10000)]), str(settle4["payments"]))
    for p in settle4["payments"]:
        api("POST", f"/api/cashier/payments/{p['id']}/execute", "wang", json={})
    t4f = api("GET", f"/api/shared/tickets/{t4['id']}", "chen").json()["ticket"]
    paid4 = {p["employee_id"]: p["amount_cents"] for p in t4f["payments"] if p["status"] == "succeeded"}
    check("T4 公司实付合计 900（林晓800+吴迪100），员工间事实另链",
          paid4.get(_id("lin")) == 80000 and paid4.get(_id("wu")) == 10000
          and t4f["plan"]["company_paid_total_cents"] == 90000, str(paid4))

    # ---- 10.8 A 同时有基础借款：按 net-offset 只抵扣一次，不重复冲借款 ----
    tripL = approved_trip("lin", "zhou", "E2E共票A基础借款行程", "2026-12-28", "2026-12-29")
    r = api("POST", "/api/loans", "lin", json={"trip_id": tripL, "requested_cents": 30000, "reason": "E2E共票基础借款"})
    ln_sh = r.json()["loan"]
    r = api("POST", f"/api/finance/loans/{ln_sh['id']}/approve", "chen", json={"approved_cents": 30000})
    disb = r.json()["payment"]
    r = api("POST", f"/api/cashier/payments/{disb['id']}/execute", "wang", json={})
    check("A 基础借款 300 已放款到账", r.json()["payment"]["status"] == "succeeded")
    tripLB = approved_trip("wu", "zhou", "E2E借款票B", "2026-12-28", "2026-12-29")
    tripLC = approved_trip("he", "li", "E2E借款票C", "2026-12-28", "2026-12-29")
    r = api("POST", "/api/shared/tickets", "lin", json={
        "title": "E2E 共票 + A 基础借款净额抵扣",
        "receipt": {"receipt_no": "E2E-SH-LOAN-900", "issuer": "E2E借款抵扣酒店", "kind": "hotel",
                    "total_cents": 90000, "service_start": "2026-12-28", "service_end": "2026-12-29"},
        "payment_evidence_ref": "POS-E2E-LOAN",
        "shares": [
            {"employee_id": _id("lin"), "trip_id": tripL, "allocated_cents": 30000},
            {"employee_id": _id("wu"), "trip_id": tripLB, "allocated_cents": 30000},
            {"employee_id": _id("he"), "trip_id": tripLC, "allocated_cents": 30000}]})
    t5 = r.json()["ticket"]
    api("POST", f"/api/shared/tickets/{t5['id']}/verify-advance", "chen", json={"verified": True})
    for uname, sid_ in [("lin", share_of(t5, "lin")["id"]), ("wu", share_of(t5, "wu")["id"]),
                        ("he", share_of(t5, "he")["id"])]:
        api("POST", f"/api/shared/shares/{sid_}/confirm", uname, json={})
        api("POST", f"/api/shared/shares/{sid_}/adopt", "chen", json={"recognized_cents": 30000})
    r = api("POST", f"/api/shared/tickets/{t5['id']}/settle", "chen", json={})
    s5 = r.json()
    check("共票结算对 A 本人 300 份额抵基础借款 300（loan_offset=30000），现金只付 A 600",
          s5["loan_offset_cents"] == 30000 and len(s5["payments"]) == 1
          and s5["payments"][0]["employee_id"] == _id("lin") and s5["payments"][0]["amount_cents"] == 60000,
          r.text[:300])
    api("POST", f"/api/cashier/payments/{s5['payments'][0]['id']}/execute", "wang", json={})
    r = api("GET", f"/api/loans/{ln_sh['id']}", "lin")
    loan_after = r.json()["loan"]
    check("基础借款经共票抵扣后未清=0、shared_offset=30000、状态 settled（未在普通结算重复冲）",
          loan_after["outstanding_cents"] == 0 and loan_after["shared_offset_cents"] == 30000
          and loan_after["status"] == "settled", str({k: loan_after.get(k) for k in
          ("outstanding_cents", "shared_offset_cents", "offset_cents", "status")}))
    r2 = api("POST", f"/api/shared/tickets/{t5['id']}/settle", "chen", json={})
    check("重复结算幂等：不生成新付款、不第二次冲借款",
          r2.status_code == 200 and r2.json()["payments"] == [] and r2.json()["loan_offset_cents"] == 0,
          r2.text[:200])
    r = api("GET", "/api/ledger/balances", "admin")
    check("共票全链路后台账仍借贷平衡", r.json()["trial_balance"]["balanced"], str(r.json()["trial_balance"]))
    r = api("GET", "/api/shared/receivables", "lin")
    codes = {i["ticket_code"] for i in r.json()["items"]}
    check("林晓实际应收总览含种子 C7/C8",
          {"SHR-2026-1204-ZZ900", "SHR-2026-1205-ZZ100"} <= codes, str(sorted(codes))[:300])

    # ---------------------------------------------------------------- 11. 审计日志
    section("11. 审计日志")
    r = api("GET", "/api/ledger/audit?limit=1000", "admin")
    actions = {l["action"] for l in r.json()["logs"]}
    for must in ["trip.approve", "loan.approve", "payment.succeeded", "line.approve",
                 "line.return", "line.supplement", "settlement.create", "report.close",
                 "line.deny_after_settlement", "org.change_manager", "repayment.submit"]:
        check(f"审计记录含 {must}", must in actions, str(sorted(actions))[:400])

    # ---------------------------------------------------------------- 11. 演示动作 + 重置
    section("12. 演示剧本动作端点（重置后逐个真实执行，含 5 个共票剧本）")
    r = api("POST", "/api/demo/reset", "admin", json={})
    check("管理员重置演示数据", r.status_code == 200 and r.json()["counts"]["users"] == 10, r.text[:200])
    # 重置会清空 sessions，重新登录 admin 取得新令牌
    r = client.post("/api/auth/login", json={"username": "admin", "password": "demo1234"})
    token["admin"] = r.json()["token"]
    demo_keys = ["private-stay", "file-rename", "duplicate-receipt", "self-approve",
                 "manager-change", "receipt-lost", "denial-chain",
                 "shared-duplicate-import", "shared-withdraw-paid", "shared-different-trips",
                 "shared-refund-payer", "shared-concurrent-edit"]
    demo_results = {}
    for key in demo_keys:
        r = api("POST", "/api/demo/action", "admin", json={"key": key})
        ok = r.status_code == 200 and r.json()["ok"] and r.json()["result"]["ok"]
        nsteps = len(r.json().get("result", {}).get("steps", [])) if r.status_code == 200 else 0
        check(f"演示动作 {key} 执行成功（{nsteps} 步）", ok, r.text[:300])
        if r.status_code == 200:
            demo_results[key] = r.json()["result"]
    wd = demo_results.get("shared-withdraw-paid", {}).get("facts", {})
    check("剧本 A撤回B已付：B 已采用付 300、A withdrawn、采用余额 300/剩余 300",
          wd.get("b_status") == "adopted" and wd.get("a_status") == "withdrawn"
          and wd.get("adopted_cents") == 30000 and wd.get("remaining_cents") == 30000
          and wd.get("paid_cents") == 30000, str(wd))
    rf = demo_results.get("shared-refund-payer", {}).get("facts", {})
    check("剧本退款原路：退款 300 且收款人=林晓",
          rf.get("refund_cents") == 30000 and rf.get("refund_to") == "林晓", str(rf))
    cc = demo_results.get("shared-concurrent-edit", {}).get("facts", {})
    outs = cc.get("outcomes", [])
    check("剧本并发修改：一成一拒（allocation_exceeds_remaining），最终合计 700/剩余 200",
          len(outs) == 2 and any(o.get("result") == "success" for o in outs)
          and any(o.get("code") == "allocation_exceeds_remaining" for o in outs)
          and cc.get("final_allocated_cents") == 70000 and cc.get("remaining_cents") == 20000, str(cc))
    r = api("GET", "/api/meta/scenarios")
    check("场景目录含 12 个剧本（7 主任务 + 5 共票）", len(r.json()["scenarios"]) == 12,
          str([s["key"] for s in r.json()["scenarios"]]))

    # 重置后的演示链也应留下关键审计
    r = api("GET", "/api/ledger/audit?limit=1000", "admin")
    actions_after = {l["action"] for l in r.json()["logs"]}
    for must in ["org.change_manager", "line.deny_after_settlement", "report.close",
                 "repayment.submit", "receipt.dedup"]:
        check(f"重置后演示审计含 {must}", must in actions_after, str(sorted(actions_after))[:400])

print(f"\n================ 验证结果：{PASS} 通过 / {FAIL} 失败 ================")
if FAIL:
    print("失败项：")
    for f in FAILURES:
        print(" -", f)
    sys.exit(1)
print("ALL E2E CHECKS PASSED")
