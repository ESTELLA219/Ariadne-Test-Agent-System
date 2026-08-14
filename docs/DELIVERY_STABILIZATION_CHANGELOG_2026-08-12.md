# Agent 执行架构与持续自修复契约

> 本文描述当前系统的架构模型、调用链、状态流和职责边界，不记录改动时间线。发生冲突时，以当前代码和 `AGENTS.md` 为准。

## 1. 架构模型：从 A 到 B

### 架构 A：多层恢复与重复验证

```text
Planner
  -> Generator
      -> Generator 内部 Runner 验证
          -> Healer
              -> Runner
                  -> 外层 Closed Loop
                      -> Planner / Generator / Healer
```

架构 A 的恢复责任不唯一：同一个失败可能在 Generator 内部验证、Healer、Runner 和外层闭环之间重复传递；相同上下文、相同代码和相同失败也可能被多次生成和执行。固定轮次只能限制次数，不能判断候选是否真正改变。

### 架构 B：单层证据驱动 Candidate 恢复

```text
Planner -> Generator -> Local Runner
                         |
                         v
                       FAIL
                         |
                 最新 Failure Evidence
                         |
                       Triage
                         |
          Planner / Generator / Healer 三选一
                         |
                    新 Candidate
                         |
                    Local Runner
                         |
                 Local PASS -> Platform Run/Report
```

架构 B 只有一个恢复循环和一个真实执行权威。Generator 只生成 Candidate，Healer 只修复 Candidate，Local Runner 负责从初始 URL 完整执行并产生 Failure Evidence；平台 Runner 只在 Local PASS 后生成持久化 Run/Report。Planner Recovery 后，Generator 只是把新计划编译成 Candidate，不构成第二个 Recovery Owner。

平台仍负责环境、账号、用例、版本、Run 和 Report 的持久化；Agent 只维护本次执行所需的临时上下文、候选、证据和恢复审计。

## 2. 当前真实主链

### 2.1 首次成功路径

```text
平台单用例边界
  -> generation_context / 直接父级 Setup（如有）
  -> Planner live exploration
  -> Dynamic TargetReached（确定性 shadow/hard）
  -> Generator Action DSL + Candidate TS
  -> Local Runner（唯一 Agent 侧真实验证）
  -> Local PASS
  -> 平台 Runner/Report（最终持久化）
```

平台已经提供单用例边界时，不再由 Architect 把该用例扩成额外导航或退出登录用例。一个可识别的直接父版本只作为路由安全的确定性 Setup；没有平台排序契约的多个父版本仍是无序证据。

### 2.2 失败恢复路径

```text
Local Runner FAIL
  -> 最新 Failure Evidence（活动页 URL、snapshot、结构化诊断、Trace/Report）
  -> Triage
  -> 唯一 Recovery Owner
       Planner：目标/页面/观察/计划证据失效
       Generator：DSL、代码、覆盖、Oracle 生成错误
       Healer：Locator、Scope、等待、Dialog/Drawer/Page、局部交互错误
       Stop：环境、凭据、权限、验证码/MFA、Provider、必需数据等外部阻塞
  -> 新 Proposal / 新 Candidate
  -> Local Runner
```

Planner Recovery 后 Generator 只负责把刷新后的计划物化为代码，不构成第二个 Recovery Owner。正式主链不再使用 Planner → Generator → Healer 连续套娃，也不再把内层恢复嵌套在外层 Closed Loop。

## 3. Runner 执行语义

该阶段名称代表一次 Local Runner 验证调用，不代表同一份代码被无条件重复执行。

每个被 Recovery Owner 接受的不同 Candidate 都必须从初始 URL 完整运行一次 Playwright，以证明修复后的完整 TS 仍然满足登录、导航、业务动作和最终断言。因此，失败后再次出现该阶段表示不同 Candidate 依次接受完整验证：

1. Candidate #1 运行失败；
2. Triage 使用最新证据选择 Generator 或 Healer；
3. Owner 生成 Candidate #2；
4. Candidate #2 再次由 Local Runner 从头验证；
5. 若仍失败，继续按最新 Failure Type 选择下一策略。

Runner 是有状态浏览器流程的真实权威。不能只在失败点局部执行几行代码就宣布整份 TS 可用，因为那会绕过从登录开始的完整性验证。相同 Candidate hash、相同 Failure Evidence + Behavior Fingerprint + Strategy 组合会在 Runner 前拒绝，不增加 `runner_candidate_count`。

运行记录中的计数含义：

| 字段 | 含义 |
| --- | --- |
| `runner_candidate_count` | 实际进入 Local Runner 的不同 Candidate 数量 |
| `proposal_attempts` | Owner 提出的 Candidate/Proposal 总记录 |
| `proposal_rejections` | 在 Runner 前因重复、非法或无进展而拒绝的 Proposal |
| `repair_attempt_count` | 已进入 Runner 且形成修复记录的失败/修复尝试 |
| `recovery_elapsed_seconds` | 单层恢复循环消耗的时间 |

