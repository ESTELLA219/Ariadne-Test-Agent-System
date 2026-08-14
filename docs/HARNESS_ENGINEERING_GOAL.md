# Harness Engineering：当前 Agent 闭环架构、已实现状态与演进边界

> 状态同步：2026-08-12。本文最初是 Harness Engineering v1 的实施 Goal；Phase 0–2、Phase 4 及其核心门禁现已落入当前代码，Phase 3 的 Agent 侧交付契约也已接入外部平台。对外模型配置仅支持 `openai`、`openai_http` 和 `deepseek`。保留详细条目作为实现约束和回归依据，不能再把它们理解为尚未开始的“未来设计”。

当前架构、恢复责任和运行计数说明见 [Agent 执行架构与持续自修复契约](DELIVERY_STABILIZATION_CHANGELOG_2026-08-12.md)。

当前实现还在原有 `AgentService`、状态模型和 Planner / Generator / Runner / Healer 中完成，没有新增 Agent 或第二套 Orchestrator。Full Auto 使用一个成功优先的证据驱动循环：每次 Runner 失败重新 Triage，只由一个 Recovery Owner 提出下一 Candidate；被门禁拒绝的 Proposal 在有界 Proposal 预算内重提，不消耗 Runner Candidate。默认及最多允许 50 个不同 Runner Candidate、每个 Failure Episode 20 个 Proposal 和 43200 秒恢复时间，同时保留重复代码、等价行为策略和不可变业务意图门禁。单次空计划、空/非法代码、业务动作覆盖缺口或等价 Healer Proposal 都不能直接结束任务。

> 本文档可以直接作为 Codex 的实现 Goal。执行前必须先阅读仓库中的 `AGENTS.md`、`docs/PROJECT_CONTEXT.md`、`docs/P0_FINAL.md` 和 `docs/NEXT_PHASE_GUIDE.md`，并以实际代码和测试为准，不得仅按本文档中的文件名或历史判断盲目修改。

## 1. Goal

在当前 `Planner -> Generator -> Runner -> Healer` 架构上完成 Harness Engineering v1 的收口和加固，使 Playwright UI 自动化链路具备统一执行权威、不可变业务意图、确定性失败路由、受控恢复、完整审计和可导出的成功修复经验。

本 Goal 不是从零重建 Harness。仓库已经具有结构化 `HealingInput`、Runner 诊断、失败指纹、确定性 triage、多轮恢复、Healer 补丁门禁、修复历史和终态分类。实现时必须复用这些能力，只补齐缺口，不得创建第二套平行 Orchestrator、运行状态或失败分类框架。

本 Goal 只负责 Agent 层实现。不得要求或修改 `agentic-test-platform` 源码。

## 2. 当前架构和所有权边界

开始修改前，先从当前工作树确认以下事实；如果实际代码已经变化，应在实现说明中记录差异，并基于当前实现调整方案：

- `AgentService` 及其共享 Runner/Healer 控制流程是当前全自动执行的主要实现。
- `CaseState`、`JobState`、`RunnerResult`、`HealingInput`、`HealerRunResult` 和运行产物共同构成当前运行状态，不需要新的大型 `HarnessRunState`。
- `failure_triage.py` 已有确定性分类和恢复所有者路由，不应再创建含义重叠的第二套分类器。
- `graph.py` 和 `orchestrator.py` 可能仍保留旧的一次修复流程，必须核对其真实调用者和兼容责任。
- 外部平台拥有项目、环境、账号、用例、版本、运行和报告等持久业务数据。
- Agent 在平台模式下拥有临时执行状态和验证产物，成功交付后可以被清理。
- Karate API 链路拥有独立 Planner、Generator 和失败分析路径；本 Goal 不得把 API 用例路由到 Playwright UI Harness。

## 3. 强制约束

实现全过程必须遵守：

