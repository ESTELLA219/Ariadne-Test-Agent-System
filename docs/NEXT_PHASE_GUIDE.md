# Playwright 生成与自主恢复稳定性：当前实现与后续演进指导

> 状态同步：2026-08-12。本文最初描述的“下一阶段”P0 项已经实现，以下长篇规则现在同时承担设计依据、回归清单和后续增强边界。对外模型配置仅支持 `openai`、`openai_http` 和 `deepseek`。若示例目录与现有模块不同，以当前 `agent/`、`tests/helpers/` 和 `AgentService` 为准；不得据此创建第二套流程。

当前持续自修复架构和阶段边界见 [Agent 执行架构与持续自修复契约](DELIVERY_STABILIZATION_CHANGELOG_2026-08-12.md)。

当前落地映射：

| 原指导项 | 当前实现 |
| --- | --- |
| Planner 语义路线与稳定页面识别 | `agent/planner.py`、`browser_preflight.py`、Graph 页面状态进展守卫 |
| schema 化 Action DSL 与 G001-G013 | `action_models.py`、`action_schema.py`、`generator.py`、`generator_risk.py` |
| 确定性 Helper/Resolver | `tests/helpers/`，覆盖登录、菜单、搜索、表格、弹窗、跨页、运行时捕获 |
| Runner 结构化失败和证据包 | `runner.py`、`runner_diagnostics.py`、`run_artifacts.py`、`healing.py` |
| Healer 分层 Patch 与修复记忆 | `healer.py`、`healer_strategy.py`、`repair_memory.py` |
| 跨阶段自主收敛 | `service.py` 的单层 triage 路由、Planner 观察检查点、Proposal 重提、候选去重和策略升级 |
| 详情形态与断言归一化 | `detail_contract.py`、`failure_triage.py`、`healer_strategy.py` |
| 解析残片过滤与结构化兼容 | `action_schema.py`、`healing.py` |
| 测试人员可读的失败摘要 | `service.py`、`app.py` |

用例定义冲突仍须独立二次确认，但确认的描述与步骤/预期冲突只触发步骤和预期优先、描述次要的运行 instruction，不再提前终止；无冲突时保留原 instruction 结合探索。

最新补强要求：成功 Planner 计划作为运行内检查点，静态 DSL/覆盖或 Runner 实现失败从 Generator 恢复，只有观察失效或实时捕获证据缺失才重跑 Planner；每轮恢复必须携带最新 Runner Evidence、上一 Candidate 和已尝试策略。等价/空 Healer Proposal 在 Runner 前拒绝，不消耗 Runner Candidate，并在有界 Proposal 预算内强制换策略；详情返回按 modal/drawer → 本地返回 → 当前页历史 → 已证明的独立详情 Page 顺序处理，详情断言优先使用最近可见的 dialog/drawer/tabpanel、ARIA/page title、正文和 URL 证据；操作按钮文案不能冒充详情内容。用例定义冲突仍须独立二次确认，最终成功只接受完整 Runner-verified Playwright TS。

## 1. 文档目的

本文用于说明 `Testing-Agent-main` 当前实现原则，并指导仍需渐进完成的增强。

当前系统的 Agent 主工作流必须保持不变：

```text
Planner → Generator → Runner → Healer
```

现有职责保持不变：

- **Planner**：根据测试需求生成 Markdown 测试计划。
- **Generator**：根据计划生成 DSL 和 Playwright TypeScript 代码。
- **Runner**：执行生成代码并收集运行结果。
- **Healer**：根据失败证据修复 DSL 或 Playwright 代码，再次交给 Runner 执行。

本阶段不新增 Agent，不改变节点顺序，不替换现有工作流。改造目标是在四个现有节点内部增加约束、校验、诊断和能力复用机制，降低 LLM 生成 Playwright 代码的不确定性。

---

## 2. 原始核心问题与当前防回归重点

当前失败并不主要来自 Playwright 本身，而是来自 LLM 在缺少严格约束时生成了脆弱或错误的定位与业务关联逻辑。

典型问题包括：

1. 模糊文本定位后直接使用 `.first()`：
   ```ts
   page.getByText('订单', { exact: false }).first()
   ```
   实际可能匹配隐藏的“订单管理”，而不是可见的“订单”菜单。

2. 根据需求中的概念直接猜测页面文案：
   ```ts
   actionText: '查看'
   ```
   实际页面按钮可能叫“详情”。

3. 使用固定序号定位动态业务对象：
   ```ts
   serial: '6'
   ```
   页面排序或数据变化后，第 6 行不再是目标订单。

4. 定位范围过大：
   ```ts
   page.getByText('订单')
   ```
   可能同时匹配侧边栏、面包屑、页面标题、隐藏模板或弹窗。

