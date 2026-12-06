// 金额一律为整数分（*_cents）；展示用 yuan 字符串由 format.ts 处理。
export type Role = 'employee' | 'manager' | 'finance' | 'cashier' | 'admin'

export interface UserBrief {
  id: number
  username: string
  name: string
  role: Role
  department: string
  manager_id: number | null
}

export interface ApiErrorBody {
  error: { code: string; message: string; details?: any }
}

export interface Receipt {
  id: number
  receipt_no: string
  issuer: string
  kind: string
  title: string
  total_cents: number
  total_yuan?: string
  service_start: string | null
  service_end: string | null
  period_evidence: string
  file_name: string
  file_aliases: string[]
  content_sha256: string
  sample: any
  registered_by: number
  registered_by_name?: string
  occupancy?: Occupancy | null
}

export interface Occupancy {
  line_id: number
  line_status: string
  report_id: number
  report_code: string
  report_status: string
  employee_id: number
  employee_name: string
}

export interface ExpenseLine {
  id: number
  report_id: number
  seq: number
  receipt_id: number
  category: string
  description: string
  payer_type: 'self' | 'company' | 'third_party'
  payer_name: string
  paid_cents: number
  business_cents: number
  private_cents: number
  recognized_cents: number | null
  status: 'draft' | 'submitted' | 'approved' | 'returned' | 'rejected' | 'denied' | 'cancelled'
  verify_note: string
  verified_by_name?: string
  verified_at?: string | null
  supplement_request: string
  supplement_evidence: string
  supplement_file: string
  returned_at?: string | null
  return_count: number
  denied_reason: string
  denied_at?: string | null
  service_start?: string | null
  service_end?: string | null
  period_basis: string
  receipt?: Receipt
}

export interface Trip {
  id: number
  code: string
  employee_id: number
  purpose: string
  destinations: string[]
  start_date: string
  end_date: string
  status: 'draft' | 'submitted' | 'approved' | 'rejected' | 'cancelled' | 'completed'
  scope_note: string
  approved_scope: Record<string, any>
  submitted_manager_id: number | null
  submitted_at?: string
  approved_by_name?: string | null
  approved_at?: string | null
  approve_note: string
  reject_reason: string
  employee?: UserBrief
}

export interface PaymentOrder {
  id: number
  code: string
  direction: 'out' | 'in'
  kind: 'loan_disbursement' | 'net_settlement' | 'repayment' | 'recovery_repayment' | 'shared_reimbursement' | 'shared_refund'
  employee_id: number
  employee_name?: string
  amount_cents: number
  amount_yuan?: string
  status: 'pending' | 'succeeded' | 'failed' | 'unknown'
  account_label: string
  receipt_ref: string
  sim_script: string
  sim_step: number
  query_count: number
  gateway_ref: string
  fail_reason: string
  loan_id?: number | null
  report_id?: number | null
  settlement_id?: number | null
  adjustment_id?: number | null
  shared_ticket_id?: number | null
  created_by_name?: string
  executed_by_name?: string
  executed_at?: string | null
  settled_at?: string | null
  created_at: string
}

export interface Loan {
  id: number
  code: string
  trip_id: number
  employee_id: number
  requested_cents: number
  approved_cents: number | null
  status: 'submitted' | 'approved' | 'disbursed' | 'settled' | 'closed' | 'rejected' | 'cancelled'
  reason: string
  submitted_at: string
  approved_by_name?: string | null
  approved_at?: string | null
  approve_note: string
  reject_reason: string
  employee?: UserBrief
  trip_code?: string
  payments: PaymentOrder[]
  disbursed_cents: number
  repaid_cents: number
  offset_cents: number
  outstanding_cents: number
}

export interface Settlement {
  id: number
  code: string
  report_id: number
  loan_id: number
  recognized_total_cents: number
  loan_balance_cents: number
  offset_cents: number
  net_payable_cents: number
  repayment_due_cents: number
  status: 'open' | 'awaiting_payment' | 'awaiting_repayment' | 'completed'
  created_at: string
  completed_at?: string | null
}

