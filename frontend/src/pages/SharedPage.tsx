import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  api, fmtMoney, fmtDateTime, yuanToCents, centsToYuan, sharedPill, PAYMENT_KIND_LABEL,
} from '../api'
import {
  Btn, Card, Field, Input, Modal, Notice, Select, Tabs, Textarea, useToast, Loading, Empty,
} from '../components/ui'
import { useApi } from '../hooks'
import { useAuth } from '../auth'
import type {
  SharedTicket, ReceivableItem, SharedShare, SharedReallocation, ColleagueRepayment, SharedRefund,
} from '../types'

/* ---------------------------------------------------------------- 小工具 */

function SPill({ status, text }: { status: string; text?: string }) {
  const m = sharedPill(status)
  return <span className={`pill pill-${m.cls}`}>{text ?? m.text}</span>
}

const REPAY_PILL: Record<string, { text: string; cls: string }> = {
  submitted: { text: '回执待财务核验', cls: 'orange' },
  unknown: { text: '渠道未知', cls: 'orange' },
  confirmed: { text: '财务已确认（计入应收）', cls: 'green' },
  rejected: { text: '凭证已驳回', cls: 'red' },
}
function RepayPill({ status }: { status: string }) {
  const m = REPAY_PILL[status] || { text: status, cls: 'gray' }
  return <span className={`pill pill-${m.cls}`}>{m.text}</span>
}

function BalanceBar({ t }: { t: SharedTicket }) {
  const b = t.balance
  const segs = [
    { k: '已确认退款', v: b.refunded_cents, c: '#b45309' },
    { k: '财务已采用', v: b.adopted_recognized_cents, c: '#047857' },
    { k: '已确认待采用/草稿份额', v: Math.max(0, b.allocated_active_cents - b.adopted_recognized_cents), c: '#1d4ed8' },
    { k: '票内剩余', v: Math.max(0, b.remaining_cents), c: '#cbd5e1' },
  ].filter((s) => s.v > 0)
  const total = b.face_cents || 1
  return (
    <div>
      <div className="split-bar" style={{ height: 12 }}>
        {segs.map((s) => (
          <div key={s.k} className="b" style={{ width: `${(s.v / total) * 100}%`, background: s.c }} title={`${s.k} ${centsToYuan(s.v)}`} />
        ))}
      </div>
      <div className="flex flex-wrap gap-12 mt-8 small">
        <span>票面 <b>{fmtMoney(b.face_cents)}</b></span>
        <span style={{ color: '#b45309' }}>已退款 {fmtMoney(b.refunded_cents)}</span>
        <span style={{ color: '#047857' }}>已正式采用 {fmtMoney(b.adopted_recognized_cents)}</span>
        <span style={{ color: '#1d4ed8' }}>份额占用 {fmtMoney(b.allocated_active_cents)}</span>
        <span className="muted">票内剩余 <b>{fmtMoney(b.remaining_cents)}</b></span>
      </div>
    </div>
  )
}

/* ---------------------------------------------------------------- 通用表单弹窗 */

interface FieldDef { key: string; label: string; type?: 'text' | 'number' | 'textarea' | 'select'; required?: boolean; hint?: string; options?: { value: string; label: string }[]; defaultValue?: string }