5. 关键操作缺少后置条件：
   ```ts
   await button.click();
   ```
   点击完成不等于业务动作完成。

6. Runner 只返回通用 Playwright 错误：
   ```text
   expect(locator).toBeVisible() failed
   ```
   Healer 需要重新分析大量日志，无法稳定选择修复策略。

7. Healer 只修复本次生成代码，没有将成功修复沉淀为可复用能力。

这些问题不能仅靠修改单次生成的 TypeScript 代码解决，也不能只依赖增加 Prompt 规则。需要同时改造 Planner 输出契约、Generator 生成约束、Runner 诊断能力和 Healer 的修复优先级。

---

## 3. 本阶段总体目标

本阶段要实现以下五个目标：

1. **减少危险 Playwright 代码进入 Runner。**
2. **让常见动作优先通过稳定 Helper 执行，而不是由 LLM自由生成底层定位器。**
3. **让 Runner 能识别“找不到、隐藏、歧义、选错元素”等具体失败类型。**
4. **让 Healer 优先修复 DSL 和 Helper 参数，而不是直接重写大段 TS。**
5. **为后续能力沉淀建立结构化数据基础。**

目标不是保证 LLM 永远生成正确代码，而是建立防线：

```text
生成约束 → 静态检查 → 运行时确定性定位 → 结构化诊断 → 分层修复
```

---

## 4. 不可变约束

### 4.1 Agent 拓扑不可改变

必须继续使用：

```text
Planner → Generator → Runner → Healer
```

禁止在主链路中新增 Explorer、Grounder、Validator 等独立 Agent 节点。

若需要类似功能，应作为现有节点内部模块实现，例如：

- Generator 内部静态校验器
- Runner 内部 Locator Resolver
- Runner 内部失败分类器
- Healer 内部修复策略选择器

### 4.2 Planner 继续输出 Markdown

Planner 不改为 JSON-only 输出。

可以要求 Markdown 使用稳定结构，但仍应保持可读、可审查。

### 4.3 Generator 继续同时输出 DSL 和 Playwright

不能取消现有 Playwright 代码产物。

改造方向是：

```text
Planner Markdown
→ Generator 生成 DSL
→ Generator 基于 DSL 和 Helper 生成 Playwright
```

DSL 应成为主要语义来源，Playwright 是可执行产物。

### 4.4 Runner 继续执行生成代码

Runner 可以增加执行前检查和执行后诊断，但不能改变为另一个生成 Agent。

### 4.5 Healer 继续承担失败修复

Healer 可以修复：

1. DSL 参数
2. Helper 调用参数
3. 局部 Playwright 代码

修复优先级必须从高层到低层，避免默认直接重写 TS。

---

## 5. 改造原则

### 5.1 LLM 描述意图，确定性代码处理细节

LLM 适合决定：

- 业务步骤是什么
- 目标元素是什么语义
- 成功后的页面状态是什么
- 哪个业务变量应跨步骤传递
- 哪个 Helper 能完成动作

确定性代码应负责：

- 过滤隐藏元素
- 处理多个候选
- role、label、testid 的优先级
- 点击前可见性和可操作性检查
- 点击后的状态验证
- 失败信息采集

### 5.2 禁止把 DOM 顺序当成业务语义

除非有明确依据，否则禁止依赖：

- `.first()`
- `.last()`
- `.nth()`
- 第 N 行
- 最新一条
- DOM 中第一个同名文本

### 5.3 业务对象必须使用稳定标识关联

跨页面操作应优先使用：

- 订单号
- 用户 ID
- 手机号
- 票种名称
- 创建时间
- API 返回的业务主键

避免使用页面序号。

### 5.4 每个关键动作都要有后置条件

例如：

```text
点击“订单”
→ “统一订单”子菜单可见

点击“统一订单”
→ URL 进入 unified-order
→ 页面出现“全部订单”

点击“详情”
→ 详情弹窗、抽屉或详情页出现
→ 内容包含目标订单号
```

---

## 6. Planner 改造

### 6.1 改造目标

Planner 继续输出 Markdown，但每个关键步骤应明确以下内容：

- 业务意图
- 目标语义类型
- 目标名称
- 建议角色
- 作用域
- 前置条件
- 后置条件
- 业务变量
- 禁止使用的脆弱策略

### 6.2 推荐 Markdown 模板

```markdown
## Step N：打开订单菜单

- 业务意图：展开左侧导航中的订单模块
- 目标类型：sidebar-group
- 目标名称：订单
- 建议角色：menuitem
- 匹配方式：精确匹配
- 作用域：目标业务左侧导航栏
- 前置条件：
  - 当前页面为现场售票页
  - 左侧导航栏可见
- 后置条件：
  - “统一订单”子菜单可见
- 业务变量：
  - 无
- 禁止策略：
  - 不允许使用模糊文本匹配后直接 `.first()`
  - 不允许将“订单管理”视为“订单”
```

