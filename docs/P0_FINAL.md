# P0-Final：Harness 自主恢复闭环当前实施规范

> 状态同步：2026-08-11。本文原有 Healer P0-Final 规则已经实现并扩展到整个 Harness。当前失败不会一律进入 Healer：页面/路线/观察错误回 Planner，DSL/业务覆盖/生成错误回 Generator，局部 Locator、Helper 参数和 TS 错误才进入 Healer；成功 Planner 观察作为运行内检查点，后续实现失败不再无条件启动新一轮页面探索；外部阻塞由环境/测试数据分类处理。对外模型配置仅支持 `openai`、`openai_http` 和 `deepseek`。

## 1. 目标

在现有测试 Agent 系统中完成真正的自动自愈闭环，使测试人员只负责描述业务测试需求，不再需要理解或处理 Locator、DOM、Playwright strict mode、表格克隆、新页面切换、等待策略等自动化技术问题。

系统内部仍保持现有主流程：

```text
Planner → Generator → Runner → Healer
```

不得新增主流程 Agent，不修改 `agentic-test-platform`。

本阶段不实施 P1/P2，不继续针对单个页面、菜单、表格或 Locator 向公共 Helper 追加补丁。

当前详情返回和阶段检查点属于跨站点语义能力：`returnFromDetail` 统一展示文本空白并按 modal/drawer、本地返回、当前页历史、已证明的独立详情 Page 顺序恢复；详情断言优先读取最近可见的 dialog/drawer/tabpanel、ARIA/page title、详情正文和已观察 URL，并过滤“查看/查看详情/详情”等操作标签；除非原始需求明确要求 Modal，否则不锁定展示形态。外层闭环依据 triage 选择最早失效阶段，不以网站名称、URL 常量或页面专用分支实现。

---

## 2. 产品边界

测试人员最终只应看到以下三种业务终态。

### 2.1 PASSED

系统经过必要的自动探索、修复和重跑后执行成功。

输出：

- 最终通过 Runner 验证的 Playwright TypeScript；
- 最终 DSL；
- 测试报告和证据；
- 自动修复次数可记录为内部信息，但不要求测试人员处理。

### 2.2 SUT_DEFECT

系统已确认：

- 当前页面正确；
- 操作对象正确；
- 关键操作确实执行；
- 网络请求已发送或页面动作已完成；
- 页面或接口已合理刷新；
- 自动化执行策略不存在未解决问题；
- 实际业务结果仍不符合用户原始预期。

例如：

```text
预期：退票后订单状态为“已退票”
实际：订单状态仍为“待使用”
```

此时必须报告被测系统业务缺陷，不得通过修改预期、删除断言、点击其他记录或增加无限等待伪造成功。

输出：

- 缺陷摘要；
- expected；
- actual；
- 业务对象唯一标识；
- 操作时间；
- 关键请求和响应；
- 截图、Trace 和页面快照；
- 最终可复现的 Playwright TS。

### 2.3 HUMAN_BLOCKED

只允许以下 AI 无法合法解决的情况进入：

- 密码失效、账号锁定；
- 验证码、短信验证码、MFA；
- 权限不足；
- 测试环境不可访问；
- 必须人工审批或线下操作；
- 需求本身存在无法消除的歧义；
- 未得到授权的高风险不可逆操作；
- 必须由用户提供新的测试数据或凭据。

输出必须明确说明人工需要完成什么，不得只输出底层技术日志。

---

## 3. 内部技术错误不得直接暴露给测试人员

以下错误均属于自动化系统内部问题，应由 triage 交给 Planner、Generator 或 Healer 中正确的恢复所有者：

- `LOCATOR_NOT_FOUND`
- `LOCATOR_HIDDEN`
- `LOCATOR_AMBIGUOUS`
- `LOCATOR_WRONG_CANDIDATE`
- `TEXT_ALIAS_MISMATCH`
- `TABLE_ROW_NOT_FOUND`
- `POSTCONDITION_FAILED`
- `NAVIGATION_NOT_COMPLETED`
- `NEW_PAGE_NOT_CAPTURED`
- `OVERLAY_BLOCKING`
- `STALE_ELEMENT`
- 元素重新渲染；
- 菜单、面包屑、页签和内容区文本重复；
- 表格排序、分页、固定列、虚拟滚动和 DOM 克隆；
- iframe、弹窗、抽屉和新窗口；
- 页面加载和异步数据更新；
- Generator 生成的局部 Playwright 代码错误；
- 当前用例使用的 Locator、等待或作用域不稳定。