1. 不新增 Agent，不引入 Hermes、Curator 或其他新角色。
2. 不重写 Planner、Generator、Runner 或 Healer。
3. 不创建第二套 Orchestrator、第二套运行状态存储或第二套失败分类体系。
4. 不修改 `agentic-test-platform`。
5. 不在 Agent 中建立跨运行的永久业务数据仓库。
6. 不删除原始业务断言，不弱化业务目标，不用 `.first()`、固定 DOM 索引、无限等待或跳过断言制造成功。
7. 不因单次成功修复自动修改 Shared Helper、DSL、生成规则或核心 Harness。
8. 保持既有 MCP、Streamlit、本地调试和平台调用的兼容性；新增 schema 字段优先采用可选字段和安全默认值。
9. 保留并复用 G001-G013、Runner preflight、Action DSL 校验和现有安全门禁。
10. 不把一次 Runner 失败直接判定为应用缺陷；`SUT_DEFECT` 必须继续要求可验证证据。
11. 修改前检查工作树；保留用户已有修改，不覆盖、不重置无关文件。
12. 先检查真实调用链，再改代码；不得通过复制现有实现快速制造新的平行流程。

## 4. 实施范围

### Phase 0：统一执行权威和现有契约

#### 4.0.1 梳理所有入口

检查并记录以下入口最终经过的控制器和校验 Gate：

- 单用例全自动执行；
- 套件或批量执行；
- 平台触发执行；
- 单独 Runner；
- 单独 Healer；
- 手工 DSL、手工 TS、请求中直接提供代码；
- `graph.py` 和旧 `orchestrator.py`；
- Karate API 自动执行。

#### 4.0.2 确立唯一 UI Harness 控制流程

- 将 `AgentService` 当前共享的 Runner/Healer 闭环确立为 Playwright UI 全自动运行的唯一权威实现。
- 单用例、套件和平台模式必须复用同一个核心控制函数，不得各自复制重试逻辑。
- 对旧 `graph.py`/`orchestrator.py` 不得盲目删除：先确认是否仍有外部调用者；仍需兼容时将其变成薄适配层，或明确标记为 legacy 且禁止新入口继续使用旧闭环。
- Karate API 路径保持独立，不得调用 UI Locator/DOM/截图驱动的 Healer 流程。

#### 4.0.3 消除过时契约冲突

- 找出仍假设 Agent 永久持有 case/version/report 的测试或文档。
- 按 `docs/PROJECT_CONTEXT.md` 的当前所有权修正 Agent 侧过时断言。
- 不通过重新引入本地永久 case store 让旧测试通过。

### Phase 1：加固现有 Harness 闭环

#### 4.1.1 增加不可变业务期望 Manifest

在现有 `BusinessExpectation`、`ExplicitTarget` 和 `immutable_expectations` 基础上增加规范化、可序列化的不可变期望清单。名称可按现有 schema 风格调整，但语义应等价于：

```text
ImmutableExpectationManifest
  schemaVersion
  originalRequirementHash
  businessObjects
  explicitTargets
  requiredActions
  requiredAssertions
  protectedValues
  forbiddenRelaxations
```

要求：

- Manifest 必须由原始用户需求和平台提供的不可变 generation context 生成一次，并在第一次 Generator/Healer 修改前冻结。
- 后续不得从 Healer 改写后的 DSL 或代码重新推导基准 Manifest。
- 将其作为现有 `CaseState`/`HealingInput` 的扩展字段传递，不新建独立运行状态存储。
- Planner 恢复、Generator 重生、DSL patch、Helper 参数 patch、TS patch 和整份 spec 替换都必须与同一 Manifest 校验。
- 校验失败必须产生结构化原因，并阻止代码进入 Runner。
- 允许不改变业务语义的实现差异，但不得允许删除必需动作、删除断言、替换业务对象、改变目标状态或改写受保护值。
- 对旧请求和旧状态提供向后兼容的构造或迁移逻辑。

#### 4.1.2 复用现有 triage，增加规范化报告映射

