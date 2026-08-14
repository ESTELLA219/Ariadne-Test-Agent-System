# Agent 技术细节与运行契约

> 本文集中记录 README 不展开的实现约束，已按 2026-08-12 的 Agent 实现同步。部署和平台接入步骤请先看仓库根目录的 `README.md`。

## 1. 所有权边界

- `agentic-test-platform` 持久化项目、环境、账号、用例、版本、运行记录和报告。
- `Testing-Agent-main` 负责 Planner、Generator、Runner、Healer、Playwright 执行、失败分类、恢复和临时证据。
- 平台触发的 Job、case、suite、源码和报告是运行期产物。平台版本和原生报告完成归档后，Agent 清理临时业务产物。
- 平台模式不读取或写入 Agent 的持久化 route assets；前置节点通过只读 `generation_context` 传入。

## 2. 成功条件

生成代码、Healer 补丁或单次 Agent 调用成功，都不等于测试通过。发布前必须同时满足：

1. 原始业务目标和必需断言仍由不可变 Manifest 保护。
2. Action DSL 通过 schema、业务动作覆盖、运行时数据流和 G001-G013 门禁。
3. Playwright TypeScript 通过安全、结构和依赖检查。
4. 最终候选由 Runner 实际执行并通过。
5. 平台模式写回的是同一份 Runner 验证过的自包含源码。

Runner 是唯一的最终 PASS/FAIL 权威；Planner、Generator 和 Healer 的输出都只是候选。

## 3. Auto 单层恢复与责任

默认 Full Auto 关闭历史外层 Closed Loop，并在一个证据驱动的成功优先循环中持续提出和验证不同 Runner Candidate。`auto_recovery_max_cycles` 是可配置的 Runner Candidate 预算，默认及上限均为 50；`closed_loop_max_elapsed_seconds` 不再启动外层 Closed Loop，而是作为单层恢复总时限，默认及上限均为 43200 秒。每个 Runner 失败都使用最新 Failure Evidence 重新 Triage，并只选择一个恢复所有者：

- 页面、路线或观察证据失效：回 Planner。
- Action DSL、业务覆盖或生成实现错误：回 Generator。
- Locator、Scope、等待、Dialog/Drawer/Page 切换、Helper 参数或局部交互错误：进入 Healer。
- 凭据、权限、验证码/MFA、站点不可达或必需业务数据缺失：形成明确外部阻塞。

一次成功的 live Planner 计划是当前 Job 的恢复检查点。Planner 所有者刷新计划后由 Generator 仅负责编译；Generator 或 Healer 所有者负责提出下一 Candidate，Runner 是唯一真实验证者。只有 triage 明确证明观察失效，或缺少当前运行的数据捕获证据时才重新探索。完全相同的代码 Candidate，以及“未变化的 Failure Evidence Fingerprint + Behavior Fingerprint + Recovery Strategy”机械重试，会在 Runner 前被拒绝；拒绝 Proposal 不消耗 Runner Candidate，并可在 `recovery_max_proposals_per_failure` 的有界预算（默认及上限均为 20）内携带拒绝原因要求不同方案。同一 Failure Type 若携带新的结构化页面证据，则允许重新分类并改变策略。未知内部故障默认至少进入一次 `single_diagnostic_heal`，只有明确外部阻塞、取消、总时限/候选预算耗尽，或所有允许的实质不同策略均耗尽时才停止。

恢复结果通过 `proposal_attempts`、`proposal_rejections`、`runner_candidate_count` 和 `recovery_elapsed_seconds` 暴露内部审计计数/记录。`runner_candidate_count` 只计算真实进入 Local Runner 的不同 Candidate；Proposal 被静态门禁或去重拒绝时只记录拒绝原因，不增加该计数。

为避免 Generator/Healer 已完成的结构校验在服务层重复阻断有效修复，恢复 Owner 返回的 Proposal 不再重复执行完整 TS/DSL 静态门禁；服务层仍执行代码/行为/策略去重和可选业务覆盖 Gate，随后由 Local Runner 在执行前统一校验不可变 Manifest、完整 TypeScript 结构与运行契约。只有 Local Runner PASS 的代码可进入平台写回与最终报告。

