# 项目上下文与职责边界

> 已与 2026-08-11 的 Agent 实现同步。

对外模型配置只支持 `openai`、`openai_http` 和 `deepseek`；其他 Provider 名称不属于平台部署契约。

## 必须遵守的边界

本仓库仅实现 Agent 层。它接收现有任务、URL/环境标识符、可选的已准备测试用例上下文、不可变的平台 `generation_context` 以及当前执行配置。它返回现有的结构化计划、Action DSL、Playwright 源码、执行结果、恢复审计和证据引用，并且不改变公开 API/MCP 的结构。

同级的 `agentic-test-platform` 集成当前处于启用状态。Agent 侧的改进不应要求对该项目进行源代码修改。

## 职责归属

外部平台是以下持久化数据的权威记录系统：

- 项目、环境、账号和受保护凭据；
- 测试用例、前置条件图、版本和审批；
- 平台原生运行记录、报告和面向用户的报告索引。

本仓库负责：

- Architect、Planner/Explorer、Generator、Runner 和 Healer 的执行；
- Action DSL 以及基于 Helper 的确定性 Playwright 代码生成；
- 失败分类、有界恢复、不可变意图校验以及 Runner 验证；
- 临时 Job/测试用例/测试套件、截图、Trace、修复历史和 Harness 时间线；
- 通过平台现有 HTTP 契约进行自包含源码打包和交付。

由平台触发的 Agent 状态是临时状态。在一个已验证版本以及平台原生运行记录/报告完成归档后，本次交付创建的业务产物会被移除，只保留精简的 Job 摘要和平台 ID。仓库本地的历史路由资产仅为现有本地/调试兼容性而保留；远程平台工具不会读取、匹配、提升或写入这些资产。

## 权威执行架构

```text
Streamlit 调试 UI 或 MCP 适配器
               |
               v
         AgentService + Job 存储
               |
               v
Planner/Explorer -> Generator -> Runner -> 确定性失败分类
       ^              ^             |
       |              |             v
       +------ 正确的恢复责任方 / Healer
                              |
                              v
                    不可变校验 + 结构校验门控
                              |
                              v
                   经 Runner 验证的最终代码
                              |
                              v
                 平台版本/运行记录/报告
```

`AgentService` 是权威的 Full Auto Harness。MCP 和 Streamlit 都调用服务层；它们不得再创建第二套重试状态机。Runner 始终是唯一的 PASS/FAIL 判定权威。在 Runner 验证完整最终代码之前，Planner、Generator 和 Healer 的输出都只能视为候选结果。

Karate API 编写仍是一条独立的策略路径，并使用平台原生 Karate Runner。它不得被路由到 UI Locator/DOM/截图修复流程中。

## 支持的运行模式

- Full Auto：一个现有测试用例通过有界的全新 Planner → Generator → Runner → 分类/恢复轮次执行，中途不需要用户输入。
- Platform batch Auto：平台拥有的测试用例独立运行，使用临时凭据，并且只回写经过验证的自包含源码。
- Architect split：在测试用例 Auto 之前，显式将一个较宽泛需求拆分。
- Staged/debug：Architect、Planner、Generator、Runner 和 Healer 仍可被单独调用和编辑，用于本地诊断。

不得将 Staged 模式误认为生产环境的回退方案。失败的 Auto 任务不能要求测试人员修复 Agent 内部逻辑，也不能要求其联系 Agent 管理员。

## 恢复契约

当前恢复采用成功优先的单层 Candidate 循环：`Local Runner FAIL → 最新 Failure Evidence → Triage → Planner/Generator/Healer 唯一 Owner → 新 Candidate → Local Runner`。默认及上限为 50 个不同 Candidate、每个 Failure Episode 20 个 Proposal、43200 秒恢复总时限。相同代码或未变化的 Failure Evidence + Behavior + Strategy 组合在 Runner 前拒绝，不消耗 Candidate。Generator/Healer 不在 Full Auto 内部自行调用 Runner；平台 Run/Report 只在 Local PASS 后执行。

Dynamic TargetReached 使用当前 Requirement/最终 Expected/最终 Step 与最新 snapshot 的确定性通用匹配，不调用 LLM。正式模式为 `hard`，可用 `shadow` 做观察验证或 `off` 紧急回退。