表格业务对象示例：

```markdown
## Step N：查看本次创建的订单详情

- 业务意图：打开当前测试流程创建的订单
- 目标类型：table-row-action
- 行定位字段：订单号
- 行定位值：来自 `createdOrderNumber`
- 操作语义：view-detail
- 可接受按钮文案：
  - 详情
  - 查看详情
  - 查看
- 作用域：统一订单表格的目标行操作列
- 后置条件：
  - 打开订单详情面板
  - 详情内容包含 `createdOrderNumber`
- 禁止策略：
  - 不允许使用固定序号
  - 不允许在全页面范围直接点击“详情”
```

### 6.3 Planner Prompt 规则

Planner Prompt 中增加：

1. 每个交互步骤必须描述作用域。
2. 每个关键动作必须描述后置条件。
3. 动态业务对象必须定义稳定业务标识。
4. 不得将固定序号作为跨步骤业务对象的唯一定位依据。
5. 不得要求 Generator 通过 `.first()`、`.last()` 或 `.nth()` 解决歧义。
6. 页面文案不确定时，使用“业务语义 + 可接受别名”，不要假设唯一文案。

---

## 7. Generator 改造

### 7.1 Generator 的内部顺序

保持一个 Generator 节点，但内部应遵循：

```text
读取 Planner Markdown
→ 生成受约束 DSL
→ 校验 DSL
→ 根据 DSL 选择 Helper
→ 生成 Playwright
→ 静态检查生成代码
→ 不通过时在 Generator 内重新生成
```

### 7.2 DSL 增强

#### 侧边栏菜单动作

```json
{
  "action": "expand_sidebar_group",
  "target": {
    "semantic_type": "sidebar-group",
    "name": "订单",
    "preferred_role": "menuitem",
    "exact": true,
    "scope": "sidebar",
    "must_be_visible": true,
    "must_be_enabled": true
  },
  "postcondition": {
    "type": "element_visible",
    "target": {
      "semantic_type": "sidebar-item",
      "name": "统一订单",
      "preferred_role": "menuitem",
      "exact": true
    }
  }
}
```

#### 表格行操作

```json
{
  "action": "click_table_row_action",
  "row_match": {
    "column": "订单号",
    "value_from_context": "createdOrderNumber"
  },
  "action_target": {
    "semantic_action": "view-detail",
    "accepted_names": ["详情", "查看详情", "查看"],
    "preferred_role": "button"
  },
  "postcondition": {
    "type": "panel_contains",
    "values_from_context": ["createdOrderNumber"]
  }
}
```

### 7.3 Helper 优先

Generator 应优先生成：

```ts
await expandSidebarGroup(activePage, {
  name: '订单',
  preferredRole: 'menuitem',
  exact: true,
  scope: 'sidebar',
  expectedChild: '统一订单',
});
```

而不是：

```ts
await activePage
  .getByText('订单', { exact: false })
  .first()
  .click();
```

优先收口以下动作：

- `expandSidebarGroup`
- `clickSidebarItem`
- `clickButton`
- `fillField`
- `selectOption`
- `searchTable`
- `clickTableRowAction`
- `expectPageOrPanelContains`
- `clickTextAndMaybeSwitchPage`

其中 `clickTextAndMaybeSwitchPage` 应降级为最后兜底能力，不能作为普通点击的首选。

### 7.4 Generator 静态检查规则

建议建立代码级规则编号。

#### G001：模糊文本后使用 DOM 顺序选择

禁止：

```ts
getByText(..., { exact: false }).first()
getByText(...).last()
getByText(...).nth(...)
```

#### G002：菜单操作未使用菜单语义

菜单目标应优先使用：

```ts
getByRole('menuitem', { name, exact: true })
```

或稳定 Helper。

#### G003：表格操作未限定目标行

禁止：

```ts
page.getByRole('button', { name: '详情' }).first().click()
```

应先定位业务目标行。

#### G004：动态业务对象使用固定序号

当需求涉及“本次创建”“刚刚生成”“目标订单”等语义时，禁止：

```ts
serial: '6'
nth(5)
```

#### G005：关键点击无后置条件

关键操作后必须至少验证一项：

- URL
- 页面标志文本
- 子菜单
- 弹窗或抽屉
- 业务状态
- API 响应
- 目标数据

#### G006：全页面模糊点击高频词

例如：

```ts
page.getByText('订单').click()
page.getByText('详情').click()
```

必须限定 role、scope 或目标行。

#### G007：使用 CSS 结构选择器作为首选

禁止首选：