export interface Adjustment {
  id: number
  code: string
  report_id: number
  line_id?: number | null
  employee_id: number
  amount_cents: number
  repaid_cents: number
  outstanding_cents: number
  status: 'open' | 'partially_repaid' | 'repaid'
  reason: string
  evidence: string
  created_by_name?: string
  created_at: string
  resolved_at?: string | null
}

export interface Closure {
  can_close: boolean
  blockers: { code: string; message: string; count?: number }[]
}

export interface Report {
  id: number
  code: string
  employee_id: number
  trip_id: number
  title: string
  status: 'draft' | 'submitted' | 'needs_supplement' | 'verified' | 'settling' | 'settled' | 'closed' | 'cancelled'
  created_at: string
  updated_at: string
  submitted_at?: string | null
  closed_at?: string | null
  reopen_count: number
  employee?: UserBrief
  trip?: Trip
  lines: ExpenseLine[]
  totals: {
    line_count: number
    paid_total: number
    business_total: number
    private_total: number
    recognized_total: number
    open_lines: number
    returned_lines: number
    approved_lines: number
    rejected_lines: number
    denied_lines: number
  }
  settlement?: Settlement | null
  adjustments: Adjustment[]
  payments: PaymentOrder[]
  closure: Closure
}

export interface LedgerEntry {
  id: number
  event_key: string
  occurred_at: string
  account: string
  account_name?: string
  direction: 'debit' | 'credit'
  amount_cents: number
  ref_type: string
  ref_id?: number | null
  memo: string
}

export interface Scenario {
  key: string
  title: string
  desc: string
  icon: string
}

// ---------------------------------------------------------------- 多人共票

export type SharedTicketStatus = 'open' | 'adopting' | 'completed' | 'cancelled'
export type SharedShareStatus = 'draft' | 'confirmed' | 'returned' | 'adopted' | 'rejected' | 'withdrawn'
export type ColleagueRepayStatus = 'submitted' | 'unknown' | 'confirmed' | 'rejected'
export type SharedRefundStatus = 'pending' | 'confirmed' | 'failed'
export type ReallocStatus = 'pending_consent' | 'approved' | 'rejected' | 'cancelled'

export interface SharedBalance {
  face_cents: number
  refunded_cents: number
  net_quota_cents: number
  allocated_active_cents: number
  remaining_cents: number
  adopted_recognized_cents: number
  confirmed_pending_cents: number
  draft_cents: number
  occupied_locked_cents: number
  face_yuan?: string
  remaining_yuan?: string
}

export interface SharedPayee {
  user_id: number
  name: string
  role_kind: 'card_payer' | 'colleague_repayer'
  due_cents: number
  gross_cents: number
  loan_offset_cents: number
  account_label: string
  instructed_cents?: number
  paid_cents?: number
  pending_delta_cents?: number
}

export interface SharedPlan {
  recognized_total_cents: number
  confirmed_repayment_total_cents: number
  payer_gross_cents: number
  loan_offset_cents: number
  loan_candidate?: { loan_id: number; code: string; balance_cents: number; own_recognized_cents: number; proposed_offset_cents: number } | null
  payees: SharedPayee[]
  repay_facts: any[]
  company_paid_total_cents: number
  company_instructed_total_cents: number
}

export interface SharedShare {
  id: number
  ticket_id: number
  employee_id: number
  trip_id: number
  seq: number
  department: string
  cost_center: string
  allocated_cents: number
  allocated_yuan?: string
  status: SharedShareStatus
  confirm_note: string
  confirmed_at?: string | null
  returned_reason: string
  return_count: number
  supplement_evidence: string
  recognized_cents: number | null
  recognized_yuan?: string | null
  verify_note: string
  verified_by?: number | null
  verified_at?: string | null
  withdraw_reason: string
  withdrawn_at?: string | null
  version: number
  created_at: string
  updated_at: string
  employee?: UserBrief
  trip?: { id: number; code: string; purpose: string; start_date: string; end_date: string; status: string; scope_note: string } | null
  repayments?: ColleagueRepayment[]
  adjustments?: SharedAdjustment[]
}

