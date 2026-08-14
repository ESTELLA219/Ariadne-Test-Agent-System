# 固定 Agent 与多测试平台的 MCP 接入

> 与 2026-08-12 的启动脚本、MCP 工具和 Auto 单层恢复实现同步。对外支持的 LLM Provider 仅为 `openai`、`openai_http` 和 `deepseek`。

Candidate/Proposal 计数和登录/恢复架构见 [Agent 执行架构与持续自修复契约](DELIVERY_STABILIZATION_CHANGELOG_2026-08-12.md)。

## 运行边界

- `Testing-Agent-main` 只部署在固定 Agent 电脑，作为远程 MCP Server。
- 每台 `agentic-test-platform` 是 MCP Client，也是项目、环境、账号、用例版本和报告的唯一持久化端。
- 平台触发的 Auto 任务不使用 Agent `.env` 中的测试账号。Agent 按任务选择的平台环境和账号读取，并且只在该次运行的内存中使用。
- `tests/helpers` 只放在 Agent 电脑。回写前会被内联为单个 `.spec.ts`，测试人员电脑无需安装或同步 helpers。

## 1. 启动远程 MCP Server

在 Agent 电脑的 `.env` 中配置。为了保留本机 stdio，把默认传输保持为
`stdio`；内网 HTTP 启动脚本会只为当前进程覆盖传输类型：

```dotenv
AGENT_MCP_TRANSPORT=stdio
AGENT_MCP_HOST=192.168.1.100
AGENT_MCP_PORT=8000
AGENT_MCP_PATH=/mcp
# 这是 Client 可访问的基础地址，可以是内网 IP，不要求公网域名。
AGENT_MCP_PUBLIC_URL=http://192.168.1.100:8000
AGENT_MCP_CLIENT_TOKENS_JSON={"tester-a":"替换为高强度随机值A","tester-b":"替换为高强度随机值B"}
AGENT_MCP_REMOTE_PLATFORM_ONLY=true
AGENT_RUNTIME_ROOT=D:\AgentRuntime

# 可选：主模型额度耗尽、鉴权/模型不可用或持续 HTTP 故障时自动切换。
# 每项使用 provider 或 provider=model；API Key 仍配置在 Agent 电脑。
AGENT_LLM_AUTO_FAILOVER=true
AGENT_LLM_FAILOVER_PROVIDERS=openai_http,deepseek=deepseek-v4-flash
# 如需按阶段单独设置，可使用以下变量覆盖全局链：
# ARCHITECT_LLM_FAILOVER_PROVIDERS=
# CASE_DEFINITION_VALIDATION_LLM_FAILOVER_PROVIDERS=
# PLANNER_LLM_FAILOVER_PROVIDERS=
# GENERATOR_LLM_FAILOVER_PROVIDERS=
# HEALER_LLM_FAILOVER_PROVIDERS=
```

`AGENT_MCP_REMOTE_PLATFORM_ONLY=true` 会让远程 Bearer Client 只能使用平台 Auto
所需的健康检查、批量启动、本人 Job 状态/上下文/报告工具；Agent 本地 case、suite、
DSL 调试仍可由本机 stdio/Streamlit 使用。Agent 不再提供本地 route asset
存储或智能复用；前置节点必须由测试平台通过 `generation_context` 传入。

推荐由 Nginx、Caddy 或企业网关负责 TLS，转发到 `127.0.0.1:8000`。非回环地址默认拒绝无 Token 或非 HTTPS 的配置。仅在完全隔离的可信局域网调试时，才可显式设置：

`AGENT_RUNTIME_ROOT` 必须是 Agent 服务进程可写的目录，用于临时 job、case、suite、Runner 代码和证据。源码目录以及 `tests/helpers` 保持只读也可以；Runner 启动前会把 Agent 自有 helpers 同步到运行目录。平台保存的是内联 helpers 的单文件 spec，因此测试人员电脑无需部署或更新 helpers。