不得用以下高层类别替换现有细粒度 triage；如平台展示或报告需要，可增加只读映射层：

```text
TEST_IMPLEMENTATION_ERROR
APPLICATION_BUG
ENVIRONMENT_BLOCKED
AUTH_OR_PERMISSION_BLOCKED
TEST_DATA_REQUIRED
UNKNOWN
```

要求：

- 现有类别继续决定恢复所有者：Planner、Generator、Healer、环境或人工。
- `APPLICATION_BUG` 只能映射自经过现有证据规则确认的 `SUT_DEFECT`，不能从单次异常、超时或断言失败直接产生。
- `HUMAN_BLOCKED` 必须保留具体阻塞原因，不能伪装成测试失败。
- `UNKNOWN` 增加显式策略字段，例如 `stop` 或 `single_diagnostic_heal`。
- 平台无人值守运行默认采用有界闭环：先按 triage 回到 Planner/Generator/Healer 的正确所有者；只有明确外部阻塞、证据充分的 `SUT_DEFECT` 或内部收敛预算耗尽才形成终态。本地分阶段调试仍可显式运行单阶段诊断。
- 成功的 live Planner 输出是本次运行的观察检查点。Generator/Runner/Healer 失败不得无条件重跑 Planner；只在 triage 明确否定页面/路线观察，或当前运行的数据捕获来源缺失时回到 Planner，静态 DSL/业务覆盖缺口从 Generator 恢复。
- 详情返回必须按运行时页面形态决策：展示文本先消除空白差异，依次处理页内 modal/drawer、本地返回控件和当前页历史；仅当路由、页面标题或主标题证明当前 Page 本身是独立详情 popup 时才允许关闭 opener-backed Page。
- `UNKNOWN` 即使尝试修复失败，也不得转成 `SUT_DEFECT`。
- 策略字段必须有向后兼容处理，不得无意改变所有现有入口的默认语义。

#### 4.1.3 使整份 spec 替换可见、可控

在现有 Healer 结构化结果中明确记录修复范围，至少能区分：

```text
DSL_PATCH
HELPER_ARGS_PATCH
LOCAL_TS_PATCH
FULL_SPEC_REGENERATION
```

要求：

- 不以本 Goal 为由直接删除当前整份 spec 恢复能力。
- 为整份替换增加明确策略、审计事件和前后代码哈希。
- 新策略的默认值必须根据现有入口语义兼容设置，不能全局静默改变行为。
- 平台无人值守执行必须能从事件和最终报告看出曾发生整份替换。
- 整份替换仍必须通过不可变 Manifest、G001-G013、Runner preflight 和现有安全检查。

#### 4.1.4 增加强类型 Harness 时间线

在现有 Job/Case events 上增加统一的强类型审计事件或投影，不创建新的控制状态机。每个关键决策至少记录：

```text
timestamp
runId / caseId（仅作关联，不复制业务对象）
stage
eventType
attemptNumber
failureFingerprint
triageCategory
normalizedCategory
recoveryOwner
decision
reason
patchScope
beforeCodeHash
afterCodeHash
artifactReferences
terminalStatus
```

要求：

- 统一使用一个事件构造/写入入口，避免不同分支产生格式不同的字典。
- 保留现有事件消费者的兼容性。
- 时间线必须覆盖初始 Runner、triage、Planner/Generator 恢复、每次 Healer、校验拒绝、重复失败停止和最终终态。
- 不在事件中保存密码、token、cookie、完整请求头、完整 DOM 或未经处理的控制台内容。
- 最终报告能够读取该时间线，而不需要重新解析自由文本日志。

#### 4.1.5 封闭所有最终校验绕过路径

检查所有可执行 Playwright TS 的入口，确保在真正运行前统一经过：

1. 不可变 Manifest 校验；
2. Action DSL 最终校验（适用时）；
3. 规范化渲染或来源标记；
4. G001-G013 和现有静态安全规则；
5. Helper import/调用契约检查；
6. Runner runtime preflight。