如果内部修复达到上限仍未解决，应记录为：

```text
INTERNAL_AUTOMATION_FAILURE
```

该状态进入内部 Harness 时间线和运维审计。普通测试人员不会看到 Locator/Playwright 堆栈，也不会收到“联系 Agent 管理员”作为正常 fallback；平台只得到脱敏的中文业务失败摘要和 `解决建议`/`建议检查`，且未验证代码不得写回。原始 Runner 日志、文件路径和内部合同诊断只保留在 Agent 内部。后续自动运行可以从同一业务目标重新开始新鲜闭环。

---

## 4. Runner 到 Healer 的完整失败包

Runner 每次失败后必须形成结构化 `HealingInput`，供 triage、Planner/Generator 恢复和 Healer 共同使用，至少包含：

```ts
type HealingInput = {
  requirement: {
    rawText: string;
    immutableExpectations: BusinessExpectation[];
    explicitTargets: ExplicitTarget[];
  };

  plannerContext: {
    markdownPlan: string;
    failedStepIndex: number;
    failedStep: unknown;
  };

  generatedArtifacts: {
    dsl: unknown;
    failedDslAction: unknown;
    playwrightCode: string;
    failedCodeSnippet: string;
    codeLocation?: string;
  };

  failure: {
    type: string;
    stage: string;
    message: string;
    fingerprint: string;
    candidates?: LocatorCandidate[];
  };

  activePage: {
    url: string;
    title: string;
    pageIndex: number;
    pageCount: number;
    screenshotPath?: string;
    snapshotPath?: string;
    accessibilitySnapshot?: string;
    tracePath?: string;
  };

  runtimeEvidence: {
    networkRequests?: NetworkEvidence[];
    consoleMessages?: string[];
    pageWarnings?: string[];
    runContext: Record<string, unknown>;
  };

  repairHistory: RepairAttempt[];
};
```

关键要求：

1. 必须传递用户原始需求和不可修改的业务预期。
2. 必须精确关联失败 DSL 动作与对应 TS 片段。
3. 必须使用实际 `activePage`，不能固定使用原始 fixture page。
4. 必须携带之前每次修复的策略和结果。
5. 必须携带可供重新探索的页面、表格、候选元素和网络证据。

---

## 5. Healer 的重新探索能力

Healer 不得只根据错误文本猜测修复。

Healer 应能在当前运行上下文中触发受控重新探索，至少支持：

- 重新获取当前 activePage 的 DOM 和可访问性快照；
- 重新识别 sidebar、breadcrumb、tabbar、content、dialog、drawer、table 等区域；
- 重新扫描目标元素的 role、accessible name、可见性和启用状态；
- 检查 iframe、新窗口和弹出页；
- 读取表格表头；
- 建立列名到单元格索引的映射；
- 区分 DOM row 和逻辑业务行；
- 识别固定列、固定操作列、虚拟滚动和克隆表格；
- 根据业务主键、指定序号或多列组合重新定位；
- 检查目标按钮的文本别名；
- 检查是否存在遮挡层；
- 检查关键网络请求是否发送及其响应；
- 检查页面是否完成刷新；
- 检查业务状态是否真正变化。

重新探索属于 Healer 内部能力，不新增主流程 Agent。

---

## 6. Healer 修复优先级

当 triage 确认由 Healer 负责时，Healer 必须按固定顺序修复：

```text
1. DSL Patch
2. Target / scope / role / rowMatch / PageState 等语义参数
3. 当前用例 Helper 调用参数
4. 当前用例局部 Playwright TS Patch
5. 重新生成当前失败步骤
```

默认不得：

- 重写整份 TS；
- 修改公共 Helper；
- 修改用户业务预期；
- 删除关键断言；
- 增加无限等待；
- 使用 `.first()`、`.last()`、`.nth()` 静默掩盖歧义；
- 使用固定 DOM 索引；
- 更换到另一个业务对象以让用例通过。

---

## 7. Patch 数据结构

### 7.1 DSL Patch

```ts
type DslPatch = {
  repairType: 'dsl_patch';
  failureFingerprint: string;
  actionIndex: number;
  changes: Record<string, unknown>;
  reason: string;
  expectedEffect: string;
};
```

示例：

