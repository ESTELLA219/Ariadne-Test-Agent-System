# LLM Provider 配置

> 已按项目当前约定及 `agent/graph.py`、`agent/orchestrator.py`、`agent/service.py` 和 `.env.example` 同步（2026-08-11）。对外支持的 Provider 仅保留 `openai`、`openai_http` 和 `deepseek`。

本项目可以使用官方 OpenAI SDK 路径、OpenAI-compatible HTTP 路径，以及 DeepSeek 的 OpenAI-compatible chat completions API。默认 Provider 由 `LLM_PROVIDER` 指定，也可以在 Streamlit sidebar 中为单次运行选择 Provider 和 model。API keys 始终从 Agent 主机的 `.env` 读取，不通过 MCP 参数传递。

## 支持的 Provider IDs

| Provider ID | Display name | API key env var | Model env var | Base URL env var |
| --- | --- | --- | --- | --- |
| `openai` | OpenAI | `OPENAI_API_KEY` | `OPENAI_MODEL` | `OPENAI_BASE_URL` |
| `openai_http` | OpenAI-compatible HTTP | `OPENAI_HTTP_API_KEY` 或 `OPENAI_API_KEY` | `OPENAI_HTTP_MODEL` 或 `OPENAI_MODEL` | `OPENAI_HTTP_BASE_URL` 或 `OPENAI_BASE_URL` |
| `deepseek` | DeepSeek | `DEEPSEEK_API_KEY` | `DEEPSEEK_MODEL` | `DEEPSEEK_BASE_URL` |

除上述三个 Provider 外，其他名称不属于本项目对外支持范围。Provider failover 示例和部署配置也只应使用这三个 ID。

## 示例

OpenAI：

```env
LLM_PROVIDER=openai
OPENAI_API_KEY=your-key
OPENAI_MODEL=gpt-5.5
OPENAI_BASE_URL=
```

OpenAI-compatible HTTP：

```env
LLM_PROVIDER=openai_http
OPENAI_HTTP_API_KEY=your-key
OPENAI_HTTP_MODEL=gpt-5.5
OPENAI_HTTP_BASE_URL=https://gateway.example.com/v1
OPENAI_HTTP_AUTH_SCHEME=raw
```

当 `OPENAI_HTTP_*` 的 Key、model 或 URL 留空时，HTTP Provider 会回退到对应的 `OPENAI_*` 变量。若网关要求 `Authorization: Bearer <key>`，将 `OPENAI_HTTP_AUTH_SCHEME` 设为 `bearer`；要求直接发送 Key 时使用 `raw`。

DeepSeek：

```env
LLM_PROVIDER=deepseek
DEEPSEEK_API_KEY=your-key
DEEPSEEK_MODEL=deepseek-v4-flash
DEEPSEEK_BASE_URL=https://api.deepseek.com
```

DeepSeek 和 `openai_http` 需要使用 OpenAI-compatible chat API，并支持项目使用的 tool calling 能力。有些服务使用 deployment ID 或 endpoint ID，而不是公开 model name；这种情况下把准确值填入对应的 model 环境变量。

## 同阶段 Failover

Provider/auth/quota/model-availability 和持续传输失败必须在原阶段切换，不会因为模型失败重新启动 Planner 页面探索，也不会被当作普通模型输出格式错误。显式链优先；未配置显式链且 `AGENT_LLM_AUTO_FAILOVER=true` 时，Harness 只会在项目支持范围内发现 Agent 主机上凭据、model 和必要 Base URL 均完整的其他 Provider。

```env
AGENT_LLM_AUTO_FAILOVER=true
AGENT_LLM_FAILOVER_PROVIDERS=openai_http,deepseek=deepseek-v4-flash

# 非空时覆盖全局链
ARCHITECT_LLM_FAILOVER_PROVIDERS=
CASE_DEFINITION_VALIDATION_LLM_FAILOVER_PROVIDERS=
PLANNER_LLM_FAILOVER_PROVIDERS=
GENERATOR_LLM_FAILOVER_PROVIDERS=
HEALER_LLM_FAILOVER_PROVIDERS=
```

链中每项可以写 `provider` 或 `provider=model`。用例定义检查是 advisory gate：该阶段的 Provider 全部不可用时记录 `case_definition_validation=deferred_to_pipeline`，保留原始 instruction 并继续 Planner、Generator、不可变 Manifest 和 Runner；其他执行必需阶段耗尽候选时才形成对应阶段的环境阻塞。

## 安全和运行说明

- API keys、Provider headers 和 model 配置只保留在 Agent 主机，不作为 MCP tool arguments、Job JSON 或平台源码传递。
- Job events、artifacts 和平台结果会做脱敏；Provider failover 成功也不代表测试成功。
- 最终结果必须继续通过不可变业务预期、Action DSL/G001-G013、静态安全检查和完整 Runner 验证。
- 修改 Provider 或 model 后，通常只需更新 `.env` 并重启 Agent 服务；不需要改变平台 MCP 请求格式。

## References

- DeepSeek API Quick Start:
  https://api-docs.deepseek.com/
