# MCP 外部平台集成指南

本文档面向将本项目作为基于 MCP 的 Web 测试 Agent 引擎接入的外部测试平台团队。本文档已与 2026-08-12 的服务实现同步；现有工具的输入输出结构保持不变，失败摘要和详情断言语义已更新。

当前架构、运行计数和登录/恢复契约见 [Agent 执行架构与持续自修复契约](DELIVERY_STABILIZATION_CHANGELOG_2026-08-12.md)。

全自动（Full Auto）是生产环境的标准路径。Harness 在一个证据驱动的成功优先单层循环中持续提出和验证不同 Local Runner Candidate：每次失败都携带最新实时页面证据和结构化 Runner 诊断重新 Triage，并只选择 Planner、Generator、Healer 之一生成下一 Candidate；只有明确外部阻塞、取消、总预算耗尽或不同策略确实耗尽才停止。Planner 恢复后的 Generator 仅负责编译新计划，等价 Candidate 在 Runner 前拒绝且不消耗 Runner Candidate，并在有界 Proposal 预算内要求不同方案。只有最终 Local PASS 的 Playwright TypeScript 才会进入平台原生 Run/Report。分阶段工具仍可用于调试；正常的平台运行不需要客户端手动编排恢复流程。

## 本服务器的作用

本项目通过 MCP 暴露一个与 UI 无关的 Agent 引擎。Streamlit UI 仅用于本地/调试。外部平台应调用 `agent/mcp_server.py` 中的 MCP 工具，这些工具会委托给 `agent/service.py` 中的服务层执行。

该引擎负责：

- Architect：将较宽泛的测试目标拆分为共享路由片段和测试用例草稿。
- Planner：探索/观察目标站点并生成 Markdown 测试计划。
- Generator：生成结构化 Action DSL，然后以确定性方式渲染基于 Helper 的 Playwright 代码。
- Runner：执行 Playwright Test 并收集报告/证据。
- Healer：在适当情况下，根据 Runner 的失败结果修复已生成代码。
- 平台前置上下文：通过 `generation_context` 提供不可变的直接父级测试用例版本。

## 重要部署说明

仓库中默认提交的传输方式是供本地 MCP 客户端使用的 stdio：

```powershell
python -m agent.mcp_server
```

生产平台集成使用已经实现的、带 Bearer 身份验证的 Streamable HTTP 模式，并运行在固定的 Agent 主机上：

```powershell
# 仅限回环地址的 HTTP
.\run_mcp_server_local.bat

# 使用 AGENT_MCP_HOST / AGENT_MCP_PUBLIC_URL 的局域网 HTTP
.\run_mcp_server_http.bat
```

在 localhost 之外应通过内部网关使用 TLS，在 `AGENT_MCP_CLIENT_TOKENS_JSON` 中为每个客户端配置独立 Token，并将每个已认证客户端 ID 绑定到 `AGENT_PLATFORM_TARGETS_JSON` 中的同名键。当 MCP 客户端直接启动该进程时，仍可使用 stdio。

服务器返回的证据路径是 MCP 服务器主机上的本地路径。如果平台需要将截图、Trace 或视频作为可下载文件提供，部署时还必须配置共享存储或文件服务层。`get_run_report` 会以内联方式返回报告 Markdown，但截图/Trace/视频字段目前仍是路径引用。

## 需要提供给平台团队的文件

请发送以下文件，或向对方团队开放仓库访问权限：

- `docs/MCP_EXTERNAL_PLATFORM_INTEGRATION.md`：本指南。
- `docs/PROJECT_CONTEXT.md`：架构边界和长期 MCP 方向。
- `agent/mcp_server.py`：完整的 MCP 工具及可调用签名。
- `agent/service_schemas.py`：请求/响应 Schema 字段。
- `scripts/mcp_platform_smoke.py`：参考 Python MCP 客户端，用于启动本地 stdio 服务器并调用工具。
- `requirements.txt`、`package.json`、`playwright.config.ts`、`tests/helpers/`：Python MCP + Playwright 执行所需的运行时依赖。

## 运行环境要求

运行 MCP 服务器的主机需要：