Healer 的 Repair History 只记录真实进入过 Local Runner 的修复 Candidate；Runner 前被拒绝的 Proposal 不能伪造 `runnerSuccess=false`。只有某一 RepairAttempt 确实失败，且其 Failure/Result Fingerprint 与当前最新失败一致时，才会推动修复层级从 DSL、Helper 参数、已验证 Alias/Capability、局部 TS 依次升级到大范围重写。相同代码、历史已失败 Patch，以及 Locator/Table/Execution-context 类故障中的 assertion-only 等价 Proposal，会在 Healer 内部拒绝并把拒绝原因和最低新层级交给下一 Proposal。

## 4. Planner 与 Generator 的边界

Planner 的 `browser_navigate`、`browser_snapshot` 等命令只属于探索层，不得进入可执行 Action DSL。Generator 只可删除与配置起始 URL 完全相同的冗余首次导航；不同 URL 的导航仍是业务动作，不能静默删除。

Planner 会从当前 Requirement 的最终 Expected Result（缺失时回退到最终 Step）提取 Dynamic Target，并只对最新 preflight/`browser_snapshot` 做确定性匹配，不调用 LLM 判断。单独出现的 menu/link/button/tab 文案或 Page Title 不会触发停止；明确 Heading/Dialog/Tabpanel 等主证据、多项独立业务控件，或 Requirement 中显式目标 URL 的精确匹配才可复用 forced-stop。`PLANNER_TARGET_REACHED_MODE` 支持 `shadow`、`hard` 和 `off`，默认 `hard`；`shadow` 只记录匹配、不停止探索。

Action DSL 运行时归一化会：

- 移除未闭合引号等解析残片；
- 跳过步骤中仅用于描述控件的程序性短语，避免把“点击某按钮”冻结为页面断言；
- 保留合法预期结果和 Manifest 保护的业务断言；
- 对未知结构化 postcondition fail closed，不通过删字段或删断言绕过。

## 5. 平台父版本与 `generation_context`

一个可识别的直接父版本可以作为确定性 Setup：

1. 从父版本自包含源码的 `// <platform-case-body>` 后提取有界正文。
2. 只恢复登录、菜单/侧栏、搜索、选择和路由安全断言等支持的 DSL 前缀。
3. 通过既有 Planner replay/Generator composition 在子用例前执行。
4. 父版本的 Helper bundle 不进入模型上下文。

多个父版本没有平台提供的执行顺序时，只作为无序证据，不能擅自串行。父源码中的 regex any-of 文本和 `toHaveURL` checkpoint 按源顺序恢复；Setup 断言不会再次追加到 child 尾部。非唯一页面标记只有在同一次导航后有 fresh observed URL checkpoint 时才可作为组合证据。

## 6. 登录和运行时凭据

平台只发送环境/账号标识。Agent 在一次凭据互斥区内读取并映射：

| 平台数据 | 运行时变量 |
| --- | --- |
| 环境 `baseUrl` | `TEST_BASE_URL` |
| 用户名 | `TEST_USERNAME` |
| 密码 | `TEST_PASSWORD` |
| 固定验证码 | `TEST_CAPTCHA` |
| Token | `TEST_TOKEN` / `TEST_AUTH_TOKEN` |

父版本密码登录步骤每次重新绑定当前运行的 `TEST_USERNAME`、`TEST_PASSWORD`、`TEST_CAPTCHA`，不复用历史字面凭据。固定验证码识别 `captchaCode`、`imageCode`、`verifyCode` 等模板别名。SPA 登录表单会在有界时间内通过语义快照等待控件挂载；如果已经看到持久有效的工作台、导航、应用入口或门户选择，则视为登录前置已满足。

若 Setup Replay 在新浏览器中失败，只保留当前运行的登录前缀，丢弃失效的登录后路线；不得连同 `TEST_*` 注入一起清空。真实凭据不会进入模型、Job JSON、报告或平台源码。

## 7. 用例定义检查

用例描述与步骤/预期结果检查是 advisory gate：

- Provider 全部耗尽时保留原始 instruction，记录 `case_definition_validation=deferred_to_pipeline`，继续 Planner → Generator → Manifest → Runner。
- 确认存在描述与步骤/预期冲突时，记录冲突并生成步骤和预期优先、描述次要的运行 instruction；不提前终止。
- 没有冲突时保留原始 instruction，让描述和结构化步骤一起参与探索。