```json
{
  "repairType": "dsl_patch",
  "failureFingerprint": "locator_ambiguous:table-row:serial-10",
  "actionIndex": 7,
  "changes": {
    "rowMatch": {
      "type": "column-value",
      "column": "序号",
      "operator": "equals",
      "value": "10"
    }
  },
  "reason": "用户明确要求序号 10，不应按整行包含字符串 10 匹配。",
  "expectedEffect": "唯一定位序号列值为 10 的逻辑业务行。"
}
```

### 7.2 Helper 参数 Patch

```ts
type HelperPatch = {
  repairType: 'helper_args_patch';
  actionIndex: number;
  helperName: string;
  replaceArgs: Record<string, unknown>;
  reason: string;
};
```

### 7.3 局部 TS Patch

```ts
type TsPatch = {
  repairType: 'local_ts_patch';
  file: string;
  startLine: number;
  endLine: number;
  replacement: string;
  reason: string;
};
```

局部 TS Patch 只能修改失败步骤及必要的上下文传递，不得无边界重写整个测试文件。

---

## 8. 表格类问题的内部处理原则

表格问题应由 Healer 和当前用例执行层自动处理，不直接报告给测试人员。

### 8.1 明确业务语义

支持：

- 指定列精确匹配；
- 业务主键匹配；
- 多列组合匹配；
- 用户明确指定的位置或序号。

例如：

```json
{
  "rowMatch": {
    "type": "column-value",
    "column": "序号",
    "operator": "equals",
    "value": "10"
  }
}
```

不得退化为：

```text
整行文本包含 "10"
```

### 8.2 逻辑行业务抽象

必须区分：

- DOM row；
- LogicalRow。

固定列、固定操作列、虚拟滚动和克隆表格产生的相同业务记录应归并为一个 LogicalRow。

只有存在多个不同逻辑业务记录时才属于真正歧义。

### 8.3 操作列关联

定位到逻辑业务行后，应将其与固定操作列中的对应按钮关联，不得依赖全页面按钮顺序或固定 DOM 索引。

---

## 9. 页面状态验证原则

不得只通过通用页面名称判断导航成功。

例如禁止仅使用：

```ts
await expect(page.getByText('统一订单')).toBeVisible();
```

应使用多信号页面状态：

- URL 或路由；
- 页面内容区独特标志；
- 表格列；
- 查询区域；
- 业务卡片；
- 页面标题；
- 关键网络请求。

Healer 可以修改页面状态验证方式，但不得删除原始业务后置条件。

---

## 10. 自动重试和停止规则

当前交付主链默认及最多允许 50 个不同 Runner Candidate，并受默认及上限均为 43200 秒的单层恢复总时限约束。每个 Failure Episode 默认及最多允许 20 个 Proposal；Runner 前拒绝的等价或非法 Proposal 不消耗 Runner Candidate。

每次修复必须：

1. 输出新的结构化策略；
2. 记录修改内容；
3. 重新生成受影响代码；
4. 自动调用 Runner 重跑；
5. 保存新的失败指纹或成功结果。

停止条件：

- 明确的环境、凭据、权限、安全挑战、Provider 或必需测试数据阻塞；
- 用户取消或单层恢复总时限/Runner Candidate 预算耗尽；
- 当前 Failure Episode 的所有允许 Proposal 均被证明等价、非法或无进展；
- 已确认 SUT_DEFECT；
- 修复预算耗尽；
- 操作可能造成未授权的不可逆影响。

不得无限探索或无限消耗 Token。

---

## 11. 业务预期保护

用户原始业务预期必须作为 immutable expectation 保存。

Healer 可以修改：

- Locator；
- scope；
- role；
- 文本别名；
- 等待方式；
- 页面切换；
- 表格匹配；
- 当前用例 DSL；
- 当前用例局部 TS。

Healer 不得修改：

- 应出现的业务状态；
- 预期金额；
- 预期接口结果；
- 预期是否创建、删除或退款成功；
- 用户指定的目标记录；
- 用户指定的业务动作。

例如“退票后应为已退票”必须始终保留。

---

## 12. SUT_DEFECT 判定条件

只有同时满足以下条件才允许输出 `SUT_DEFECT`：

1. 当前页面正确；
2. 目标业务对象正确；
3. 关键动作已执行；
4. 网络请求已发送或页面动作已确认；
5. 页面或接口已合理刷新；
6. 自动化定位、等待和页面切换问题已排除；
7. 使用稳定业务标识重复验证；
8. actual 仍不符合 immutable expectation。