- 已执行 `pip install -r requirements.txt` 的 Python 环境。
- Node.js/npm。
- 通过 `npm install` 安装 Playwright 依赖。
- 通过 `npx playwright install chromium` 或 `npm run install:browsers` 安装 Chromium。
- 所选 LLM Provider 所需的环境变量，通常通过 `.env` 配置。
- 如果目标站点需要登录，则本地/调试环境需要测试凭据以及验证码/安全码相关变量，例如：
  - `TEST_USERNAME`
  - `TEST_PASSWORD`
  - `TEST_CAPTCHA`
  - `TEST_SMS_CODE`
  - `TEST_OTP`
- `TEST_MFA_CODE`

Provider failover 可按阶段配置 `ARCHITECT_LLM_FAILOVER_PROVIDERS`、`CASE_DEFINITION_VALIDATION_LLM_FAILOVER_PROVIDERS`、`PLANNER_LLM_FAILOVER_PROVIDERS`、`GENERATOR_LLM_FAILOVER_PROVIDERS` 和 `HEALER_LLM_FAILOVER_PROVIDERS`；显式链优先，未声明时由 `AGENT_LLM_AUTO_FAILOVER=true` 自动发现 Agent 主机上配置完整的其他 Provider。

Platform Auto 发送的是环境/账号 ID，而不是真实密钥。Agent 会在一次凭据锁定的运行中从平台读取所选凭据，不会将这些凭据暴露给 Planner LLM，并会在运行结束后恢复进程环境。绝不要把密钥写入客户端可见日志。

## MCP 服务器配置示例

对于支持 stdio 服务器配置的 MCP 客户端：

```json
{
  "mcpServers": {
    "web-test-agent-engine": {
      "command": "python",
      "args": ["-m", "agent.mcp_server"],
      "cwd": "M:\\Desktop\\Merge\\Testing-Agent-main",
      "env": {
        "OPENAI_API_KEY": "...",
        "OPENAI_BASE_URL": "...",
        "TEST_USERNAME": "...",
        "TEST_PASSWORD": "...",
        "TEST_CAPTCHA": "1"
      }
    }
  }
}
```

对于 Linux 或服务器部署，请将 `cwd` 替换为实际部署的项目路径。

## 工具概览

长时间运行的工具会返回 `job_id`。平台必须轮询 `get_job_status`，直到 `status` 为 `completed`、`failed` 或 `waiting_approval`。其中最后一种状态只有在 `require_architect_approval=true` 时才会返回；审批完成后调用 `continue_full_agent_run`。

### 全自动工具

正常的一键式流程应使用这些工具。

- `start_full_agent_run`
- `start_auto_agent_run`
- `start_platform_batch_auto`

输入：

```json
{
  "instruction": "测试目标",
  "initial_url": "https://target.example",
  "llm_provider": "可选的 Provider ID",
  "llm_model": "可选的模型 ID",
  "case_id": "可选的 Agent 内部测试用例 ID",
  "platform_project_id": "外部平台项目 ID",
  "platform_suite_id": "外部平台测试套件 ID",
  "platform_case_id": "外部平台测试用例 ID",
  "max_drafts": 10,
  "browser_headless": false,
  "planner_explorer_enabled": true,
  "generator_live_verify": false,
  "auto_heal": true,
  "closed_loop_required": false,
  "closed_loop_max_rounds": 3,
  "closed_loop_max_repeated_failures": 2,
  "auto_recovery_max_cycles": 50,
  "recovery_max_proposals_per_failure": 20,
  "recovery_max_stagnant_failures": 50,
  "closed_loop_max_elapsed_seconds": 43200,
  "max_auto_items": 30,
  "stop_on_failure": true,
  "suite_pipeline_mode": true,
  "max_permission_mode": false,
  "allow_security_challenges": false
}
```

典型响应：

```json
{
  "job_id": "job_...",
  "status": "queued",
  "case_id": "case_...",
  "suite_id": ""
}
```

轮询：

```json
{"job_id": "job_..."}
```

然后读取报告：

```json
{"job_id": "job_..."}
```

### Job 与报告工具

- `get_job_status(job_id)`：返回状态、当前阶段、进度、事件、错误、产物引用和结果。
- `get_agent_health()`：返回当前 MCP 部署支持的平台批处理、运行时凭据、原生报告交付和自包含源码能力，不暴露密钥。
- `cancel_job(job_id, reason="")`：将取消操作传播到所属批处理树以及 Runner 进程。
- `get_context_budget_status(job_id)`：返回 Prompt/工具历史压缩遥测信息，但不会暴露密钥。
- `get_case_state(case_id)`：返回已持久化的中间状态，包括 `plan_markdown`、`action_dsl`、`generated_code`、Runner 结果、报告路径和证据路径。
- `get_run_report(job_id="", run_id="", case_id="")`：返回报告 Markdown 和证据引用。

