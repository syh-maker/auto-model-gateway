# Windows + 多平台客户端使用说明

## 1. 解压

建议路径：

```text
D:\auto-model-gateway-v1.0.0
```

路径中尽量不要使用中文、空格或系统保护目录。

## 2. 安装 Python

推荐 Python 3.12，也支持 3.11 和 3.13。安装时启用 `py launcher` 或勾选 `Add Python to PATH`。

验证：

```powershell
py -3.12 --version
```

## 3. 一键安装

在项目目录打开 PowerShell：

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\scripts\install.ps1
```

首次安装会生成：

- `AMG_HERMES_KEY`：Hermes 连接密钥；
- `AMG_CODEX_KEY`：Codex 连接密钥；
- `AMG_CLAUDE_CODE_KEY`：Claude Code 连接密钥；
- `AMG_OPENCLAW_KEY`：OpenClaw 连接密钥；
- `AMG_ADMIN_API_KEY`：管理员接口密钥；
- `AMG_STORE_SECRET`：状态数据库加密密钥。

安装器不会覆盖已有 `.env`。

## 4. 配置上游

```powershell
notepad .env
```

主要和备用 API：

```env
PRIMARY_API_KEY=你的主要 API 密钥
SECONDARY_API_KEY=你的备用 API 密钥
```

同时在 `config/models.yaml` 填写对应 Base URL、模型 ID 和能力信息。网页订阅凭据通常不能代替开发者 API Key。

本地 Ollama：

1. 安装并启动 Ollama；
2. 下载模型；
3. 将 `config/models.yaml` 中 `local.model` 改为真实模型名；
4. 只在经过测试后才开启该模型的工具、视觉、文件或 Responses 能力。

## 5. 启动

```powershell
.\scripts\start.ps1
```

成功后访问：

```text
http://127.0.0.1:8000/health
http://127.0.0.1:8000/ready
http://127.0.0.1:8000/docs
```

保持 PowerShell 窗口运行。也可双击 `start-gateway.bat`。

## 6. Hermes Desktop

在支持自定义 Chat Completions Base URL 的 provider 中填写：

```text
Base URL: http://127.0.0.1:8000/v1
API Key:  .env 中 AMG_HERMES_KEY 的值
Model:    auto
```

示例：`examples/hermes-config.yaml`。

直接编辑时，关闭 Hermes 后打开：

```powershell
notepad "$env:USERPROFILE\.hermes\config.yaml"
```

部分 Hermes 版本可能保存模型名但仍沿用旧 provider。此时在 Hermes 中使用 `/model`，明确选择 custom provider 和 `auto`。

建议保留两套 provider：

- 官方 ChatGPT/Codex OAuth：使用订阅额度；
- Custom + Auto Model Gateway：使用 API Key 或本地模型并自动路由。

两套额度路径不能透明合并。

## 7. Codex CLI / IDE

备份：

```powershell
Copy-Item "$env:USERPROFILE\.codex\config.toml" "$env:USERPROFILE\.codex\config.toml.backup" -ErrorAction SilentlyContinue
```

复制示例：

```powershell
New-Item -ItemType Directory -Force "$env:USERPROFILE\.codex" | Out-Null
Copy-Item ".\examples\codex-config.toml" "$env:USERPROFILE\.codex\config.toml"
```

安装器已将 `AMG_CODEX_KEY` 写入 Windows 用户环境变量。完全退出并重新打开 Codex、IDE 和终端。

验证：

```powershell
[Environment]::GetEnvironmentVariable("AMG_CODEX_KEY", "User")
```

不要在 Codex 配置中使用 Hermes 密钥。

## 8. 选择模型

推荐默认：

```text
auto
```

其他常用选项：

```text
auto-cheap
auto-balanced
auto-quality
auto-frontier-only
auto@high
auto-quality@medium
economy@high
balanced@medium
frontier@none
```

`auto-frontier-only` 只固定模型，不固定推理等级；简单任务仍可使用 `frontier@none`。

## 9. 高风险确认

第一次响应会给出 `amg_...` 请求号。在同一客户端回复：

```text
确认 amg_...
降级 amg_...
使用 balanced@high amg_...
取消 amg_...
```

Hermes 创建的确认任务只能由 Hermes 密钥确认；Codex 创建的任务只能由 Codex 密钥确认。

## 10. 常见错误

### 401 Invalid gateway API key

使用了错误客户端的密钥，或修改环境变量后未重启桌面应用。

### 403 Administrator key required

普通 Hermes/Codex 密钥调用了重载、熔断器或管理接口。应使用 `AMG_ADMIN_API_KEY`。

### 503 No available configured model

默认范围没有已配置凭据且兼容当前请求的模型。填写上游 API Key，启动本地模型，或修正模型能力配置。

### 429 / Retry-After

上游或网关队列暂时拥塞。网关会遵循有限的 Retry-After 和熔断策略；不要同时在客户端开启大量自动重试。

### Port 8000 is already in use

```powershell
Get-NetTCPConnection -LocalPort 8000 -State Listen
```

停止旧进程，或修改端口并同步更新 Hermes/Codex Base URL。

### unknown previous_response_id

Codex 多轮状态不属于当前密钥、已过期或网关未保存成功。开始新的会话链，不要伪造 response ID。

## 11. 升级

不要覆盖运行中的旧目录：

1. 关闭 Hermes、Codex 和旧网关；
2. 备份旧 `.env`、`config/models.yaml` 和 `data/`；
3. 解压新版本到新目录；
4. 运行新版本安装器；
5. 合并 API Key 和自定义模型，不要整份覆盖新版配置；
6. 运行 `doctor.py --online`、测试和一个无害请求；
7. 再切换桌面端 Base URL。

需要回滚时，停止新版并重新启动旧目录。不要让两个版本同时使用同一个 SQLite 文件。