```dotenv
AGENT_ALLOW_INSECURE_MCP_HTTP=true
```

启动与切换：

```powershell
# 仅监听 127.0.0.1，供同一台电脑上的平台连接
.\run_mcp_server_local.bat

# 监听配置的内网 IP，供其他电脑连接
.\run_mcp_server_http.bat

# stdio 没有交互式 launcher；由 MCP Client 以管道方式直接启动
python -m agent.mcp_server
```

stdio 是 JSON-RPC 管道传输，不是可人工操作的控制台 Server。不要直接双击或把
菜单输入产生的回车交给 stdio 协议进程；MCP Client 必须管理 stdin/stdout。

HTTP 进程停止后无需修改 `.env`，本机 MCP Client 下次启动仍是 stdio。

内网示例 MCP 地址为 `http://192.168.1.100:8000/mcp`，Client 请求头为：

```text
Authorization: Bearer <当前平台对应的 Token>
```

## 2. 注册测试平台回调地址

Agent 需要调用每台平台已有的版本、账号、就绪校验和运行 API。建议在 Agent `.env` 注册别名，避免 MCP 调用方传入任意 URL：

```dotenv
AGENT_PLATFORM_TARGETS_JSON={"tester-a":{"base_url":"https://tester-a.example.com"},"tester-b":{"base_url":"https://tester-b.example.com"}}
PLATFORM_HTTP_TIMEOUT_SECONDS=360
```

如果平台前面有网关，可把访问头保存在 Agent 端：

```json
{
  "tester-a": {
    "base_url": "https://tester-a.example.com",
    "headers": {"Authorization": "Bearer platform-side-token"}
  }
}
```

这些 headers 不接受 MCP 参数传入，也不会出现在任务状态或报告中。平台电脑必须能被 Agent 电脑访问；如果平台只监听 `localhost`，需要反向代理、VPN 或安全隧道。临时可信局域网可启用 `AGENT_ALLOW_INSECURE_PLATFORM_HTTP=true`，生产环境应使用 HTTPS。

## 3. 平台 Client 调用

每台平台在 `agentic-test-platform/.env.local` 中配置：

```dotenv
REMOTE_AGENT_MCP_URL=https://agent.example.com/mcp
REMOTE_AGENT_MCP_AUTH_TOKEN=替换为当前平台专属Token
REMOTE_AGENT_PLATFORM_TARGET_ID=tester-a
REMOTE_AGENT_MCP_TIMEOUT_MS=15000
REMOTE_AGENT_ALLOW_INSECURE_HTTP=false
```

其中 Token 对应 `AGENT_MCP_CLIENT_TOKENS_JSON["tester-a"]`，target ID 对应 `AGENT_PLATFORM_TARGETS_JSON["tester-a"]`。两个 JSON 的键必须相同：Agent 会把认证 Token 的 `client_id` 强制绑定到该 target ID，跨平台目标请求会被拒绝。父 Job 和每个子 Job 也会在入队时绑定同一 `client_id`；即使另一平台知道 `job_id`，也不能读取状态、上下文或报告。浏览器不会收到这些值；MCP 会话由平台 Next.js 服务端建立。

测试人员在工作台选择环境，点击“Auto 批量编排”，勾选 1–30 个 Playwright UI 用例后即可启动。平台会轮询父 Job；任务完成后，弹窗中的“查看平台报告”继续打开平台原有报告抽屉。

下面是实际 MCP 工具契约，便于排查或用通用 MCP Client 验证。

批量入口：`start_platform_batch_auto`。

```json
{
  "platform_target_id": "tester-a",
  "platform_project_id": "project-id",
  "platform_environment_id": "environment-id",
  "platform_account_id": "account-id",
  "cases": [
    {"platform_case_id": "case-id-1"},
    {"platform_case_id": "case-id-2", "instruction": "可选；为空时使用平台用例描述"}
  ],
  "browser_headless": true,
  "stop_on_failure": false
}
```