Job 状态：

- `queued`
- `running`
- `waiting_approval`
- `completed`
- `failed`

重要 Job 字段：

- `current_stage`：`architect`、`planner`、`generator`、`runner`、`healer`、`report`、`full_agent`、`suite_runner`。
- `progress`：从 `0.0` 到 `1.0` 的浮点数。
- `events`：带时间戳的阶段消息列表。
- `artifact_refs`：已生成产物的路径和 ID。全自动运行成功后，应读取 `verified_playwright_code_paths`；当结果存在唯一权威最终 Spec 时，也会提供 `final_generated_code_path`。Suite Pipeline 运行会以 `pipeline_generated_code_path` 暴露同一个文件。
- `result`：执行结束后的最终结构化结果。

`completed` 表示编排已结束，并不一定表示测试通过。应使用 `result.success` 以及 `pipeline_runner_success`/条目级 `final_success` 判断测试结果。只有对应的最终 Runner 已通过时，路径才会被写入 `verified_playwright_code_paths`。内部失败绝不能授权客户端回写任何中间产物。失败项的 `failure_reason`/summary 是脱敏的中文业务说明，通常包含 `解决建议` 或 `建议检查`；原始 Runner 堆栈、路径和内部合同诊断不属于平台可见契约。

全自动流程只在同一个成功优先 Candidate 循环中恢复。Runner Candidate 默认及最大预算均为 50，单层恢复总时限默认及上限均为 43200 秒；一次成功的实时 Planner 结果会成为本次运行范围内的观察检查点：目标/观察/计划证据错误由 Planner 刷新，DSL/代码/覆盖/Oracle 生成错误由 Generator 修复，Locator/Scope/等待/局部交互错误由 Healer 修复；每次失败都用最新证据重新分类，Failure Type 改变时可以切换唯一 Owner。详情页返回逻辑会规范化显示空白，优先使用页面内 Surface/本地控件/页面历史；只有在能够证明由 opener 支持的 Page 确实是独立详情页时，才会关闭该 Page。重复代码或未变化的失败证据、行为与策略组合会在 Runner 前拒绝且不计入 Runner Candidate，并在每类失败默认及最多 20 次的 Proposal 预算内要求实质不同方案。未知内部故障至少执行一次诊断性恢复。客户端应继续轮询同一个 Job，而不是启动新的手动修复流程。

结果中的 `proposal_attempts`、`proposal_rejections`、`runner_candidate_count`、`recovery_elapsed_seconds` 用于审计恢复深度和空转；只有 `runner_candidate_count` 表示真实 Local Runner 执行次数，Proposal 拒绝不计入其中。

Recovery Owner 已完成的静态结构检查不会在服务编排层重复执行；每个被接受的不同 Proposal 仍必须通过 Local Runner 的不可变 Manifest、TypeScript 结构和真实执行校验，未 PASS 的源码不得写回平台。

`start_full_agent_run` / `start_auto_agent_run` 为兼容既有 Wire Contract，继续使用字段名 `closed_loop_max_elapsed_seconds` 表示单层恢复总时限；`start_platform_batch_auto` 使用语义更明确的 `recovery_max_elapsed_seconds`。三者默认值均为 43200 秒，均不会重新启用历史外层 Closed Loop。

Planner 的 Dynamic TargetReached 只使用当前用例的最终 Expected/Step 与最新浏览器快照做确定性判断，不调用额外模型。菜单、链接、按钮或页签文字单独出现不算到达；主标题/对话框/主内容等强语义证据、多项独立业务控件，或显式目标 URL 的精确匹配才允许提前结束探索。部署验证时可用 `PLANNER_TARGET_REACHED_MODE=shadow` 只记录命中，正式默认值为 `hard`，紧急回退可设为 `off`。

对于 Suite Pipeline，还应检查 `pipeline_contract_gaps` 和 `pipeline_contract_recovery_attempts`。Auto 会在 Runner 启动前重建不完整的累积 DSL；如果仍缺少必需的 Architect 条目，则不会启动 Runner，并设置 `result.success=false`，避免将不完整流程误报为 PASS。

### 分阶段/手动工具

当平台希望在各阶段之间进行审批/编辑时使用这些工具。

