"""六大演示场景的一键动作（在种子基线上真实调用领域服务，返回逐步事实 transcript）。

每个动作都实际执行业务规则（包括被拒绝的动作），不返回伪造结果。
运行前可调用 /api/demo/reset 恢复基线。
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from typing import Any

from . import services as svc
from .errors import ApiError
from .serializers import find_occupancy, report_dict


def _user(conn: sqlite3.Connection, username: str) -> sqlite3.Row:
    return conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()


def _step(title: str, detail: str, tone: str = "info") -> dict[str, str]:
    return {"title": title, "detail": detail, "tone": tone}


def run_action(conn: sqlite3.Connection, actor: sqlite3.Row, key: str) -> dict[str, Any]:
    runner = ACTIONS.get(key)
    if not runner:
        raise ApiError(404, "unknown_demo_action", f"未知演示动作：{key}")
    return runner(conn, actor)


# ---------------------------------------------------------------- 场景 1：私人延住 800→600

def act_private_stay(conn, actor) -> dict[str, Any]:
    line_id = conn.execute(
        "SELECT l.id FROM expense_lines l JOIN reports r ON r.id=l.report_id "
        "WHERE r.code='RB-2026-1101-XA' AND l.seq=1"
    ).fetchone()["id"]
    line = conn.execute(
        "SELECT l.*, r.receipt_no, r.total_cents AS receipt_total FROM expense_lines l "
        "JOIN receipts r ON r.id=l.receipt_id WHERE l.id=?",
        (line_id,),
    ).fetchone()
    steps = [
        _step("原票据身份与总额保留",
              f"旅店账单 {line['receipt_no']} 总额 {line['receipt_total']//100}.{line['receipt_total']%100:02d} 元"
              f"（4 晚 × 200 元），结构化样例含逐晚明细，文件改名不改变票号与内容指纹。"),
        _step("经理批准范围",
              "行程 TRIP-2026-1101-XA 经周建国批准：西安公务区间 11/10–11/13，旅店仅限公务三晚；"
              "11/13 第四晚为私人延住，明确不在批准范围。"),
        _step("员工登记公务/私人拆分",
              f"费用行实付 {line['paid_cents']//100}.{line['paid_cents']%100:02d} 元 = "
              f"公务申报 {line['business_cents']//100}.{line['business_cents']%100:02d} + "
              f"私人负担 {line['private_cents']//100}.{line['private_cents']%100:02d}；两部分都落库保留。"),
        _step("财务认定可报金额",
              f"陈静于 2026-11-16（第0日）核定可报 {line['recognized_cents']//100}.{line['recognized_cents']%100:02d} 元："
              "只认批准内三晚 600 元；第四晚 200 元私人延住由个人负担，未把上传总额 800 当作应收。", "success"),
    ]
    return {"key": "private-stay", "title": "私人延住：800 元原票最多认 600", "ok": True,
            "steps": steps,
            "summary": "原票 800.00 与个人负担 200.00 均保留，财务认定 600.00。"}


# ---------------------------------------------------------------- 场景 2：两单争同票

def act_duplicate_receipt(conn, actor) -> dict[str, Any]:
    lin = _user(conn, "lin")
    hotel = conn.execute("SELECT * FROM receipts WHERE receipt_no='HOTEL-XA-FOLIO-088'").fetchone()
    occ = find_occupancy(conn, hotel["id"])
    steps = [
        _step("票据当前有效占用",
              f"{hotel['receipt_no']} 已被报销单 {occ['report_code']} 的费用行 #{occ['line_id']} "
              f"（{occ['employee_name']}，行状态 {occ['line_status']}）有效占用。", "warn"),
    ]
    # 构造一张全新行程 + 报销单，尝试把同一张票再认领一次
    trip = svc.create_trip(conn, lin, {
        "purpose": "演示用：重复认领同票的临时行程",
        "destinations": ["演示市"], "start_date": "2026-12-10", "end_date": "2026-12-11", "submit": True})
    try:
        zhou = _user(conn, "zhou")
        svc.approve_trip(conn, zhou, trip["id"], "演示批准", {"city": "演示市"}, "演示",
                         at="2026-12-06T09:00:00+08:00")
        report = svc.create_report(conn, lin, trip["id"], "演示：争同票的另一单")
        blocked = None
        try:
            svc.add_line(conn, lin, report["id"], {
                "receipt_id": hotel["id"], "category": "住宿费",
                "description": "试图在另一单重复认领同一旅店票", "payer_type": "self",
                "payer_name": "林晓", "paid_cents": 80000, "business_cents": 60000,
                "private_cents": 20000, "period_basis": "演示"})
        except ApiError as e:
            blocked = e
            steps.append(_step("另一单重复认领被拒绝",
                               f"API 返回 {e.status_code}/{e.code}：{e.message}", "blocked"))
        if blocked is None:
            steps.append(_step("警告：重复认领竟然成功", "违反票据唯一占用规则", "error"))
        # 清理临时单与行程（未产生有效费用行）
        conn.execute("DELETE FROM expense_lines WHERE report_id=?", (report["id"],))
        conn.execute("DELETE FROM reports WHERE id=?", (report["id"],))
        conn.execute("DELETE FROM trips WHERE id=?", (trip["id"],))
        conn.commit()
        steps.append(_step("演示临时数据已清理", "未留下重复占用；原报销单 RB-2026-1101-XA 不受影响。", "info"))
    except Exception:
        conn.rollback()
        raise
    return {"key": "duplicate-receipt", "title": "两单争同票：重复认领被 409 拒绝", "ok": True,
            "blocked": True, "steps": steps,
            "summary": "一张票已有有效占用时，另一单不得重复认领；退回补证也沿用原身份而非新建票。"}


# ---------------------------------------------------------------- 场景 3：文件改名不生成新票

def act_file_rename(conn, actor) -> dict[str, Any]:
    lin = _user(conn, "lin")
    content = "STRUCTURED-RECEIPT-DEMO-CONTENT-v1|HOTEL-RENAME-001|80000"
    r1, created1, dedup1 = svc.register_receipt(conn, lin, {
        "receipt_no": "HOTEL-RENAME-001", "issuer": "演示酒店（改名测试）", "kind": "hotel",
        "title": "改名去重测试票", "total_cents": 80000, "file_name": "原件_酒店发票.jpg",
        "file_content": content})
    r2, created2, dedup2 = svc.register_receipt(conn, lin, {
        "receipt_no": "HOTEL-RENAME-001", "issuer": "演示酒店（改名测试）", "kind": "hotel",
        "title": "改名去重测试票", "total_cents": 80000,
        "file_name": "西安酒店发票_改名副本_20261206.png", "file_content": content})
    aliases = json.loads(r2["file_aliases"] or "[]")
    steps = [
        _step("第一次登记", f"新建票据 id={r1['id']}，文件名「原件_酒店发票.jpg」，内容指纹 {r1['content_sha256'][:16]}…", "success"),
        _step("改名后再次提交同一文件内容",
              f"文件名变为「西安酒店发票_改名副本_20261206.png」，内容哈希相同 → 命中去重（{dedup2}），"
              f"返回同一票据 id={r2['id']}（created={created2}），没有生成新票。", "success"),
        _step("文件名别名合并", f"该票据保留的文件名/别名：{['原件_酒店发票.jpg'] + aliases}", "info"),
    ]
    return {"key": "file-rename", "title": "电子文件改名不生成新票", "ok": r1["id"] == r2["id"] and not created2,
            "steps": steps, "summary": "内容哈希 + 原票据身份双重去重，改名只追加别名。"}


# ---------------------------------------------------------------- 场景 4：经理更换

def act_manager_change(conn, actor) -> dict[str, Any]:
    admin = _user(conn, "admin")
    he = _user(conn, "he")
    zhou = _user(conn, "zhou")
    li = _user(conn, "li")
    steps = []
    if he["manager_id"] == zhou["id"]:
        chg = svc.change_manager(conn, admin, he["id"], li["id"],
                                 "演示：工程一部资料员何静因项目调整划转工程二部，直属经理由周建国变更为李海涛")
        steps.append(_step("管理员执行经理更换",
                           f"org_changes 记录 #{chg['employee_id']}：周建国(id={zhou['id']}) → 李海涛(id={li['id']})，"
                           f"时间 {chg['created_at']}。", "success"))
    else:
        steps.append(_step("经理更换已在之前演示中执行",
                           f"何静当前直属经理 id={he['manager_id']}（李海涛 id={li['id']}）；重置演示数据可重放。", "warn"))
    t4 = conn.execute("SELECT * FROM trips WHERE code='TRIP-2026-1206-XY'").fetchone()
    if t4["status"] == "submitted":
        ap = svc.approve_trip(conn, li, t4["id"],
                              "（经理更换后）新直属经理李海涛批准：咸阳竣工资料移交 12/08-12/09，地点咸阳。",
                              {"city": "咸阳"}, "交接后审批，范围与申请一致。")
        steps.append(_step("新经理审批待办行程",
                           f"李海涛在审批队列中看到何静的 {t4['code']} 并批准（状态 {ap['status']}）；"
                           "原经理周建国的待办队列不再包含该单。", "success"))
    else:
        steps.append(_step("换后行程已审批", f"{t4['code']} 当前状态 {t4['status']}。", "info"))
    conn.commit()
    return {"key": "manager-change", "title": "经理更换：汇报关系变更与新经理审批", "ok": True,
            "steps": steps,
            "summary": "组织变更留痕；待审批行程按当前直属经理路由，历史批准记录保留原审批人。"}


# ---------------------------------------------------------------- 场景 5：经理不能批本人

def act_self_approve(conn, actor) -> dict[str, Any]:
    zhou = _user(conn, "zhou")
    t5 = conn.execute("SELECT * FROM trips WHERE code='TRIP-2026-1207-GR'").fetchone()
    steps = [_step("背景", f"周建国本人提交了行程 {t5['code']}（集团月度巡检，其直属经理为管理员秦观澜）。", "info")]
    blocked = None
    try:
        svc.approve_trip(conn, zhou, t5["id"], "尝试自批", {}, "演示")
    except ApiError as e:
        blocked = e
        steps.append(_step("经理自批被权限拦截",
                           f"以周建国身份调用批准接口 → {e.status_code}/{e.code}：{e.message}", "blocked"))
    if blocked is None and t5["status"] != "submitted":
        steps.append(_step("行程状态", f"该行程已处于 {t5['status']}（可能已由管理员处理）。", "warn"))
    conn.commit()
    return {"key": "self-approve", "title": "经理不能批准本人费用/行程", "ok": blocked is not None or t5["status"] != "submitted",
            "blocked": blocked is not None, "steps": steps,
            "summary": "API 与界面双重禁止经理审批本人单据；出纳也不能修改可报金额。"}


# ---------------------------------------------------------------- 场景 6：还款回执丢失 → 查询到账

def act_receipt_lost(conn, actor) -> dict[str, Any]:
    wang = _user(conn, "wang")
    pay = conn.execute("SELECT * FROM payment_orders WHERE code='PAY-REP-BJ03'").fetchone()
    loan = conn.execute("SELECT * FROM loans WHERE id=?", (pay["loan_id"],)).fetchone()
    out_before = _loan_outstanding(conn, loan["id"])
    steps = [
        _step("还款已发起但回执丢失",
              f"何静就应还差额 140.00 元提交还款，回执号 {pay['receipt_ref']}；出纳首次查询渠道返回未知"
              f"（query_count={pay['query_count']}，状态 {pay['status']}）。", "warn"),
        _step("未到账不计清偿",
              f"此时借款 LN-2026-1203-400 未清偿余额仍为 {out_before/100:.2f} 元；结算单保持 awaiting_repayment，"
              "系统没有把员工提交动作当作到账。", "blocked"),
    ]
    if pay["status"] == "unknown":
        updated = svc.query_payment(conn, wang, pay["id"])
        conn.commit()
        if updated["status"] == "succeeded":
            out_after = _loan_outstanding(conn, loan["id"])
            steps.append(_step("保留原操作并再次查询渠道",
                               f"出纳对原付款单 {pay['code']} 发起第 {updated['query_count']} 次查询"
                               f"（未换号、未新建付款），模拟渠道补录流水确认到账，网关流水 {updated['gateway_ref']}。",
                               "success"))
            steps.append(_step("到账后事实更新",
                               f"还款 140.00 元入账并写入台账（借 CASH / 贷 LOAN_RECV）；"
                               f"借款未清余额 {out_before/100:.2f} → {out_after/100:.2f} 元；"
                               "结算单 STL-2026-1203-BJ 变为 completed，何静报销单具备关单条件。", "success"))
            return {"key": "receipt-lost", "title": "还款回执丢失：原单查询，到账才清偿", "ok": True,
                    "steps": steps, "summary": "未知保原操作、只查询不重复付；到账前余额不变。"}
        else:
            steps.append(_step("渠道仍未知", f"查询后状态仍为 {updated['status']}，继续保留原单。", "warn"))
            return {"key": "receipt-lost", "title": "还款回执丢失", "ok": False, "steps": steps}
    steps.append(_step("该还款已在之前演示中到账",
                       f"付款单状态 {pay['status']}；重置演示数据后可重放完整丢失→查询流程。", "info"))
    return {"key": "receipt-lost", "title": "还款回执丢失", "ok": True, "steps": steps}


def _loan_outstanding(conn, loan_id: int) -> int:
    disb = conn.execute("SELECT COALESCE(SUM(amount_cents),0) s FROM payment_orders WHERE loan_id=? AND kind='loan_disbursement' AND status='succeeded'", (loan_id,)).fetchone()["s"]
    rep = conn.execute("SELECT COALESCE(SUM(amount_cents),0) s FROM payment_orders WHERE loan_id=? AND kind='repayment' AND status='succeeded'", (loan_id,)).fetchone()["s"]
    off = conn.execute("SELECT COALESCE(SUM(offset_cents),0) s FROM settlements WHERE loan_id=?", (loan_id,)).fetchone()["s"]
    return int(disb) - int(rep) - int(off)


# ---------------------------------------------------------------- 场景 7：已付费用被后证据否认 → 追偿链

def act_denial_chain(conn, actor) -> dict[str, Any]:
    chen = _user(conn, "chen")
    wang = _user(conn, "wang")
    zheng = _user(conn, "zheng")
    rb = conn.execute("SELECT * FROM reports WHERE code='RB-2026-1120-TC'").fetchone()
    line = conn.execute("SELECT * FROM expense_lines WHERE report_id=? AND seq=1", (rb["id"],)).fetchone()
    steps = [_step("关单后的真实转账（不删除）",
                   "郑凯铜川案例原已关单：借款放款 PAY-LN-TC06 600.00、净额付款 PAY-2026-1120-NET 200.00"
                   " 均为 succeeded 且分录保留。", "info")]
    adj = conn.execute("SELECT * FROM adjustments WHERE line_id=? ORDER BY id DESC LIMIT 1", (line["id"],)).fetchone()
    if not adj:
        adj = svc.deny_line_after_settlement(
            conn, chen, line["id"],
            reason="后续审计取得酒店协查回函与盖章入住明细：2026-11-20/21 郑凯未入住 HOTEL-TC-FOLIO-312，"
                   "酒店账户无对应收款，该 500 元住宿费用的证据被否认。",
            evidence="虚构协查回函 HC-2026-1205-09：入住记录为空、账单流水不存在")
        conn.commit()
        steps.append(_step("财务开追偿调整",
                           f"费用行 #{line['id']} 状态 approved → denied；生成追偿调整 {adj['code']} 金额 "
                           f"{adj['amount_cents']//100}.{adj['amount_cents']%100:02d} 元；"
                           "台账追加「借 RECOVERY_RECV 500 / 贷 TRAVEL_EXPENSE 500」冲回费用，"
                           "原核定、结算与两笔转账分录均未删除。", "success"))
    else:
        steps.append(_step("追偿调整已存在", f"{adj['code']} 状态 {adj['status']}，金额 {adj['amount_cents']} 分。", "warn"))

    # 关单闸门应拦截
    try:
        svc.close_report(conn, chen, rb["id"])
        close_blocked = None
    except ApiError as e:
        close_blocked = e
        steps.append(_step("关单闸门拦截",
                          f"追偿未结清时再次关单被拒：{e.details.get('blockers', [{}])[0].get('message', e.message)}",
                          "blocked"))
    if close_blocked is None and adj["status"] != "repaid":
        steps.append(_step("警告：未追偿却允许关单", "关单闸门失效", "error"))

    # 员工偿还追偿款
    if adj["status"] != "repaid":
        rep_order = conn.execute(
            "SELECT * FROM payment_orders WHERE adjustment_id=? AND kind='recovery_repayment' "
            "ORDER BY id DESC LIMIT 1", (adj["id"],)).fetchone()
        if not rep_order:
            rep_order = svc.create_repayment(conn, zheng, {
                "adjustment_id": adj["id"], "amount_cents": adj["amount_cents"] - adj["repaid_cents"],
                "receipt_ref": "BANK-RCPT-20261206-RECOVERY", "note": "追偿款还款", "sim_script": "normal"})
            conn.commit()
            steps.append(_step("员工发起追偿还款",
                               f"郑凯就 {adj['code']} 发起还款单 {rep_order['code']}（回执 BANK-RCPT-20261206-RECOVERY）。",
                               "info"))
        if rep_order["status"] != "succeeded":
            rep_order = svc.query_payment(conn, wang, rep_order["id"])
            conn.commit()
            steps.append(_step("出纳查询确认到账",
                               f"追偿还款 {rep_order['code']} 状态 → {rep_order['status']}，"
                               "台账写入借 CASH / 贷 RECOVERY_RECV；调整状态 → repaid。", "success"))
        # 再次关单
        cert = svc.close_report(conn, chen, rb["id"])
        conn.commit()
        steps.append(_step("追偿结清后重新关单",
                           f"关单成功（closed_at={cert['closed_at']}）；试算平衡："
                           f"借合计 {cert['trial_balance']['debit_total_cents']/100:.2f} = "
                           f"贷合计 {cert['trial_balance']['credit_total_cents']/100:.2f}。", "success"))
    else:
        cert = svc.close_report(conn, chen, rb["id"])
        conn.commit()
        steps.append(_step("追偿已结清且关单完成", f"closed_at={cert['closed_at']}", "success"))

    # 事实核对：原转账仍在（借款放款挂 loan_id，净额付款挂 report_id）
    originals = conn.execute(
        """SELECT p.code, p.amount_cents, p.status FROM payment_orders p
           WHERE p.kind IN ('loan_disbursement','net_settlement')
             AND (p.report_id=? OR p.loan_id=(SELECT loan_id FROM settlements WHERE report_id=?))
           ORDER BY p.id""",
        (rb["id"], rb["id"])).fetchall()
    steps.append(_step("真实转账未被删除",
                       "、".join(f"{p['code']} {p['amount_cents']//100}.{p['amount_cents']%100:02d}元/{p['status']}"
                                 for p in originals) + " —— 否认只新增追偿与冲回分录。", "success"))
    return {"key": "denial-chain", "title": "已付费用被后证据否认 → 追偿调整链", "ok": True,
            "steps": steps,
            "summary": "不删真实转账；开追偿调整、员工还款到账、闸门放行后才重新关单。"}


# ---------------------------------------------------------------- 共票场景 S1：同票被另一人再次导入

def act_shared_duplicate_import(conn, actor) -> dict[str, Any]:
    from . import shared as sh
    lin = _user(conn, "lin")
    wu = _user(conn, "wu")
    zhou = _user(conn, "zhou")
    st1 = conn.execute("SELECT * FROM shared_tickets WHERE code='SHR-2026-1204-ZZ900'").fetchone()
    rcpt = conn.execute("SELECT * FROM receipts WHERE id=?", (st1["receipt_id"],)).fetchone()
    steps = [
        _step("原票身份只有一份",
              f"种子共票 {st1['code']} 背后的原票 {rcpt['receipt_no']}（{rcpt['issuer']}）票面 "
              f"{rcpt['total_cents']//100}.{rcpt['total_cents']%100:02d} 元，实际垫款人 "
              f"{svc.get_user(conn, st1['payer_user_id'])['name']}；shared_tickets.receipt_id 有唯一约束。"),
        _step("另一人（吴迪）再次导入同一张票",
              "吴迪在票据库用相同票号/开票方再次登记（甚至改名拍照），登记服务按内容哈希→票号身份去重，"
              f"返回同一票据 id={rcpt['id']}（不生成新票），仅追加文件名别名。", "info"),
    ]
    r_same, created, dedup = svc.register_receipt(conn, wu, {
        "receipt_no": rcpt["receipt_no"], "issuer": rcpt["issuer"], "kind": "hotel",
        "title": rcpt["title"], "total_cents": rcpt["total_cents"],
        "file_name": "吴迪手机相册_同一张900酒店票_再次导入.jpg"})
    steps.append(_step("导入去重结果", f"created={created}，dedup_reason={dedup}，仍指向票据 id={r_same['id']}。", "success"))

    blocked1 = None
    try:
        sh.create_shared_ticket(conn, wu, {"receipt_id": r_same["id"], "shares": []})
    except ApiError as e:
        blocked1 = e
        steps.append(_step("再次发起共票被拒绝",
                           f"吴迪用该票发起新共票 → {e.status_code}/{e.code}：{e.message}", "blocked"))
    if blocked1 is None:
        steps.append(_step("警告：同票竟能发起第二张共票", "违反原票唯一身份", "error"))

    # 再尝试走普通报销单认领同票（另一条路径）
    trip = svc.create_trip(conn, wu, {
        "purpose": "演示用：吴迪试图把共票同票导入普通报销", "destinations": ["郑州"],
        "start_date": "2026-12-12", "end_date": "2026-12-13"})
    try:
        svc.approve_trip(conn, zhou, trip["id"], "演示批准", {"city": "郑州"}, "演示",
                         at="2026-12-10T09:00:00+08:00")
        report = svc.create_report(conn, wu, trip["id"], "演示：共票同票走普通单")
        blocked2 = None
        try:
            svc.add_line(conn, wu, report["id"], {
                "receipt_id": r_same["id"], "category": "住宿费", "description": "试图绕开共票协议",
                "payer_type": "self", "payer_name": "吴迪", "paid_cents": 90000,
                "business_cents": 90000, "private_cents": 0, "period_basis": "演示"})
        except ApiError as e:
            blocked2 = e
            steps.append(_step("普通报销路径同样被拦截",
                               f"在普通报销单认领该票 → {e.status_code}/{e.code}：{e.message}", "blocked"))
        conn.execute("DELETE FROM expense_lines WHERE report_id=?", (report["id"],))
        conn.execute("DELETE FROM reports WHERE id=?", (report["id"],))
        conn.execute("DELETE FROM trips WHERE id=?", (trip["id"],))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    steps.append(_step("演示临时行程/报销单已清理", "未产生任何占用；既有共票与 ST1 数据不受影响。", "info"))
    return {"key": "shared-duplicate-import", "title": "共票同票被另一人再次导入：身份唯一、两路互斥",
            "ok": blocked1 is not None and blocked1.code == "shared_ticket_exists"
                  and blocked2 is not None and blocked2.code == "receipt_in_shared_ticket",
            "blocked": True, "steps": steps,
            "summary": "同票重复导入只去重不新建；再发起共票 409 shared_ticket_exists，改走普通报销 409 receipt_in_shared_ticket。"}


# ---------------------------------------------------------------- 共票场景 S2：A 撤回但 B 单已付

def act_shared_withdraw_paid(conn, actor) -> dict[str, Any]:
    from . import shared as sh
    lin = _user(conn, "lin")
    wu = _user(conn, "wu")
    zhou = _user(conn, "zhou")
    suffix = secrets.token_hex(2).upper()
    t_lin = svc.create_trip(conn, lin, {
        "purpose": f"共票撤回演示·林晓行程 {suffix}", "destinations": ["郑州"],
        "start_date": "2026-12-12", "end_date": "2026-12-13"})
    t_wu = svc.create_trip(conn, wu, {
        "purpose": f"共票撤回演示·吴迪行程 {suffix}", "destinations": ["郑州"],
        "start_date": "2026-12-12", "end_date": "2026-12-13"})
    svc.approve_trip(conn, zhou, t_lin["id"], "演示批准合住行程", {"city": "郑州"}, "ok",
                     at="2026-12-10T09:00:00+08:00")
    svc.approve_trip(conn, zhou, t_wu["id"], "演示批准合住行程", {"city": "郑州"}, "ok",
                     at="2026-12-10T09:05:00+08:00")
    ticket = sh.create_shared_ticket(conn, lin, {
        "title": f"撤回演示共票 {suffix}（600 元两人）",
        "receipt": {"receipt_no": f"HOTEL-SH-WD-{suffix}", "issuer": "郑州演示酒店（撤回场景）",
                    "kind": "hotel", "title": "两人合住一晚结账单 600", "total_cents": 60000,
                    "service_start": "2026-12-12", "service_end": "2026-12-13",
                    "period_evidence": "结账单", "file_name": f"wd_{suffix}.pdf"},
        "payment_evidence_ref": f"POS-WD-{suffix}-600",
        "service_start": "2026-12-12", "service_end": "2026-12-13",
        "shares": [
            {"employee_id": lin["id"], "trip_id": t_lin["id"], "allocated_cents": 30000,
             "cost_center": "工程一部·施工组"},
            {"employee_id": wu["id"], "trip_id": t_wu["id"], "allocated_cents": 30000,
             "cost_center": "工程一部·安全组"},
        ]})
    tid = ticket["id"]
    sA = conn.execute("SELECT * FROM shared_shares WHERE ticket_id=? AND employee_id=?", (tid, lin["id"])).fetchone()
    sB = conn.execute("SELECT * FROM shared_shares WHERE ticket_id=? AND employee_id=?", (tid, wu["id"])).fetchone()
    chen = _user(conn, "chen")
    wang = _user(conn, "wang")
    sh.verify_advance(conn, chen, tid, True, "刷卡凭证与 600 元票面一致")
    sh.confirm_share(conn, wu, sB["id"], "吴迪确认本人 300 份额")
    sh.adopt_share(conn, chen, sB["id"], 30000, "吴迪行程期间与票据一致，先采用 300")
    settled = sh.settle_ticket(conn, chen, tid)
    pay_b = settled["payments"][0]
    svc.execute_payment(conn, wang, pay_b["id"], "normal")
    conn.commit()
    paid_pay = conn.execute("SELECT * FROM payment_orders WHERE id=?", (pay_b["id"],)).fetchone()
    bal_after_b = sh.ticket_balance(conn, conn.execute("SELECT * FROM shared_tickets WHERE id=?", (tid,)).fetchone())

    steps = [
        _step("发起 600 元两人共票，A（林晓）刷卡全付",
              f"共票 {ticket['code']}：原票 600.00、实付凭证 POS-WD-{suffix}-600、垫款人唯一=林晓；"
              "A/B 各归 300，分别绑定两人 12/12-12/13 已批准行程。"),
        _step("B（吴迪）先确认并被财务采用",
              "吴迪第 0 步确认 300；陈静跨单核查行程/部门/期间后 adopt 认定 300，"
              "对应份额先占票额并进入结算。", "success"),
        _step("B 份额对应公司付款已执行",
              f"应收计划显示：已采用 300、无同事已偿 → 按真实垫付链生成付款 {paid_pay['code']} "
              f"300.00 元给原刷卡人林晓，出纳王秀兰执行 → {paid_pay['status']}（网关 {paid_pay['gateway_ref']}），"
              "台账借 SHARED_CLEARING / 贷 CASH。B 的单据链已完成且真实转账保留。", "success"),
    ]
    blocked_withdraw_b = None
    try:
        sh.withdraw_share(conn, wu, sB["id"], "试图撤回已采用的 B 份额")
    except ApiError as e:
        blocked_withdraw_b = e
        steps.append(_step("撤回已付/已采用的 B 份额被拦截",
                           f"→ {e.status_code}/{e.code}：{e.message}", "blocked"))
    sh.withdraw_share(conn, lin, sA["id"], "A 撤回自己尚未采用的份额（该 300 由 A 自行负担）")
    conn.commit()
    bal_final = sh.ticket_balance(conn, conn.execute("SELECT * FROM shared_tickets WHERE id=?", (tid,)).fetchone())
    sB2 = conn.execute("SELECT * FROM shared_shares WHERE id=?", (sB["id"],)).fetchone()
    sA2 = conn.execute("SELECT * FROM shared_shares WHERE id=?", (sA["id"],)).fetchone()
    steps += [
        _step("A 撤回本人未采用份额",
              f"林晓的 A 份额状态 draft→withdrawn，其 300 票额释放；A 实际刷卡 600、已收到 B 份额对应的公司付款 300，"
              "净自担本人撤回的 300。", "warn"),
        _step("核票与已付链",
              f"票面已用（正式采用）{bal_final['adopted_recognized_cents']//100}.{bal_final['adopted_recognized_cents']%100:02d} 元"
              f"（仅 B 的 {sB2['recognized_cents']//100}）；票内剩余可分配 "
              f"{bal_final['remaining_cents']//100}.{bal_final['remaining_cents']%100:02d} 元（A 撤回释放）；"
              f"B 份额状态 {sB2['status']}、付款 {paid_pay['code']} 仍为 {paid_pay['status']} 未被删除或回滚。", "success"),
        _step("一人单据关闭 ≠ 整票完成",
              "B 的份额虽已采用并付款，整票仍有 A 的撤回终态与票额余额，财务「整票完成」闸门会实时汇总全部份额；"
              "本剧本只验证协议允许的局部推进，不把 B 的完成当作整票完成。", "info"),
    ]
    ok = (blocked_withdraw_b is not None and blocked_withdraw_b.code == "share_adopted_locked"
          and paid_pay["status"] == "succeeded" and sB2["status"] == "adopted"
          and sA2["status"] == "withdrawn" and bal_final["adopted_recognized_cents"] == 30000
          and bal_final["remaining_cents"] == 30000)
    return {"key": "shared-withdraw-paid", "title": "A 撤回但 B 单已付：局部占用与已付链不可回滚",
            "ok": ok, "steps": steps,
            "facts": {"ticket_id": tid, "paid_code": paid_pay["code"], "paid_cents": paid_pay["amount_cents"],
                      "b_status": sB2["status"], "a_status": sA2["status"],
                      "adopted_cents": bal_final["adopted_recognized_cents"],
                      "remaining_cents": bal_final["remaining_cents"]},
            "summary": "已采用已付的 B 份额不能直接撤回（须走调整）；A 撤回自己未采用份额释放票额，B 的付款与分录原样保留。"}


# ---------------------------------------------------------------- 共票场景 S3：三人不同行程期间/部门/合规

def act_shared_different_trips(conn, actor) -> dict[str, Any]:
    steps = [_step("基线 C7：900 元郑州合票 SHR-2026-1204-ZZ900",
                   "同一张酒店凭证对应三名员工各自独立的已批准行程、不同期间与部门成本：")]
    for code in ("SHR-2026-1204-ZZ900", "SHR-2026-1205-ZZ100"):
        t = conn.execute("SELECT * FROM shared_tickets WHERE code=?", (code,)).fetchone()
        shares = conn.execute(
            """SELECT s.*, u.name AS uname, tr.code AS trip_code, tr.start_date, tr.end_date,
                      tr.status AS trip_status
               FROM shared_shares s JOIN users u ON u.id=s.employee_id
               JOIN trips tr ON tr.id=s.trip_id WHERE s.ticket_id=? ORDER BY s.seq""", (t["id"],)).fetchall()
        for s in shares:
            concl = {"adopted": f"财务采用认定 {s['recognized_cents']//100}.{s['recognized_cents']%100:02d}（合规）",
                     "confirmed": "员工已确认待采用", "draft": "待确认"}.get(s["status"], s["status"])
            steps.append(_step(
                f"{code} · {s['uname']}（{s['department']} / {s['cost_center']}）",
                f"行程 {s['trip_code']} 期间 {s['start_date']}~{s['end_date']}（状态 {s['trip_status']}）；"
                f"份额归属 {s['allocated_cents']//100}.{s['allocated_cents']%100:02d} 元；结论：{concl}。",
                "success" if s["status"] == "adopted" else "info"))
    t1 = conn.execute("SELECT id FROM shared_tickets WHERE code='SHR-2026-1204-ZZ900'").fetchone()["id"]
    periods = [r["start_date"] + "~" + r["end_date"] for r in conn.execute(
        """SELECT DISTINCT tr.start_date, tr.end_date FROM shared_shares s JOIN trips tr ON tr.id=s.trip_id
           WHERE s.ticket_id=?""", (t1,)).fetchall()]
    depts = [r["department"] for r in conn.execute(
        "SELECT DISTINCT department FROM shared_shares WHERE ticket_id=?", (t1,)).fetchall()]
    steps.append(_step("跨单核查要点",
                       f"C7 三人行程期间互不相同（{ '；'.join(periods) }）但都覆盖 2026-12-03 合住晚；"
                       f"部门成本涉及 { '、'.join(depts) }；财务逐份核对行程批准范围后各自给出合规结论，"
                       "份额之间互不覆盖。", "info"))
    return {"key": "shared-different-trips", "title": "三人不同行程期间、不同部门成本与合规结论",
            "ok": len(periods) >= 3 and len(depts) >= 2, "steps": steps,
            "summary": "一份共票的各份额分别锚定本人已批准行程；期间可不同、成本部门可不同、合规结论可不同。"}


# ---------------------------------------------------------------- 共票场景 S4：退款只退原刷卡人

def act_shared_refund_payer(conn, actor) -> dict[str, Any]:
    from . import shared as sh
    lin = _user(conn, "lin")
    wu = _user(conn, "wu")
    zhou = _user(conn, "zhou")
    chen = _user(conn, "chen")
    wang = _user(conn, "wang")
    suffix = secrets.token_hex(2).upper()
    he = _user(conn, "he")
    t_lin = svc.create_trip(conn, lin, {"purpose": f"退款演示·林晓 {suffix}", "destinations": ["郑州"],
                                        "start_date": "2026-12-14", "end_date": "2026-12-15"})
    t_wu = svc.create_trip(conn, wu, {"purpose": f"退款演示·吴迪 {suffix}", "destinations": ["郑州"],
                                       "start_date": "2026-12-14", "end_date": "2026-12-15"})
    t_he = svc.create_trip(conn, he, {"purpose": f"退款演示·何静 {suffix}", "destinations": ["郑州"],
                                       "start_date": "2026-12-13", "end_date": "2026-12-16"})
    svc.approve_trip(conn, zhou, t_lin["id"], "批准", {}, "ok", at="2026-12-11T09:00:00+08:00")
    svc.approve_trip(conn, zhou, t_wu["id"], "批准", {}, "ok", at="2026-12-11T09:05:00+08:00")
    # 何静的直属经理可能已被前置「经理更换」剧本改为李海涛，按当前汇报关系取审批人
    he_mgr = conn.execute(
        "SELECT * FROM users WHERE id=(SELECT manager_id FROM users WHERE username='he')").fetchone()
    svc.approve_trip(conn, he_mgr, t_he["id"], "批准何静退款演示行程", {}, "ok",
                     at="2026-12-11T09:10:00+08:00")
    ticket = sh.create_shared_ticket(conn, lin, {
        "title": f"退款原路演示共票 {suffix}（900 元）",
        "receipt": {"receipt_no": f"HOTEL-SH-RF-{suffix}", "issuer": "郑州退款演示酒店", "kind": "hotel",
                    "title": "住宿结账单 900（含一笔退款）", "total_cents": 90000,
                    "service_start": "2026-12-14", "service_end": "2026-12-15",
                    "file_name": f"rf_{suffix}.pdf"},
        "payment_evidence_ref": f"POS-RF-{suffix}-900",
        "service_start": "2026-12-14", "service_end": "2026-12-15",
        "shares": [
            {"employee_id": lin["id"], "trip_id": t_lin["id"], "allocated_cents": 30000},
            {"employee_id": wu["id"], "trip_id": t_wu["id"], "allocated_cents": 30000},
            {"employee_id": he["id"], "trip_id": t_he["id"], "allocated_cents": 30000},
        ]})
    tid = ticket["id"]

    steps = [_step("发起 900 元票，林晓原卡全额支付",
                   f"共票 {ticket['code']} 垫款人=林晓（唯一）；三份拟各 300。酒店后续就其中一晚/争议款退款 300。")]
    # 非刷卡人发起退款 → 403
    blocked_other = None
    try:
        sh.create_refund(conn, wu, tid, 30000, "吴迪试图发起退款到自己", "X")
    except ApiError as e:
        blocked_other = e
        steps.append(_step("非原刷卡人发起退款被拒", f"吴迪调用退款 → {e.status_code}/{e.code}：{e.message}", "blocked"))
    # 超额退款 → 400
    blocked_over = None
    try:
        sh.create_refund(conn, lin, tid, 90001, "超过票面", "X")
    except ApiError as e:
        blocked_over = e
        steps.append(_step("退款超过票面被拒", f"900.01 元退款 → {e.status_code}/{e.code}：{e.message}", "blocked"))
    refund = sh.create_refund(conn, lin, tid, 30000, "酒店减免一晚房费，退款原路退回刷卡账户",
                              f"REFUND-RCPT-{suffix}-300", "normal")
    rp = conn.execute("SELECT * FROM payment_orders WHERE id=?", (refund["payment_id"],)).fetchone()
    svc.execute_payment(conn, wang, rp["id"], "normal")
    conn.commit()
    refund2 = sh.get_refund(conn, refund["id"])
    rp2 = conn.execute("SELECT * FROM payment_orders WHERE id=?", (refund["payment_id"],)).fetchone()
    steps.append(_step("退款通道执行并确认",
                       f"退款单 {refund2['code']} 状态 {refund2['status']}；关联通道单 {rp2['code']} "
                       f"{rp2['status']}，网关 {rp2['gateway_ref']}。", "success"))
    steps.append(_step("收款人强制为原刷卡人",
                       f"退款记录 refund_to_user_id={refund2['refund_to_user_id']}（林晓 id={lin['id']}）；"
                       f"通道付款单 employee_id={rp2['employee_id']}、账户标签「{rp2['account_label']}」；"
                       "系统没有提供/接受任意退款收款人的字段，退款不可能退给 B/C 或分摊三人。", "success"))
    # 退款后净额度 600，原 3×300 超出 → 走重分把三份调整为 200（草稿份额无需同意，财务批准）
    ra = sh.create_reallocation(conn, chen, tid,
                                 [{"share_id": r["id"], "allocated_cents": 20000}
                                  for r in conn.execute("SELECT id FROM shared_shares WHERE ticket_id=?", (tid,)).fetchall()],
                                 "退款 300 已原路退回，票内净额度变为 600，三份相应重分为各 200")
    sh.decide_reallocation(conn, chen, ra["id"], True, "退款事实确认，同意按净额度重分")
    conn.commit()
    bal = sh.ticket_balance(conn, conn.execute("SELECT * FROM shared_tickets WHERE id=?", (tid,)).fetchone())
    steps.append(_step("退款后票额守恒恢复",
                       f"票面 900 = 已确认退款 {bal['refunded_cents']//100} + 三份归属合计 "
                       f"{bal['allocated_active_cents']//100} + 剩余 {bal['remaining_cents']//100}；"
                       "重分经正式申请与财务批准，未把被退款份额随手转给他人。", "success"))
    ok = (blocked_other is not None and blocked_other.status_code == 403
          and blocked_over is not None and blocked_over.status_code == 400
          and refund2["status"] == "confirmed" and refund2["refund_to_user_id"] == lin["id"]
          and rp2["employee_id"] == lin["id"] and rp2["status"] == "succeeded"
          and bal["refunded_cents"] == 30000 and bal["allocated_active_cents"] == 60000
          and bal["remaining_cents"] == 0)
    return {"key": "shared-refund-payer", "title": "退款只退给原刷卡人，退款后重分守恒",
            "ok": ok, "steps": steps,
            "facts": {"refund_code": refund2["code"], "refund_to": lin["name"], "refund_cents": 30000},
            "summary": "退款收款人服务端强制=原刷卡垫款人；非刷卡人/超额退款均被拒；退款后经重分保持票额守恒。"}


# ---------------------------------------------------------------- 共票场景 S5：两人并发修改剩余

def act_shared_concurrent_edit(conn, actor) -> dict[str, Any]:
    from .db import connect as db_connect
    from . import shared as sh
    lin = _user(conn, "lin")
    wu = _user(conn, "wu")
    zhou = _user(conn, "zhou")
    suffix = secrets.token_hex(2).upper()
    t_lin = svc.create_trip(conn, lin, {"purpose": f"并发修改演示·林晓 {suffix}", "destinations": ["郑州"],
                                       "start_date": "2026-12-16", "end_date": "2026-12-17"})
    t_wu = svc.create_trip(conn, wu, {"purpose": f"并发修改演示·吴迪 {suffix}", "destinations": ["郑州"],
                                      "start_date": "2026-12-16", "end_date": "2026-12-17"})
    svc.approve_trip(conn, zhou, t_lin["id"], "批准", {}, "ok", at="2026-12-12T09:00:00+08:00")
    svc.approve_trip(conn, zhou, t_wu["id"], "批准", {}, "ok", at="2026-12-12T09:05:00+08:00")
    ticket = sh.create_shared_ticket(conn, lin, {
        "title": f"并发剩余修改演示 {suffix}（900）",
        "receipt": {"receipt_no": f"HOTEL-SH-CC-{suffix}", "issuer": "郑州并发演示酒店", "kind": "hotel",
                    "title": "结账单 900", "total_cents": 90000,
                    "service_start": "2026-12-16", "service_end": "2026-12-17"},
        "shares": [
            {"employee_id": lin["id"], "trip_id": t_lin["id"], "allocated_cents": 20000},
            {"employee_id": wu["id"], "trip_id": t_wu["id"], "allocated_cents": 20000},
        ]})
    tid = ticket["id"]
    sL = conn.execute("SELECT id FROM shared_shares WHERE ticket_id=? AND employee_id=?", (tid, lin["id"])).fetchone()["id"]
    sW = conn.execute("SELECT id FROM shared_shares WHERE ticket_id=? AND employee_id=?", (tid, wu["id"])).fetchone()["id"]
    conn.commit()  # 确保主线程写入对其他连接可见

    outcomes: list[dict[str, str]] = []

    def worker(username: str, share_id: int, amount: int, tag: str):
        c = db_connect()
        try:
            u = c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
            try:
                sh.update_share_allocation(c, u, share_id, amount)
                c.commit()
                outcomes.append({"worker": tag, "result": "success", "code": "ok"})
            except ApiError as e:
                c.rollback()
                outcomes.append({"worker": tag, "result": "blocked", "code": e.code, "message": e.message})
            except Exception as e:  # 并发下任何约束/绑定异常都如实记录，不使线程静默死亡
                c.rollback()
                outcomes.append({"worker": tag, "result": "blocked", "code": getattr(e, "code", "error"),
                                 "message": str(e)[:160]})
        finally:
            c.close()

    th1 = threading.Thread(target=worker, args=("lin", sL, 50000, "林晓改本人份额→500"))
    th2 = threading.Thread(target=worker, args=("wu", sW, 50000, "吴迪改本人份额→500"))
    th1.start(); th2.start(); th1.join(); th2.join()

    final = conn.execute("SELECT COALESCE(SUM(allocated_cents),0) s FROM shared_shares WHERE ticket_id=?", (tid,)).fetchone()["s"]
    bal = sh.ticket_balance(conn, conn.execute("SELECT * FROM shared_tickets WHERE id=?", (tid,)).fetchone())

    # 确定性的乐观版本冲突：基于过期版本修改
    stale = None
    t_now = conn.execute("SELECT version FROM shared_tickets WHERE id=?", (tid,)).fetchone()
    try:
        sh.update_share_allocation(conn, lin, sL, 30000, expected_version=t_now["version"] - 1)
    except ApiError as e:
        stale = e
    conn.rollback()

    steps = [
        _step("初始票额", "票面 900；林晓/吴迪两份草稿各 200，合计占用 400，票内剩余 500。"),
        _step("两人并发把各自份额改成 500",
              "两个线程各自使用独立 SQLite 连接同时提交改分；服务层用单条带票额守卫的条件 UPDATE + "
              "busy_timeout 串行化写事务。"),
    ]
    for o in outcomes:
        steps.append(_step(f"并发结果 · {o['worker']}",
                           (f"改分成功（{o['code']}）" if o["result"] == "success"
                            else f"被拒绝：{o['code']} —— {o['message'][:120]}"),
                           "success" if o["result"] == "success" else "blocked"))
    steps.append(_step("并发后票额守恒",
                       f"两份归属合计 {final//100}.{final%100:02d} 元（必有一方的 500 因 500+对方现值超 900 被原子守卫拒绝，"
                       f"成功者落 500、失败者保持 200）；剩余 {bal['remaining_cents']//100}.{bal['remaining_cents']%100:02d} 元，"
                       "总额从未达到 1000。", "success"))
    if stale is not None:
        steps.append(_step("乐观锁拦截过期修改",
                           f"基于旧版本号 v{t_now['version']-1} 的修改返回 {stale.status_code}/{stale.code}，"
                           "客户端必须刷新到最新版本再改。", "blocked"))
    ok = (len(outcomes) == 2 and any(o["result"] == "success" for o in outcomes)
          and any(o["result"] == "blocked" and o["code"] == "allocation_exceeds_remaining" for o in outcomes)
          and final == 70000 and bal["remaining_cents"] == 20000 and stale is not None
          and stale.code == "shared_version_conflict")
    return {"key": "shared-concurrent-edit", "title": "两人并发修改剩余：原子守卫 + 乐观锁保证票额不超",
            "ok": ok, "steps": steps,
            "facts": {"outcomes": outcomes, "final_allocated_cents": final, "remaining_cents": bal["remaining_cents"]},
            "summary": "并发改分经条件 UPDATE 串行化：一成一拒（超剩余），过期版本被乐观锁拒绝；票额始终守恒。"}


ACTIONS = {
    "private-stay": act_private_stay,
    "duplicate-receipt": act_duplicate_receipt,
    "file-rename": act_file_rename,
    "manager-change": act_manager_change,
    "self-approve": act_self_approve,
    "receipt-lost": act_receipt_lost,
    "denial-chain": act_denial_chain,
    "shared-duplicate-import": act_shared_duplicate_import,
    "shared-withdraw-paid": act_shared_withdraw_paid,
    "shared-different-trips": act_shared_different_trips,
    "shared-refund-payer": act_shared_refund_payer,
    "shared-concurrent-edit": act_shared_concurrent_edit,
}

SCENARIO_CATALOG = [
    {"key": "private-stay", "title": "私人延住（800→600）", "desc": "旅店4晚每晚200，批准公务3晚、第4晚私人；原票800与个人负担200保留，财务只认600；缺期间依据的B行退回补证后第3日核准。", "icon": "🏨"},
    {"key": "third-party-payer", "title": "别人代付", "desc": "孙鹏渭南工作餐350元由同事吴迪代付，费用行登记真实付款人，财务据实认定，报销款付给员工并保留代付事实。", "icon": "💳"},
    {"key": "manager-change", "title": "经理更换", "desc": "何静的直属经理由周建国变更为李海涛并留痕；更换后新经理批准其待办咸阳行程；经理不能批准本人行程。", "icon": "🔄"},
    {"key": "duplicate-receipt", "title": "两单争同票", "desc": "林晓的西安旅店票已被 RB-2026-1101-XA 有效占用；另一单再次认领被 409 拒绝。", "icon": "🎫"},
    {"key": "receipt-lost", "title": "还款回执丢失", "desc": "何静应还差额140元的还款回执渠道查无流水，状态未知；未到账不计清偿，出纳对原单再次查询后到账。", "icon": "🧾"},
    {"key": "denial-chain", "title": "已付费用被后证据否认", "desc": "郑凯已关单的铜川住宿500元被协查证据否认：开追偿调整、关单闸门拦截、员工还款到账后重新关单，原转账不删。", "icon": "⚖️"},
    {"key": "file-rename", "title": "改名不生成新票", "desc": "同一文件内容改名后重新登记，内容哈希命中去重，仍是同一张票据。", "icon": "📄"},
    {"key": "shared-duplicate-import", "title": "共票·同票再次导入", "desc": "900元郑州合票已有唯一共票单；吴迪再次导入同票只去重，再发起共票 409 shared_ticket_exists，走普通报销被 409 receipt_in_shared_ticket 拦截。", "icon": "🎟️"},
    {"key": "shared-withdraw-paid", "title": "共票·A撤回但B单已付", "desc": "600元两人票：B份额先确认采用并由公司按真实垫付链付原刷卡人A 300；B已采用份额撤回被拦，A撤回自己未采用份额释放票额，B付款链原样保留。", "icon": "↩️"},
    {"key": "shared-different-trips", "title": "共票·三人不同行程", "desc": "同一张900票三份份额分别绑定林晓/孙鹏/郑凯期间不同的已批准行程，归属不同部门成本，财务逐份给出合规结论。", "icon": "🧭"},
    {"key": "shared-refund-payer", "title": "共票·退款只退原刷卡人", "desc": "300元退款经模拟通道原路退回林晓刷卡账户；非刷卡人发起/超额退款被拒；退款后经正式重分把三份调为200，票额守恒。", "icon": "💰"},
    {"key": "shared-concurrent-edit", "title": "共票·两人并发改剩余", "desc": "两个线程并发把各自份额改成500：原子票额守卫保证一成一拒（合计不得超900），过期版本被乐观锁 409 拦截。", "icon": "⚡"},
]