Generator/Healer 的 `verify_with_runner` 在 Full Auto 主链中为 `false`。Generator 和 Healer 只生成/修复 Candidate；Local Runner 负责真实验证，最终 Local PASS 后才调用平台 Run/Report。因此“运行并验证 TS 代码”多次是成功优先恢复的预期行为，但同一 Candidate 重复运行不是预期行为。

## 4. 核心架构组件

### 4.1 通用 Dynamic TargetReached

实现位置：`agent/graph.py`，覆盖 `_evaluate_dynamic_target_reached`、`_target_reached_mode` 和 Planner graph forced-stop。

判定模型：

```text
Dynamic Target（Requirement / 最终 Expected / 最终 Step）
  -> 最新 fresh browser snapshot
  -> Generic deterministic match
  -> Reached / Not Reached
```

约束：

- 不调用 LLM 判断是否到达。
- 不写死门户、菜单、URL、Case 名称或业务关键词词典。
- 单独的 menu/link/button/tab 文案或 Page Title 不足以判定到达。
- 需要强主语义证据、多项独立的请求来源控件，或 Requirement 中显式目标 URL 的精确匹配。
- `PLANNER_TARGET_REACHED_MODE=shadow` 只记录命中不停止；`hard` 启用确定性 forced stop；`off` 用于紧急回退。

### 4.2 单层成功优先恢复

实现位置：`agent/service.py` 的 `_run_full_agent_runner_with_heal`、`triage_runner_failure`，以及 `agent/failure_triage.py`、`agent/runner_diagnostics.py`。

- 默认及上限：50 个不同 Runner Candidate。
- 每个 Failure Episode 默认及上限：20 个 Proposal。
- 单层恢复时间默认及上限：43200 秒。
- 旧平台仍发送固定 `auto_recovery_max_cycles=3` 时，`agent/mcp_server.py` 将这个历史 sentinel 兼容为 Agent 默认 50；其他显式值仍按调用方设置执行。
- 每次 Local Runner FAIL 都重新读取最新 evidence 并 Triage。
- Unknown internal failure 至少获得一次诊断性恢复机会。
- 明确外部阻塞直接停止，不通过机械重试掩盖。

### 4.3 Runner 职责收敛

Full Auto 中：

- Generator：只生成 Candidate。
- Healer：只修复 Candidate。
- Local Runner：唯一 Agent 侧真实执行和 Failure Evidence 来源。
- Platform Runner：仅在最终 Local PASS 后执行平台 Run/Report。

`generator_verify_with_runner=False` 和 `verify_with_runner=False` 是主链约束，防止 Generator 内部 Runner 与服务层 Runner 叠加。

### 4.4 Setup 与业务 Tail 的边界

实现位置：`agent/generator.py::compose_action_plan_with_setup`。

当确定性 Setup 已包含 `login_with_fields`，且业务 Tail 在第一个真实业务动作前再次包含认证前缀时，组合器只保留一份前置认证步骤，保留后续 chooser、断言和业务动作。真实业务动作之后的显式重新认证仍属于业务语义，不被删除。

### 4.5 登录后通用 chooser 识别

实现位置：`tests/helpers/login.ts::hasExplicitPostLoginChooser`。

部分 SPA 登录成功后仍停留在 `#/login`，门户选择项由普通 `div`/generic 容器实现，只有 click handler、`tabindex` 或 `cursor:pointer`，没有 button/link/ARIA role。登录 Helper 现在只在明确的动态 chooser prompt 边界内识别这类可见、可操作、非 disabled 选项；没有 prompt 或只有静态文字时仍不判定为登录成功。

这样登录成功的中间态不会因为仍处于 `/login` URL 或使用 generic 容器而被误判为未登录；没有动态 chooser 边界时，静态业务文本仍不能触发 post-login。

### 4.6 登录失败诊断和恢复路由

实现位置：`agent/runner_diagnostics.py`、`agent/failure_triage.py`、`agent/service.py`。

- 登录阶段 + 明确 chooser：`PORTAL_SELECTION_REQUIRED`，Owner=Generator。
- 登录阶段但无 chooser：`AUTH_STATE_NOT_READY`，Owner=Planner。
- 不再把登录 Helper 超时被 fallback 覆盖为 `LOCATOR_NOT_FOUND`/“目标控件”。
- 登录后中间态不会仅因 URL 仍含 `/login` 就被判定为认证失败；必须结合页面实时证据。

### 4.7 证据文件名不再误识别为目标 URL

实现位置：`agent/service.py::_explicit_target_url_from_instruction`。

无 scheme 的 `.png`、`.jpg`、`.trace`、`.json`、`.ts` 等 artifact 文件名不再被裸域名正则识别为目标 URL；多级真实域名仍可识别。这样不会因为“采集证据截图 `TC-xxxx.png`”而错误覆盖平台环境 URL。