```ts
div:nth-child(...)
.el-menu > div:nth-child(...)
```

#### G008：定位器可能匹配多个元素但无歧义处理

若定位器不是天然唯一，应使用 Helper 或显式的作用域和语义约束。

### 7.5 Generator 输出附加元数据

Generator 输出中建议增加：

```json
{
  "locator_risk_summary": {
    "high_risk_count": 0,
    "warnings": []
  },
  "business_context_variables": [
    "createdOrderNumber"
  ],
  "required_helpers": [
    "expandSidebarGroup",
    "clickTableRowAction"
  ]
}
```

该元数据可由 Runner 和 Healer读取。

---

## 8. Runner 改造

### 8.1 Runner 内部阶段

Runner 仍是一个节点，但内部拆成：

```text
Preflight → Execute → Diagnose
```

### 8.2 Preflight

执行前检查：

1. 生成代码能否通过语法和类型检查。
2. DSL 与代码中的关键动作是否一致。
3. 是否命中 Generator 高风险规则。
4. 需要的 Helper 是否存在。
5. 业务上下文变量是否在使用前被赋值。
6. 固定序号是否错误用于动态业务对象。

不要求在执行前完成全部页面定位，因为部分元素只有运行到对应页面后才存在。

### 8.3 Runtime Locator Resolver

在 Helper 内实现统一元素解析策略。

推荐优先级：

```text
1. data-testid
2. role + exact accessible name
3. label
4. placeholder
5. 受作用域限制的精确文本
6. 受作用域限制的模糊文本
7. CSS / XPath
```

候选元素必须记录：

- 文本
- role
- visible
- enabled
- scope
- exact match
- DOM path
- 可访问名称

推荐评分规则：

| 条件 | 分值 |
|---|---:|
| 可见 | +50 |
| role 精确匹配 | +30 |
| 名称精确匹配 | +25 |
| 作用域匹配 | +20 |
| 可操作 | +15 |
| data-testid 匹配 | +40 |
| 仅包含文本 | +5 |
| 隐藏 | -100 |
| disabled | -50 |
| 位于隐藏模板 | -50 |

若最高候选和第二候选分差过小，应返回 `LOCATOR_AMBIGUOUS`，而不是直接点击。

### 8.4 Helper 的运行时要求

#### `expandSidebarGroup`

应执行：

1. 在侧边栏作用域查找。
2. 优先使用 `menuitem`。
3. 优先精确名称。
4. 排除隐藏元素。
5. 点击后验证目标子菜单可见。
6. 失败时输出所有候选信息。

#### `clickSidebarItem`

应执行：

1. 只在可见侧边栏查找。
2. 排除面包屑、页面标题和隐藏菜单副本。
3. 点击后验证 URL 或页面标志。

#### `clickTableRowAction`

应执行：

1. 根据稳定业务字段定位行。
2. 在目标行内查找操作按钮。
3. 支持动作语义别名。
4. 排除隐藏和禁用按钮。
5. 点击后验证详情面板或页面状态。

#### `clickTextAndMaybeSwitchPage`

应限制为：

- 无稳定 role
- 无 label
- 无 testid
- 无更具体 Helper
- 可见候选唯一

否则拒绝执行并返回结构化失败。

### 8.5 结构化失败分类

Runner 除原始 stdout、stderr、截图、视频和 trace 外，应输出结构化诊断。

建议失败类型：

```text
LOCATOR_NOT_FOUND
LOCATOR_HIDDEN
LOCATOR_AMBIGUOUS
LOCATOR_WRONG_CANDIDATE
TEXT_ALIAS_MISMATCH
TABLE_ROW_NOT_FOUND
BUSINESS_CONTEXT_MISSING
POSTCONDITION_FAILED
NAVIGATION_NOT_COMPLETED
NEW_PAGE_NOT_CAPTURED
OVERLAY_BLOCKING
AUTH_STATE_EXPIRED
ELEMENT_DISABLED
STALE_ELEMENT
```

示例：

```json
{
  "failure_type": "LOCATOR_WRONG_CANDIDATE",
  "failure_stage": "expand_sidebar_group",
  "semantic_target": {
    "type": "sidebar-group",
    "name": "订单"
  },
  "original_strategy": {
    "type": "text",
    "exact": false,
    "selection": "first"
  },
  "candidate_count": 3,
  "visible_count": 1,
  "selected_candidate": {
    "text": "订单管理",
    "role": null,
    "visible": false
  },
  "best_candidate": {
    "text": "订单",
    "role": "menuitem",
    "visible": true
  },
  "recommended_repair": "use_exact_visible_menuitem"
}
```

### 8.6 Runner 证据包

每次失败尽量保存：