否则应继续内部修复，或归类为 `HUMAN_BLOCKED` / `INTERNAL_AUTOMATION_FAILURE`。

---

## 13. HUMAN_BLOCKED 判定条件

必须返回明确的阻塞类型：

```ts
type HumanBlockedReason =
  | 'CREDENTIALS_INVALID'
  | 'ACCOUNT_LOCKED'
  | 'CAPTCHA_OR_MFA'
  | 'PERMISSION_DENIED'
  | 'ENVIRONMENT_UNAVAILABLE'
  | 'MANUAL_APPROVAL_REQUIRED'
  | 'TEST_DATA_REQUIRED'
  | 'REQUIREMENT_AMBIGUOUS'
  | 'UNAUTHORIZED_IRREVERSIBLE_ACTION';
```

同时输出：

- 阻塞原因；
- 人工需要完成的操作；
- 完成后从哪个步骤恢复；
- 当前已保留的运行上下文。

---

## 14. 修复结果持久化

当前用例修复成功后必须：

- 保存修复后的 DSL；
- 保存最终通过的 Playwright TS；
- 创建当前用例的新版本；
- 保存失败指纹；
- 保存成功修复策略；
- 保存适用页面、业务目标和证据；
- 在本次任务的 repair history/审计中记录已验证策略；平台模式下由平台保存经过 Runner 验证的版本，Agent 不把临时运行产物升级为跨平台永久业务数据。

修复经验默认只属于：

```text
case-level repair
```

不得因为单个用例成功就直接修改公共 Helper。

能力提升顺序：

```text
case-level
→ page-level
→ project-level
→ global-level
```

提升前必须经过历史回归，并在多个不同用例中验证无新增回归。

---

## 15. 公共 Helper 保护

本阶段暂时冻结现有公共 Helper 的行为。

Healer 在单次失败中不得自动修改：

- `tests/helpers/table.ts`
- `tests/helpers/menu.ts`
- `tests/helpers/locator.ts`
- 其他全局公共 Helper

如确实发现公共能力缺陷，只能：

1. 记录 `repair candidate`；
2. 在隔离分支或测试范围中实现；
3. 运行完整 golden regression；
4. 确认无历史回归；
5. 再由明确的能力晋升流程合并。

---

## 16. 外部输出约束

普通测试人员只看到：

### PASSED

```json
{
  "status": "PASSED",
  "playwrightCode": "...",
  "reportPath": "..."
}
```

### SUT_DEFECT

```json
{
  "status": "SUT_DEFECT",
  "summary": "...",
  "expected": "...",
  "actual": "...",
  "evidence": []
}
```

### HUMAN_BLOCKED

```json
{
  "status": "HUMAN_BLOCKED",
  "reason": "CAPTCHA_OR_MFA",
  "requiredAction": "请人工完成验证码并继续执行。"
}
```

Locator、strict mode、DOM clone、候选元素、Helper 参数和内部修复过程仅进入开发诊断日志。

平台/Streamlit 对外的失败 `summary`/`failure_reason` 应先转换为测试人员可理解的业务说明，并附带下一步建议。例如控件缺失应说明控件名称和检查用例/网站版本，后置条件失败应分别说明预期与实际，目标站点 HTTP 错误应与 Agent 内部实现失败分开。原始错误堆栈和敏感值不得进入上述公开字段。

---

## 17. 真实验收案例

至少使用以下真实案例验证完整闭环：

1. **现场巡查**
   - 序号 10；
   - 行文本“航空一般”；
   - 点击“查看详情”；
   - 页面存在固定列 DOM 克隆；
   - 首次失败后由 Healer 自动探索、修复和重跑。

2. **统一订单**
   - 序号 6；
   - 其他订单号、日期和时间也包含数字 6；
   - 点击详情；
   - 不得按整行字符串包含匹配。

3. **重复页面文本**
   - sidebar、breadcrumb、tabbar 同时出现“统一订单”；
   - 内部修复后不向测试人员暴露 strict mode。

4. **动作别名**
   - “查看”“查看详情”“详情”；
   - Healer 自动重新识别并修复当前用例。

5. **新页面**
   - 应用入口打开新窗口；
   - activePage 自动切换；
   - 证据和修复都绑定实际页面。

6. **真实业务缺陷**
   - 退票操作正确执行；
   - 状态未变为“已退票”；
   - 输出 SUT_DEFECT，不得修改预期。

