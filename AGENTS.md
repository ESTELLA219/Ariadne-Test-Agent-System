# Agent Instructions

Documentation synchronization: these instructions and repository Markdown were verified against the Agent implementation on 2026-08-12. Keep them current when orchestration, MCP contracts, deployment scripts, or ownership boundaries change.

Current scope:

- Implement the Agent layer only.
- External test-platform MCP integration is active. Keep all implementation in
  this repository; do not require source changes in `agentic-test-platform`.
- The platform owns durable environments, accounts, cases, versions, runs, and
  reports. Platform-triggered Agent artifacts are transient.

Orchestration convention:

- Treat one recognized direct platform parent version as deterministic prerequisite setup: compact its self-contained source to the case body, recover only the supported route-safe Action DSL prefix, and replay it before the child case. Multiple parents remain unordered evidence and must not be assigned an invented execution order.
- Preserve route-safe parent assertions in source order, including regex any-of text checks and observed URL checkpoints. Setup assertions belong to the setup boundary and must never be restored again at the child tail. A non-unique page marker is acceptable only as compound evidence after a fresh observed URL checkpoint for the same navigation.
- Keep Planner exploration commands such as `browser_navigate` and `browser_snapshot` out of Generator Action DSL. The Generator may remove only a redundant initial navigation to the exact configured start URL; a different navigation remains a business action and must fail validation if unsupported.
- Provider/auth/quota/model failures returned as either exceptions or structured failed results must use same-stage failover. Explicit chains win; otherwise the Harness automatically discovers other locally complete provider configurations. They must not restart page exploration or be reclassified as malformed model output.
- The documented external provider surface is intentionally limited to `openai`, `openai_http`, and `deepseek`; failover discovery and examples must stay within these three IDs.
- The case-definition check is advisory. Exhausting providers must preserve the unchanged instruction, record `case_definition_validation=deferred_to_pipeline`, and continue through Planner, Generator, immutable Manifest, and Runner gates. A confirmed description-versus-step/expected conflict must not stop execution: record the conflict, build a priority instruction with steps and expected results authoritative and description secondary, then continue through the same gates; when no conflict is found, keep the original instruction so description and steps are explored together.
- Platform password-login setup must bind every parent-version credential field back to the current run's `TEST_USERNAME`, `TEST_PASSWORD`, and `TEST_CAPTCHA`. Recognize fixed login-template aliases such as `imageCode`, wait for SPA login controls by semantic snapshot within a bounded timeout before typing, and accept a durable authenticated workbench/navigation surface as an already-satisfied login state.
- If deterministic Planner setup cannot be replayed in a fresh MCP browser, retain only its run-scoped login prefix for recovery. Never discard current `TEST_*` credential injection together with a stale post-login route.
- Planner TargetReached must derive its target only from the current Requirement/final Expected/final Step and match it deterministically against the latest fresh browser snapshot. A menu/link/button/tab label or Page Title alone is never enough; require strong primary semantic evidence, multiple independent request-derived controls, or an exact explicit target URL. Do not call an LLM for this decision or add business keyword dictionaries.
- Treat structured `POSTCONDITION_FAILED` as an assertion-oracle problem unless a more specific portal/detail/modal contract matches. Accessibility refs such as `e401`/`e403` are not HTTP auth status. Reconcile only against later immutable DSL assertions visibly proven on the active page, preserve final business assertions, and require a fresh full Runner pass without restarting Planner solely for that failure.
- Preserve assertion polarity in the immutable Manifest. A Requirement such as "must not appear" is a negative-visibility contract and must compile to `expect_text_not_visible`; its forbidden literal must never be restored as a positive protected value. Re-derive the Manifest from the original Requirement when the stored contract is stale, and count alternating positive-oracle/immutable-removal failures for the same literal as one stagnant recovery cause.
- Normalize explicit pagination requests such as "page N" to the generic `click_pagination_page` Action DSL. Pagination is not a menu item; the runtime helper must locate a unique visible page control inside a semantic pagination boundary and verify that the requested page became current.
- Relative pagination outcomes such as "next page" or "previous page" describe state transitions unless explicitly quoted as visible controls. They must not become immutable visible literals, and pagination wording such as "return to the previous page" must not be classified as `return_from_detail` without an actual detail/list boundary.
- Relative pagination outcomes such as "next page" or "previous page" describe state transitions unless explicitly quoted as visible controls. They must not become immutable visible literals, and pagination wording such as "return to the previous page" must not be classified as `return_from_detail` without an actual detail/list boundary.
- Preserve every successful live Planner result as a recovery checkpoint. After each failed Local Runner, triage the latest evidence and select exactly one recovery owner: Planner for invalid target/observation/plan evidence (with Generator only compiling the refreshed plan), Generator for DSL/code/coverage/oracle generation defects, or Healer for locator/scope/wait/local-interaction defects. Explicit environment, credential, permission, challenge, provider, or required-data blockers stop. Formal Full Auto uses a configurable success-first candidate budget that may exceed three and keeps recovering while a materially new proposal or strategy remains. Reject duplicate code or an unchanged failure-evidence + behavior + strategy combination before Runner; a rejected proposal consumes no Runner candidate and should request a different proposal within its bounded proposal budget. Unknown internal failures receive at least one diagnostic recovery attempt instead of being treated as an external blocker. Do not nest inner recovery inside an outer closed loop.
- Keep existing-row and current-run data contracts distinct. A literal multi-column row match with a Planner-observed stable business identifier remains existing data; insert `capture_order_number` only when an actual mutation, a current-run producer/consumer relationship, and a downstream context consumer are all proven.
- If Planner omits canonical `EXISTING_VALUE` prose, deterministic recovery may derive it only from the latest fresh table snapshot with one unambiguous matching column, an exact non-empty cell, and observation provenance. It must not infer or invent required business data.
- `returnFromDetail` must resolve the current detail shape before using `page.opener()`: normalize display whitespace when matching modal titles, close an in-page modal/drawer or use an application-local return control first, prefer the current page's own history, and close the page only when its route/title/heading proves that the page itself is the detail popup.
- Detail evidence must use the most recent visible dialog/drawer/tabpanel boundary and observed ARIA/page title/body/URL. View-control labels such as `查看` or `查看详情` are not detail content; shape-agnostic page/panel checks are allowed unless the case explicitly requires a modal.
- Runtime Action DSL normalization must remove malformed parser fragments such as unmatched quoted text and must not freeze procedural step clauses into immutable page assertions. Preserve valid expected-result assertions, and reject unknown structured postconditions rather than weakening them.
- Tester-facing failure summaries must be redacted, business-readable Chinese with an actionable `解决建议`/`建议检查`; raw Runner stacks, paths, and internal contract diagnostics remain internal-only.
- A running platform batch must publish completed child results incrementally in the existing `result.cases` shape so the current UI can show each concrete `failure_reason` without a platform-side fallback or API change.
- A child Job that ultimately passes after recovery must clear stale intermediate `error` text; terminal `result.success`, `terminal_status`, and Job error state must agree.
- A platform-triggered run may publish code only after safety, structure, business-coverage, and Runner validation pass. Exhausted internal recovery is an internal automation outcome, never a request to contact an Agent administrator.
- Full Auto's repeated `运行并验证 TS 代码` stage messages represent separate accepted Local Runner Candidates, each executed from the initial URL for full-flow proof; they must not be interpreted as an internal Generator verification loop. Inspect `runner_candidate_count`, `proposal_attempts`, and `proposal_rejections` to distinguish distinct candidates from pre-Runner rejected proposals. The architecture contract is `docs/DELIVERY_STABILIZATION_CHANGELOG_2026-08-12.md`.
- A changed strategy label is not recovery progress. For execution-context failures, repair wait/state transition first and then rebuild the failed action from evidence. If two materially different requests return the same unusable output fingerprint and rejection class for unchanged evidence, stop that proposal branch instead of cycling through labels. Validate immutable intent before Runner, and require every helper imported by a Local-PASS candidate to be present in the platform self-contained bundle before writeback.
- A changed strategy label is not recovery progress. For execution-context failures, repair wait/state transition first and then rebuild the failed action from evidence. If two materially different requests return the same unusable output fingerprint and rejection class for unchanged evidence, stop that proposal branch instead of cycling through labels. Validate immutable intent before Runner, and require every helper imported by a Local-PASS candidate to be present in the platform self-contained bundle before writeback.