- `run_architect`：将较宽泛的目标拆分为测试套件路由片段和测试用例草稿。
- `run_planner`：为单个路由/测试用例创建或修订 Markdown 计划。
- `save_plan`：持久化平台编辑后的 Markdown 计划。
- `run_generator`：根据已批准计划创建 Action DSL 并渲染 Playwright 代码。
- `save_generated_code`：持久化平台编辑后的生成代码或 Action DSL。
- `start_case_run`：使用 Playwright 执行单个测试用例。
- `start_suite_run`：按照依赖顺序执行已生成的测试套件条目。
- `run_healer`：根据失败上下文修复已生成的 Playwright 代码。

推荐的分阶段流程：

1. 调用 `run_architect`。
2. 轮询 `get_job_status`。
3. 从已完成 Job 的结果或产物引用中读取 `suite_id`。
4. 平台展示路由片段和草稿。
5. 对选中的 `suite_item_id` 调用 `run_planner`。
6. 轮询 `get_job_status`，然后调用 `get_case_state(case_id)` 读取 `plan_markdown`。
7. 平台编辑/批准计划，然后调用 `save_plan`。
8. 使用 `approved_plan`、`suite_id` 和 `suite_item_id` 调用 `run_generator`。
9. 轮询完成后，调用 `get_case_state(case_id)` 读取 `action_dsl` 和 `generated_code`。
10. 如有需要，平台进行编辑，然后调用 `save_generated_code`。
11. 调用 `start_case_run`。
12. 轮询，然后调用 `get_run_report`。
13. 如果执行失败且平台希望进行修复，则调用 `run_healer`，随后保存并运行修复后的代码。

### 平台前置上下文

由 Agent 管理的路由资产匹配、存储、提升和 Smart Reuse 已被
移除。改为通过 `generation_context` 将不可变的直接父级测试用例版本传递给
Planner/Generator。原有的路由资产 MCP 名称仍作为已弃用的
兼容性空操作保留，并且绝不会读取或写入 Agent 资产库。

## 全自动客户端伪代码

```python
job = await session.call_tool("start_full_agent_run", {
    "initial_url": "https://target.example",
    "instruction": "验证登录和购票流程。",
    "platform_project_id": "project_001",
    "platform_suite_id": "suite_001",
    "platform_case_id": "case_001",
    "planner_explorer_enabled": True,
    "generator_live_verify": False,
    "auto_heal": True,
    "suite_pipeline_mode": True,
    "browser_headless": False
})

job_id = job["job_id"]

while True:
    status = await session.call_tool("get_job_status", {"job_id": job_id})
    render_status_in_platform(status)
    if status["status"] in ("completed", "failed", "waiting_approval"):
        break
    await asyncio.sleep(2)

report = await session.call_tool("get_run_report", {"job_id": job_id})
render_report(report["report_markdown"], report)
```

## 参考 Python 客户端

仓库中已经提供了一个参考客户端：

```powershell
python scripts/mcp_platform_smoke.py tools

python scripts/mcp_platform_smoke.py full-run `
  --initial-url "https://target.example" `
  --instruction "验证目标流程" `
  --headless
```

默认的 `smoke` 子命令只检查 MCP 传输和轮询。`runner` 和 `full-run` 子命令在测试 Job 完成且 `result.success != true` 时会以非零状态码退出，这是 CI 和外部平台适配器推荐采用的行为。

该脚本通过 stdio 启动 `python -m agent.mcp_server`，并演示工具调用、轮询和报告读取。

## 最小 Python Stdio 客户端示例

```python
import asyncio
import json
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


PROJECT_ROOT = Path(r"M:\Desktop\Merge\Testing-Agent-main")


def payload(result):
    content = result.content or []
    if not content:
        return {}
    text = getattr(content[0], "text", "")
    return json.loads(text) if text else {}


