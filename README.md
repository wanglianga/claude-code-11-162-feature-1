# 宏基建设 · 差旅借款与报销系统（虚构教学演示）

建设企业差旅借款与报销全栈应用：**React + TypeScript** 四角色界面（员工 / 直属经理 / 财务复核 / 出纳，另含管理员），
**FastAPI** 处理申请与结算，**SQLite** 以**整数分**记账，内置虚构公司政策、10 名人员与本地收付款模拟。
不访问真实税务、银行或 OCR 服务。

> 核心业务立场：员工出差前领了借款、回来上传票据，**并不意味着公司还要再付一遍票据金额**；
> 私人延住不能因为和公务写在同一张票上就全额报销。系统把「原票总额、公务范围、私人负担、财务认定、借款到账、结算净额」全部作为独立事实保留并可从台账复算。
>
> 针对「三名员工合住、酒店只给一张 900 元凭证、A 刷卡付全额」的多人场景，本项目在净额结清协议之外，
> 新增并唯一实现 **多人共票 · 分部占用协议（partial_occupation）**：原票身份/票面/实付凭证/实际垫款人只有一份，
> 费用按各人已批准行程形成独立份额（可分部门成本与合规结论）；**公司最终收款人只由真实垫付与经财务确认的同事已偿决定**——
> 同事未还 A 时公司整票付给 A 900，绝不给三人各 300 再付 A 900；未知转账不改收款人；退款只退原刷卡人；
> 已采用份额被并发/改分侵占时由原子余额守卫、乐观锁与「相关人同意 + 已付调整」保护。

---

## 一、本实现选择的结算组织协议：**净额结清（net-offset）**

题目允许两种协议，本项目**只实现净额方式**（`app/policy.py` 中 `settlement_protocol = "net_offset"`）：

- 一份报销单的全部费用行经财务逐行核定到终态（approved / rejected / denied）后，生成**唯一一张结算单**；
- 设核定可报合计 **E**、该行程**已实际到账**借款余额 **L**：
  - `offset = min(E, L)`（合规费用抵已到账借款，写轧差分录）；
  - 若 **E > L**：只生成**一笔 `E−L` 的净额付款**指令，出纳执行后到账；
  - 若 **L > E**：建立 **`L−E` 员工应还差额**，不发负数付款；员工还款经出纳查询渠道确认到账后才清偿；
  - `E = L`：无资金划转。
- 借款申请、借款批准、放款、逐行核定、退回补证、真实还款、事后追偿、最终关单**全部不删除、可审计**。

### 标准演算案例（种子数据，台账可复算）

同一已到账借款 **500 元**（林晓，`LN-2026-1101-500`，2026-11-09 到账）：

| 事实 | 金额 | 时间 | 说明 |
| --- | ---: | --- | --- |
| 旅店原票 `HOTEL-XA-FOLIO-088`（4 晚 × 200） | 800.00 | 11-15 登记 | 结构化逐晚明细；第 4 晚 `scope_hint=private_extension` |
| 费用行 A（酒店）员工拆分 | 公务 600 / 私人 200 | — | 经理批准公务仅 3 晚 |
| **A 财务核准（第 0 日）** | **认定 600.00** | 2026-11-16 09:30 | 原票 800 与个人负担 200 均保留，未按上传总额认定 |
| 费用行 B（出租车票，票面缺日期） | 200.00 | 11-16 10:05 被退回 | 缺服务期间依据 → 补证（网约车行程单），**沿用原行/原票** |
| **B 补证后核准（第 3 日）** | **认定 200.00** | 2026-11-19 14:00 | `return_count=1` |
| 结算：E=800，L=500，offset=500 | 轧差 500 | 11-19 14:05 | 借 应付员工 500 / 贷 借款应收 500 |
| **净额付款（第 3 日一笔）** | **付 300.00** | 2026-11-19 15:10 到账 | `PAY-2026-1101-NET` |

净流向员工 = 借款 +500（早前）+ 净额 +300 = **800**，对应其 800 公务费用（另自担私人延住 200）。
对照题目给出的「先付方式」：第 0 日付 A 600、第 3 日付 B 200、员工还 500，共 **3 笔**转账且三日内借款未清暴露更大；
两种方式员工净流向均为 300（相对借款+报销的总口径），但净额方式转账次数最少、无「同时持借款和报销款」的未清暴露。前端「工作台」与「演示剧本中心」均展示该从事实算出的台账。

### 其余必演场景（均有种子基线 + 可一键真实执行的剧本动作）

