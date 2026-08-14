# Testing-Agent-main 对 agentic-test-platform 的适配说明

> 与 2026-08-12 Agent 实现同步；外部平台输入输出结构和前端调用方式未改变，失败摘要和详情断言语义已同步更新。

当前架构与持续自修复契约见 [Agent 执行架构与持续自修复契约](DELIVERY_STABILIZATION_CHANGELOG_2026-08-12.md)。

## 1. 两个项目的职责

`agentic-test-platform` 是测试人员使用的业务平台，负责持久化项目、环境、账号、用例、版本、运行记录和报告。浏览器只访问平台，不直接持有中央 Agent 的令牌。

`Testing-Agent-main` 部署在固定的 Agent 电脑上，作为带 Bearer Token 认证的 Streamable HTTP MCP Server，负责 Architect、Planner、Generator、Runner、Healer、Playwright 浏览器执行和证据生成。平台触发的中间状态只在 Agent 运行期间存在，最终版本和报告仍归平台所有。

## 2. 实际连接链路

```text
测试人员浏览器
  -> agentic-test-platform 服务端
  -> MCP start_platform_batch_auto
  -> 固定电脑上的 Testing-Agent-main
  -> 平台 HTTP API（读取用例/环境/账号，回写版本，启动平台原生运行）
  -> MCP get_job_status
  -> 测试人员浏览器显示进度和平台报告
```

平台发给 Agent 的批量输入保持不变：

```json
{
  "platform_target_id": "tester-a",
  "platform_project_id": "project-id",
  "platform_environment_id": "environment-id",
  "platform_account_id": "account-id",
  "cases": [{ "platform_case_id": "case-id" }],
  "browser_headless": true,
  "stop_on_failure": false
}
```

Agent 不要求平台发送明文密码。它根据 `platform_target_id` 从 Agent 机的 `AGENT_PLATFORM_TARGETS_JSON` 找到平台回调地址，然后调用平台已有接口：

- `GET /api/cases/{caseId}`：读取用例说明和最新版本；
- `GET /api/projects/{projectId}/workbench`：读取环境；
- `GET /api/projects/{projectId}/accounts?environmentId=...`：读取账号元数据；
- `POST /api/projects/{projectId}/accounts/{accountId}/reveal`：只在本次运行内存中读取密码或 Token；
- `POST /api/cases/{caseId}/versions`：保存最终 Playwright 源码；
- `POST /api/projects/{projectId}/environments/{environmentId}/readiness-verifications`：平台原生就绪校验；
- `POST /api/cases/{caseId}/runs` 和 `GET /api/case-runs/{runId}`：平台原生运行和报告。

## 3. Agent 内部输入格式

平台字段在 Agent 中转换为以下运行时契约：

| 平台数据 | Agent 运行时数据 |
| --- | --- |
| 环境 `baseUrl` | `TEST_BASE_URL` |
| 密码登录账号 `username` | `TEST_USERNAME` |
| reveal 返回的 `password` | `TEST_PASSWORD` |
| 手工或缓存 Token | `TEST_TOKEN`、`TEST_AUTH_TOKEN` |
| 登录配置中的固定验证码 | `TEST_CAPTCHA` |

这些值只在一次平台 Auto 的凭据锁内写入进程环境，任务结束后恢复；Job JSON、报告和 MCP 输出不得保存明文。

如果平台没有固定验证码字段，而目标测试环境使用固定测试验证码，可以只在 Agent 机配置：

```dotenv
TEST_CAPTCHA=固定测试值
AGENT_PLATFORM_ALLOW_LOCAL_CAPTCHA_FALLBACK=true
```

这个回退只适用于 `TEST_CAPTCHA`。用户名、密码和 Token 仍必须来自平台，不能回退到 Agent `.env`。

## 4. Agent 输出格式

Agent 内部生成 helper-based Playwright Test；写回平台前会：