手工 TS、请求直接提供 TS、Healer TS patch、整份 spec 替换、套件生成代码和平台触发代码都不得绕过最终 Gate。失败时返回结构化失败，不得继续运行。

### Phase 2：导出经过验证的 Repair Episode

本阶段只实现“当前运行内生成并随结果导出”，不实现 Agent 本地跨运行持久化或历史检索。

#### 4.2.1 定义 Repair Episode Export schema

新增可选、版本化的导出结构，至少包含：

```text
schemaVersion
episodeId
failureFingerprint
triageCategory
normalizedCategory
failureStage
semanticTargetSummary
evidenceSummary
repairOwner
patchScope
patchSummary
beforeCodeHash
afterCodeHash
verificationStatus
immutableIntentPreserved
compatibility
provenance
createdAt
```

`compatibility` 至少能够表达 DSL schema、Helper/Generator 版本或哈希、执行类型以及必要的站点来源摘要，防止未来把旧修复盲目用于不兼容环境。

#### 4.2.2 严格限定生成条件

只有同时满足以下条件才能生成 Episode：

- 初始 Runner 存在真实失败；
- 系统进行了可识别的修复；
- 修复后的代码通过所有静态和不可变意图门禁；
- Runner 重新执行并真实通过；
- 最终终态为 `PASSED`；
- 没有检测到断言弱化或业务目标改变。

以下情况不得生成可复用 Episode：

- `SUT_DEFECT`；
- `HUMAN_BLOCKED`；
- `INTERNAL_AUTOMATION_FAILURE`；
- 未执行的 dry-run；
- 仅靠跳过、删除或弱化断言得到的结果；
- 没有 Runner 复验的代码修改。

#### 4.2.3 脱敏和临时交付

- 只保存摘要、稳定标识和哈希，不保存密码、token、cookie、授权头、完整表单值或原始 DOM。
- 对 URL query、控制台、网络证据和业务数据使用现有脱敏逻辑；缺少统一逻辑时建立一个共享脱敏入口并覆盖测试。
- Episode 可以写入当前运行的临时 artifact，并作为 Agent 结构化结果/报告的可选部分交付。
- 平台交付完成后的 Agent 临时清理行为保持不变。
- 不建立本地全局索引，不实现 `find_similar_repairs`，不声称具有跨运行学习能力。

### Phase 3：当前平台边界与持久学习扩展契约

当前 Agent 已能在通过 Runner 复验后输出脱敏 Repair Episode，并通过现有 MCP/HTTP 交付边界把运行结果交还平台；耐久存储、租户隔离和跨运行检索继续由外部平台负责。真正启用跨运行学习时，平台契约至少必须满足：

- 平台接收并持久化脱敏 Repair Episode；
- 按租户、项目、站点来源和兼容版本隔离；
- 按失败指纹和语义目标查询 Top-K；
- 支持保留期限、版本、成功/失败计数和失效标记；
- 返回证据来源和兼容性信息；
- Agent 只读取平台明确返回的候选，不扫描其他项目本地文件。

Agent 仓库不得为了满足这部分而修改平台仓库、增加隐藏数据库或把 Agent 临时 store 变成永久业务数据库。平台未返回可验证候选时，Harness 仍按当前闭环独立运行，不依赖本地隐式“记忆”。

### Phase 4：能力候选不自动晋升

本 Goal 最多允许在 Repair Episode 中记录非执行性的 `capabilityCandidate` 摘要。不得：

- 从一次修复直接修改 Shared Helper；
- 自动新增 DSL action；
- 自动修改 G001-G013；
- 自动覆盖 Planner/Generator/Healer prompt；
- 自动把候选标记为已验证公共能力。

未来只有多个兼容场景重复 Runner 验证成功，并经过回归测试和规则或人工审批后，才能进入能力资产流程。

## 5. 必须补充的测试