- 在一个冻结的 Manifest 中保留原始业务目标、目标对象、取值、步骤和断言。
- 将页面/计划错误路由给 Planner，将 DSL/覆盖错误路由给 Generator，将本地可执行交互错误路由给 Healer，将明确的外部条件路由到环境/测试数据处理。
- 将成功的实时 Planner 计划视为本次运行范围内的观察检查点。除非失败分类明确判定该观察已失效，否则从该检查点继续 Generator/Runner 恢复；只有实时采集证据缺口才强制重新进入 Planner，而静态业务覆盖缺口仍应留在 Generator。
- 持续携带已脱敏的当前页面 URL/快照、结构化 Runner 诊断、失败与策略指纹以及修复历史。
- 在再次执行 Runner 之前拒绝等价代码/行为，并要求采用不同策略或不同修复层。
- 使用有界轮次、重复失败次数限制和总耗时限制；绝不允许无限重试/无限探索。
- 只有经过 Runner 验证的完整 TypeScript 才能被接受为最终代码。
- 不得将内部失败发布为 SUT 缺陷。`SUT_DEFECT` 需要稳定、重复出现的业务证据；`HUMAN_BLOCKED` 需要明确的外部操作/取值。
- 在 `// <platform-case-body>` 边界压缩平台父级源码。一个已识别的直接父级可以提供确定性的、路由安全的 Setup 前缀；除非平台契约提供顺序，否则多个父级仍只作为无序证据。
- 按原始顺序恢复父级正则替代项和已观察到的 URL 检查点。属于 Setup 的断言应保留在 Setup/子任务边界，并从子任务尾部 Manifest 恢复中排除。G010 只有在同一次导航中存在新观察到的 URL 检查点时才接受页面标记；较旧的检查点不能跨越后续导航继续生效。
- 不得让仅供 Planner 使用的 `browser_*` 命令进入可执行 Action DSL。Provider 故障应保留在其原始模型阶段，并采用有界 Failover，而不是重新启动浏览器探索。
- 将从父级版本恢复的密码登录 Setup 重新绑定到当前平台运行时凭据。必须先通过有界语义快照等待确认 SPA 登录字段已经挂载，再进行确定性输入；绝不能重放历史凭据字面量。如果已经存在稳定的已认证工作台/导航界面，则将登录视为已满足，并基于该证据继续执行。
- 将流程性的返回要求视为 Action DSL 语义，例如 `return_from_detail`，而不是必须在页面上可见的字面文本。不可变校验必须同时在 DSL 和 TypeScript 中保留该动作。Helper 会规范化显示空白，解析页面内 Modal/Drawer 和本地返回控件，优先使用页面历史，并且在通过 opener 关闭页面之前，要求先证明路由/标题/Heading 符合预期。
- 详情断言归一化优先读取当前活动页最近的可见 dialog/drawer/tabpanel 边界、ARIA dialog/heading 标题、页面标题、详情正文和已观察 URL；“查看/查看详情/详情”等触发控件文案不得冒充详情内容。除非原始需求明确要求 Modal 形态，否则 Modal、Drawer、详情页和内容面板可使用形态无关的断言；明确的 Modal 需求仍保持形态约束。
- Action DSL 运行时归一化会删除未闭合引号等解析残片，并跳过步骤中用于描述控件的程序性短语，避免把解析错误或“点击某按钮”冻结为不可变页面断言。合法预期结果仍由 Manifest 保护；未知结构化 postcondition 继续 fail closed。
- 将 LLM 测试用例定义检查视为建议性的预检：独立确认的“描述”与“步骤/预期结果”冲突会被记录，并转化为本次运行范围内的优先级指令，其中步骤和预期结果为权威来源，描述为次要来源；随后仍继续通过 Planner、Generator、Manifest 和 Runner 校验。若 Provider/传输/结构化输出修复全部耗尽，则记录 `deferred_to_pipeline` 并保留原始指令。不存在冲突时，原始指令会将描述和结构化步骤一起用于探索。
- 在更具体的登录后/详情页/Modal 契约之后，将结构化 `POSTCONDITION_FAILED` 视为 Oracle/已到达状态问题。不得从 `e401`/`e403` 之类的 Accessibility Ref 推断认证失败；只有带上下文的 HTTP 401/403 证据才属于认证证据。
- 失败的过渡性断言只能与活动页面上能够明确证明的后续不可变 DSL 断言进行对账。必须保留下游最终断言以及 All-of 语义，然后要求完整 Runner 再重新通过一次。单独这一类失败不会重新启动 Planner。
- 如果确定性的 Setup Replay 失败，则进入新的 Planner Session 时只保留当前运行绑定的登录前缀，并丢弃过期的登录后路由。运行时凭据必须继续可用，同时不能暴露其字面量。
- 在字面量列匹配和多列匹配中，保留 Planner 观察到的现有行来源信息。一个稳定的字面量标识符加上其他字面量佐证列代表的是已有记录，而不是当前运行中发生变更的证据；运行时采集需要另行证明生产者/消费者关系。

## 服务与 MCP 行为

平台旧客户端若固定发送 `auto_recovery_max_cycles=3`，Agent MCP 将该历史 sentinel 兼容为默认成功优先预算 50；其他显式预算保持调用方设置。详见 [Agent 执行架构与持续自修复契约](DELIVERY_STABILIZATION_CHANGELOG_2026-08-12.md)。

长时间运行的工具会返回 `job_id`，并通过 `get_job_status` 观察；报告通过 `get_run_report` 读取。对于远程 Bearer 客户端，Job 绑定到其 Owner。取消操作会向批处理父/子 Job 以及 Runner 进程传播。

当一个平台批处理仍在运行时，每个已经完成的子任务都会立即发布到父级现有的 `result.cases` 数组中；如果该子任务失败，则其中会包含非空失败原因。这属于现有 Wire Shape 中的增量值，而不是新增 API 字段。

当一个子任务经过内部恢复后最终通过，其临时 Job Error 会被清除，从而避免 Job 状态与 `result.success` 相互矛盾。失败的子任务会保留其具体的公开失败原因。

公开失败原因按失败阶段和结构化诊断生成脱敏的业务摘要，并附带 `解决建议` 或 `建议检查`。测试人员可直接看到“缺少哪个控件/字段、预期与实际是什么以及下一步检查什么”；Runner 原始堆栈、文件路径、凭据和内部合同诊断只保留在内部时间线或审计产物中。

生产服务在进程重启后，会将遗留的 `queued/running` JSON 状态对账为终止状态 `failed + interrupted_by_restart`，因为旧进程中的 Python 线程任务无法跨进程存活。这属于状态对账，而不是进程内恢复；它能够避免永久轮询，同时保留由平台负责的持久化数据。

在修改本仓库之前，必须保留这些边界以及现有 Wire Contract。