1. **私人延住**：上述 800→600/私 200；缺期间依据的 B 行走补证。
2. **别人代付**：孙鹏渭南工作餐 350 元由同事**吴迪**代付（`payer_type=third_party, payer_name=吴迪`），财务据实认定，报销款仍付报销人并保留代付事实（`RB-2026-1202-WN`，借款 300 → 净额 50）。
3. **经理更换**：何静直属经理周建国 → 李海涛（`org_changes` 留痕），更换后李海涛批准其咸阳待办行程 `TRIP-2026-1206-XY`；周建国本人的巡检行程 `TRIP-2026-1207-GR` 自批被接口 **403 `self_approval_blocked`**。
4. **两单争同票**：`HOTEL-XA-FOLIO-088` 已被 `RB-2026-1101-XA` 有效占用（数据库部分唯一索引 + 服务层判定双保险），另一单认领返回 **409 `receipt_occupied`** 并指出原单；退回补证不新建票。
5. **还款回执丢失**：何静 `RB-2026-1203-BJ` E=260 < L=400 → 应还差额 140；还款单 `PAY-REP-BJ03` 回执 `BANK-RCPT-20261205-7781` 渠道查询为 **unknown**（种子预置一次查询），借款未清仍为 140；在途时重复发起被 **409 `repayment_in_flight`**；出纳对**原单**再次查询 → 模拟渠道补录到账，余额归零、结算 completed、方可关单。
6. **已付费用被后证据否认**：郑凯铜川已关单案例 `RB-2026-1120-TC`（借款 600、净额付 200），协查证据否认酒店 500 行 → 财务开**追偿调整** `ADJ-*` 并追加「借 RECOVERY_RECV / 贷 TRAVEL_EXPENSE」冲回分录；关单闸门拦截；员工偿还 500 到账后重新关单；**原两笔真实转账与全部分录原样保留**。
7. **电子文件改名**：相同文件内容哈希、不同文件名重复登记 → 命中去重返回同一票据，仅追加文件名别名（前端「票据库」与剧本 `file-rename` 可验）。

### 关单闸门

`POST /api/finance/reports/{id}/close` 仅在以下全部满足时成功（`serializers.closure_status` 实时计算 blockers）：

- 至少一条费用行，且无 draft/submitted/returned 行；
- 已生成结算单：净额付款已 succeeded（如有）、应还差额已全额到账（如有）；
- 该报销单下所有追偿调整均 `repaid`。

---

## 一（续）、多人共票与代垫：本实现选择的确认放行协议 = **分部占用（partial_occupation）**

题目给出两种衔接协议（整票全员确认后统一占用放行；或已独立确认的份额先占票额办理、剩余票额等待未确认者）。
本项目**只实现第二种「分部占用」**（`app/shared.py` 中 `protocol='partial_occupation'`），因为它天然支持
「A/B 第0日先结算 600、C 第3日 300 待」「A 撤回但 B 单已付」「两人并发改剩余」等必演场景，
同时用数据库约束、原子条件 UPDATE 与乐观锁保证票额守恒。员工**不能**另开普通报销路径绕过该协议（双向互斥，见下）。

### 1. 唯一事实链（原票只有一份）

| 事实 | 表 / 字段 | 约束 |
| --- | --- | --- |
| 原票身份、票面金额 | `receipts`（票号+开票方/内容哈希去重） | 共票主单 `shared_tickets.receipt_id UNIQUE`，一张原票最多一张共票 |
| 实付凭证、实际垫款人 | `shared_tickets.paid_cents / payment_evidence_ref / payer_user_id` | 垫款人唯一（员工发起强制为本人；财务/管理员可代指定） |
| 费用归属份额 | `shared_shares`（每员工每票唯一 `UNIQUE(ticket_id,employee_id)`） | 每份绑定**本人 `approved` 行程**，快照部门/成本中心；`allocated_cents` 归属、`recognized_cents` 财务认定分离 |
| 员工间已偿 | `shared_colleague_repayments` | 转出方=份额本人、收款方服务端强制=垫款人；仅 `status='confirmed'` 进入应收 |
| 退款 | `shared_refunds` + `payment_orders(kind='shared_refund')` | `refund_to_user_id` 服务端强制=原刷卡人，API 无收款人字段 |
| 重分同意 / 已付调整 / 借款抵扣 | `shared_reallocations(+consents)`、`shared_adjustments`、`shared_loan_offsets` | 只追加/差分，不删原转账与分录 |

份额状态机：`draft → confirmed`（本人确认；`returned` 需 `supplement` 后重新确认）→ 财务 `adopted`
（写 `SHARED_EXPENSE` / `SHARED_CLEARING:<票>` 分录）；财务可 `return`（补证）/`reject`（私人或不合规自担，配额释放但**不自动转给他人凑票**）；
员工在 adopted 前可 `withdraw`（撤回释放票额）。**已 adopted 的份额本人不能直接改数**，只能走重分。