- 当前 URL
- 页面标题
- 截图
- trace
- 视频
- error-context
- 可访问性树或页面快照
- 目标候选元素列表
- 关键业务上下文变量
- 失败动作对应 DSL
- 失败动作对应 TS 片段

Healer 应优先消费结构化诊断，不应只依赖自然语言日志。

---

## 9. Healer 改造

### 9.1 修复优先级

Healer 必须遵循：

```text
1. 修 DSL 参数
2. 修 Helper 调用参数
3. 使用已有别名或页面能力
4. 局部修 Playwright
5. 最后才允许重写较大代码段
```

### 9.2 典型修复映射

#### `LOCATOR_HIDDEN`

优先策略：

```text
过滤隐藏候选
→ 加作用域
→ 使用 role
→ 使用精确名称
→ 拒绝 `.first()`
```

#### `LOCATOR_AMBIGUOUS`

优先策略：

```text
增加 scope
→ 增加 role
→ 增加 exact
→ 增加父容器或目标行
→ 若仍歧义则停止静默选择
```

#### `TEXT_ALIAS_MISMATCH`

优先策略：

```text
根据业务语义读取别名
→ 在正确作用域查找实际可见按钮
→ 确认唯一后点击
```

#### `TABLE_ROW_NOT_FOUND`

优先策略：

```text
检查业务上下文变量
→ 搜索稳定业务主键
→ 检查分页和排序
→ 检查数据是否创建成功
→ 禁止退回固定序号
```

#### `POSTCONDITION_FAILED`

优先策略：

```text
确认点击是否发生
→ 检查新页面、弹窗、抽屉或异步加载
→ 调整正确的状态等待
→ 不以单纯 sleep 作为主要修复
```

### 9.3 成功修复记录

Healer 修复后若 Runner 成功，应记录：

```json
{
  "failure_pattern": "fuzzy_text_first_selected_hidden",
  "semantic_type": "sidebar-group",
  "original_strategy": {
    "type": "text",
    "exact": false,
    "selection": "first"
  },
  "successful_strategy": {
    "preferred_role": "menuitem",
    "exact": true,
    "visible_only": true,
    "scope": "sidebar"
  },
  "verified": true
}
```

Repair Episode 只在当前运行中生成并脱敏导出；当前 Agent 不建立本地跨运行 JSON/SQLite 索引。平台模式下由外部平台决定是否持久化和检索，未有平台契约时不得把临时 repair history 升级为永久业务记忆。

---

## 10. Run Context

### 10.1 目的

解决跨页面业务对象丢失的问题。

### 10.2 建议字段

```json
{
  "createdOrderNumber": null,
  "selectedAttraction": null,
  "selectedTicketType": null,
  "buyerPhone": null,
  "createdEntityId": null,
  "lastBusinessTimestamp": null
}
```

### 10.3 使用规则

1. 只有明确的 mutation、current-run 生产/消费关系和下游 context consumer 同时成立时，才插入 `capture_order_number` 等运行时 producer。
2. Producer 必须声明真实的 `sourceType`、`sourceRef` 和 `evidenceRef`，由运行时响应、回执、表格变化或显式 DOM 证据填充，不能从按钮名称猜测。
3. 后续页面查询优先使用已验证的 Run Context 标识；缺少证据时返回明确阻塞，不替换成环境变量、空字符串、固定行或猜测值。
4. Planner 已观察到的稳定字面业务键（包括带稳定标识和字面佐证字段的多列 RowMatch）属于 existing-row contract，保持原值和 `valueSource/evidenceRef`，不得自动重绑定到 current-run producer。
5. Runner 失败时将相关 Context 一并输出。
6. Healer 不得将缺失的 Context 替换为任意硬编码值。

---

## 11. 动作别名库

建立简单的语义动作别名：

```json
{
  "view-detail": ["详情", "查看详情", "查看"],
  "delete": ["删除", "移除"],
  "confirm": ["确定", "确认", "提交"],
  "refund": ["退票", "退款", "申请退款"],
  "search": ["搜索", "查询"]
}
```

使用规则：

1. 别名只能在正确作用域内使用。
2. 表格操作必须限制在目标行的操作列。
3. 若多个别名按钮同时存在，不得直接点击第一个。
4. 应结合 Planner 中的业务意图和后置条件判断。

---

## 12. 能力与页面资产

本阶段先建立最小可用的数据结构。当前平台托管运行不读取、命中、提升或写入 Agent 的持久化 route assets；这些示例只适用于本地/调试兼容流程，平台前置节点必须通过 `generation_context` 传入。

### 12.1 通用能力规则

```json
{
  "capability": "expand_sidebar_group",
  "semantic_type": "sidebar-group",
  "preferred_role": "menuitem",
  "resolution_policy": "exact_role_visible_scoped",
  "required_postcondition": "child_menu_visible"
}
```