### 4.8 断言极性与 Manifest 收敛

实现位置：`agent/healing.py`、`agent/generator.py`、`agent/service.py`。

- Requirement 中“未出现/不得显示/must not appear”等否定可见性预期作为独立 `negative-visibility` 契约保存，并编译为 `expect_text_not_visible`；禁止文本不会进入正向 `protected_values`。
- 每次正式恢复从原始 Requirement 派生当前 Manifest。若 Case State 中仍有旧版错误契约，则以当前通用规则重新派生，不沿用已经失效的正向冻结结果。
- 同一业务文本在“正向包含断言失败”和“移除后 Manifest 拒绝”之间交替时，恢复层把它识别为同一个停滞根因，避免不同 Candidate 在不可兼容约束之间长期振荡。

### 4.9 通用分页动作

实现位置：`agent/action_schema.py`、`agent/action_codegen.py`、`tests/helpers/pagination.ts`。

`第 N 页/page N` 归一化为 `click_pagination_page`，不再借用 `click_menu_item` 绕过通用点击 Guard。Helper 只在语义分页边界内定位唯一可见页码控件，点击后以 `aria-current`、组件 current/active 状态或跳页输入值验证页码切换完成，不包含门户、页面或业务名称硬编码。

### 4.10 已有业务值的确定性证据补全

实现位置：`agent/business_data_contract.py`、`agent/planner.py`。

Planner 已到达正确列表但遗漏规范 `EXISTING_VALUE` 文本时，系统只允许从最新 fresh table snapshot 中补全：Requirement 必须明确要求已有值，表头必须唯一匹配，单元格必须精确非空且直接存在于观察证据，并记录 observation hash。条件不完整时继续保持 `TEST_DATA_REQUIRED`，不猜测业务数据。

### 4.11 Proposal 实质进步与平台发布边界

实现位置：`agent/service.py`、`agent/healing.py`、`agent/platform_source.py`。

- Strategy 名称变化本身不算进步。执行上下文失败按“等待/状态切换 → 基于证据重建失败动作”顺序恢复；相同 Failure Evidence 下，若两个不同策略请求仍返回相同不可用输出指纹和拒绝类型，则终止该 Proposal 分支，不再遍历无关标签。
- Recovery Proposal 在进入 Local Runner 前执行不可变 Manifest 校验，避免已知违反原始意图的 Candidate 消耗一次完整执行。
- `后续页/前一页` 等相对分页结果是状态描述，不作为可见 protected value；分页返回不会被误判成详情页返回。
- Local Runner 使用仓库 Helper，平台 Runner 使用单文件 Bundle。写回前必须验证所有导入 Helper 均已进入 Bundle，打包后的自包含源码也必须验证每个 Helper 调用都有定义。分页和否定断言 Helper 与其他 Helper 使用同一发布契约。

## 5. 运行审计指标

架构 B 的运行审计应观察：

- 登录后是否直接识别 chooser，不再等待 60 秒；
- 最终 TS 中 `login_with_fields` 是否只有一个前置认证步骤；
- `runner_candidate_count` 是否只随不同 Candidate 增加；
- 同一 Candidate 是否零重复 Runner；
- `.png`/`.trace` 证据名是否不再覆盖环境 URL；
- `result.success`、`terminal_status`、Job `error` 是否一致。

## 6. 当前运行边界

- 进程重启会把旧进程遗留的 `queued/running` Job 对账为 `failed + interrupted_by_restart`；Python 线程不能跨进程继续恢复。
- 平台界面的真正运行中取消仍需要平台向 Agent 调用 `cancel_job`；Agent 不能仅靠本地状态文件中断已运行浏览器。
- CAPTCHA/MFA、人脸验证、人工审批、真实权限不足、站点不可达和必需业务数据缺失仍是外部阻塞。
- 只有最终 Local Runner PASS 的完整自包含 TS 才可发布；内部恢复耗尽不会发布未验证 Candidate。
- Agent 层与外部平台层保持边界；平台实现不属于本仓库的恢复逻辑。

## 7. 相关文档和代码入口

- [技术细节与运行契约](TECHNICAL_DETAILS.md)
- [MCP 外部平台集成](MCP_EXTERNAL_PLATFORM_INTEGRATION.md)
- [固定 Agent 部署](PLATFORM_MCP_DEPLOYMENT.md)
- [平台适配说明](AGENTIC_TEST_PLATFORM_ADAPTATION.md)
- [Harness 工程目标](HARNESS_ENGINEERING_GOAL.md)
- [P0 自主恢复规范](P0_FINAL.md)
- [后续演进指导](NEXT_PHASE_GUIDE.md)
- `agent/graph.py`
- `agent/service.py`
- `agent/generator.py`
- `agent/failure_triage.py`
- `agent/runner_diagnostics.py`
- `agent/mcp_server.py`
- `tests/helpers/login.ts`