7. **人工阻塞**
   - 密码失效、验证码或权限不足；
   - 输出 HUMAN_BLOCKED 和明确操作。

8. **自动化代码错误**
   - 首次生成的 Locator 或 TS 不可用；
   - 通过重新探索和局部修复，最终只输出验证通过的 TS。

---

## 18. 回归保护

建立 golden regression，至少覆盖：

- 登录；
- 门户切换；
- 新页面；
- sidebar 导航；
- 重复文本；
- 普通表格；
- 固定列表格；
- 序号定位；
- 业务主键定位；
- 弹窗和抽屉；
- 页面状态验证；
- 真实业务后置条件。

每次修改自动自愈链路后必须报告：

- 历史成功用例通过率；
- 自动修复成功率；
- 平均修复次数；
- 相同失败指纹停止率；
- 新增回归数量；
- SUT_DEFECT 误判数量；
- HUMAN_BLOCKED 误判数量。

---

## 19. 实施约束

- 不新增主流程 Agent；
- 不修改 `agentic-test-platform`；
- 不开始 P1/P2；
- 不继续为具体页面硬编码；
- 不因单次失败修改公共 Helper；
- 不通过 `.first()`、固定 DOM 索引、删除断言或无限等待伪造成功；
- 不覆盖用户原有未提交修改；
- 开始前备份当前工作树或生成 patch；
- 修改必须渐进、可回退；
- 保持现有 Planner、Generator、Runner、Healer 对外接口兼容。

---

## 20. 完成标准

只有满足以下条件才算完成：

1. Runner 技术失败会先结构化归因，并自动进入 Planner、Generator 或 Healer 的正确恢复路径；
2. Planner/Healer 能消费当前活动页证据并在受控范围内重新探索；
3. Healer 输出结构化 Patch；
4. 修复后自动重跑；
5. 普通技术错误不再直接暴露给测试人员；
6. 原始业务预期不可被修改；
7. 能正确区分 PASSED、SUT_DEFECT 和 HUMAN_BLOCKED；
8. 修复后的 DSL、TS、repair history 和 Harness 时间线会在任务范围内持久化；平台成功交付后仅平台版本/报告长期持久化；
9. 单次修复不会修改公共 Helper；
10. “现场巡查”“统一订单”及登录后门户中间态等真实案例具备自动闭环回归保护；
11. 历史成功用例无新增回归；
12. 最终输出经过 Runner 验证的 Playwright TS。

---

## 21. 完成报告要求

完成后报告：

- 实际修改的模块和文件；
- Runner 到 Healer 的输入结构；
- Healer 重新探索的调用路径；
- DSL Patch、Helper Patch、TS Patch 的实现；
- 自动重跑与停止机制；
- 三种业务终态的判定；
- immutable expectation 的保护方式；
- SUT_DEFECT 与自动化失败的区分；
- 修复结果持久化方式；
- 公共 Helper 是否保持冻结；
- 真实案例执行结果；
- golden regression 结果；
- 尚未解决的内部自动化失败；
- 后续进入 P1 前仍需满足的条件。

## 22. 平台编排补充规范

## 23. 单层 Candidate 恢复架构

Full Auto 使用成功优先的单层 Candidate 循环，而不是固定三轮或内外嵌套恢复。默认及最多 50 个不同 Candidate；每个 Failure Episode 默认及最多 20 个 Proposal；43200 秒为单层恢复总时限。Generator/Healer 负责提出或修复 Candidate，Local Runner 是 Agent 侧唯一真实验证者；只有 Local PASS 后才执行平台 Run/Report。

平台旧客户端固定发送 `auto_recovery_max_cycles=3` 时，MCP 入口将该历史 sentinel 兼容为 Agent 默认 50，避免旧平台 Wire Contract 继续造成 Candidate #3 截断。相同 Candidate 不得重复 Runner；被拒绝的 Proposal 不计入 `runner_candidate_count`。

登录后 generic chooser、Setup/Tail 边界、登录失败分类和 artifact URL 识别属于架构 B 的通用登录与证据契约，详见 [Agent 执行架构与持续自修复契约](DELIVERY_STABILIZATION_CHANGELOG_2026-08-12.md)。