### 12.2 页面级资产

```json
{
  "page_key": "travel.onsite_sale",
  "url_pattern": "#/ticket-system/ticket/onsite-sale",
  "target": {
    "semantic_type": "sidebar-group",
    "business_name": "订单"
  },
  "verified_strategy": {
    "role": "menuitem",
    "name": "订单",
    "exact": true,
    "scope": "sidebar"
  },
  "postcondition": {
    "child_visible": "统一订单"
  },
  "success_count": 1,
  "failure_count": 0,
  "confidence": 0.6
}
```

### 12.3 资产使用原则

1. 本地/调试 Generator 可读取高置信度资产；平台托管运行不读取 Agent 持久化 route assets。
2. Runner 执行时仍要验证。
3. 本地调试成功后可以更新临时资产状态，但不得据此自动修改公共 Helper 或 DSL。
4. 失败后降低临时资产置信度。
5. 页面 URL 或结构指纹变化时重新验证。
6. 不允许仅凭一次 Healer 成功就永久硬编码或跨平台提升资产。

---

## 13. 实施范围

### P0：已实现并必须持续回归

1. Planner Markdown 增加目标语义、作用域、后置条件和业务变量要求。
2. Generator 增加 G001–G013 静态规则。
3. Generator 对常见操作优先生成稳定 Helper 调用。
4. 升级以下 Helper：
   - `expandSidebarGroup`
   - `clickSidebarItem`
   - `clickTableRowAction`
   - `clickTextAndMaybeSwitchPage`
5. Runner 增加结构化失败分类。
6. Runner 在失败时输出候选元素信息。
7. Healer 按 DSL → Helper 参数 → TS 的顺序修复。
8. 增加基础 Run Context，至少支持订单号传递。
9. 为本次两类问题增加回归测试：
   - “订单”匹配到隐藏“订单管理”
   - “查看”与“详情”文案不一致

### P1：当前可继续增强

1. 动作别名库。
2. 页面级能力资产（仅本地/调试兼容；平台前置节点使用 `generation_context`）。
3. 成功修复自动记录。
4. 定位策略置信度。
5. Generator 优先读取已验证能力（仅适用于允许读取本地资产的流程）。
6. 更多业务对象的 Run Context（仍须满足真实 producer/consumer 证据）。

### P2：长期建设

1. 前端统一 `data-testid` 规范。
2. 能力资产管理界面。
3. 页面结构版本和失效检测。
4. 定位策略成功率统计。
5. 按站点、项目、页面和组件维度复用能力。

---

## 14. 建议代码模块

具体目录应根据现有仓库结构调整，不要为了符合本文而大规模迁移现有代码。

建议能力模块：

```text
src/
  agent/
    planner/
      plan-contract.ts
    generator/
      dsl-validator.ts
      generated-code-linter.ts
      generator-risk-rules.ts
    runner/
      locator-resolver.ts
      locator-diagnostics.ts
      failure-classifier.ts
      run-context.ts
    healer/
      repair-strategy.ts
      repair-record.ts
  playwright/
    helpers/
      expand-sidebar-group.ts
      click-sidebar-item.ts
      click-table-row-action.ts
      click-text-and-maybe-switch-page.ts
    aliases/
      action-aliases.ts
  capabilities/
    capability-registry.ts
    page-asset-registry.ts
```

如果仓库已有类似模块，应复用和扩展现有实现，不要重复建设平行系统。

---

## 15. 测试要求

### 15.1 单元测试

至少覆盖：

1. Resolver 排除隐藏元素。
2. Resolver 优先精确 role。
3. Resolver 在两个高分候选接近时返回歧义。
4. Generator Linter 拦截模糊文本加 `.first()`。
5. Generator Linter 拦截动态对象固定序号。
6. 表格行操作只能在目标行内查找按钮。
7. 别名能够将 `view-detail` 解析为“详情”。
8. Run Context 未赋值时返回明确错误。

### 15.2 集成测试

场景一：

```text
页面同时存在：
- 隐藏“订单管理”
- 可见 menuitem“订单”
```

预期：

```text
系统选择可见 menuitem“订单”
```

场景二：

```text
计划语义为 view-detail
页面按钮为“详情”
```

预期：

```text
系统在目标行内点击“详情”
```

场景三：

```text
本次创建订单号为 X
列表排序发生变化
```

预期：

```text
系统搜索订单号 X，不依赖第 6 行
```

场景四：

```text
两个可见“订单”候选均满足基础条件
```

预期：

```text
Runner 返回 LOCATOR_AMBIGUOUS，不静默使用 first()
```

### 15.3 回归测试

确保以下原有能力不受影响：