export interface ColleagueRepayment {
  id: number
  code: string
  ticket_id: number
  share_id: number
  from_user_id: number
  to_user_id: number
  amount_cents: number
  amount_yuan?: string
  receipt_ref: string
  note: string
  status: ColleagueRepayStatus
  sim_script: string
  query_count: number
  gateway_ref: string
  verified_at?: string | null
  reject_reason: string
  created_at: string
  updated_at: string
  from_user?: UserBrief | null
  to_user?: UserBrief | null
}

export interface SharedRefund {
  id: number
  code: string
  ticket_id: number
  amount_cents: number
  amount_yuan?: string
  reason: string
  receipt_ref: string
  refund_to_user_id: number
  payment_id?: number | null
  status: SharedRefundStatus
  created_at: string
  confirmed_at?: string | null
  refund_to_user?: UserBrief | null
  payment?: SharedPaymentBrief | null
}

export interface SharedPaymentBrief {
  id: number
  code: string
  kind: string
  status: string
  direction: string
  employee_id: number
  employee_name: string
  amount_cents: number
  amount_yuan: string
  account_label: string
  receipt_ref: string
  gateway_ref: string
  query_count: number
  sim_script: string
  settled_at?: string | null
}

export interface SharedAdjustment {
  id: number
  code: string
  ticket_id: number
  share_id?: number | null
  employee_id: number
  amount_cents: number
  amount_yuan?: string
  delta_cents: number
  delta_yuan?: string
  kind: string
  reason: string
  status: 'open' | 'applied' | 'recovered'
  payment_id?: number | null
  created_at: string
  resolved_at?: string | null
  employee?: UserBrief
  payment?: SharedPaymentBrief | null
}

export interface ReallocConsent {
  id: number
  reallocation_id: number
  share_id: number
  user_id: number
  decision: 'consent' | 'reject'
  note: string
  created_at: string
  user?: UserBrief | null
  share_employee?: UserBrief | null
}

export interface SharedReallocation {
  id: number
  code: string
  ticket_id: number
  requested_by: number
  reason: string
  payload: { share_id: number; allocated_cents: number }[]
  status: ReallocStatus
  created_at: string
  updated_at: string
  decided_by?: number | null
  decided_at?: string | null
  decision_note: string
  requested_by_user?: UserBrief | null
  decided_by_name?: string | null
  consents?: ReallocConsent[]
}

export interface SharedCompletion {
  can_complete: boolean
  blockers: { code: string; message: string }[]
  counts: Record<string, number>
}

export interface SharedTicket {
  id: number
  code: string
  receipt_id: number
  title: string
  kind: string
  face_cents: number
  face_yuan?: string
  currency: string
  service_start?: string | null
  service_end?: string | null
  payer_user_id: number
  paid_cents: number
  paid_yuan?: string
  payment_evidence_ref: string
  advance_status: 'pending' | 'verified' | 'disputed'
  advance_verified_at?: string | null
  advance_note: string
  protocol: string
  status: SharedTicketStatus
  version: number
  created_at: string
  updated_at: string
  closed_at?: string | null
  payer?: UserBrief
  payer_account_label?: string
  created_by_name?: string
  receipt?: Receipt | null
  balance: SharedBalance
  shares?: SharedShare[]
  colleague_repayments?: ColleagueRepayment[]
  refunds?: SharedRefund[]
  reallocations?: SharedReallocation[]
  adjustments?: SharedAdjustment[]
  payments?: SharedPaymentBrief[]
  plan?: SharedPlan
  completion?: SharedCompletion
  share_count?: number
  action_flags?: string[]
}

export interface ReceivableItem {
  ticket_id: number
  ticket_code: string
  title: string
  receipt_no: string
  role_kind: 'card_payer' | 'colleague_repayer'
  payee_user_id: number
  payee_name: string
  due_cents: number
  due_yuan: string
  paid_cents: number
  paid_yuan: string
  pending_cents: number
  pending_yuan: string
  loan_offset_cents: number
  ticket_status: SharedTicketStatus
  version: number
}

export interface DemoStep {
  title: string
  detail: string
  tone: 'info' | 'success' | 'warn' | 'blocked' | 'error'
}

export interface DemoResult {
  key: string
  title: string
  ok: boolean
  blocked?: boolean
  steps: DemoStep[]
  summary: string
}