async def main():
    params = StdioServerParameters(
        command="python",
        args=["-m", "agent.mcp_server"],
        cwd=str(PROJECT_ROOT),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print([tool.name for tool in tools.tools])

            started = payload(await session.call_tool("start_full_agent_run", {
                "initial_url": "https://target.example",
                "instruction": "验证目标流程。",
                "platform_project_id": "project_001",
                "platform_suite_id": "suite_001",
                "platform_case_id": "case_001",
                "browser_headless": False,
            }))
            job_id = started["job_id"]

            while True:
                status = payload(await session.call_tool("get_job_status", {"job_id": job_id}))
                print(status["status"], status.get("current_stage"), status.get("progress"))
                if status["status"] in {"completed", "failed", "waiting_approval"}:
                    break
                await asyncio.sleep(2)

            report = payload(await session.call_tool("get_run_report", {"job_id": job_id}))
            print(report.get("report_markdown", ""))


asyncio.run(main())
```

## 提供给对方团队 Codex 的 Prompt

将下面的 Prompt 与本文档及前面列出的源文件一起提供给对方的 Codex：

```text
你需要为外部测试平台实现 MCP 客户端侧。

使用 docs/MCP_EXTERNAL_PLATFORM_INTEGRATION.md 作为集成契约。
Agent 引擎 MCP 服务器定义在 agent/mcp_server.py 中，并使用 stdio 传输。
Schema 位于 agent/service_schemas.py。
参考客户端行为位于 scripts/mcp_platform_smoke.py。

实现平台侧代码，使其能够：
1. 生产环境通过带 Bearer 身份验证的 Streamable HTTP 连接，本地集成测试则通过 stdio 连接。
2. 对平台拥有的测试用例调用 `start_platform_batch_auto`，或对一个已有 Agent 测试用例调用 `start_auto_agent_run`。只有在需要其更广泛的兼容选项时才使用 `start_full_agent_run`。
3. 轮询 `get_job_status`，直到状态为 `completed`、`failed` 或 `waiting_approval`；审批仅属于显式启用了审批门控的 Architect 工作流。
4. 渲染 current_stage、progress、events 和 artifact_refs。
5. 读取 get_run_report，并展示 report_markdown 以及证据引用。
6. 分阶段/调试模式可以暴露 `run_architect`、`run_planner`、`save_plan`、`run_generator`、`save_generated_code`、`start_case_run` 和 `run_healer`；不要在客户端使用这些工具重新实现 Full Auto 的恢复逻辑。
7. 通过 `generation_context` 传递平台拥有的直接父级节点；不要使用 Agent 侧路由资产模式。
8. 保持 platform_project_id、platform_suite_id 和 platform_case_id 为平台自身的不透明 ID。
9. 将返回的本地证据路径视为 MCP 服务器主机上的路径；除非已配置共享存储或文件服务，否则不要假定客户端能够直接读取这些路径。

不要调用 Streamlit，也不要依赖 app.py。只能使用 MCP 工具。
长时间运行的调用会返回 job_id；始终轮询 get_job_status。
```

## 当前契约边界

- stdio 和 Streamable HTTP 均已实现。远程 HTTP 要求配置 Bearer 客户端/目标绑定，并部署在安全网络环境中。
- `get_run_report` 返回报告 Markdown 和证据路径引用。平台原生交付仍是持久化报告/证据的正式路径；远程客户端无法任意下载服务器本地文件。
- Planner 可以在 Agent 主机上使用 Playwright MCP；Runner 在同一主机上执行 Playwright Test，并且是唯一有权判定 PASS 的组件。
- Platform Auto 通过现有平台 API 解析所选环境/账号值。本地 `TEST_*` 变量仅用于调试，明确启用的固定验证码回退除外。
- 密码登录模板可以识别包括 `imageCode` 在内的固定验证码别名；父版本中的登录步骤会重新绑定到当前运行时账号。Planner 的 Setup 会通过有界语义快照循环等待 SPA 表单控件出现，然后以确定性方式输入凭据。
- Planner 的 Setup 还会识别持久有效的已认证工作台/导航/应用入口/门户选择证据。复用的已认证浏览器状态可以满足登录前置条件，不会因为登录表单不存在而错误失败。
- Full Auto 具备有界恢复机制，并且不会产生客户端侧中间提示。内部失败绝不能授权保存未经验证的代码。
- 对于 `generation_context`，一个已识别的直接父级版本可以提供确定性的、路由安全的 Setup 前缀。Agent 会在 `// <platform-case-body>` 处剥离自包含 Helper Bundle，对摘录范围进行限制，并复用现有 Planner Replay/Generator Composition 路径。除非平台提供排序契约，否则多个父级仍只作为无序证据处理。
- 兼容的结果审计字段可能包括 `platform_parent_version_ids`、`platform_parent_setup_version_id` 和 `platform_parent_setup_step_count`；忽略这些字段的客户端仍保持兼容。
- Planner 的 `browser_*` 探索命令绝不会成为可执行 Action DSL 的一部分。Provider 故障会停留在其原始阶段，并使用显式 Failover Chain；默认情况下也可以切换到另一个本地配置完整的 Provider，而不是重新开始页面探索。
- 测试用例定义检查是围绕不可变执行门控的建议性基础设施。确认存在“描述”与“步骤/预期结果”冲突时会记录该冲突，但不会 Fail Closed：Agent 会创建一条本次运行范围内的优先级指令，其中步骤和预期结果仍为权威来源，描述为次要来源，然后继续执行 Planner、Generator、Manifest 和 Runner。不存在冲突时，会保留原始指令，以便描述与结构化步骤一起被探索。如果所有验证 Provider 或结构化输出修复均已耗尽，子任务会记录 `case_definition_validation=deferred_to_pipeline`，并使用未修改的原始指令继续执行。现有 MCP 请求/响应结构保持不变。
- 详情页返回逻辑会先解析应用内 Modal/Drawer 或本地返回控件，然后才使用 `page.opener()`。这样可以保留从工作台启动的应用，同时仍能关闭真正独立弹出的详情页 Page。
- 详情断言会读取最近可见的 dialog/drawer/tabpanel 边界、ARIA/page title、详情正文和已观察 URL；“查看/查看详情/详情”等操作控件标签不会被当作详情正文。除非用例明确要求 Modal，否则 Generator/Healer 使用形态无关的页面/面板断言；明确的 Modal 要求仍会保留。
- Action DSL 运行时归一化会移除未闭合引号等解析残片，并跳过步骤中仅用于描述控件的程序性文本，避免把错误片段写入不可变 Manifest；合法预期结果继续受保护，未知结构化 postcondition 仍 fail closed。
- 批处理运行期间，已经完成的子任务结果会直接出现在现有父级 `result.cases` 数组中。客户端应优先显示每个非空的 `failure_reason`，而不是使用通用 UI 回退信息；无需扩展契约。
- 在确定恢复责任归属之前，会先将结构化 `POSTCONDITION_FAILED` 诊断与当前活动页面进行核对。`e401`/`e403` 等 Accessibility Ref 并不是 HTTP 状态码；仅断言失败不会重新启动 Planner，除非独立的路由证据表明确有必要。
- 过渡性断言只有在活动页面能够明确证明后续不可变 DSL 检查点成立时，才可以接受该后续检查点。最终断言以及页面/Panel 的 All-of 检查保持不变，并且完整 Spec 必须重新通过一次 Runner 执行。
- 当 Setup Replay 失败时，新的 Planner Session 会保留当前运行绑定的 `login_with_fields` 前缀，只丢弃过期的登录后路由。因此无需修改 MCP 请求，即可继续保留平台用户名、密码和固定验证码绑定。
- 最终通过的子任务会清除陈旧的中间 Job 错误文本。客户端不会收到 `result.success=true` 同时还携带旧内部失败原因的结果。
- 直接父级中的正则替代项和 URL 检查点保持源顺序。Setup 断言保留在前置边界，不会在子任务尾部恢复；非唯一页面标记只有与同一次导航中新观察到的 URL 检查点配对时才会被接受。
- Planner 观察到的字面量 RowMatch 来源仍属于现有记录契约，包括“一个稳定标识符 + 多个字面量佐证字段”的多列匹配。运行时采集只用于已证明存在的“变更/当前运行/上下文消费者”链路；兼容的结构化 Postcondition 会规范化为现有 DSL，而不会修改 MCP Payload。
- 平台目标站点的 HTTP 502/503 等访问失败会与 Agent 内部生成/Runner 失败分开呈现，避免把目标环境网络问题误报为脚本、账号或验证码问题。
- `completed` 表示后台 Job 已结束。业务是否成功应检查 `result.success` 以及各个平台运行状态。
- 进程重启会将遗留的 `queued/running` Job 对账为 `failed + interrupted_by_restart`；旧进程中的 Python 线程无法继续恢复执行。持久化的测试用例、版本、运行记录和报告仍由平台负责管理。
- CAPTCHA/MFA/人脸验证、强制人工审批、真实账号权限不足、站点不可用、平台凭据读取失败，或缺少必需业务数据，都属于有效的外部阻塞。Locator、页面判断、生成或修复失败属于内部自动化结果，不应要求测试人员替 Agent 修复。
