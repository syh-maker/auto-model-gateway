# Auto Model Gateway 1.0.0

Auto Model Gateway 是一个**协议中立、多平台、多 API 的智能模型路由器**。用户配置自己的模型接口后，客户端只需请求 `auto`，网关会根据当前对话内容、任务复杂度、工具需求、上下文长度、模态、预算和风险自动选择合适的模型与推理等级。

它不是绑定某一家模型厂商的项目，也不要求所有上游来自同一平台。云端 API、聚合 API、企业网关和本地模型服务可以同时加入候选池。

## 支持的客户端协议与平台

| 接口 | 路径 | 可连接的客户端示例 |
|---|---|---|
| Chat Completions | `POST /v1/chat/completions` | OpenClaw、Open WebUI、Continue、通用聊天客户端 |
| Responses | `POST /v1/responses` | Codex、Hermes 及支持 Responses 的代理工具 |
| Anthropic Messages | `POST /v1/messages` | Claude Code、OpenClaw 的 `anthropic-messages` provider、兼容客户端 |

Anthropic Messages 适配器支持：系统提示词、文本/图片内容块、工具定义、`tool_use`、`tool_result`、非流式响应和原生 SSE 流式事件。

> “支持协议”不等于复用任何平台订阅。实际调用由用户配置的 API Key、本地运行时或企业网关承担。

## 自动路由做什么

每次对话请求都会先生成任务画像，再筛选候选模型：

1. 从最近且相关的用户内容识别任务类型，而不是被客户端附带的大段通用系统提示误导。
2. 估算复杂度、风险、歧义、上下文和预期输出长度。
3. 检查编码、研究、工具调用、代理执行、视觉、文件、音频等能力需求。
4. 排除协议、上下文、输出长度、模态或工具类型不兼容的模型。
5. 根据 profile 的质量、成本和延迟权重计算候选排序。
6. 自动选择实际模型和 `none/minimal/low/medium/high/xhigh/max` 推理等级。
7. 遇到限流、可安全重试的服务错误或模型不可用时，按候选顺序回退。
8. 对高风险、有副作用、能力不足或超预算任务要求用户确认；状态不确定时禁止盲目重试。

## 空白发布模板

仓库不包含真实 API Key、个人模型目录、本机路径、运行数据库或在线目录快照。

`config/models.yaml` 提供三个空白上游槽位：

- `cloud_primary`：主要云端或企业 API；
- `cloud_secondary`：第二个独立 API；
- `local_runtime`：本地运行时。

示例模型 ID 使用 `REPLACE_WITH_*_MODEL_ID`。发布前必须填写真实 URL、模型 ID、上下文、输出上限、价格、能力、模态和工具支持情况。

## 快速安装

### Windows

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\scripts\install.ps1
.\.venv\Scripts\python.exe scripts\configure.py
.\scripts\start.ps1
```

也可以双击 `start-gateway.bat`。

### Linux / macOS

```bash
./scripts/install.sh
.venv/bin/python scripts/configure.py
./scripts/start.sh
```

安装器会生成彼此隔离的 Hermes、Codex、Claude Code、OpenClaw、管理员和状态加密密钥。
配置向导会隐藏输入的 API Key，把密钥写入 `.env`，并将用户自己的模型目录写入被 Git 忽略的 `config/user-models.yaml`；公共模板不会被覆盖。

检查：

```text
http://127.0.0.1:8000/health
http://127.0.0.1:8000/ready
http://127.0.0.1:8000/docs
```

## 配置多个 API

只把密钥写入 `.env`：

```env
PRIMARY_API_KEY=
PRIMARY_API_KEY_2=
PRIMARY_API_KEY_3=
SECONDARY_API_KEY=
SECONDARY_API_KEY_2=
SECONDARY_API_KEY_3=
LOCAL_API_KEY=
```

在 `config/models.yaml` 中填写接口：

```yaml
providers:
  cloud_primary:
    base_url: https://your-primary.example/v1
    auth_required: true
    local: false
    api_key_env: PRIMARY_API_KEY
    api_key_envs: [PRIMARY_API_KEY_2, PRIMARY_API_KEY_3]

  cloud_secondary:
    base_url: https://your-secondary.example/v1
    auth_required: true
    local: false
    api_key_env: SECONDARY_API_KEY
```

同一个 provider 的多个非空 Key 会按请求轮换。若同一模型可通过多个 API 调用，请建立不同模型别名并分别指向对应 provider；它们会共同参与自动选择和故障回退。

模型示例：

```yaml
models:
  coding_fast:
    provider: cloud_primary
    model: your-fast-coding-model
    routing_tier: economy
    endpoints: [chat_completions, responses]
    supported_efforts: [none, low, medium, high]
    default_effort: low
    supports_reasoning: true
    supports_vision: false
    supports_files: true
    supports_audio: false
    supports_tools: true
    tool_types: [function, shell, apply_patch]
    context_window: 200000
    max_output_tokens: 32000
    input_price_per_mtok: 0
    cached_input_price_per_mtok: 0
    output_price_per_mtok: 0
    latency_rank: 1
    capabilities:
      general: 70
      reasoning: 72
      coding: 88
      research: 55
      tool_use: 85
      agentic: 80
      exactness: 78
      instruction_following: 82