工具立即返回父 `job_id`。平台使用 `get_job_status` 轮询：

```json
{"job_id":"<job_id>"}
```

终态为 `completed` 或 `failed`。`result.cases` 中每项包含：

- `platform_case_version_id`
- `platform_run_id`
- `platform_run_status`
- `platform_report_persisted`
- `failed_stage` / `failure_reason`

`completed` 只表示后台任务已结束。业务成功必须检查 `result.success=true`，以及每项 `platform_run_status=passed`。

父 Job 尚在 `running` 时，已经完成的子用例也会增量出现在同一个 `result.cases` 数组中。失败项保证携带具体 `failure_reason`；平台无需等整个批次结束，也不应以“查看报告”代替该字段。

## 4. 无人介入的执行顺序

1. Agent 从平台读取用例、环境和所选账号。
2. Agent 将当前账号映射为本次运行的 `TEST_*` 值；固定验证码可从登录模板的 `imageCode` 等别名解析。父版本登录步骤重新绑定当前账号，Planner setup 等 SPA 表单语义控件挂载后再提交；若浏览器已有工作台/导航/应用入口等耐久认证证据，则确认登录已满足并继续。setup 路线失效时只删除登录后部分，新鲜 Planner 仍携带当前运行的登录前缀和凭据绑定。
3. 平台已经提供单用例边界，因此 Agent 在凭据互斥区内完成 Planner/Explorer → Generator → Local Runner → triage → 唯一 Recovery Owner → Local Runner；不会再用 Architect 扩写该用例。
4. 仅当最终代码被 Agent Runner 验证通过时才允许回写。
5. Agent 把 helpers 内联，并把三个运行值转为 `{{baseUrl}}`、`{{username}}`、`{{password}}`。
6. Agent 新建平台用例版本并回读核对。
7. Agent 调用平台 readiness verification。
8. Agent 调用平台 case run；平台保存日志、步骤、断言、附件和最终报告。
9. Agent 删除本次产生的本地用例、suite、代码和报告，仅保留可轮询的精简任务摘要。

单次可恢复失败不会直接结束平台任务。每个用例只有一个成功优先的 Local Runner Candidate 恢复循环，不再叠加阶段内重试和外层 Closed Loop；默认及最大 Candidate 预算均为 50，单层恢复总时限默认及上限均为 43200 秒。每次失败都用最新活动页证据、结构化诊断、失败/行为指纹和 repair history 重新 Triage：目标/观察/计划证据问题归 Planner，DSL/代码/覆盖/Oracle 生成问题归 Generator，Locator/Scope/等待/局部交互问题归 Healer；只有明确环境阻塞、取消、总预算或不同策略耗尽才停止。Planner Recovery 后 Generator 只编译新计划，不成为第二个 Recovery Owner。重复代码或未变化的 Failure Evidence + Behavior + Strategy Proposal 不会进入 Runner 或消耗 Candidate，并在每类失败默认及最多 20 次的有界 Proposal 预算内请求不同方案；最终 Local PASS 后才执行平台 Run/Report。

Runner 的结构化 `POSTCONDITION_FAILED` 会先与登录后门户、详情、弹窗等专门契约匹配，再进入通用断言恢复。ARIA 引用 `e401`/`e403` 不会被当成 HTTP 认证失败；普通断言差异不会单独触发 Planner。只有不可变 DSL 中后续目标已在活动页被真实观察到时，才能作为单一过渡断言的备选，最终断言和 all-of 页面检查保持不变。

只有验证码/MFA/人脸验证、人工审批、账号权限、平台凭据 reveal、网站不可达或缺失必需业务数据等明确外部阻塞可以提前形成非成功终态。普通 Planner/Generator/Runner/Healer 判断错误由阶段检查点、确定性契约归一化和策略切换继续处理；任何候选仍须 Runner 通过后才可写回，也不会提示测试人员修复 Agent。