- 登录
- 门户选择
- 产品入口搜索
- 新页面切换
- 弹窗处理
- 截图与 trace
- Runner 报告生成
- Healer 重试流程
- DSL 与代码持久化

---

## 16. 验收标准

本阶段完成后应满足：

1. 主工作流仍为 `Planner → Generator → Runner → Healer`。
2. Planner 仍输出 Markdown。
3. Generator 仍输出 DSL 和 Playwright TS。
4. 模糊文本加 `.first()` 的高风险代码不能直接进入 Runner。
5. 菜单、表格行操作优先经过稳定 Helper。
6. Runner 能区分：
   - 找不到
   - 隐藏
   - 歧义
   - 选错候选
   - 别名不匹配
   - 目标行不存在
7. Healer 默认先修 DSL 和 Helper 参数。
8. 创建订单后的后续查询可以使用订单号或其他稳定标识。
9. 已覆盖“订单/订单管理”和“查看/详情”两个回归案例。
10. 不通过简单增加固定等待时间掩盖定位问题。
11. 不通过删除断言掩盖业务步骤未完成。
12. 新增能力有单元测试和集成测试。

---

## 17. 观察指标

建议记录以下指标，用于判断改造是否有效：

- 首次 Runner 成功率
- Healer 一次修复成功率
- 每个用例平均 Healer 次数
- `LOCATOR_NOT_FOUND` 比例
- `LOCATOR_HIDDEN` 比例
- `LOCATOR_AMBIGUOUS` 比例
- 模糊文本定位数量
- `.first()`、`.last()`、`.nth()` 使用数量
- 固定序号定位动态业务对象的数量
- Helper 调用占全部交互动作的比例
- 业务 Context 使用比例
- 页面能力资产命中率和成功率

本阶段不要求立即建设完整仪表盘，但应保证日志或运行结果中可以提取这些数据。

---

## 18. 风险与边界

### 18.1 不要过度依赖 Prompt

Prompt 是第一层规范，不是最终保障。关键规则必须由代码校验。

### 18.2 不要把 Helper 变成新的脆弱封装

若 Helper 内部仍然只是：

```ts
page.getByText(text).first()
```

则没有真正解决问题。

### 18.3 不要无条件自动点击最高分候选

当候选分数接近或关键语义不确定时，应返回歧义给 Healer。

### 18.4 不要将单次修复永久硬编码

页面资产需要置信度、成功次数和失效机制。

### 18.5 不要大规模重写现有系统

应先阅读现有 Planner、Generator、Runner、Healer、DSL、Helper、运行产物和测试代码，在当前架构上渐进改造。

---

## 19. 已采用的实施顺序与后续修改顺序

### 第一批

1. 阅读现有四阶段实现和数据结构。
2. 找到 DSL schema、Generator Prompt、Helper、Runner 错误报告和 Healer 输入。
3. 增加 Generator 风险规则。
4. 增强三个核心 Helper。
5. 增加 Runner 结构化定位失败。
6. 增加两个历史问题回归测试。

### 第二批

1. 增加 Run Context。
2. 将固定序号订单查询改为稳定业务标识。
3. 增加动作别名库。
4. 调整 Healer 修复优先级。

### 第三批

1. 保存成功修复记录。
2. 建立最小页面能力资产。
3. 增加置信度和失效处理。
4. 统计稳定性指标。

---

## 20. 最终设计原则

四个现有节点的职责应收敛为：

```text
Planner：
写清楚要做什么、目标是什么、成功是什么。

Generator：
生成受约束 DSL，选择稳定 Helper，拒绝高风险代码。

Runner：
通过确定性 Resolver 执行，收集完整证据并分类失败。

Healer：
根据结构化失败优先修 DSL 和 Helper，并记录验证成功的策略。
```

最终目标不是让 LLM 每次都猜对页面，而是让错误能够：

```text
提前发现
→ 明确分类
→ 可控修复
→ 验证成功
→ 形成可复用能力
```

## 21. 平台父版本与模型故障的当前语义

平台 `generation_context` 不是无条件拼入 prompt 的大段参考文本。一个可识别直接父版本会被压缩到 case body，并在确定性解析器确认其路线安全前缀后，作为子用例 setup 交给现有 Planner/Generator 链路；多个父版本没有明确拓扑顺序时只保留为证据。解析在首次业务屏障处停止，不能把父用例的业务写操作误当作公共前置条件。

确认的描述与步骤/预期冲突记录为非终止的执行策略：步骤和预期保持原顺序并优先执行，描述只作为次要参考；无冲突时仍将原始描述与结构化步骤结合探索。