## 8. 详情页和 `POSTCONDITION_FAILED`

结构化 `POSTCONDITION_FAILED` 默认视为断言 Oracle 问题，除非匹配更具体的门户、详情页或 Modal 契约。`e401`、`e403` 是 Accessibility Ref，不是 HTTP 401/403。

详情证据优先来自最近可见的 dialog/drawer/tabpanel 边界、ARIA dialog/heading、页面标题、详情正文和已观察 URL。`查看`、`查看详情`、`详情` 等操作控件文案不是详情正文。除非用例明确要求 Modal，否则 Modal、Drawer、详情页和内容面板可以使用形态无关的断言；明确 Modal 要求仍保留。

`returnFromDetail` 的顺序是：

1. 关闭当前应用内 Modal/Drawer；
2. 使用应用内本地返回控件；
3. 使用当前页面自身历史；
4. 仅当路由、标题或 Heading 证明当前 Page 本身是独立详情 popup 时，才关闭该 Page。

单一过渡断言只能与活动页上已观察到的后续不可变 DSL 断言组成 any-of；最终业务断言和多文本 all-of 必须保留，修复后必须完整重跑 Runner。

## 9. Existing Row 与 Current Run 数据

带 Planner 观察 provenance 的稳定字面多列 RowMatch 仍是 existing-row，不得因为附近有搜索、菜单或“本次”等词就改成新建对象。只有以下条件同时成立时才插入 `capture_order_number`：

- 有真实 mutation；
- 存在 current-run producer/consumer 关系；
- 下游确实有 context consumer。

运行时 producer 必须有真实的 `sourceType`、`sourceRef`、`evidenceRef`。不能用环境变量空值、固定行、猜测值替代缺失业务数据。

## 10. Provider 与 Failover

对外支持的 Provider 仅为 `openai`、`openai_http`、`deepseek`。Provider/auth/quota/model-availability 和持续传输失败必须在原阶段切换，显式链优先；未配置显式链且 `AGENT_LLM_AUTO_FAILOVER=true` 时，只在这三个 Provider 中自动发现本地配置完整的候选。

支持的链格式：

```dotenv
AGENT_LLM_AUTO_FAILOVER=true
AGENT_LLM_FAILOVER_PROVIDERS=openai_http,deepseek=deepseek-v4-flash
ARCHITECT_LLM_FAILOVER_PROVIDERS=
CASE_DEFINITION_VALIDATION_LLM_FAILOVER_PROVIDERS=
PLANNER_LLM_FAILOVER_PROVIDERS=
GENERATOR_LLM_FAILOVER_PROVIDERS=
HEALER_LLM_FAILOVER_PROVIDERS=
```

Provider 失败不会重新启动页面探索，也不会被重新分类为普通模型输出错误。Failover 成功仍不代表测试成功，候选必须继续通过所有业务和 Runner 门禁。

## 11. 平台结果与对外失败摘要

批次运行时，父 Job 在既有 `result.cases` 数组中增量发布已完成子用例。客户端直接读取每项 `failure_reason`，无需等待整批结束或新增平台字段。

Job 最终恢复为 PASS 时会清除中间 `error`；`result.success`、`terminal_status` 和 Job Error 状态保持一致。`completed` 只表示后台任务结束，不等于业务通过。

测试人员可见的 `summary`/`failure_reason` 是脱敏的中文业务说明，并附带 `解决建议` 或 `建议检查`。Runner 原始堆栈、路径、凭据和内部合同诊断只进入 Agent 内部审计。目标站点 HTTP 错误与 Agent 内部实现错误分开呈现。

## 12. 更深入的契约

- [项目上下文与职责边界](PROJECT_CONTEXT.md)
- [MCP 外部平台集成](MCP_EXTERNAL_PLATFORM_INTEGRATION.md)
- [固定 Agent 部署](PLATFORM_MCP_DEPLOYMENT.md)
- [平台适配说明](AGENTIC_TEST_PLATFORM_ADAPTATION.md)
- [Harness 工程目标](HARNESS_ENGINEERING_GOAL.md)
- [P0 自主恢复规范](P0_FINAL.md)
- [后续演进指导](NEXT_PHASE_GUIDE.md)