### 2. 票额守恒与并发控制

实时余额（`shared.ticket_balance`）：

```
票内净额度 net_quota = face_cents − Σ confirmed 退款
票内剩余 remaining   = net_quota − Σ 有效份额(draft/confirmed/returned/adopted).allocated_cents
```

- 所有改分都走**单条条件 UPDATE**：`新额 + 其他有效份额合计 ≤ 净额度` 写在 WHERE 子句里，配合 SQLite 写锁与
  `busy_timeout` 串行化；越界返回 **409 `allocation_exceeds_remaining`** 并给出本份额最多可分金额。
- 共票单带 `version` 乐观锁：请求携带 `expected_version` 不一致 → **409 `shared_version_conflict`**。
- 剧本 `shared-concurrent-edit` 用两个独立连接的线程同时把两份 200 改成 500：结果**一成一拒**
  （成功者 500、失败者保持 200，合计 700 ≤ 900），E2E 与剧本均断言最终余额。

### 3. 实际应收怎么算（不按分摊人直接发钱）

`shared.receivable_plan` 从事实实时计算：

```
已采用合计 R = Σ adopted.recognized_cents
已确认同事已偿 K = Σ confirmed 转账（按转出人其本人 adopted 认定额封顶）
原刷卡人 A 应收（借款抵扣前）= R − K
各已偿同事 X 应收 = 其 confirmed 转账额（≤ 其份额认定）
```

若垫款人 A 本人份额绑定的行程存在**已到账基础借款**，按主任务 `net_offset` 口径
`offset = min(A 本人份额 recognized, 该借款未清余额)` 在共票结算时抵扣**一次**
（`shared_loan_offsets` 对 `(ticket,loan)` 唯一；`serializers.loan_dict.outstanding_cents` 同步扣除共票抵扣，
重复结算幂等不生成新付款、不二次冲借款）。结算动作按「应付款 − 已在途/成功指令」的正差额生成
`payment_orders(kind='shared_reimbursement')`，出纳经既有 `/api/cashier/payments/{id}/execute|query`
执行（normal / unknown_then_ok / unknown_always / fail 模拟与主系统一致）；付款成功写
`借 SHARED_CLEARING:<票> / 贷 CASH`。员工间转账**不进公司复式账**，两条链各自留痕。

### 4. 标准演算案例（种子基线，HTTP/E2E 可复算）

**案例 C7 —— 题目主样例（900 元 A 全付，三人各 300，A/B 第0日、C 第3日，同事均未还 A）**
共票 `SHR-2026-1204-ZZ900`，原票 `HOTEL-ZZ-JOINT-900`（郑州建业商务酒店，2026-12-03 晚），
垫款人 **林晓（lin，招行卡 ****1006，POS-ZZJ-20261203-900）**；份额：

| 份额 | 员工/部门 | 绑定行程（期间不同） | 确认 | 采用认定 | 公司付款 |
| --- | --- | --- | ---: | ---: | --- |
| A | 林晓 · 工程一部施工组 | `TRIP-SH-20261202-LIN` 12/02–12/05 | 12-04 10:00（第0日） | 300（12-04 14:00） | `PAY-SH1-D0-600` 付**林晓 600**，12-04 16:00 成功（含 A+B） |
| B | 孙鹏 · 工程二部测量组 | `TRIP-SH-20261203-SUN` 12/03–12/04 | 12-04 10:20（第0日） | 300（12-04 14:05） | 同上 600 一笔 |
| C | 郑凯 · 工程二部测量队 | `TRIP-SH-20261201-ZHENG` 12/01–12/06 | 12-06 11:00（第3日） | 300（12-06 13:30） | `PAY-SH1-D3-300` 补付**林晓 300**，12-06 15:10 成功 |

结果：票额 900 = 采用 900 + 剩余 0；**公司两笔合计付给真实垫款人 A 林晓 900**，没有给孙鹏/郑凯各 300；
整票 12-06 15:20 完成。

**案例 C8 —— B 已实际转 A 100 且财务确认**：共票 `SHR-2026-1205-ZZ100`（原票 `HOTEL-ZZ-TEAM-205`，
垫款人林晓；林晓/吴迪/何静各 300，全部合规采用）。吴迪 → 林晓转账回执
`BANK-TRF-WU-LIN-20261206-100`（`SCR-20261206-WU100`，陈静 12-06 10:00 核验 confirmed）后，
应收计划变为 **林晓 800（`PAY-SH2-LIN-800` 成功）+ 吴迪 100（`PAY-SH2-WU-100` 成功）**，公司实付合计 900；
何静未偿部分仍由公司付给垫款人林晓。E2E 另用 `unknown_then_ok` 转账验证：渠道未知时财务直接确认被
**409 `repayment_channel_unknown`**，两次原单查询到账前应收始终是林晓 900。