Planner Explorer 使用的 `browser_*` 命令只属于探索层。生成执行计划前会过滤 `browser_snapshot` 和冗余的初始 `browser_navigate`，而指向其他 URL 的导航不会静默删除。模型配额、鉴权、授权、模型不可用或持续网络错误则保留在原阶段切换 provider；显式链为空时只在对外支持的 `openai`、`openai_http`、`deepseek` 中自动发现 Agent 机上已完整配置的其他 provider。Planner/Generator/Healer 等执行必需阶段的候选全部不可用时形成明确环境阻塞，不重新打开浏览器制造重复探索；前置的用例定义冲突检查属于 advisory gate，provider 全部不可用时会记录降级并把未修改的用例继续交给后续不可变门禁验证。

## 22. 最新真实运行回归基线

- 平台登录模板固定码字段必须覆盖 `imageCode` 等常见别名；解析成功时不得使用 Agent 本地旧验证码。
- 父版本密码登录步骤只保留路线语义，用户名、密码、验证码每次都重新绑定当前平台运行值。
- SPA 首次快照可能只有启动 Logo。Planner setup 需在 `PLANNER_SETUP_LOGIN_FORM_TIMEOUT_SECONDS` 的有界窗口内按用户名/密码语义轮询，表单挂载后立即停止等待并提交。
- 浏览器若已显示工作台、导航菜单、应用入口或门户选择等耐久认证证据，Planner setup 应把登录视为已满足并继续目标探索，不再等待不存在的登录控件。
- Generator/Runner 清单拒绝属于 Generator 所有的内部问题，应在同轮携带精确错误重生成；“返回列表或上一层页面”由 `return_from_detail` 语义满足，不能要求页面显示该流程描述。
- `returnFromDetail` 必须先判断应用内 modal/drawer 和返回控件，再处理 opener 页签；从工作台打开的应用不能因为关闭详情窗口而被整体关闭。
- 用例定义模型连接/结构输出在 failover 与有界修复后仍失败时，记录 `deferred_to_pipeline` 并继续 Planner/Generator/Manifest/Runner；不得再生成“用例定义校验未完成”式的前置终止。
- `action_dsl`、`healed_action_dsl` 等嵌套 JSON 字符串按结构脱敏并重新序列化，环境变量名保留，凭据和安全码字面量清除。
- 批次父 Job 运行中发布已完成子用例结果；前端读取具体 `failure_reason`，不再因父结果为空显示“查看报告了解原因”的兜底。
- 结构化 `POSTCONDITION_FAILED` 不得因可访问性快照里的 `e401`/`e403` 引用误归认证失败；真实 HTTP 401/403 必须有状态码语境。普通断言差异回 Generator/Healer，不能单独触发全新的 Planner 探索。
- 已到达目标状态的判断使用活动页标题/快照与不可变 DSL 后续断言的交集：只允许为单一过渡断言补充已观察到的后续目标作为 any-of，保留后续最终断言，并完整重跑 Runner；多文本 all-of 断言不可降级。
- Planner setup 重放失败后仍要保留当前运行的 `login_with_fields` 前缀，删除的是失效的登录后路线而不是 `TEST_*` 注入。页面/面板 checkpoint 的多文本语义按 all-of 判断，命中后停止重复 setup。
- 子用例从中间失败恢复为 PASS 后必须清空 Job 的旧错误字段，避免最终成功结果和 UI 错误文案互相矛盾。
- 父源码的 regex any-of 与 `toHaveURL` 必须按源码顺序恢复；setup 已拥有的断言进入去重 corpus，不得在 child tail 重复。G010 以同一次导航后的“fresh URL checkpoint + 页面标记”为组合证据，后续导航会使旧 checkpoint 失效。
- existing-row 与 current-run data flow 必须结构化区分：Planner-observed 的稳定字面业务键及其多列佐证保持原值；只有明确 mutation、current-run 关系与 context consumer 同时存在时才允许 `capture_order_number`。
- 常见 provider 合法变体可在不弱化语义时归一到现有 DSL（例如结构化 postcondition → `postconditionTexts`）；未知字段/类型仍由 schema 拒绝，不能通过删除动作或断言消除错误。
- 详情断言优先使用最近可见的 dialog/drawer/tabpanel 边界、ARIA dialog/heading 标题、页面标题、详情正文和已观察 URL；`查看`、`查看详情`、`详情` 等操作控件文案会被过滤。未明确要求 Modal 时使用形态无关的页面/面板断言，明确的 Modal 需求仍保留。
- 运行时归一化会移除未闭合引号等解析残片，并跳过步骤中仅描述控件的程序性短语；合法预期结果继续由 Manifest 保护，未知结构化 postcondition 继续 fail closed。
- 平台和 Streamlit 对外失败摘要使用脱敏中文业务说明并附带 `解决建议`/`建议检查`；原始 Runner 日志、文件路径和内部合同诊断仅用于内部审计。