优先扩展现有测试文件和 fixture；只有职责明确且现有文件不适合时才创建新测试模块。

### 5.1 单元测试

至少覆盖：

- Manifest 从原始需求生成后保持冻结；
- Planner/Generator/Healer 删除必需断言时被拒绝；
- 改变业务对象、目标状态或受保护值时被拒绝；
- 合法的语义等价实现差异被允许；
- 旧 CaseState/HealingInput 缺少新字段时仍可读取；
- triage 细分类到高层报告分类的确定映射；
- 平台 `UNKNOWN=stop` 和本地显式单次诊断策略；
- `SUT_DEFECT` 不会由单次 Runner 失败产生；
- 每种 patch scope 的序列化和时间线事件；
- 整份 spec 替换仍经过全部 Gate；
- 时间线字段、顺序和兼容性；
- Repair Episode 仅在真实修复后 Runner PASS 时生成；
- 阻塞、应用缺陷、内部失败和未复验修改不生成 Episode；
- URL、网络、控制台和凭证字段的脱敏；
- 重复失败指纹和无进展修复能在上限内停止。

### 5.2 集成/回归测试

至少覆盖：

1. 初始 Runner 失败 -> triage -> Healer 局部修复 -> Runner PASS -> 生成 Episode。
2. 相同失败和相同代码连续出现 -> 受控停止，不无限循环。
3. Planner 或 Generator 是正确恢复所有者时，不直接跳到 Healer。
4. 环境、认证、权限或测试数据阻塞 -> 不调用不合适的 Healer。
5. 有充分业务证据的后置条件失败 -> `SUT_DEFECT`，不生成 Episode。
6. 手工 TS、请求 TS、Healer TS 和整份替换都不能绕过 G001-G013/Runner preflight。
7. 单用例、套件和平台模式使用相同核心闭环及终态语义。
8. 平台交付成功后临时状态仍按现有规则清理，但交付结果包含可选的审计摘要/Episode。
9. legacy 入口若保留，行为由薄适配层进入权威流程，或明确拒绝新闭环调用。
10. Karate API 用例保持 API 路由，不进入 Playwright UI Harness。
11. 现有 order/order-management、view/detail、固定索引拒绝和歧义候选测试继续通过。

### 5.3 验证要求

- 先运行与改动直接相关的单元测试。
- 再运行 P0 healing、closed-loop、failure triage、service、platform delivery 和本地 route-asset 兼容性相关回归测试；平台托管路径仍须验证 `generation_context`，不能以 Agent route asset 代替。
- 再运行 Agent Python 全量测试。
- 若改动触及生成的 Playwright 代码、Helper 契约或静态规则，运行对应 Node/Playwright helper 测试和 TypeScript 检查。
- 测试因锁文件、环境、浏览器或外部平台不可用而不能执行时，必须区分“环境未验证”和“代码测试失败”，不得宣称通过。
- 不得为了让旧测试通过而恢复已废弃的 Agent 永久业务数据所有权。

## 6. 完成标准

只有同时满足以下条件才能宣布本 Goal 完成：

1. Playwright UI 全自动运行只有一个权威 Harness 控制闭环。
2. 单用例、套件和平台模式复用相同 Runner/Healer 控制逻辑。
3. 所有可执行代码入口都经过统一最终 Gate。
4. 不可变业务 Manifest 在修复前冻结，并能阻止业务意图弱化。
5. 现有细粒度 triage 保留，高层分类只作为报告映射。
6. `UNKNOWN` 行为显式、受控且有测试。
7. 每一轮诊断、路由、补丁、门禁、重跑和终止都有强类型审计事件。
8. 整份 spec 替换具有明确范围、策略、哈希和审计记录。
9. 只有 Runner 验证通过且业务意图保持不变的修复才导出 Repair Episode。
10. Episode 已脱敏、版本化、包含兼容性和证据来源信息。
11. Agent 没有新增跨运行永久业务数据仓库或历史检索伪实现。
12. Karate API 行为没有被 UI Harness 改造破坏。
13. 相关测试和全量可运行测试通过；所有未执行验证被明确列出。
14. 没有新增 Agent，没有修改 `agentic-test-platform`，没有平行状态机或分类器。