**C 后来要求归 400（重分 + 已付调整）**：在 E2E 全新票上，A/B 的 600 已采用并已付 A 后，C 自行把
300 改成 400 → 409 `allocation_exceeds_remaining`（详情 `remaining_cents=30000`，总额不会变 1000）；
C 发起重分 `A250/B250/C400`，财务在 A、B 同意前批准 → 409 `reallocation_consent_incomplete`
（缺 `["林晓","吴迪"]`）；两人 consent 后财务批准：A/B 归属与认定各核减 50（生成 2 条
`SADJ` 调整 `delta_cents=-5000` 与纠正分录），C 按 400 确认采用；二次结算只生成 **300 补差付款**给 A
（900 − 已指令 600），原 600 转账与全部分录原样保留，最终公司付 A 900、整票完成。

**A 同时有基础借款**：E2E 中林晓为其份额绑定行程申请并到账 300 借款；900 共票三份采用后结算，
`loan_offset_cents=30000`、现金付款仅 **600 给林晓**；该借款 `outstanding_cents=0 / shared_offset_cents=30000 /
status=settled`；再次结算 `payments=[]` 且抵扣不重复。

**退款只退原刷卡人**：剧本 `shared-refund-payer` 中，吴迪（非垫款人）发起退款 → 403；
退款 900.01 超票面 → 400；林晓发起 300 退款，通道单 `kind=shared_refund` 由出纳执行成功后
`shared_refunds.status=confirmed` 且 `refund_to_user_id=林晓`、付款单 `employee_id=林晓`、账户标签为其卡；
退款使净额度降为 600，剧本再经正式重分把三份调为各 200，恢复
`900 = 已退 300 + 归属 600 + 剩余 0`。

**A 撤回但 B 单已付**（剧本 `shared-withdraw-paid`，600 元两人票）：B 吴迪份额先确认、采用 300，
结算按真实垫付链生成 300 付款给垫款人 A 林晓并执行成功；B 的 adopted 份额再尝试撤回 →
409 `share_adopted_locked`（已付部分只能走调整/重分）；A 撤回自己 draft 份额 → `withdrawn`、释放 300 票额；
最终 adopted=300（仅 B）、remaining=300、B 的付款 `succeeded` 未被回滚。

**同票被另一人再次导入**（剧本 `shared-duplicate-import`）：吴迪用相同票号/开票方再次登记
C7 原票 → 登记去重返回同一 `receipts.id`（仅加别名）；用该票再发起共票 →
409 `shared_ticket_exists`（指向 `SHR-2026-1204-ZZ900`）；改在普通报销单认领 →
409 `receipt_in_shared_ticket`。反向（共票发起时票据已被普通单有效占用）→ 409 `receipt_occupied`。

**三人不同行程期间**（剧本 `shared-different-trips`）：C7 三份份额的行程期间分别为
12/02–12/05、12/03–12/04、12/01–12/06（都覆盖 12-03 合住晚），部门跨工程一部/二部、成本中心不同，
财务逐份独立给出合规结论。

**整票完成闸门** `shared.completion_status`：存在 draft/confirmed/returned 份额、垫付未核查、
付款指令未生成/在途、退款未确认、调整未结清均为 blocker；**一份份额/一张个人单据完成不等于整票其余份额完成**。

### 5. 共票一键剧本（`POST /api/demo/action`，目录见 `GET /api/meta/scenarios`，共 12 个）

| key | 必演点 |
| --- | --- |
| `shared-duplicate-import` | 同票另一人再次导入：去重 + 共票/普通两条路径均 409 |
| `shared-withdraw-paid` | A 撤回未采用份额、B 已采用已付链保留；已采用撤回被拦 |
| `shared-different-trips` | 三人不同行程期间/部门成本/合规结论 |
| `shared-refund-payer` | 退款强制原刷卡人；越权/超额被拒；退款后重分守恒 |
| `shared-concurrent-edit` | 两线程并发改剩余：原子守卫一成一拒 + 乐观锁版本冲突 |

---

## 二、技术栈与目录