1. 内联 `tests/helpers`，形成单个自包含 `.spec.ts`；
2. 把 `process.env.TEST_BASE_URL` 转成 `{{baseUrl}}`；
3. 把 `process.env.TEST_USERNAME` 转成 `{{username}}`；
4. 把 `process.env.TEST_PASSWORD` 转成 `{{password}}`；
5. 如果本次运行解析到了固定 `TEST_CAPTCHA`，把它转成转义后的 TypeScript 字符串字面量；
6. 拒绝仍依赖 `TEST_SMS_CODE`、`TEST_OTP`、`TEST_MFA_CODE`、`TEST_TOKEN` 或其他平台无法注入的 `TEST_*` 变量的版本；
7. 拒绝其他相对导入和危险代码；
8. 回读平台刚保存的版本，逐字节核对；
9. 返回平台版本 ID、运行 ID、运行状态和报告持久化状态。

因此最终平台版本满足两个硬条件：不包含 `../helpers`，也不包含任何 `process.env.TEST_*` 依赖。用户名和密码不会写入源码，仍由平台在临时运行目录中替换占位符；固定测试验证码只有在 Agent 机显式启用回退时才会固化。

平台继续按现有 `get_job_status` 结构读取结果：

```json
{
  "status": "completed",
  "result": {
    "success": true,
    "cases": [
      {
        "platform_case_id": "case-id",
        "platform_case_version_id": "version-id",
        "platform_run_id": "run-id",
        "platform_run_status": "passed",
        "platform_report_persisted": true
      }
    ]
  }
}
```

注意：`status=completed` 只表示后台 Job 已结束；业务是否通过仍以 `result.success` 和 `platform_run_status` 为准。

## 5. 多平台电脑部署

固定 Agent 电脑只启动一套 MCP Server。每台平台电脑使用独立的 `client_id`、Bearer Token 和 `platform_target_id`；Agent 机配置同名映射：

```dotenv
AGENT_MCP_CLIENT_TOKENS_JSON={"tester-a":"token-a","tester-b":"token-b"}
AGENT_PLATFORM_TARGETS_JSON={"tester-a":{"base_url":"https://tester-a.example"},"tester-b":{"base_url":"https://tester-b.example"}}
```

每个平台地址必须能被固定 Agent 电脑访问。平台只监听 `localhost` 时，Agent 无法回调；需要 HTTPS 反向代理、企业内网地址、VPN 或安全隧道。生产部署应设置独立可写的 `AGENT_RUNTIME_ROOT`，不要把运行产物写入只读源码目录。

MCP 入口会在导入 Service/Runner 路径常量之前加载项目 `.env`，因此 `AGENT_RUNTIME_ROOT` 对 `python -m agent.mcp_server` 生效。`agent` 包入口使用延迟导入，避免在 MCP 启动前提前冻结运行目录。

## 6. 当前 Agent 侧实现