## 7. 明确不在本 Goal 内

- 平台 Repair Episode 数据表、API 或查询界面；
- 跨租户、跨项目历史经验检索；
- 自动将历史经验注入 Healer；
- 自动修改 Shared Helper、DSL、校验规则或核心 prompt；
- 新增 Capability Curator/Hermes Agent；
- 将 Karate API 和 Playwright UI 强行合并为同一个修复协议；
- Agent 进程重启后的永久任务恢复机制；
- 与本 Goal 无关的 Streamlit UI 重构；
- 针对某个具体业务页面硬编码 Locator 或流程补丁。

## 8. Codex 执行方式

1. 先检查当前工作树和真实调用路径，列出已有能力、缺口及准备修改的文件。
2. 按 Phase 0 -> Phase 1 -> Phase 2 的依赖顺序连续实施，不要先创建抽象空壳。
3. 每完成一个阶段运行针对性测试，再进入下一阶段。
4. 遇到平台持久化需求时停在 Agent 的导出边界，不得以本地数据库绕过限制。
5. 保持修改集中、可回滚、向后兼容；避免无关格式化和大规模重命名。
6. 最终交付必须说明：
   - 实际统一了哪些入口；
   - 新增或扩展了哪些 schema；
   - 哪些安全门禁覆盖了哪些执行路径；
   - Repair Episode 在何时生成、如何脱敏、交付后如何清理；
   - 修改的文件；
   - 执行的测试及结果；
   - 未验证项和仍依赖平台契约的后续工作。

不要把“写完 schema”或“单元测试通过”视为完成。最终结果必须证明真实执行入口已收口、业务意图门禁能够阻止危险修复、循环能够受控终止，并且跨运行持久化边界没有被破坏。

## 9. 2026-08-11 自主收敛加固基线