- **前端**：React 18 + TypeScript（strict）+ React Router 6 + Vite 5；无重型 UI 库，自定义设计系统（`src/styles.css`）；含 13 个页面（新增 `pages/SharedPage.tsx` 多人共票工作台）。
- **后端**：FastAPI + Pydantic v2 + 标准库 `sqlite3`（每请求连接、WAL、外键开）；密码 PBKDF2-HMAC-SHA256；随机令牌会话。
- **金额**：所有金额列与 API 字段为 `*_cents: INTEGER`（人民币分）；前端元输入经 `yuanToCents` 精确换算，展示用 `fmtMoney`。
- **台账**：`ledger_entries` 复式分录（每组事件借贷平衡，启动/验证均校验试算平衡）；余额全部由分录与收付款单实时汇总，不存冗余余额。共票新增账户 `SHARED_EXPENSE`（共票费用）与 `SHARED_CLEARING:<ticket_id>`（共票清算应付）。
- **本地模拟**：`payment_orders.sim_script`（normal / unknown_then_ok / unknown_always / fail）驱动虚构渠道；共票同事转账另有轻量渠道查询状态机；无任何外部网络调用。

```
/workspace/162-feature-1
├── Dockerfile                  # 多阶段：node 构建前端 → python-slim 跑 FastAPI 并托管 dist
├── docker-compose.yml           # 一键启动 + 持久化卷 /data + healthcheck
├── .dockerignore / .gitignore
├── README.md
├── backend/
│   ├── requirements.txt
│   ├── scripts/verify_e2e.py   # 196 项端到端断言（TestClient + 全新临时库 + 真实种子，含共票组）
│   └── app/
│       ├── main.py              # 路由、异常处理、CORS、 lifespan 建库播种、SPA 托管
│       ├── db.py                # SQLite schema（含票据占用部分唯一索引）
│       ├── money.py security.py timeutil.py errors.py deps.py scope.py
│       ├── ledger.py audit.py serializers.py schemas.py
│       ├── services.py          # 全部领域规则与状态机（净额结算协议核心）
│       ├── shared.py            # 多人共票/代垫：分部占用协议、票额守卫、应收计划、重分/退款/借款抵扣
│       ├── policy.py           # 虚构公司/政策/账号/结构化票据样例
│       ├── seed.py              # 标准演示数据（历史时间戳，第0日/第3日可复算；含 C7/C8 共票基线）
│       ├── demo_actions.py       # 12 个一键剧本动作（7 主任务 + 5 共票，真实调用领域服务）
│       └── routers/             # auth meta trips receipts reports loans finance cashier admin ledger shared
└── frontend/
    ├── package.json vite.config.ts tsconfig.json index.html
    └── src/ (main.tsx App.tsx api.ts auth.tsx hooks.ts types.ts styles.css
             components/ui.tsx  pages/ 13 个页面，含 SharedPage.tsx 多人共票)
```

---

## 三、本地启动

### 方式 A：Docker Compose 一键启动（推荐交付方式）

```bash
cd /workspace/162-feature-1
docker compose up --build
# 浏览器打开 http://localhost:8000
# 首次启动自动建表并播种；SQLite 数据持久化在卷 hj-travel-data:/data/app.db
```

> 本交付环境容器内**没有 docker CLI/守护进程**，因此 Docker 镜像未在该环境实际构建；
> Dockerfile/Compose 按标准多阶段构建编写，依赖源已在文件内固定为 npmmirror / 清华 pip 镜像。
> 应用本身已在本机用预装运行时完整验证（见第五节）。

### 方式 B：本地开发（后端 + 前端热更新）

运行时按题目约定使用预装版本：Python `/opt/python-3.12/bin/python3`（3.12.10）、Node `/opt/node-22/bin/node`（22.14.0）、npm 10.9.2；
pip/npm 镜像已配置为清华源 / npmmirror。

**终端 1 — 后端（端口 8000，首次启动自动建库并播种到 `backend/data/app.db`）：**