- 平台 reveal 返回 500 时，错误会明确指出“平台没有释放账号密码/Token”，避免误判为字段名不兼容；Agent 无法自行解密平台数据库中的密文。
- Agent 服务重启时，旧进程遗留的 `queued/running` Job 会自动转成终态 `failed`，平台不会永久轮询“运行中”。
- 支持显式启用本机固定 `TEST_CAPTCHA` 回退，但不允许账号密码回退。
- 平台登录模板中的固定验证码支持 `captcha`、`captchaCode`、`imageCode`、`imageCaptcha`、`verifyCode` 等字段别名；只要平台模板给出固定值，就优先使用该值，不再误用 Agent 本机旧验证码。
- 从直接父版本恢复出的密码登录步骤会把用户名、密码和验证码全部重新绑定到当前运行的 `TEST_*` 环境名，历史版本中的凭据字面量不会进入子用例。
- Planner setup 对 SPA 登录表单执行有界语义快照轮询，确认用户名、密码及所需验证码控件挂载后再输入；一次过早快照不再直接放弃登录。
- Planner setup 同时识别已有工作台、导航菜单、应用入口和门户选择等耐久认证面；浏览器已登录时不会因为找不到登录表单而禁用父 setup 或重启无上下文探索。
- 本地 Runner 和写回打包器使用同一份有效运行时映射；不会再出现 Agent 本地拿到验证码、写回平台时又丢失的情况。
- Job `artifact_refs` 只记录已配置字段名和布尔状态，例如 `platform_runtime_has_password=true`，不记录明文，便于定位输入连接问题。
- Runner 会把直接生成的 `getByPlaceholder(...)` 与 `input, textarea` 求交，并只在该语义交集已明确指向真实输入控件时解析为单一目标，避免 Vue/Element 包装 `div` 和真实输入框同时命中导致 Playwright strict mode 失败；不依赖页面 DOM 顺序解决业务歧义。
- 固定验证码、短信码、OTP 或 MFA 值存在时，Runner 会拒绝只记录 `captcha_mfa blocker` 的伪测试；Healer 也会拒绝未消除该 blocker 的修复结果。
- 平台已经按 `platform_case_id` 提供单用例边界，因此平台托管运行直接执行该用例的 `Planner -> Generator -> Local Runner -> Triage -> 唯一 Recovery Owner -> Local Runner`，不会再由 Architect 扩成额外的导航、消息或退出登录用例。本地/调试模式的 Architect 套件能力不受影响。
- 每个单用例 Auto 使用一个成功优先、可配置深度预算的证据驱动 Candidate 循环，不再同时存在阶段内恢复和外层 Closed Loop。默认及最多验证 50 个不同 Runner Candidate，并受默认及上限均为 43200 秒的单层恢复总时限约束；每个 Failure Episode 默认及最多允许 20 个 Proposal。Generator 只生成 Candidate，Healer 只修复 Candidate，Local Runner 是 Agent 侧唯一真实验证者；最终 Local PASS 后才调用平台 Runner 生成持久化 Run/Report。
- Local Runner 失败先进入结构化 triage：页面路线/目标/观察证据问题回 Planner，Action DSL/代码/覆盖/Oracle 生成问题回 Generator，局部 Locator/Scope/等待/Helper/交互问题进入 Healer，认证、权限、验证码/MFA、Provider、站点和必需测试数据问题保留为外部阻塞。
- Planner 完成 live 探索后，其计划成为当前 Job 的观察检查点。Planner Recovery 后 Generator 只把新计划物化成代码，不成为第二个 Recovery Owner；每个后续失败都基于最新 Evidence 重新分类，Failure Type 改变时允许切换唯一 Owner。
- 单层循环携带活动页 URL/快照、结构化诊断、失败证据指纹、行为指纹和 repair history。完全相同的代码，以及未变化的 Failure Evidence + Behavior + Strategy Proposal，会在 Runner 前拒绝且不消耗 Runner Candidate；同一 Failure Episode 默认及最多允许 20 次有界 Proposal 重提。未知内部错误至少进入一次诊断性恢复，不会直接伪装成外部阻塞。
- Healer 只根据与当前最新 Failure Fingerprint 匹配、且确实被 Runner 执行失败的 RepairAttempt 升级修复层级；Runner 前拒绝的 Proposal 只进入拒绝审计，不得伪装成失败执行记录。相同代码、已失败 Patch 或仅改断言但没有修复交互行为的 Proposal 会携带拒绝原因进入下一次有界重提。
- 原始业务目标在恢复前冻结为不可变 Manifest。Planner/Generator/Healer 都不能删除关键业务步骤、目标和值或断言来获得假 PASS。
- 平台只会收到最终 Runner 验证过的完整 Playwright TS。内部自动化预算耗尽时返回内部失败，不保存代码版本，也不会要求测试人员联系 Agent 管理员。
- 用例定义的 LLM 检查使用结构修复重试和独立二次确认；两次对同一可定位的描述与步骤/预期冲突达成一致后，Agent 记录冲突并按步骤和预期优先、描述次要生成本次运行 instruction，继续 Planner、Generator、不可变 Manifest 和 Runner 验证。没有冲突时保留原用例文本并结合探索。全部 provider 因连接、鉴权或输出结构问题无法完成该 advisory 检查时，Agent 记录 `deferred_to_pipeline`，保持用例文本不变并继续后续验证。
- `returnFromDetail` 对“查看/查 看”等展示空白统一匹配，依次关闭当前应用内 modal/drawer、点击应用内返回或使用当前页历史；只有路由、页面标题或主标题能证明当前 Page 本身是独立详情 popup 时才关闭页签。业务应用由工作台打开时，其 `opener` 不再被误当成详情关系。
- 详情形态判断会优先使用最近可见的 dialog/drawer/tabpanel 边界、ARIA/page title、详情正文和已观察 URL；`查看`、`查看详情`、`详情` 等操作按钮不再作为详情正文。未明确要求 Modal 时，Generator/Healer 会把 Modal、Drawer、详情页和内容面板归一为形态无关的页面/面板断言。
- `generation_context` 中只有一个可识别直接父版本时，Agent 会从 `// <platform-case-body>` 后的源码恢复登录、菜单/侧栏点击、搜索、选择和断言等路线安全 setup，并通过既有 Planner replay/Generator composition 在子用例前执行；共享 Helper bundle 不进入 LLM prompt。
- 多个直接父版本没有平台提供的顺序时只作为紧凑证据，不会擅自串行。结果审计保留父版本 ID、实际 setup 版本 ID 和 setup 步数。
- Planner Explorer 的 `browser_navigate`、`browser_snapshot` 不属于 Action DSL。冗余初始导航会被安全清理，不同目标 URL 的导航仍会被校验拒绝或要求重新生成。
- 用例定义、Planner、Generator、Healer 的 provider 故障均可使用阶段级 failover。失败即使以结构化 `success=false` 返回也会被识别，且不会因此重新开始页面探索。显式链为空时默认自动发现 Agent 机上其他完整 provider 配置；可用 `AGENT_LLM_AUTO_FAILOVER=false` 明确关闭。
- 批次父 Job 在运行中增量填充既有 `result.cases`，使平台前端可以立即读取已完成子用例的具体 `failure_reason`，无需新增平台接口或修改前端。
- 结构化 `POSTCONDITION_FAILED` 先走确定性目标状态分流；快照中的 `e401`/`e403` 是元素引用而非 HTTP 状态码，不能把已认证工作台误判成认证失败并重新启动 Planner。普通断言差异只回 Generator/Healer，修复后完整重跑 Runner。
- 过渡断言只能接受 Action DSL 中更后的、且已经在活动页标题/可访问性快照中观察到的目标作为备选；最终断言、多文本 all-of 语义和原始业务步骤不会被削弱。
- 父 setup 或确定性 setup 重放失败时，新鲜 Planner 会话仍携带当前平台运行绑定的登录前缀，只去掉失效的登录后路线，因此账号、密码、固定测试码不会随空 setup 一起丢失。
- 子 Job 最终 PASS 时会清除中间恢复阶段留下的旧 `error`；失败子项仍保留具体 `failure_reason`，既有 MCP 结构不变。
- 父源码中的 regex any-of 文本与 `toHaveURL` checkpoint 按原顺序恢复；setup-owned 断言在 Generator Manifest 恢复前去重并留在 child 边界，不再被追加到业务尾部。同一导航内的 URL checkpoint + 页面标记可作为组合证据，旧 URL 不能跨导航复用。
- Planner 现场证明的 existing-row 多列字面条件保留原业务键和 `valueSource/evidenceRef`；只有真实 mutation、current-run 关系和下游 context consumer 同时存在时才建立 `capture_order_number`。受支持的结构化 row postcondition 会归一到已有 canonical 字段，未知语义仍拒绝。
- Action DSL 运行时归一化会过滤未闭合引号等解析残片，并把步骤中描述控件的程序性文本排除出不可变页面断言；合法预期结果继续保留，未知结构化 postcondition 仍拒绝执行。
- 平台可见的 `failure_reason`/summary 现在按阶段和诊断映射为脱敏中文业务说明，并附带 `解决建议`/`建议检查`。原始 Runner 日志、路径和内部合同细节仍仅用于 Agent 内部审计；目标站点 HTTP 错误与 Agent 内部实现错误分别展示。

## 7. 不能只靠 Agent 完成的事项

平台当前没有调用取消工具的 HTTP/MCP 路由，因此在完全不修改平台的前提下，无法在平台界面新增一个真正中断正在执行线程/浏览器的“停止”按钮。本次修复解决的是 Agent 重启后的遗留运行状态；若要在任务运行中点击停止，平台必须至少向 Agent 发送一次取消请求。

同样，如果平台 `/accounts/{accountId}/reveal` 持续返回 500，Agent 只能报告问题，不能从平台密文反推出密码。平台必须能够用自己的保护密钥成功 reveal，或者测试人员重新保存该账号凭据。

验证码/MFA/人脸验证、必须人工审批、账号确实没有权限、目标站点持续不可达，或用例要求的业务数据在环境中不存在且没有提供，也属于 Agent 不能猜测或绕过的外部阻塞。这些阻塞必须给出具体证据和所需外部动作；普通页面定位、代码生成和 Healer 失败不属于此清单。