平台任务不会读取、命中、更新或新建 Agent 持久化的 case cache / 全局 route assets。Architect、Planner、Generator 仍可在单次任务中使用 suite、Action DSL 和累计 DSL 完成编排，但这些只是本次运行的临时中间数据；跨平台可复用资产仍以各测试平台保存的用例版本为准。

任何一步在有界自主恢复后仍失败，都会停止后续不安全写入；未通过 Runner 验证的代码不会进入平台版本历史。

若 `generation_context` 只有一个可识别直接父版本，Agent 会压缩其自包含源码并恢复受支持的路线安全前置 DSL，再通过现有 Planner replay/Generator composition 执行；多个父版本仍按无序证据处理。Planner 的 `browser_*` 探索命令不会进入执行 DSL。

确认的描述与步骤/预期冲突不会提前终止用例；Agent 会记录冲突并采用步骤和预期优先、描述次要的运行 instruction，继续后续不可变门禁。无冲突时保留原 instruction 结合探索。

模型 failover 可按阶段配置 `ARCHITECT_LLM_FAILOVER_PROVIDERS`、`CASE_DEFINITION_VALIDATION_LLM_FAILOVER_PROVIDERS`、`PLANNER_LLM_FAILOVER_PROVIDERS`、`GENERATOR_LLM_FAILOVER_PROVIDERS` 和 `HEALER_LLM_FAILOVER_PROVIDERS`。未声明显式链且 `AGENT_LLM_AUTO_FAILOVER=true` 时，Harness 只在 `openai`、`openai_http`、`deepseek` 三个对外支持 Provider 中自动发现其他本地完整配置。Planner/Generator/Healer 等执行必需阶段的鉴权、额度、授权、模型不存在或持续传输错误在原阶段切换，全部失败后形成环境阻塞，不重新触发页面探索；用例定义冲突检查全部失败时则记录 `deferred_to_pipeline`，保持原用例不变并继续后续不可变门禁。

详情返回遵循“当前页面形状优先”：展示标题先消除空白差异，再关闭应用内 modal/drawer、点击应用内返回或使用当前页历史；只有路由、页面标题或主标题证明当前 Page 本身是独立详情 popup 时才关闭页签。工作台通过新页签打开业务应用时，应用页的 opener 不再被误当成详情关系。

详情断言会优先读取最近可见的 dialog/drawer/tabpanel 边界、ARIA/page title、详情正文和已观察 URL；`查看`、`查看详情`、`详情` 等操作按钮不会被当作详情正文。除非用例明确要求 Modal，否则 Generator/Healer 使用形态无关的页面/面板断言；明确的 Modal 要求仍会保留。

父 setup 从源码恢复 regex any-of 与 URL checkpoint 时保持原顺序；setup-owned 断言参与 Generator 去重并留在 child 边界。同一导航内的 observed URL + 页面标记是允许的组合证据，后续导航不会继承旧 URL。Planner-observed 的 existing-row 多列字面业务键保持原值，只有真实 mutation/current-run/context-consumer 链才建立运行时捕获。

Action DSL 运行时归一化会移除未闭合引号等解析残片，并把步骤中用于描述控件的程序性文本排除出不可变页面断言；合法预期结果继续保留，未知结构化 postcondition 仍拒绝执行。

子用例在内部恢复后最终 PASS 时，Agent 会清除 Job 中旧的中间错误；失败子项仍保留具体失败原因。因此平台可直接以 `result.success`、`terminal_status` 和 `failure_reason` 展示一致结果，无需新增字段。失败摘要使用脱敏中文业务说明并附带 `解决建议`/`建议检查`；Runner 原始日志、路径和内部合同细节只保留在 Agent 内部审计。

## 5. 健康检查

连接后先调用 `get_agent_health`。返回的能力应包含：

```json
{
  "platform_batch_auto": true,
  "platform_runtime_credentials": true,
  "platform_native_report_delivery": true,
  "self_contained_playwright_source": true
}
```