function FormModal({ title, fields, initial, submitText = '提交', busy, onSubmit, onClose, wide }: {
  title: string
  fields: FieldDef[]
  initial?: Record<string, string>
  submitText?: string
  busy?: boolean
  onSubmit: (values: Record<string, string>) => Promise<void> | void
  onClose: () => void
  wide?: boolean
}) {
  const [vals, setVals] = useState<Record<string, string>>(() => {
    const v: Record<string, string> = {}
    for (const f of fields) v[f.key] = initial?.[f.key] ?? f.defaultValue ?? ''
    return v
  })
  const [err, setErr] = useState('')
  async function submit() {
    for (const f of fields) {
      if (f.required && !String(vals[f.key] ?? '').trim()) { setErr(`请填写：${f.label}`); return }
    }
    setErr('')
    try { await onSubmit(vals) } catch (e) { setErr((e as Error).message) }
  }
  return (
    <Modal open onClose={onClose} title={title} wide={wide}>
      <div style={{ display: 'grid', gap: 12 }}>
        {fields.map((f) => (
          <Field key={f.key} label={f.label} required={f.required} hint={f.hint}>
            {f.type === 'textarea'
              ? <Textarea value={vals[f.key]} onChange={(e) => setVals({ ...vals, [f.key]: e.target.value })} />
              : f.type === 'select'
                ? <Select value={vals[f.key]} onChange={(e) => setVals({ ...vals, [f.key]: e.target.value })}>
                    {f.options?.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
                  </Select>
                : <Input type={f.type === 'number' ? 'number' : 'text'} step="0.01" value={vals[f.key]}
                        onChange={(e) => setVals({ ...vals, [f.key]: e.target.value })} />}
          </Field>
        ))}
        {err && <div className="error-box">{err}</div>}
        <div className="flex justify-end gap-8">
          <Btn variant="ghost" onClick={onClose}>取消</Btn>
          <Btn variant="primary" disabled={busy} onClick={submit}>{busy ? '处理中…' : submitText}</Btn>
        </div>
      </div>
    </Modal>
  )
}

/* ---------------------------------------------------------------- 发起共票 */

interface EmployeeOpt { id: number; username: string; name: string; role: string; department: string }
interface TripOpt { id: number; code: string; purpose: string; start_date: string; end_date: string; status: string }

function CreateSharedModal({ onClose, onCreated }: { onClose: () => void; onCreated: (t: SharedTicket) => void }) {
  const { user } = useAuth()
  const toast = useToast()
  const isStaff = user!.role === 'finance' || user!.role === 'admin'
  const empApi = useApi(() => api.get<{ employees: EmployeeOpt[] }>('/api/shared/employees'), [])
  const rcptApi = useApi(() => api.get<{ receipts: any[] }>('/api/receipts'), [])
  const [mode, setMode] = useState<'inline' | 'existing'>('inline')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const [form, setForm] = useState({
    receiptNo: '', issuer: '', totalYuan: '900.00', start: '2026-12-22', end: '2026-12-23',
    title: '', evidence: '', receiptId: '', payerId: String(user!.id),
  })
  const [rows, setRows] = useState<{ empId: string; tripId: string; yuan: string; center: string; trips: TripOpt[]; tripsLoaded: boolean }[]>([
    { empId: String(user!.id), tripId: '', yuan: '300.00', center: user!.department, trips: [], tripsLoaded: false },
    { empId: '', tripId: '', yuan: '300.00', center: '', trips: [], tripsLoaded: false },
    { empId: '', tripId: '', yuan: '300.00', center: '', trips: [], tripsLoaded: false },
  ])

  const employees = empApi.data?.employees ?? []
  const receipts = rcptApi.data?.receipts ?? []
  const faceCents = yuanToCents(form.totalYuan || '0')
  const sumCents = rows.reduce((s, r) => s + yuanToCents(r.yuan || '0'), 0)

  // 首行默认是当前登录员工：员工列表就绪后自动加载其已批准行程
  useEffect(() => {
    if (employees.length > 0 && rows[0]?.empId && !rows[0].tripsLoaded) {
      loadTrips(0, rows[0].empId)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [employees.length])

  async function loadTrips(idx: number, empId: string) {
    if (!empId) return
    const r = await api.get<{ trips: TripOpt[] }>(`/api/shared/employee-trips?employee_id=${empId}`)
    setRows((rs) => rs.map((r2, i) => i === idx ? { ...r2, trips: r.trips, tripsLoaded: true } : r2))
    const emp = employees.find((e) => String(e.id) === empId)
    setRows((rs) => rs.map((r2, i) => i === idx ? { ...r2, center: r2.center || emp?.department || '' } : r2))
  }

  function setRow(i: number, patch: Partial<typeof rows[number]>) {
    setRows((rs) => rs.map((r, idx) => idx === i ? { ...r, ...patch } : r))
  }

  function splitEven() {
    const n = rows.length
    const each = Math.floor(faceCents / n) / 100
    const rem = faceCents - Math.floor(faceCents / n) * n
    setRows((rs) => rs.map((r, i) => ({ ...r, yuan: (each + (i === 0 ? rem / 100 : 0)).toFixed(2) })))
  }

  async function submit() {
    setErr('')
    if (mode === 'inline' && !form.receiptNo.trim()) { setErr('请填写原票票号'); return }
    if (mode === 'existing' && !form.receiptId) { setErr('请选择已有票据'); return }
    const shares = []
    for (const r of rows) {
      if (!r.empId && !r.yuan) continue
      if (!r.empId || !r.tripId || !r.yuan) { setErr('每份份额都需要选择员工、其已批准行程并填写金额'); return }
      shares.push({ employee_id: Number(r.empId), trip_id: Number(r.tripId), allocated_cents: yuanToCents(r.yuan), cost_center: r.center })
    }
    if (shares.length === 0) { setErr('至少添加一个份额'); return }
    if (sumCents > faceCents) { setErr(`份额合计 ${centsToYuan(sumCents)} 超过票面 ${centsToYuan(faceCents)}，票额必须守恒`); return }
    setBusy(true)
    try {
      const body: any = {
        title: form.title || '多人合住/共同费用共票',
        payment_evidence_ref: form.evidence,
        service_start: form.start || null,
        service_end: form.end || null,
        shares,
      }
      if (isStaff) body.payer_user_id = Number(form.payerId)
      if (mode === 'existing') body.receipt_id = Number(form.receiptId)
      else body.receipt = {
        receipt_no: form.receiptNo, issuer: form.issuer, kind: 'hotel', title: form.title || form.receiptNo,
        total_cents: faceCents, service_start: form.start || null, service_end: form.end || null,
        period_evidence: '共票发起时登记', file_name: form.evidence || 'shared-receipt',
      }
      const r = await api.post<{ ticket: SharedTicket }>('/api/shared/tickets', body)
      toast.push({ type: 'success', text: `共票 ${r.ticket.code} 已发起` })
      onCreated(r.ticket)
    } catch (e) { setErr((e as Error).message) } finally { setBusy(false) }
  }

  return (
    <Modal open onClose={onClose} title="发起多人共票（一张原票 · 一份垫付 · 多份行程归属）" wide>
      <Notice tone="info">
        协议：<b>分部占用（partial_occupation）</b>。原票身份/票面/实付凭证/垫款人唯一；各份额绑定员工本人已批准行程；
        份额合计不得超过票面；已确认/采用的份额先占票额，后人不能侵占。
      </Notice>
      <div className="flex gap-8 mb-12">
        <Btn size="sm" variant={mode === 'inline' ? 'primary' : 'ghost'} onClick={() => setMode('inline')}>登记新原票</Btn>
        <Btn size="sm" variant={mode === 'existing' ? 'primary' : 'ghost'} onClick={() => setMode('existing')}>选择票据库已有票</Btn>
      </div>

      {mode === 'existing' ? (
        <Field label="原票（票据库）" required>
          <Select value={form.receiptId} onChange={(e) => setForm({ ...form, receiptId: e.target.value })}>
            <option value="">选择一张票据…</option>
            {receipts.map((r) => <option key={r.id} value={r.id}>{r.receipt_no} · {r.issuer} · {centsToYuan(r.total_cents)} 元</option>)}
          </Select>
        </Field>
      ) : (
        <div className="form-row-3">
          <Field label="票号/凭证号" required><Input value={form.receiptNo} onChange={(e) => setForm({ ...form, receiptNo: e.target.value })} placeholder="如 HOTEL-ZZ-900" /></Field>
          <Field label="开票方"><Input value={form.issuer} onChange={(e) => setForm({ ...form, issuer: e.target.value })} placeholder="酒店/商户名称" /></Field>
          <Field label="票面金额（元）" required><Input type="number" step="0.01" value={form.totalYuan} onChange={(e) => setForm({ ...form, totalYuan: e.target.value })} /></Field>
          <Field label="服务开始"><Input type="date" value={form.start} onChange={(e) => setForm({ ...form, start: e.target.value })} /></Field>
          <Field label="服务结束"><Input type="date" value={form.end} onChange={(e) => setForm({ ...form, end: e.target.value })} /></Field>
          <Field label="实付凭证（POS/刷卡号）"><Input value={form.evidence} onChange={(e) => setForm({ ...form, evidence: e.target.value })} placeholder="如 POS-xxxx-900" /></Field>
        </div>
      )}
      <Field label="共票标题"><Input value={form.title} onChange={(e) => setForm({ ...form, title: e.target.value })} placeholder="如 郑州项目三人合住 900 元" /></Field>
      {isStaff && (
        <Field label="实际垫款人（原刷卡人，唯一）" hint="员工发起时强制为本人；财务/管理员可代指定">
          <Select value={form.payerId} onChange={(e) => setForm({ ...form, payerId: e.target.value })}>
            {employees.map((e) => <option key={e.id} value={e.id}>{e.name}（{e.department}）</option>)}
          </Select>
        </Field>
      )}

      <div className="card" style={{ boxShadow: 'none', marginBottom: 12 }}>
        <div className="card-head" style={{ padding: '10px 14px' }}>
          <h3 style={{ fontSize: 14 }}>个人份额（按各自已批准公务行程）</h3>
          <div className="flex gap-8 items-center">
            <span className={`small ${sumCents > faceCents ? '' : 'muted'}`} style={sumCents > faceCents ? { color: 'var(--red)', fontWeight: 700 } : undefined}>
              合计 {centsToYuan(sumCents)} / 票面 {centsToYuan(faceCents)}
            </span>
            <Btn size="sm" variant="ghost" onClick={splitEven}>均分票面</Btn>
            <Btn size="sm" variant="ghost" onClick={() => setRows((rs) => [...rs, { empId: '', tripId: '', yuan: '', center: '', trips: [], tripsLoaded: false }])}>+ 加一份</Btn>
          </div>
        </div>
        <div className="card-body" style={{ padding: 12 }}>
          <div style={{ display: 'grid', gap: 10 }}>
            {rows.map((r, i) => (
              <div key={i} className="form-row-3" style={{ marginBottom: 0 }}>
                <Field label={`份额 ${i + 1} · 员工`}>
                  <Select value={r.empId} onChange={(e) => { setRow(i, { empId: e.target.value, tripId: '', trips: [], tripsLoaded: false }); loadTrips(i, e.target.value) }}>
                    <option value="">选择员工…</option>
                    {employees.map((e) => <option key={e.id} value={e.id}>{e.name}（{e.department}）</option>)}
                  </Select>
                </Field>
                <Field label="其已批准行程">
                  <Select value={r.tripId} onChange={(e) => setRow(i, { tripId: e.target.value })}>
                    <option value="">{r.empId ? (r.tripsLoaded ? '选择行程…' : '加载中…') : '先选员工'}</option>
                    {r.trips.map((t) => <option key={t.id} value={t.id}>{t.code} · {t.start_date}~{t.end_date} · {t.purpose.slice(0, 18)}</option>)}
                  </Select>
                </Field>
                <Field label="归属金额（元）/ 成本部门">
                  <div className="flex gap-8">
                    <Input type="number" step="0.01" value={r.yuan} onChange={(e) => setRow(i, { yuan: e.target.value })} style={{ flex: 1 }} />
                    <Input value={r.center} placeholder="成本中心" onChange={(e) => setRow(i, { center: e.target.value })} style={{ flex: 1 }} />
                  </div>
                </Field>
              </div>
            ))}
          </div>
        </div>
      </div>

      {err && <div className="error-box">{err}</div>}
      <div className="flex justify-end gap-8">
        <Btn variant="ghost" onClick={onClose}>取消</Btn>
        <Btn variant="primary" disabled={busy} onClick={submit}>{busy ? '发起中…' : '发起共票'}</Btn>
      </div>
    </Modal>
  )
}

/* ---------------------------------------------------------------- 重分弹窗 */

function ReallocModal({ ticket, onClose, onDone }: { ticket: SharedTicket; onClose: () => void; onDone: () => void }) {
  const toast = useToast()
  const active = (ticket.shares ?? []).filter((s) => ['draft', 'confirmed', 'returned', 'adopted'].includes(s.status))
  const [reason, setReason] = useState('')
  const [amounts, setAmounts] = useState<Record<number, string>>(
    Object.fromEntries(active.map((s) => [s.id, centsToYuan(s.allocated_cents)])),
  )
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const sum = active.reduce((a, s) => a + yuanToCents(amounts[s.id] || '0'), 0)
  const quota = ticket.balance.net_quota_cents

  async function submit() {
    if (reason.trim().length < 2) { setErr('请填写重分原因'); return }
    if (sum > quota) { setErr(`重分合计 ${centsToYuan(sum)} 超过票内净额度 ${centsToYuan(quota)}`); return }
    setBusy(true); setErr('')
    try {
      await api.post(`/api/shared/tickets/${ticket.id}/reallocations`, {
        reason,
        splits: active.map((s) => ({ share_id: s.id, allocated_cents: yuanToCents(amounts[s.id] || '0') })),
      })
      toast.push({ type: 'success', text: '重分申请已提交，受影响的已采用份额需相关人同意、财务批准' })
      onDone(); onClose()
    } catch (e) { setErr((e as Error).message) } finally { setBusy(false) }
  }
  return (
    <Modal open onClose={onClose} title={`发起重分 · ${ticket.code}`} wide>
      <Notice tone="warn">重分不得超过票内净额度（票面 − 已确认退款）；已正式采用/已付的份额改动必须经相关人同意并走调整，不能由一人覆盖他人。</Notice>
      <Field label="重分原因" required><Textarea value={reason} onChange={(e) => setReason(e.target.value)} placeholder="如 C 实际承担 400，A/B 各让 50，三方同意" /></Field>
      <div className="table-wrap">
        <table className="tbl">
          <thead><tr><th>份额归属人</th><th>当前</th><th className="num">新归属（元）</th><th>状态</th></tr></thead>
          <tbody>
            {active.map((s) => (
              <tr key={s.id}>
                <td>{s.employee?.name} <span className="small muted">{s.department}</span></td>
                <td className="num">{fmtMoney(s.allocated_cents)}{s.status === 'adopted' ? `（已认定 ${fmtMoney(s.recognized_cents)}）` : ''}</td>
                <td className="num"><Input type="number" step="0.01" style={{ width: 130, marginLeft: 'auto' }}
                  value={amounts[s.id] ?? ''} onChange={(e) => setAmounts({ ...amounts, [s.id]: e.target.value })} /></td>
                <td><SPill status={s.status} /></td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className={`small mt-8 ${sum > quota ? '' : 'muted'}`} style={sum > quota ? { color: 'var(--red)', fontWeight: 700 } : undefined}>
        新合计 {centsToYuan(sum)} / 净额度 {centsToYuan(quota)}
      </div>
      {err && <div className="error-box">{err}</div>}
      <div className="flex justify-end gap-8 mt-12">
        <Btn variant="ghost" onClick={onClose}>取消</Btn>
        <Btn variant="primary" disabled={busy} onClick={submit}>{busy ? '提交中…' : '提交重分申请'}</Btn>
      </div>
    </Modal>
  )
}

/* ---------------------------------------------------------------- 共票详情 */

function DetailModal({ id, onClose, onChanged }: { id: number; onClose: () => void; onChanged: () => void }) {
  const { user } = useAuth()
  const toast = useToast()
  const { data, loading, reload } = useApi<{ ticket: SharedTicket }>(() => api.get(`/api/shared/tickets/${id}`), [id])
  const [busy, setBusy] = useState(false)
  const [form, setForm] = useState<{ kind: string; share?: SharedShare; repay?: SharedShare; refund?: boolean } | null>(null)
  const [reallocOpen, setReallocOpen] = useState(false)

  const t = data?.ticket
  const role = user!.role
  const isFinance = role === 'finance' || role === 'admin'
  const isCashier = role === 'cashier' || role === 'admin'
  const myShareIds = new Set((t?.shares ?? []).filter((s) => s.employee_id === user!.id).map((s) => s.id))

  async function call(path: string, body: any, ok: string, reloadAfter = true) {
    setBusy(true)
    try {
      await api.post(path, body ?? {})
      toast.push({ type: 'success', text: ok })
      if (reloadAfter) await reload()
      onChanged()
    } catch (e) {
      toast.push({ type: 'error', text: (e as Error).message })
      await reload()
    } finally { setBusy(false) }
  }

  async function payAction(pid: number, action: 'execute' | 'query') {
    setBusy(true)
    try {
      const r = await api.post<{ payment: any }>(`/api/cashier/payments/${pid}/${action}`, {})
      toast.push({ type: r.payment.status === 'succeeded' ? 'success' : 'info', text: `付款单 ${r.payment.code} → ${r.payment.status}` })
      await reload(); onChanged()
    } catch (e) { toast.push({ type: 'error', text: (e as Error).message }) } finally { setBusy(false) }
  }

  if (loading || !t) return <Modal open onClose={onClose} title="共票详情"><Loading /></Modal>

  const shareActionFields = (kind: string, s: SharedShare): FieldDef[] => {
    if (kind === 'adopt') return [
      { key: 'recognized', label: `认定可报金额（元，≤ 归属 ${centsToYuan(s.allocated_cents)}）`, type: 'number', required: true, defaultValue: centsToYuan(s.allocated_cents) },
      { key: 'note', label: '核查意见', type: 'textarea', defaultValue: '跨单核查：行程期间/部门/合规一致' },
    ]
    if (kind === 'edit') return [
      { key: 'amount', label: '新归属金额（元）', type: 'number', required: true, defaultValue: centsToYuan(s.allocated_cents),
        hint: `基于共票版本 v${t.version}；超出票额剩余会被原子拒绝` },
    ]
    if (kind === 'supplement') return [{ key: 'evidence', label: '补证材料说明', type: 'textarea', required: true }]
    return [{ key: 'reason', label: kind === 'withdraw' ? '撤回原因' : '原因', type: 'textarea', required: true }]
  }

  function onShareForm(values: Record<string, string>) {
    if (!form?.share) return
    const s = form.share
    const k = form.kind
    if (k === 'adopt') return call(`/api/shared/shares/${s.id}/adopt`, { recognized_cents: yuanToCents(values.recognized), note: values.note }, '份额已采用并写入费用/清算台账').then(() => setForm(null))
    if (k === 'edit') return call(`/api/shared/shares/${s.id}/edit`, { allocated_cents: yuanToCents(values.amount), expected_version: t!.version }, '归属已更新').then(() => setForm(null))
    if (k === 'supplement') return call(`/api/shared/shares/${s.id}/supplement`, { evidence: values.evidence }, '补证已提交，份额重新待确认').then(() => setForm(null))
    if (k === 'return') return call(`/api/shared/shares/${s.id}/return`, { reason: values.reason }, '已退回员工补证').then(() => setForm(null))
    if (k === 'reject') return call(`/api/shared/shares/${s.id}/reject`, { reason: values.reason }, '份额已驳回（该部分由员工自行负担）').then(() => setForm(null))
    if (k === 'withdraw') return call(`/api/shared/shares/${s.id}/withdraw`, { note: values.reason }, '份额已撤回，票额已释放').then(() => setForm(null))
  }

  function repayFields(): FieldDef[] {
    return [
      { key: 'amount', label: '实际转账金额（元）', type: 'number', required: true, defaultValue: '100.00' },
      { key: 'ref', label: '银行/转账回执号', required: true },
      { key: 'script', label: '模拟渠道', type: 'select', defaultValue: 'normal', options: [
        { value: 'normal', label: '正常（财务核验即确认）' },
        { value: 'unknown_then_ok', label: '回执未知（需两次渠道查询到账）' }] },
      { key: 'note', label: '备注', type: 'textarea' },
    ]
  }
  function onRepay(values: Record<string, string>) {
    return call(`/api/shared/tickets/${t!.id}/repayments`, {
      amount_cents: yuanToCents(values.amount), receipt_ref: values.ref, note: values.note, sim_script: values.script,
    }, '同事已偿凭证已登记（未确认前不改变收款人）').then(() => setForm(null))
  }

  function refundFields(): FieldDef[] {
    return [
      { key: 'amount', label: '退款金额（元，≤ 票面剩余可退）', type: 'number', required: true, defaultValue: '300.00' },
      { key: 'reason', label: '退款原因', type: 'textarea', required: true, defaultValue: '酒店减免/退一晚房费' },
      { key: 'ref', label: '退款凭证号' },
      { key: 'script', label: '模拟渠道', type: 'select', defaultValue: 'normal', options: [
        { value: 'normal', label: '正常原路退回' }, { value: 'unknown_then_ok', label: '未知→查询到账' }] },
    ]
  }
  function onRefund(values: Record<string, string>) {
    return call(`/api/shared/tickets/${t!.id}/refunds`, {
      amount_cents: yuanToCents(values.amount), reason: values.reason, receipt_ref: values.ref, sim_script: values.script,
    }, '退款单已创建（通道付款单在出纳工作台执行，收款人强制为原刷卡人）').then(() => setForm(null))
  }

  const pendingRa = (t.reallocations ?? []).filter((r) => r.status === 'pending_consent')

  return (
    <Modal open onClose={onClose} title={`共票详情 · ${t.code}`} wide>
      <div style={{ display: 'grid', gap: 14 }}>
        {/* 头部事实 */}
        <div className="flex items-start gap-12 flex-wrap">
          <div className="grow" style={{ minWidth: 320 }}>
            <div className="flex items-center gap-8 flex-wrap">
              <h3 style={{ fontSize: 17 }}>{t.title}</h3>
              <SPill status={t.status} />
              <span className="pill pill-purple">协议：分部占用</span>
              <span className="small muted">版本 v{t.version}</span>
            </div>
            <dl className="kv-grid mt-8">
              <div className="kv"><dt>原票</dt><dd className="mono">{t.receipt?.receipt_no}（{t.receipt?.issuer}）· 票面 {fmtMoney(t.face_cents)}</dd></div>
              <div className="kv"><dt>服务期间</dt><dd>{fmtDateTime(t.service_start)?.slice(0, 10)} ~ {fmtDateTime(t.service_end)?.slice(0, 10)}</dd></div>
              <div className="kv"><dt>实际垫款人（唯一）</dt><dd>{t.payer?.name} · {t.payer?.department}</dd></div>
              <div className="kv"><dt>实付凭证</dt><dd className="mono">{t.payment_evidence_ref || '—'} · 实付 {fmtMoney(t.paid_cents)}</dd></div>
              <div className="kv" style={{ gridColumn: '1 / -1' }}><dt>垫款账户</dt><dd className="small">{t.payer_account_label}</dd></div>
              <div className="kv"><dt>垫付核查</dt><dd><SPill status={t.advance_status === 'verified' ? 'verified' : t.advance_status === 'disputed' ? 'disputed' : 'open'} text={t.advance_status === 'verified' ? '财务已核查通过' : t.advance_status === 'disputed' ? '有异议' : '待财务核查'} /></dd></div>
            </dl>
            {isFinance && t.advance_status !== 'verified' && (
              <div className="flex gap-8 mt-8">
                <Btn size="sm" variant="success" disabled={busy} onClick={() => call(`/api/shared/tickets/${t.id}/verify-advance`, { verified: true, note: 'POS/扣款凭证与票面、垫款人一致' }, '垫付事实核查通过')}>核查通过</Btn>
                <Btn size="sm" variant="danger" disabled={busy} onClick={() => call(`/api/shared/tickets/${t.id}/verify-advance`, { verified: false, note: '垫款凭证存疑' }, '已标记异议')}>标记异议</Btn>
              </div>
            )}
          </div>
        </div>

        <Card title="票面已用余额（票额守恒）" className="mb-0"><BalanceBar t={t} /></Card>

        {/* 份额 */}
        <Card title={`个人份额与确认（${t.shares?.length ?? 0} 份，各绑本人已批准行程）`} className="mb-0"
          extra={t.shares?.some((s) => myShareIds.has(s.id) || isFinance) ? (
            <Btn size="sm" variant="ghost" onClick={() => setReallocOpen(true)}>发起重分</Btn>
          ) : undefined}>
          <div style={{ display: 'grid', gap: 10 }}>
            {(t.shares ?? []).map((s) => {
              const mine = s.employee_id === user!.id
              return (
                <div key={s.id} className="card" style={{ boxShadow: 'none', marginBottom: 0, borderColor: s.status === 'adopted' ? '#a7f3d0' : undefined }}>
                  <div className="card-body" style={{ padding: 12 }}>
                    <div className="flex items-start gap-12 flex-wrap">
                      <div className="grow" style={{ minWidth: 280 }}>
                        <div className="flex items-center gap-8 flex-wrap">
                          <b>#{s.seq} {s.employee?.name}</b>
                          <span className="small muted">{s.department} / {s.cost_center}</span>
                          <SPill status={s.status} />
                          {s.return_count > 0 && <span className="pill pill-orange">补证 {s.return_count} 次</span>}
                        </div>
                        <div className="small mt-8">
                          行程 <Link to="/trips">{s.trip?.code}</Link>（{s.trip?.start_date}~{s.trip?.end_date}，{s.trip?.status}）：{s.trip?.purpose}
                        </div>
                        <div className="small mt-8">
                          归属份额 <b>{fmtMoney(s.allocated_cents)}</b>
                          {s.recognized_cents !== null && <> · 财务认定 <b style={{ color: 'var(--green)' }}>{fmtMoney(s.recognized_cents)}</b></>}
                          {s.confirmed_at && <> · 确认于 {fmtDateTime(s.confirmed_at)}</>}
                          {s.verified_at && <> · 采用于 {fmtDateTime(s.verified_at)}（{s.verified_by ? '' : ''}）</>}
                        </div>
                        {s.verify_note && <div className="small muted mt-8">核查意见：{s.verify_note}</div>}
                        {s.returned_reason && <Notice tone="warn" style={{ margin: '8px 0 0' }}>退回原因：{s.returned_reason}</Notice>}
                        {s.supplement_evidence && <Notice tone="success" style={{ margin: '8px 0 0' }}>补证：{s.supplement_evidence}</Notice>}
                        {s.withdraw_reason && <Notice tone="info" style={{ margin: '8px 0 0' }}>撤回：{s.withdraw_reason}（{fmtDateTime(s.withdrawn_at)}）</Notice>}
                        {s.repayments && s.repayments.length > 0 && (
                          <div className="mt-8" style={{ display: 'grid', gap: 4 }}>
                            {s.repayments.map((r) => (
                              <div key={r.id} className="small flex items-center gap-8 flex-wrap">
                                <RepayPill status={r.status} />
                                <span className="mono">{r.code}</span>
                                <span>{r.from_user?.name} → {r.to_user?.name}：<b>{fmtMoney(r.amount_cents)}</b></span>
                                <span className="muted">回执 {r.receipt_ref || '—'}</span>
                              </div>
                            ))}
                          </div>
                        )}
                      </div>
                      <div className="flex flex-col gap-8" style={{ minWidth: 150 }}>
                        {mine && ['draft', 'confirmed', 'returned'].includes(s.status) && (
                          <>
                            {s.status === 'draft' && <Btn size="sm" variant="primary" disabled={busy} onClick={() => call(`/api/shared/shares/${s.id}/confirm`, { note: '本人确认份额归属与行程' }, '份额已确认，开始占用票额')}>确认份额</Btn>}
                            {s.status === 'returned' && <Btn size="sm" variant="warn" disabled={busy} onClick={() => setForm({ kind: 'supplement', share: s })}>补充材料</Btn>}
                            <Btn size="sm" variant="ghost" disabled={busy} onClick={() => setForm({ kind: 'edit', share: s })}>编辑归属</Btn>
                            <Btn size="sm" variant="danger" disabled={busy} onClick={() => setForm({ kind: 'withdraw', share: s })}>撤回份额</Btn>
                          </>
                        )}
                        {isFinance && s.status === 'confirmed' && (
                          <>
                            <Btn size="sm" variant="success" disabled={busy} onClick={() => setForm({ kind: 'adopt', share: s })}>跨单核查采用</Btn>
                            <Btn size="sm" variant="warn" disabled={busy} onClick={() => setForm({ kind: 'return', share: s })}>退回补证</Btn>
                            <Btn size="sm" variant="danger" disabled={busy} onClick={() => setForm({ kind: 'reject', share: s })}>驳回/私人负担</Btn>
                          </>
                        )}
                        {mine && (
                          <Btn size="sm" variant="ghost" disabled={busy} onClick={() => setForm({ kind: 'repay', share: s })}>登记我转给垫款人的凭证</Btn>
                        )}
                      </div>
                    </div>
                  </div>
                </div>
              )
            })}
          </div>
        </Card>

        {/* 同事已偿链 */}
        <Card title="员工间已偿事实链（与公司付款分别留链；未确认不改收款人）" className="mb-0">
          <div className="flex justify-end mb-8">
            {myShareIds.size > 0 && <Btn size="sm" variant="primary" disabled={busy} onClick={() => setForm({ kind: 'repay' })}>登记同事转账回执</Btn>}
          </div>
          {(t.colleague_repayments ?? []).length === 0 ? <Empty text="暂无同事间转账事实" /> : (
            <div className="table-wrap">
              <table className="tbl">
                <thead><tr><th>凭证号</th><th>转账</th><th className="num">金额</th><th>回执</th><th>状态/流水</th><th>核验操作</th></tr></thead>
                <tbody>
                  {t.colleague_repayments!.map((r: ColleagueRepayment) => (
                    <tr key={r.id}>
                      <td className="mono small">{r.code}</td>
                      <td className="small">{r.from_user?.name} → {r.to_user?.name}</td>
                      <td className="num"><b>{fmtMoney(r.amount_cents)}</b></td>
                      <td className="mono small">{r.receipt_ref || '—'}</td>
                      <td><RepayPill status={r.status} /><div className="small muted">{r.gateway_ref || (r.verified_at ? fmtDateTime(r.verified_at) : '')}</div></td>
                      <td className="nowrap">
                        {isFinance && r.status === 'submitted' && (
                          <Btn size="sm" variant="success" disabled={busy} onClick={() => call(`/api/shared/repayments/${r.id}/verify`, { confirmed: true, note: '财务核验转账事实属实' }, '已确认：该金额进入实际应收分配')}>核验确认</Btn>
                        )}
                        {isFinance && r.status === 'submitted' && (
                          <Btn size="sm" variant="danger" disabled={busy} onClick={() => call(`/api/shared/repayments/${r.id}/verify`, { confirmed: false, note: '回执与流水不符' }, '已驳回')}>驳回</Btn>
                        )}
                        {(isFinance || isCashier) && ['submitted', 'unknown'].includes(r.status) && (
                          <Btn size="sm" variant="warn" disabled={busy} onClick={() => call(`/api/shared/repayments/${r.id}/query`, {}, '渠道查询完成')}>查询渠道</Btn>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Card>

        {/* 退款链 */}
        <Card title="退款链（只退给原刷卡人）" className="mb-0"
          extra={(user!.id === t.payer_user_id || isFinance) && <Btn size="sm" variant="warn" disabled={busy} onClick={() => setForm({ kind: 'refund' })}>发起退款</Btn>}>
          {(t.refunds ?? []).length === 0 ? <Empty text="暂无退款" /> : (
            <div className="table-wrap">
              <table className="tbl">
                <thead><tr><th>退款单</th><th className="num">金额</th><th>原因</th><th>退款收款人（强制）</th><th>状态/通道单</th><th>出纳操作</th></tr></thead>
                <tbody>
                  {(t.refunds ?? []).map((r: SharedRefund) => (
                    <tr key={r.id}>
                      <td className="mono small">{r.code}<div className="small muted">{r.receipt_ref}</div></td>
                      <td className="num"><b>{fmtMoney(r.amount_cents)}</b></td>
                      <td className="small" style={{ maxWidth: 200 }}>{r.reason}</td>
                      <td>{r.refund_to_user?.name} <span className="pill pill-teal">原刷卡人</span></td>
                      <td><SPill status={r.status} />{r.payment && <div className="small muted mono">{r.payment.code} · {r.payment.status}</div>}</td>
                      <td className="nowrap">
                        {isCashier && r.payment && r.payment.status === 'pending' && <Btn size="sm" variant="success" disabled={busy} onClick={() => payAction(r.payment!.id, 'execute')}>执行退款</Btn>}
                        {isCashier && r.payment && r.payment.status === 'unknown' && <Btn size="sm" variant="warn" disabled={busy} onClick={() => payAction(r.payment!.id, 'query')}>查询</Btn>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Card>

        {/* 重分 */}
        <Card title="重分申请与相关人同意（已采用部分改动必须同意+财务批准，已付走调整）" className="mb-0">
          {(t.reallocations ?? []).length === 0 ? <Empty text="暂无重分申请；C 要求改 400 一类场景在此发起" /> : (
            <div style={{ display: 'grid', gap: 10 }}>
              {t.reallocations!.map((ra: SharedReallocation) => (
                <div key={ra.id} className="card" style={{ boxShadow: 'none', marginBottom: 0 }}>
                  <div className="card-body" style={{ padding: 12 }}>
                    <div className="flex items-center gap-8 flex-wrap">
                      <b className="mono small">{ra.code}</b>
                      <SPill status={ra.status} />
                      <span className="small muted">发起人 {ra.requested_by_user?.name} · {fmtDateTime(ra.created_at)}</span>
                    </div>
                    <div className="small mt-8">{ra.reason}</div>
                    <div className="small mt-8">新拆分：{ra.payload.map((p) => {
                      const sh = t.shares?.find((s) => s.id === p.share_id)
                      return `${sh?.employee?.name ?? `#${p.share_id}`} ${centsToYuan(p.allocated_cents)}`
                    }).join(' / ')}</div>
                    <div className="small mt-8 flex gap-8 flex-wrap">
                      {ra.consents?.map((c) => (
                        <span key={c.id} className={`pill pill-${c.decision === 'consent' ? 'green' : 'red'}`}>
                          {c.user?.name}：{c.decision === 'consent' ? '同意' : '拒绝'}
                        </span>
                      ))}
                    </div>
                    {ra.status === 'pending_consent' && (
                      <div className="flex gap-8 mt-12 flex-wrap">
                        {t.shares?.some((s) => s.employee_id === user!.id && s.status === 'adopted'
                          && ra.payload.some((p) => p.share_id === s.id && p.allocated_cents !== s.allocated_cents)) && (
                          <>
                            <Btn size="sm" variant="success" disabled={busy} onClick={() => call(`/api/shared/reallocations/${ra.id}/consent`, { decision: 'consent' }, '你已同意重分')}>我同意重分</Btn>
                            <Btn size="sm" variant="danger" disabled={busy} onClick={() => call(`/api/shared/reallocations/${ra.id}/consent`, { decision: 'reject', note: '不同意覆盖已采用份额' }, '你已拒绝重分，申请终止')}>我拒绝</Btn>
                          </>
                        )}
                        {isFinance && (
                          <>
                            <Btn size="sm" variant="success" disabled={busy} onClick={() => call(`/api/shared/reallocations/${ra.id}/decide`, { approve: true, note: '同意齐全，批准重分' }, '重分已批准，新拆分与调整链已落账')}>财务批准重分</Btn>
                            <Btn size="sm" variant="danger" disabled={busy} onClick={() => call(`/api/shared/reallocations/${ra.id}/decide`, { approve: false, note: '不同意重分' }, '重分已驳回')}>驳回</Btn>
                          </>
                        )}
                      </div>
                    )}
                    {ra.decision_note && <div className="small muted mt-8">决定：{ra.decided_by_name} · {ra.decision_note}</div>}
                  </div>
                </div>
              ))}
            </div>
          )}
        </Card>

        {/* 调整 + 公司付款 + 结算 */}
        <Card title="已付调整与公司实际付款（收款人由真实垫付+已确认已偿决定）" className="mb-0">
          {(t.adjustments ?? []).length > 0 && (
            <div className="mb-12">
              <div className="field-label mb-8">共票调整链</div>
              <div className="table-wrap">
                <table className="tbl">
                  <thead><tr><th>调整单</th><th>归属人</th><th className="num">差额</th><th>原因</th><th>状态</th></tr></thead>
                  <tbody>
                    {(t.adjustments ?? []).map((a) => (
                      <tr key={a.id}>
                        <td className="mono small">{a.code}</td>
                        <td className="small">{a.employee?.name}</td>
                        <td className="num" style={{ color: a.delta_cents < 0 ? 'var(--red)' : 'var(--green)' }}>{a.delta_yuan}</td>
                        <td className="small" style={{ maxWidth: 260 }}>{a.reason}</td>
                        <td><SPill status={a.status} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
          <div className="table-wrap">
            <table className="tbl">
              <thead><tr><th>付款单号</th><th>类型</th><th>收款人</th><th className="num">金额</th><th>状态/流水</th><th>出纳操作</th></tr></thead>
              <tbody>
                {(t.payments ?? []).filter((p) => p.kind === 'shared_reimbursement').map((p) => (
                  <tr key={p.id}>
                    <td className="mono small">{p.code}</td>
                    <td className="small">{PAYMENT_KIND_LABEL[p.kind] || p.kind}</td>
                    <td>{p.employee_name}</td>
                    <td className="num"><b>{fmtMoney(p.amount_cents)}</b></td>
                    <td><SPill status={p.status} />{p.gateway_ref && <div className="small muted mono">{p.gateway_ref}</div>}</td>
                    <td className="nowrap">
                      {isCashier && p.status === 'pending' && <Btn size="sm" variant="success" disabled={busy} onClick={() => payAction(p.id, 'execute')}>执行付款</Btn>}
                      {isCashier && p.status === 'unknown' && <Btn size="sm" variant="warn" disabled={busy} onClick={() => payAction(p.id, 'query')}>查询渠道</Btn>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {t.plan && (
            <Notice tone="info" style={{ marginTop: 12 }}>
              实际应收计划：已采用合计 <b>{fmtMoney(t.plan.recognized_total_cents)}</b> − 已确认同事已偿 <b>{fmtMoney(t.plan.confirmed_repayment_total_cents)}</b>
              {t.plan.loan_offset_cents ? <> − 本人基础借款净额抵扣 <b>{fmtMoney(t.plan.loan_offset_cents)}</b></> : null}；
              公司已实付 <b>{fmtMoney(t.plan.company_paid_total_cents)}</b>。
              收款人明细：{t.plan.payees.map((p) => `${p.name} ${fmtMoney(p.due_cents)}（已付 ${fmtMoney(p.paid_cents ?? 0)}）`).join('；')}
            </Notice>
          )}
          {isFinance && (
            <div className="flex gap-8 mt-12 flex-wrap">
              <Btn variant="primary" disabled={busy} onClick={() => call(`/api/shared/tickets/${t.id}/settle`, {}, '结算指令已按应收计划生成/补足（差额幂等）')}>生成/补足结算付款</Btn>
              <Btn variant="success" disabled={busy} onClick={() => call(`/api/shared/tickets/${t.id}/complete`, {}, '整票已完成')}>整票完成闸门</Btn>
            </div>
          )}
          {t.completion && !t.completion.can_complete && (
            <div className="mt-8">
              {t.completion.blockers.map((b, i) => <div key={i} className="checkline"><span className="mark">⛔</span><span className="small">{b.message}</span></div>)}
              <div className="small muted mt-8">一人份额/单据完成不等于整票其余份额完成；以上闸门实时计算。</div>
            </div>
          )}
        </Card>
      </div>

      {/* 动态表单弹窗 */}
      {form && form.kind !== 'repay' && form.kind !== 'refund' && form.share && (
        <FormModal title={
          form.kind === 'adopt' ? `财务采用份额 · ${form.share.employee?.name}`
            : form.kind === 'edit' ? `编辑归属 · ${form.share.employee?.name}`
            : form.kind === 'supplement' ? `补充材料 · ${form.share.employee?.name}`
            : form.kind === 'withdraw' ? `撤回份额 · ${form.share.employee?.name}`
            : form.kind === 'return' ? `退回补证 · ${form.share.employee?.name}`
            : `驳回份额 · ${form.share.employee?.name}`}
          fields={shareActionFields(form.kind, form.share)} busy={busy}
          onSubmit={onShareForm} onClose={() => setForm(null)} />
      )}
      {form?.kind === 'repay' && (
        <FormModal title="登记同事转给原刷卡人的凭证" fields={repayFields()} busy={busy} onSubmit={onRepay} onClose={() => setForm(null)} />
      )}
      {form?.kind === 'refund' && (
        <FormModal title={`发起退款 · 收款人强制为原刷卡人 ${t.payer?.name}`} fields={refundFields()} busy={busy} onSubmit={onRefund} onClose={() => setForm(null)} />
      )}
      {reallocOpen && <ReallocModal ticket={t} onClose={() => setReallocOpen(false)} onDone={reload} />}
    </Modal>
  )
}

/* ---------------------------------------------------------------- 财务队列 / 应收总览 */

function QueueTab({ onOpen }: { onOpen: (id: number) => void }) {
  const q = useApi(() => api.get<{ tickets: SharedTicket[] }>('/api/shared/queue'), [])
  if (q.loading) return <Loading />
  const tickets = q.data?.tickets ?? []
  if (tickets.length === 0) return <Empty text="共票队列空闲" />
  return (
    <div className="grid" style={{ gap: 12 }}>
      {tickets.map((t) => (
        <Card key={t.id} className="mb-0">
          <div className="flex items-center gap-12 flex-wrap">
            <div className="grow" style={{ minWidth: 280 }}>
              <div className="flex items-center gap-8 flex-wrap">
                <b className="mono small">{t.code}</b><span>{t.title}</span><SPill status={t.status} />
                {(t.action_flags ?? []).map((f) => (
                  <span key={f} className="pill pill-orange">{{
                    advance_verify: '待垫付核查', share_adopt: '有待采用份额', repayment_verify: '有待核已偿', realloc_decide: '有待批重分',
                  }[f] ?? f}</span>
                ))}
              </div>
              <div className="small muted mt-8">原票 {t.receipt?.receipt_no ?? t.receipt_id} · 票面 {fmtMoney(t.face_cents)} · 垫款人 {t.payer?.name} ·
                已采用 {fmtMoney(t.balance?.adopted_recognized_cents ?? 0)} · 剩余 {fmtMoney(t.balance?.remaining_cents ?? 0)}</div>
            </div>
            <Btn size="sm" variant="primary" onClick={() => onOpen(t.id)}>跨单核查/处理</Btn>
          </div>
        </Card>
      ))}
    </div>
  )
}

function ReceivablesTab() {
  const r = useApi(() => api.get<{ items: ReceivableItem[] }>('/api/shared/receivables'), [])
  if (r.loading) return <Loading />
  const items = r.data?.items ?? []
  if (items.length === 0) return <Empty text="暂无实际应收记录" />
  return (
    <Card title="实际应收查询（按真实垫付 + 财务确认的同事已偿计算，不按费用分摊人直接发钱）">
      <div className="table-wrap">
        <table className="tbl">
          <thead><tr><th>共票单</th><th>原票</th><th>收款人</th><th>角色</th><th className="num">最终应收</th><th className="num">已付</th><th className="num">待付差额</th><th>票状态</th></tr></thead>
          <tbody>
            {items.map((i) => (
              <tr key={`${i.ticket_id}-${i.payee_user_id}`}>
                <td className="mono small">{i.ticket_code}<div className="small muted">{i.title}</div></td>
                <td className="small mono">{i.receipt_no}</td>
                <td><b>{i.payee_name}</b></td>
                <td><span className={`pill pill-${i.role_kind === 'card_payer' ? 'blue' : 'purple'}`}>{i.role_kind === 'card_payer' ? '原刷卡垫款人' : '已偿同事'}</span></td>
                <td className="num"><b>{fmtMoney(i.due_cents)}</b>{i.loan_offset_cents > 0 && <div className="small muted">含借款抵扣 {fmtMoney(i.loan_offset_cents)}</div>}</td>
                <td className="num" style={{ color: 'var(--green)' }}>{fmtMoney(i.paid_cents)}</td>
                <td className="num" style={i.pending_cents > 0 ? { color: 'var(--orange)', fontWeight: 700 } : undefined}>{fmtMoney(i.pending_cents)}</td>
                <td><SPill status={i.ticket_status} /></td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Card>
  )
}

/* ---------------------------------------------------------------- 页面 */

export default function SharedPage() {
  const { user } = useAuth()
  const toast = useToast()
  const isFinance = user!.role === 'finance' || user!.role === 'admin'
  const [tab, setTab] = useState('tickets')
  const [createOpen, setCreateOpen] = useState(false)
  const [openId, setOpenId] = useState<number | null>(null)
  const tickets = useApi(() => api.get<{ tickets: SharedTicket[] }>('/api/shared/tickets'), [])

  const list = tickets.data?.tickets ?? []
  const totalFace = list.reduce((s, t) => s + t.face_cents, 0)
  const totalAdopted = list.reduce((s, t) => s + (t.balance?.adopted_recognized_cents ?? 0), 0)
  const openCount = list.filter((t) => t.status !== 'completed' && t.status !== 'cancelled').length

  return (
    <div>
      <div className="doc-banner">
        <div style={{ fontSize: 34 }}>👥</div>
        <div className="grow">
          <h2>多人共票与代垫办理 · 分部占用协议</h2>
          <p>一张原票、一份票面、一份实付凭证、一位实际垫款人；费用按各人已批准行程形成份额。已确认份额先占票额，剩余票额跨单维护、并发原子守卫；公司只按真实垫付与经确认的同事已偿付款，退款只退原刷卡人。</p>
        </div>
        <Btn variant="success" onClick={() => setCreateOpen(true)}>＋ 发起共票</Btn>
      </div>

      <div className="stat-grid">
        <div className="stat-card accent-blue"><div className="label">共票单</div><div className="value">{list.length}</div><div className="sub">{openCount} 张进行中</div></div>
        <div className="stat-card accent-purple"><div className="label">票面总额</div><div className="value">{centsToYuan(totalFace)}</div><div className="sub">整数分记账</div></div>
        <div className="stat-card accent-green"><div className="label">已正式采用</div><div className="value">{centsToYuan(totalAdopted)}</div><div className="sub">财务跨单核查后</div></div>
        <div className="stat-card accent-orange"><div className="label">必演剧本</div><div className="value">5</div><div className="sub"><Link to="/demo">演示剧本中心一键执行</Link></div></div>
      </div>

      <Card>
        <Tabs active={tab} onChange={setTab} tabs={[
          { key: 'tickets', label: '共票单列表', count: list.length },
          { key: 'receivables', label: '实际应收查询' },
          ...(isFinance ? [{ key: 'queue', label: '财务跨单核查队列' }] : []),
        ]} />
        {tab === 'tickets' && (tickets.loading ? <Loading /> : list.length === 0 ? <Empty text="还没有共票单，点击右上角「发起共票」" /> : (
          <div className="table-wrap">
            <table className="tbl">
              <thead><tr><th>共票单号</th><th>标题/原票</th><th>垫款人</th><th>份额进度</th><th className="num">票面/已用/剩余</th><th>状态</th><th>操作</th></tr></thead>
              <tbody>
                {list.map((t) => {
                  return (
                    <tr key={t.id} className="clickable" onClick={() => setOpenId(t.id)}>
                      <td className="mono small">{t.code}<div className="small muted">v{t.version} · {t.share_count ?? 0} 份</div></td>
                      <td>{t.title}<div className="small muted mono">{t.receipt?.receipt_no ?? ''}</div></td>
                      <td>{t.payer?.name}</td>
                      <td className="small">{t.balance ? `采用 ${fmtMoney(t.balance.adopted_recognized_cents)} / 归属 ${fmtMoney(t.balance.allocated_active_cents)}` : '—'}</td>
                      <td className="num small">
                        {fmtMoney(t.face_cents)}<br />
                        <span style={{ color: 'var(--green)' }}>已用 {fmtMoney(t.balance?.adopted_recognized_cents ?? 0)}</span>
                        {' / '}<span style={{ color: t.balance?.remaining_cents ? 'var(--orange)' : 'var(--muted)' }}>余 {fmtMoney(t.balance?.remaining_cents ?? 0)}</span>
                      </td>
                      <td><SPill status={t.status} /></td>
                      <td className="nowrap" onClick={(e) => e.stopPropagation()}>
                        <Btn size="sm" variant="primary" onClick={() => setOpenId(t.id)}>打开办理</Btn>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        ))}
        {tab === 'receivables' && <ReceivablesTab />}
        {tab === 'queue' && isFinance && <QueueTab onOpen={(id) => setOpenId(id)} />}
      </Card>

      <Notice tone="info">
        流程位置：发起共票（员工）→ 各人确认归属（可编辑/撤回）→ 财务核查垫付与跨单采用 → 登记/核验同事已偿 →
        财务按应收计划结算、出纳执行付款 → 退款原路退回 → 重分需相关人同意并走调整 → 整票闸门完成。
        五个必演场景可在 <Link to="/demo">演示剧本中心</Link> 一键真实执行；本页所有操作均调用真实后端规则。
      </Notice>

      {createOpen && <CreateSharedModal onClose={() => setCreateOpen(false)} onCreated={(t) => {
        setCreateOpen(false); tickets.reload(); setOpenId(t.id)
        toast.push({ type: 'success', text: '共票已创建，可在详情中继续确认与核查' })
      }} />}
      {openId !== null && <DetailModal id={openId} onClose={() => setOpenId(null)} onChanged={tickets.reload} />}
    </div>
  )
}