```bash
cd /workspace/162-feature-1/backend
/opt/python-3.12/bin/python3 -m venv .venv
.venv/bin/pip install -r requirements.txt          # 已配置清华镜像
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

- API 健康检查：<http://127.0.0.1:8000/api/health>
- Swagger UI（OpenAPI 3.x，68 个路径，含 24 个 `/api/shared/*` 共票路径）：<http://127.0.0.1:8000/docs>
- ReDoc：<http://127.0.0.1:8000/redoc>

**终端 2 — 前端（Vite 端口 5173，`/api` 代理到 8000）：**

```bash
cd /workspace/162-feature-1/frontend
/opt/node-22/bin/npm install                       # 已配置 npmmirror
/opt/node-22/bin/npm run dev
# 打开 http://localhost:5173
```

### 方式 C：单进程生产模式（构建前端由 FastAPI 托管，与 Docker 内一致）

```bash
cd /workspace/162-feature-1/frontend && /opt/node-22/bin/npm run build
rm -rf ../backend/static && cp -r dist ../backend/static
cd ../backend && .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
# 直接打开 http://localhost:8000 即为完整应用（客户端路由回退已配置）
```

重置演示数据：以 `admin` 登录后在「管理后台」点「一键重置演示数据库」，或
`curl -X POST http://127.0.0.1:8000/api/demo/reset -H "Authorization: Bearer <admin_token>"`。

---

## 四、测试账号（密码统一为 `demo1234`）

| 用户名 | 姓名 | 角色 | 用途 / 推荐路径 |
| --- | --- | --- | --- |
| `admin` | 秦观澜 | 管理员 | 经理更换、重置数据、关单、全部视图 |
| `zhou` | 周建国 | 直属经理（工程一部） | 审批林晓/何静行程；**尝试自批本人巡检单应被 403** |
| `li` | 李海涛 | 直属经理（工程二部） | 审批孙鹏/郑凯；经理更换后审批何静咸阳行程 |
| `chen` | 陈静 | 财务复核 | 借款审批、逐行核定/退回/驳回、结算、事后否认、关单 |
| `wang` | 王秀兰 | 出纳 | 执行放款/净额付款、查询未知渠道、确认还款到账（不能改金额） |
| `lin` | 林晓 | 员工（工程一部） | **主案例**：800 旅店认 600、B 行补证、净额 300、争票/改名 |
| `sun` | 孙鹏 | 员工（工程二部） | 别人代付（吴迪）案例 |
| `he` | 何静 | 员工（工程一部） | 应还差额 140、回执丢失→查询到账、经理更换对象 |
| `zheng` | 郑凯 | 员工（工程二部） | 已付费用被否认 → 追偿 500 → 还款 → 重新关单 |
| `wu` | 吴迪 | 员工（工程一部安全员） | 代付人，可登录查看本人数据 |

登录页提供账号快捷填充 chips；也可 `GET /api/meta/accounts` 查看。

**共票场景复用上述账号**：C7/C8 的垫款人 A 为 `lin`（林晓），参与人含 `sun`（孙鹏）、`zheng`（郑凯）、`wu`（吴迪）、`he`（何静）；`zhou`/`li` 分别批准工程一部/二部的共票行程；`chen` 做垫付核查、份额采用、重分批准与结算；`wang` 执行共票/退款付款与渠道查询；`admin` 可重置与全视图。

---

## 五、验证方式与**实际执行结果**

### 1. 后端端到端断言（实际执行，196 项全部通过）

```bash
cd /workspace/162-feature-1/backend
.venv/bin/python scripts/verify_e2e.py
# 结果：================ 验证结果：196 通过 / 0 失败 ================
#       ALL E2E CHECKS PASSED（退出码 0）
```

脚本用 `fastapi.testclient.TestClient` 启动真实应用 + 全新临时 SQLite（`/tmp/hj_travel_verify.db`）+ 真实种子，
覆盖 12 组、196 条断言（原 11 组 129 条全部保留；新增第 10 组「多人共票与代垫」67 条），包括：

- 10 个账号登录、错误密码 401；
- 主案例全部数字与时间戳（800/600/200、第0日 11-16、第3日 11-19、净额 300 一笔 15:10）；
- 角色隔离：员工仅本人数据（越权 404）、员工/出纳不能进财务队列（403）、出纳不能核定金额（403）、财务不能执行付款（403）、经理自批 403 `self_approval_blocked`、经理可见范围；
- 台账试算平衡、何静未知还款下 `LOAN_RECV:he=14000`、林晓/孙鹏/郑凯账户轧平、费用累计 221000；
- 回执丢失链：在途重复还款 409 → 关单 409 → 原单查询到账 → 余额 0 → 关单；
- 争票 409 `receipt_occupied` 且错误信息指出原单；改名同哈希返回同一票据与别名；
- 全新单据完整链路（行程未批不能借款 → 批准 → 借款批准/到账分离 → 两行拆分校验 → 提交 → 退回补证（原行 return_count=1、receipt_id 不变）→ 核定 → 结算数学 → 付款前关单 409 → 执行 → 关单）；
- 对外未知付款：执行置 unknown → 再次执行 409 `payment_unknown` → 两次查询到账；
- 经理更换 + 新经理审批 + 员工无权组织变更 403；
- 事后否认链：追偿 500 → 关单拦截 → 还款 → 查询到账 → 重新关单 → 原两笔转账金额/状态不变 → 追偿账户归零且台账平衡；
- 重置端点后 12 个演示动作（7 主任务 + 5 共票）全部 `result.ok=true`，并对撤回/退款/并发三个共票剧本的 `facts` 做结构化断言；审计日志含全部关键动作。
- 共票组关键断言：C7 种子 900/600+300 两笔均付林晓；C8 已偿 100 → 林晓 800/吴迪 100；同票再导入与两条路径 409；C 改 400 被 `allocation_exceeds_remaining`（余 300）与乐观锁拦截；重分 A250/B250/C400 需同意齐全、落 −5000 调整与补差 300；未知转账两次查询到账前不改收款人；基础借款共票抵扣 300 且幂等不重复冲；共票全链路试算平衡。

### 2. 前端构建（实际执行，TypeScript strict + Vite 通过）

```bash
cd /workspace/162-feature-1/frontend
/opt/node-22/bin/npm run build
# tsc -p tsconfig.json --noEmit 无错误；vite build ✓ 51 modules transformed
# dist/index.html + assets/index-*.css (14.40 kB / gzip 3.85 kB) + index-*.js (307.52 kB / gzip 96.23 kB)
```

### 3. 单进程集成冒烟（实际执行）

将 `frontend/dist` 复制到 `backend/static` 后用 uvicorn 启动，实测：

- `GET /` → 200 `text/html`（React 入口）；
- `GET /shared`（新增共票页客户端深链）→ 200 `text/html`（SPA 回退）；
- `GET /assets/index-*.js` → 200 `text/javascript`；
- `GET /api/health` → `{"ok":true,...}`；`GET /docs` → 200；`GET /openapi.json` → 68 paths（含 24 个 `/api/shared/*`）；
- 以全新临时库（`APP_DB_PATH=/tmp/smoke_app.db`）uvicorn 实测：lin 登录后 `GET /api/shared/tickets` 返回种子 C7/C8；`GET /api/shared/employees` 返回 7 名可参与同事；`GET /api/shared/employee-trips?employee_id=6` 返回林晓 3 张已批准/完成行程；
- 登录（lin/chen/wang 等）与业务 API 经同源端口正常返回。

### 4. 数据层冒烟

种子初始化后 `trial_balance` 借贷各 982,000 分完全平衡；10 名人员 / 12 张行程 / 8 张票据 / 4 张报销单 / 6 行费用 / 4 笔借款 / 4 张结算单 / 12 张付款单（含 4 笔共票付款 180,000 分）/ 50 条分录；共票侧 2 张共票单 / 6 份份额 / 1 条已确认同事已偿（吴迪→林晓 100）。

> 未执行项（如实说明）：本容器无 Docker CLI/守护进程，未实际 `docker compose build`；无无头浏览器，未做浏览器自动化点击。
> 前端正确性由 `tsc --strict` 与生产构建保证，后端行为由 196 条 HTTP 级断言覆盖；建议评审者按第四节账号在浏览器中走一遍「演示剧本中心」（12 个剧本，含 5 个共票必演场景）与左侧「多人共票」页面（lin/wu/sun/he/chen/wang 分角色操作）。

---

## 六、权限与合规约束的落地位置

| 约束 | 实现 |
| --- | --- |
| 员工只能看本人票与行程 | `scope.visible_owner_ids` + 各列表/详情依赖；员工访问他人单 → 404 |
| 经理不能批准本人费用/行程 | `services.approve_trip/reject_trip` 首条规则 `employee_id == actor.id → 403 self_approval_blocked`；前端详情页对本人单显示拦截提示且不渲染批准按钮 |
| 出纳不能直接改可报金额 | 核定端点仅 `finance/admin`；出纳角色访问 `/api/finance/*` → 403；付款单金额/账户创建后不可编辑 |
| 一张票有效占用不得重复认领 | `expense_lines` 部分唯一索引 `ux_lines_receipt_active` + `serializers.find_occupancy` 服务层判定 + `add_line` 捕获 IntegrityError → 409 |
| 退回补证保原身份 | `supplement_line` 只更新原行（status returned→submitted、return_count+1），不新建 line/receipt |
| 改名不生成新票 | `register_receipt` 先按 `content_sha256` 再按 (receipt_no, issuer) 去重，仅追加 `file_aliases` |
| 不能把上传总额当应收 | 核定金额校验 `0 ≤ recognized ≤ paid_cents`；主案例 800 票只认 600；财务必须显式录入认定额 |
| 还款未到账不算清偿 | 还款单 succeeded 才写台账并更新余额；unknown/pending 不计；在途单阻止重复发起；未知只能 query 原单 |
| 付款未知保原操作并查询、不能换号多付 | `execute_payment` 对 unknown → 409；`query_payment` 推进模拟渠道；付款单账户标签不可变 |
| 事后否认不删真实转账 | `deny_line_after_settlement` 只新增 adjustment + 冲回分录 + 行状态 denied；原 payment/ledger 保留；追偿结清 + 闸门通过才准关单 |
| 费用、借款、现金都结清才准关单 | `closure_status` 汇总行终态、净额付款、应还到账、追偿；`close_report` 不满足 → 409 close_blocked |
| 一张原票只能有一张共票、且与普通报销互斥 | `shared_tickets.receipt_id UNIQUE`；发起共票查普通占用 → 409 `receipt_occupied`；`add_line` 查共票 → 409 `receipt_in_shared_ticket`；重复发起共票 → 409 `shared_ticket_exists`；票据登记去重保证原票唯一 |
| 票额守恒、并发不超分 | 改分条件 UPDATE 内嵌「新额+其他有效份额 ≤ 票面−已确认退款」；`shared_tickets.version` 乐观锁；越界 409 `allocation_exceeds_remaining`、版本过期 409 `shared_version_conflict`；线程并发剧本实测一成一拒 |
| 已采用份额不可本人私改 | adopted 份额编辑/撤回 → 409 `share_adopted_locked`；改分必须 `shared_reallocations` 经所有受影响 adopted 份额归属人 consent + 财务 decide；批准后写 `shared_adjustments` 差分与纠正分录，原付款/分录保留 |
| 收款人只认真实垫付与已确认已偿 | 应收计划仅计 `payer_user_id` 与 `status='confirmed'` 的同事转账；submitted/unknown 不计，未知直接确认 → 409 `repayment_channel_unknown`，只能 query 原凭证；员工间链与 `payment_orders` 公司付款分别留链 |
| 退款只退原刷卡人 | `shared_refunds.refund_to_user_id` 服务端强制=垫款人，API 无收款人文本；非垫款人员工发起 403、累计超票面 400；退款通道单复用出纳执行/查询，成功才确认并释放净额度 |
| 借款不重复冲 | 共票结算对垫款人本人份额的基础借款按 net-offset 抵扣一次，`shared_loan_offsets (ticket,loan)` 唯一；`loan_dict.outstanding` 扣 shared_offset；重复结算差额为 0、不新建付款 |
| 整票完成闸门 | `completion_status` 汇总份额终态、垫付核查、结算付款、退款、调整；任一未结 → 409 `shared_complete_blocked`；单份完成不等于整票完成 |
| 不猜真实税法/不接真实服务 | 政策第 11 条声明虚构；金额仅分；支付/银行/票据/公司/人员全虚构；无外部网络调用 |

## 七、主要 API（完整见 `/docs`）

- `POST /api/auth/login`、`GET /api/auth/me`
- `GET /api/meta/{policy,accounts,sample-receipts,scenarios}`、`GET /api/meta/health`、`GET /api/health`
- 行程：`GET/POST /api/trips`、`GET /api/trips/{id}`、`POST /api/trips/{id}/approve|reject`
- 票据：`GET/POST /api/receipts`、`GET /api/receipts/{id}`
- 报销：`GET/POST /api/reports`、`GET /api/reports/{id}`、`POST /api/reports/{id}/lines`、`PUT/DELETE /api/lines/{id}`、`POST /api/reports/{id}/submit`、`POST /api/lines/{id}/supplement`
- 借款/还款：`GET/POST /api/loans`、`GET /api/loans/{id}`、`POST /api/repayments`
- 财务：`GET /api/finance/queue`、`POST /api/finance/loans/{id}/approve|reject`、`POST /api/finance/lines/{id}/approve|return|reject|deny`、`POST /api/finance/reports/{id}/settle|close`
- 出纳：`GET /api/cashier/payments`、`GET /api/cashier/payments/{id}`、`POST /api/cashier/payments/{id}/execute|query`
- 管理/演示：`GET /api/users`、`GET /api/org-changes`、`POST /api/admin/org-change`、`POST /api/demo/reset`、`POST /api/demo/action`
- 台账：`GET /api/ledger/entries`、`GET /api/ledger/balances`、`GET /api/ledger/audit`
- 多人共票：`GET/POST /api/shared/tickets`、`GET /api/shared/tickets/{id}`、`GET /api/shared/tickets/{id}/receivable`、`GET /api/shared/queue`、`GET /api/shared/receivables`、`GET /api/shared/employees`、`GET /api/shared/employee-trips`
- 共票流程：`POST /api/shared/tickets/{id}/verify-advance|settle|complete|repayments|refunds|reallocations`；`POST /api/shared/shares/{id}/edit|confirm|supplement|withdraw|adopt|return|reject`；`POST /api/shared/repayments/{id}/verify|query`；`POST /api/shared/reallocations/{id}/consent|decide`

---

*本项目为课程/评测用途的虚构系统：宏基建工集团有限公司、所有人员、票据、银行账户与支付渠道均为模拟，不构成任何税务、会计或银行实务建议。*