- 平台只有一个可识别直接父版本时，Harness 将其视为子用例的确定性前置路线：从自包含 Playwright 源码的 case body 恢复受支持、路线安全的 Action DSL 前缀，通过已有 Planner replay 和 Generator composition 执行。多个父版本因无确定顺序，只提供紧凑证据。
- 父源码中的共享 Helper bundle 不进入模型上下文；上下文保留平台 ID、摘要、哈希、步骤和有界 case-body excerpt，避免父用例把 Generator prompt 推高到不可控规模。
- Planner 浏览器工具词汇和 Generator Action DSL 严格分层。`browser_snapshot` 不可执行；`browser_navigate` 仅在与配置的初始 URL 完全相同时可作为冗余动作移除。
- Provider 错误无论以异常还是失败结果返回，都在原阶段处理：显式 failover 链优先，未声明时只在 `openai`、`openai_http`、`deepseek` 三个对外支持 Provider 中自动发现本地已完整配置的候选。Provider 全部不可用属于环境级终态，不会触发新的页面探索轮次。
- 平台密码登录 setup 使用当前任务的 `TEST_USERNAME`、`TEST_PASSWORD`、`TEST_CAPTCHA`，支持从 `imageCode` 等登录模板字段解析固定测试码；父版本字面量不会跨任务复用。
- Planner setup 通过有界语义快照等待 SPA 表单挂载。一次只看到启动 Logo 的快照不构成登录失败，表单就绪后立即输入并提交。
- Manifest 以 DSL/TS 动作语义验证“返回详情”等流程要求；Action DSL 产物按结构脱敏，保持 JSON 可解析和 env 绑定不变。
- 平台批次运行期间增量发布 `result.cases`，保证已结束子项始终有具体 `failure_reason`，不要求修改外部平台接口或前端。
- 回归必须覆盖父上下文压缩、父 setup 恢复、多父无序保护、浏览器工具词汇清理、失败结果 failover、用例定义校验 failover，以及 provider 故障不重启 Planner。
- 用例定义冲突模型在全部 provider 暂时不可用或输出无法修复时，不再把 advisory gate 变成新的终止点；Harness 记录 `deferred_to_pipeline`，保持原始 instruction 不变，并让 Planner、Generator、不可变 Manifest 和 Runner 继续交叉验证。独立二次确认的描述与步骤/预期冲突也不再终止执行：Harness 记录冲突并生成步骤与预期优先、描述次要的运行 instruction；无冲突时保留原 instruction，让两者结合探索。
- Planner setup 会识别已有工作台、导航菜单、应用入口或门户选择等耐久认证面，避免在浏览器已登录时等待不存在的登录表单；这不是跳过认证，而是基于当前页面证据确认前置状态已满足。
- 详情恢复先处理当前应用内的 modal/drawer/返回控件，再判断 opener 页签关系，防止从工作台打开的业务应用在关闭详情弹窗时被整体关闭并错误退回工作台。
- Runner 的结构化 `POSTCONDITION_FAILED` 先按登录后中间态、详情形状、弹窗等专门契约分流，剩余断言错误归 `postcondition_oracle_gap`，默认只回 Generator/Healer，不因快照中出现 `e401`、`e403` 这类可访问性引用而回到 Planner。
- 目标状态对账只能引用不可变 DSL 中更后的断言，并且该标记必须已在活动页标题或可访问性快照中被真实观察到；不得从任意页面文本发明替代断言，不得弱化多文本 all-of 业务检查，修复后必须完整重跑 Runner。
- 新鲜 Planner 会话的 setup 重放失败时，恢复路径仅保留当前运行绑定的登录前缀并丢弃失效的登录后路线，使 `TEST_USERNAME`、`TEST_PASSWORD`、`TEST_CAPTCHA` 继续注入，不再退化为空 setup 的登录页观察。
- Job 最终恢复为 PASS 时清除早先的中间 `error`；批次父结果、子结果、终态和错误字段保持一致，避免 UI 把已经通过的用例显示为失败。
- 直接父源码中的 regex any-of 断言和 `toHaveURL` checkpoint 按原顺序恢复；setup assertion corpus 参与 Manifest 去重和排序，不能在 child 业务结束后再次追加登录/门户断言。同一导航内的 URL checkpoint 与页面标记可构成 G010 组合证据，checkpoint 不能跨后续导航复用。
- 运行时对象捕获必须由真实 mutation、current-run 关系和下游 context consumer 共同证明。Planner 现场观察到的字面表格业务键（包括“稳定标识 + 名称/状态”等多列组合）保持为 existing-row contract，绝不能被归一化成 `createdOrderNumber`。
- Action DSL schema 接受表格字面值的 `valueSource/evidenceRef` provenance，并把受支持的结构化 postcondition 无损归一到既有 `postconditionTexts/postconditionFromContext`；未知类型仍 fail closed，避免提示、模型和校验器互相逼迫出无效修复。
- 详情契约会从最近可见的 dialog/drawer/tabpanel 边界、ARIA dialog/heading、页面标题、详情正文和 URL 提取稳定证据；`查看`、`查看详情`、`详情` 等操作标签不会进入详情正文。除非用例明确要求 Modal，否则 Modal、Drawer、详情页和内容面板可统一按形态无关契约验证。
- Action DSL 运行时归一化会过滤未闭合引号等解析残片，并跳过步骤中仅用于描述控件的程序性短语；有效预期结果仍由不可变 Manifest 保护，未知结构化 postcondition 继续 fail closed。
- 平台/Streamlit 对外的失败摘要由结构化诊断生成脱敏中文说明和 `解决建议`/`建议检查`；原始 Runner 堆栈、文件路径和内部合同诊断只进入内部审计，不会成为“联系 Agent 管理员”的测试人员提示。