1. 单个直接父版本可作为确定性前置路线，但只能恢复 Agent 已知的路线安全 DSL 前缀；父源码 Helper bundle 必须从模型上下文剥离。
2. 多个父版本没有平台提供的排序时不得猜测执行顺序，只能作为紧凑证据。
3. Planner 的浏览器探索命令不得泄漏为 Generator DSL。只允许移除指向初始 URL 的冗余导航，不得吞掉业务导航。
4. Provider/auth/quota/model 故障在同一阶段 failover；显式链为空时默认发现其他本地完整配置，不能由 Generator 或用例校验故障重新触发 Planner 页面探索。
5. 平台审计必须能够识别父版本集合、实际采用的 setup 版本和 setup 步数；这些兼容字段不改变既有 MCP 输入输出结构。
6. 密码登录 setup 必须把父版本中的凭据重新绑定到当前平台运行值，并通过有界语义快照等待 SPA 表单挂载；`imageCode` 等固定验证码别名属于平台运行值，不得误回退到历史本机值。
7. 不可变 Manifest 要保护动作语义而不是流程描述字面量。例如“返回列表或上一层页面”必须由 DSL/TS 的 `return_from_detail` 保留，不能被错误转成可见文本断言。
8. Action DSL 落盘前按 JSON 结构脱敏并重新序列化；不得在序列化字符串上用正则吞掉引号。批次父 Job 要在运行中增量发布已完成子项的具体失败原因。
9. 用例定义冲突门禁的 provider 全部不可用时，必须保留原 instruction 并降级到后续 Planner/Generator/Manifest/Runner 交叉验证，不得生成 `CASE_DEFINITION_VALIDATION_FAILED` 提前终止；双次确认的描述与步骤/预期冲突记录为优先级策略，步骤和预期优先、描述次要后继续执行；无冲突时保留原 instruction 结合探索。
10. Planner setup 必须区分“登录表单未就绪”和“浏览器已经处于耐久认证面”；已出现工作台/导航/应用入口时不能强制再次提交登录。
11. `return_from_detail` 的 Helper 必须先关闭当前 modal/drawer 或使用应用内返回控件，只有当前页本身确为详情 popup 时才通过 opener 关闭页签。
12. 结构化 `POSTCONDITION_FAILED` 必须优先于页面快照中的偶然登录词和 ARIA 数字引用；`e401`/`e403` 不是 HTTP 认证失败。专门的登录后中间态、详情和弹窗契约仍优先于通用断言路由。
13. 断言修复只能接受不可变 DSL 中已存在、且在活动页标题/快照中被观察到的后续目标状态作为过渡断言备选；不得发明新业务文字、删除最终断言或把多文本 all-of 改成 any-of。所有修复必须重新执行完整 Runner。
14. Planner 的确定性 setup 失败后，新鲜浏览器恢复要保留当前任务的 `login_with_fields` 前缀，只丢弃失效的登录后导航；平台凭据和固定测试码不得因清空 setup 而失去注入。
15. 恢复后的 PASS 必须清除 Job 中的历史中间错误；不得同时返回 `success=true` 和旧失败原因。
16. 父 setup 的 regex any-of、URL checkpoint 和页面标记按源码顺序恢复，setup 断言不得在 child 尾部重复。只有同一导航后存在 fresh observed URL checkpoint 时，非唯一页面名才可作为组合补充证据；后续导航会使该 URL 证据失效。
17. Planner-observed 的 existing-row 多列字面匹配必须保持原业务键；不得因附近存在搜索或菜单动作就自动插入 `capture_order_number`。Current-run 捕获需要 mutation、producer/consumer 关系和 context consumer 的共同证据。
18. 表格 RowMatch provenance 与既有 postcondition 字段必须在提示、DSL schema 和确定性归一化之间一致。可无损映射的兼容结构先归一，未知语义继续 fail closed。
19. 详情证据优先取最近可见的 dialog/drawer/tabpanel 边界以及 ARIA/page title、详情正文和 URL；“查看/查看详情/详情”等触发控件文案不得成为详情正文。除非明确要求 Modal，否则使用形态无关的页面/面板断言。
20. Action DSL 运行时归一化必须过滤未闭合引号等解析残片，并跳过步骤中仅用于描述控件的程序性短语；合法预期结果继续由 Manifest 保护，未知结构化 postcondition 不得通过删字段或删断言绕过。
21. 对外 `summary`/`failure_reason` 必须是脱敏的业务可读说明并附带 `解决建议`/`建议检查`；Runner 原始日志、文件路径和内部合同诊断只进入内部审计，目标站点 HTTP 错误与 Agent 内部错误要分开呈现。