# Agent 指令

文档同步说明：本指令以及仓库中的 Markdown 文档已于 2026-08-12 根据 Agent 实现完成核对。当编排逻辑、MCP 契约、部署脚本或职责边界发生变化时，应同步更新这些文档。

当前范围：

- 仅实现 Agent 层。
- 外部测试平台 MCP 集成当前已启用。所有实现都应保留在
  本仓库中；不得要求修改 `agentic-test-platform` 的源代码。
- 平台负责持久化环境、账号、测试用例、版本、运行记录和
  报告。由平台触发的 Agent 产物均为临时产物。

编排约定：

- 将一个已识别的直接平台父级版本视为确定性的前置 Setup：将其自包含源码压缩到测试用例主体，仅恢复受支持且路由安全的 Action DSL 前缀，并在执行子测试用例之前进行回放。多个父级仍只作为无序证据，不得人为指定不存在的执行顺序。
- 按源码顺序保留路由安全的父级断言，包括正则 any-of 文本检查和已观察到的 URL 检查点。Setup 断言属于 Setup 边界，绝不能再次恢复到子测试用例尾部。只有在同一次导航之后存在新观察到的 URL 检查点时，非唯一页面标记才可作为组合证据被接受。
- 不得让 Planner 的探索命令（例如 `browser_navigate` 和 `browser_snapshot`）进入 Generator Action DSL。Generator 只能移除与精确配置的起始 URL 完全相同的冗余初始导航；任何不同的导航都属于业务动作，如果不受支持则必须在校验时失败。
- Provider/auth/quota/model 故障无论以异常还是结构化失败结果返回，都必须在同一阶段执行 Failover。显式配置的 Failover Chain 优先；否则 Harness 会自动发现其他本地配置完整的 Provider。此类故障不得重新启动页面探索，也不得被重新归类为模型输出格式错误。
- 对外文档中的 Provider 仅限 `openai`、`openai_http` 和 `deepseek` 三个 ID；Failover 自动发现和示例不得扩展到其他名称。
- 测试用例定义检查属于建议性检查。Provider 全部耗尽时，必须保留未修改的原始指令，记录 `case_definition_validation=deferred_to_pipeline`，并继续通过 Planner、Generator、不可变 Manifest 和 Runner 门控。已确认的“描述”与“步骤/预期结果”冲突不得终止执行：应记录冲突，构建一条优先级指令，其中步骤和预期结果为权威来源、描述为次要来源，然后继续通过相同门控；若未发现冲突，则保留原始指令，使描述和步骤能够一起被探索。
- 平台密码登录 Setup 必须将每个父级版本中的凭据字段重新绑定到当前运行的 `TEST_USERNAME`、`TEST_PASSWORD` 和 `TEST_CAPTCHA`。需要识别固定登录模板别名，例如 `imageCode`；在输入之前，应通过语义快照在有界超时时间内等待 SPA 登录控件出现；如果已经存在持久有效的已认证工作台/导航界面，则应将登录状态视为已经满足。
- 如果确定性的 Planner Setup 无法在新的 MCP 浏览器中回放，则恢复时只保留其当前运行范围内的登录前缀。不得在丢弃过期登录后路由时一并丢弃当前 `TEST_*` 凭据注入。
- Planner TargetReached 只能从当前 Requirement、最终 Expected 或最终 Step 动态取得目标，并与最新浏览器快照做确定性匹配。单独的 Menu/Link/Button/Tab 文案或 Page Title 绝不能视为到达；必须具备强主语义证据、多项独立的用例来源控件，或显式目标 URL 的精确匹配。该判断不得调用 LLM，也不得增加业务关键词词典。
- 除非存在更具体的门户/详情页/Modal 契约匹配，否则应将结构化 `POSTCONDITION_FAILED` 视为断言 Oracle 问题。`e401`/`e403` 等 Accessibility Ref 并不是 HTTP 认证状态码。只能根据活动页面上能够明确证明的后续不可变 DSL 断言进行对账，必须保留最终业务断言，并要求完整 Runner 重新执行通过；不得仅因为这一类失败而重启 Planner。
- 不可变 Manifest 必须保留断言极性。“不得/未出现”属于否定可见性契约，必须编译为 `expect_text_not_visible`；被禁止出现的文本不得作为正向 protected value 恢复。存量 Manifest 与原始 Requirement 不一致时，应从原始 Requirement 重新派生；同一文本在“正向 Oracle 失败”和“移除后 Manifest 拒绝”之间摆动时，按同一个停滞根因计数。
- “第 N 页/page N”等明确分页请求必须归一化为通用 `click_pagination_page` Action DSL。分页不是菜单项；运行时只能在语义分页边界内定位唯一可见页码控件，并验证请求页已成为当前页。
- “后续页/前一页/next page/previous page”等相对分页结果默认属于状态流转，除非被明确引用为可见控件，否则不得冻结为不可变可见文本；“返回前一页”等分页语义在没有真实详情页/列表边界时不得归类为 `return_from_detail`。
- “后续页/前一页/next page/previous page”等相对分页结果默认属于状态流转，除非被明确引用为可见控件，否则不得冻结为不可变可见文本；“返回前一页”等分页语义在没有真实详情页/列表边界时不得归类为 `return_from_detail`。
- 将每个成功的实时 Planner 结果保留为恢复检查点。每次 Local Runner 失败后必须使用最新证据重新分类，并且只选择一个恢复所有者：目标/观察/计划证据错误归 Planner（Generator 仅编译刷新后的计划），DSL/代码/覆盖/Oracle 生成错误归 Generator，Locator/Scope/等待/局部交互错误归 Healer；环境、凭据、权限、安全挑战、Provider 或必需数据等明确阻塞直接停止。正式 Full Auto 使用可配置、允许超过三个 Candidate 的成功优先预算，只要仍能提出实质不同的 Candidate 或策略就继续恢复；在 Runner 前拒绝重复代码或“未变化的失败证据 + Behavior + Strategy”组合。被拒绝的 Proposal 不消耗 Runner Candidate，并应在有界 Proposal 预算内要求同一 Owner 提出不同方案。未知内部故障至少获得一次诊断性恢复机会，不得直接当作外部阻塞；不得再把内层恢复嵌套在外层 Closed Loop 中。
- 必须区分现有行数据契约与当前运行数据契约。带有 Planner 已观察稳定业务标识符的字面量多列 Row Match 仍属于现有数据；只有当实际发生数据变更、能够证明存在当前运行的生产者/消费者关系，并且下游确实存在上下文消费者时，才允许插入 `capture_order_number`。
- Planner 未输出规范 `EXISTING_VALUE` 文本时，只能在最新页面表格快照中存在唯一匹配列、精确非空单元格和可追溯观察来源时，确定性补全该证据；不得推测或虚构必需业务数据。
- `returnFromDetail` 在使用 `page.opener()` 之前必须先解析当前详情页形态：匹配 Modal 标题时应规范化显示空白，优先关闭页面内 Modal/Drawer 或使用应用内本地返回控件，其次优先使用当前页面自身的历史记录；只有当页面的路由/标题/Heading 能够证明该 Page 本身就是详情弹窗时，才允许关闭该 Page。
- 详情证据必须优先取最近可见的 dialog/drawer/tabpanel 边界以及已观察到的 ARIA/页面标题、正文和 URL；“查看/查看详情/详情”等操作控件文案不得作为详情正文。除非用例明确要求 Modal，否则应使用形态无关的页面/面板断言。
- Action DSL 运行时归一化必须移除未闭合引号等解析残片，不能把步骤中的程序性控件名冻结为不可变页面断言；合法预期结果仍须保留，未知结构化 postcondition 必须 fail closed。
- 面向测试人员的失败摘要必须脱敏并使用自然语言中文，包含可执行的 `解决建议`/`建议检查`；Runner 原始堆栈、路径和内部合同诊断只能进入内部审计。
- 正在运行的平台批处理必须在现有 `result.cases` 结构中增量发布已完成的子任务结果，使当前 UI 能够直接显示每个具体的 `failure_reason`，无需平台侧回退逻辑或 API 修改。
- 一个子 Job 如果经过恢复后最终通过，必须清除陈旧的中间 `error` 文本；最终 `result.success`、`terminal_status` 与 Job Error 状态必须保持一致。
- 由平台触发的运行只有在安全、结构、业务覆盖和 Runner 校验全部通过后，才允许发布代码。内部恢复耗尽属于内部自动化结果，绝不能被转化为“联系 Agent 管理员”的请求。
- Full Auto 中界面重复显示“运行并验证 TS 代码”通常表示不同 Candidate 依次进入 Local Runner，以从初始 URL 完整证明当前 TS；不得把它误认为 Generator 内部重复验证。同一 Candidate hash 或未变化的 Failure Evidence + Behavior + Strategy 组合必须在 Runner 前拒绝。应使用 `runner_candidate_count`、`proposal_attempts` 和 `proposal_rejections` 区分真实执行与预执行拒绝。架构说明见 `docs/DELIVERY_STABILIZATION_CHANGELOG_2026-08-12.md`。
- 仅更换 Strategy 标签不构成恢复进步。执行上下文故障应先修复等待/状态切换，再依据证据完整重建失败动作；同一 Failure Evidence 下，两个实质不同的请求若得到相同的不可用输出指纹和拒绝类型，应停止该 Proposal 分支，不得继续轮换标签。不可变意图应在 Runner 前校验；Local PASS Candidate 引用的每个 Helper 都必须在平台自包含 Bundle 中存在，才允许写回平台。
- 仅更换 Strategy 标签不构成恢复进步。执行上下文故障应先修复等待/状态切换，再依据证据完整重建失败动作；同一 Failure Evidence 下，两个实质不同的请求若得到相同的不可用输出指纹和拒绝类型，应停止该 Proposal 分支，不得继续轮换标签。不可变意图应在 Runner 前校验；Local PASS Candidate 引用的每个 Helper 都必须在平台自包含 Bundle 中存在，才允许写回平台。