```

把模型别名加入 `profiles.<name>.models` 后，它才会进入对应自动候选池。

## Claude Code

Claude Code 使用 Anthropic Messages 接口。Windows 当前终端示例：

```powershell
$env:ANTHROPIC_BASE_URL = "http://127.0.0.1:8000"
$env:ANTHROPIC_API_KEY = "<.env 中的 AMG_CLAUDE_CODE_KEY>"
$env:ANTHROPIC_DEFAULT_HAIKU_MODEL = "auto-cheap"
$env:ANTHROPIC_DEFAULT_SONNET_MODEL = "auto"
$env:ANTHROPIC_DEFAULT_OPUS_MODEL = "auto-quality"
claude
```

Linux/macOS：

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8000
export ANTHROPIC_API_KEY='<AMG_CLAUDE_CODE_KEY>'
export ANTHROPIC_DEFAULT_HAIKU_MODEL=auto-cheap
export ANTHROPIC_DEFAULT_SONNET_MODEL=auto
export ANTHROPIC_DEFAULT_OPUS_MODEL=auto-quality
claude
```

Claude Code 发来的系统提示词、工具定义和流式工具调用会被转换到内部统一请求结构，完成路由后再转换回 Messages 事件。

## OpenClaw

OpenClaw 可把本项目注册为自定义 `anthropic-messages` provider：

```json5
{
  models: {
    mode: "merge",
    providers: {
      autoGateway: {
        baseUrl: "http://127.0.0.1:8000",
        apiKey: "<.env 中的 AMG_OPENCLAW_KEY>",
        api: "anthropic-messages",
        models: [
          { id: "auto", name: "Auto Router" },
          { id: "auto-cheap", name: "Auto Cheap" },
          { id: "auto-quality", name: "Auto Quality" }
        ]
      }
    }
  },
  agents: {
    defaults: {
      model: { primary: "autoGateway/auto" }
    }
  }
}
```

也可以用 Chat Completions 方式连接：把 `baseUrl` 改为 `http://127.0.0.1:8000/v1`，选择相应的 Chat Completions API 类型，模型仍使用 `auto`。

## 其他客户端

任何允许配置以下内容的客户端都可以接入：

- 自定义 Base URL；
- API Key 或 Bearer Token；
- Chat Completions、Responses 或 Anthropic Messages 中至少一种协议；
- 自定义模型名 `auto`。

常用连接值：

```text
Base URL（Chat/Responses）: http://127.0.0.1:8000/v1
Base URL（Messages）:      http://127.0.0.1:8000
Model:                     auto
API Key:                   对应客户端身份密钥
```

## 自动入口

```text
auto                   默认 profile
auto-cheap             成本优先
auto-balanced          均衡范围
auto-quality           质量优先
auto-frontier-only     只允许最高能力层
auto-local-only        仅本地模型
auto@high              自动选模型，固定 high 推理等级
auto-quality@medium    quality 范围，固定 medium 推理等级
```

单次请求还可以通过 `amg` 字段限制：

```json
{
  "model": "auto",
  "amg": {
    "profile": "quality",
    "allowed_models": ["balanced", "frontier"],
    "max_estimated_cost_usd": 1.0,
    "classifier_mode": "auto"
  }
}
```

## 诊断和测试

```powershell
.\.venv\Scripts\python.exe scripts\doctor.py
.\.venv\Scripts\python.exe scripts\doctor.py --online
.\.venv\Scripts\python.exe scripts\evaluate_router.py
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check app scripts tests
.\.venv\Scripts\python.exe -m bandit -q -r app scripts
.\.venv\Scripts\python.exe scripts\check_release.py
```

`doctor.py --online` 会检查已配置上游的模型目录。请先离线校验，再用一个最小真实请求验证，避免为每个模型重复消耗额度。

## API

```text
POST /v1/chat/completions
POST /v1/responses
POST /v1/messages
POST /v1/router/classify
POST /v1/router/confirm
GET  /v1/router/confirmations/{request_id}
POST /v1/router/reload
GET  /v1/router/circuits
POST /v1/router/circuits/reset
GET  /v1/models
GET  /health
GET  /ready
```

## 安全边界

- 本项目负责路由和协议适配，不是工具沙箱或操作系统权限系统。
- 自动选择不能保证底层模型回答绝对正确。
- 有副作用工具、生产操作和付费媒体请求仍应使用最小权限、备份、dry-run、人工审查和回滚。
- API Key 只放在 `.env`，不要写入 YAML、代码、日志或 Git 历史。
- 流式输出一旦开始，不会把另一个模型的输出混入同一响应。

更多资料：

- [路由算法与安全边界](ROUTING.md)
- [Windows 使用](WINDOWS.md)
- [安全说明](SECURITY.md)
- [贡献指南](CONTRIBUTING.md)
- [变更记录](CHANGELOG.md)
