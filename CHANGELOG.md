# Changelog

## 1.0.0

- 新增 Anthropic Messages 入站适配，包括工具调用、图片块、非流式响应和原生 SSE 事件，Claude Code 与 OpenClaw 可直接接入。
- 默认发布配置改为 `cloud_primary`、`cloud_secondary` 和 `local_runtime`，不绑定具体模型厂商。
- 支持同一 provider 多个 API Key 自动轮换，并允许不同 API 的模型共同参与内容感知路由和故障回退。
- Windows/Linux 安装器为 Claude Code 与 OpenClaw 生成独立客户端密钥。
- 新增非破坏式多 API 配置向导，私有模型目录与密钥默认不进入 Git。
- 新增发布安全扫描器、GitHub Issue/PR 模板及标准化 pytest/Ruff 配置。
- 将任务等级、模型能力和 reasoning effort 完全解耦，按能力向量、兼容性、成本和延迟联合选择。
- 支持低模型高推理等级与高模型低推理等级，并加入关键能力余量和安全门槛。
- 新增混合分类器隐私控制、规则安全底线和本地范围默认不上传分类。
- 新增 provider/model/endpoint 熔断、半开单探针、Retry-After 和抖动退避。
- 区分安全重试、明确失败和状态不确定；有副作用工具不会被盲目重复执行。
- 加固 SSE：首事件错误预检、截断检测、终态检测、大小/时长限制和禁止跨模型混流。
- 重构确认状态机，增加 AES-GCM、身份绑定、防重放、租约、心跳、uncertain 终态和审计保留。
- 新增 Responses 路线粘性和 previous_response_id 所有者隔离。
- 严格校验 YAML 重复键、配置体积、数值、布尔值、URL、header、端点、工具和模型能力。
- Hermes、Codex 和管理员默认使用独立密钥。
- 新增 Docker `.dockerignore`，防止 `.env`、数据库、虚拟环境和缓存进入镜像。
- 升级并固定依赖，CI 覆盖 Python 3.11–3.13、Ruff、Bandit、pip check、pip-audit 和 Dependabot。
- 自动回归测试达到 116 项，确定性路由评估 11 项全部通过。

## 0.3.0

- 使用 SQLite WAL 持久化待确认请求，并采用 AES-GCM 加密。
- 待确认请求绑定 API Key 名称与指纹；增加原子 claim、失败释放、过期清理和执行租约心跳。
- 执行确认前重新验证当前配置、模型兼容和 provider 凭据。
- 不安全的 cheap downgrade 返回 409，不再清除能力不足警告后强制执行。
- 流式回退仅发生在选定输出流前；流中断后禁止混入其他模型，并发送终止事件。
- 改进中英文混合 token 估算，计入工具 schema、图片和未知文件。
- 短续接请求结合最近用户任务，减少“继续修改”被误判为简单任务。
- 普通业务 metadata 与未知兼容字段完整透传；路由参数使用 `amg` 命名空间。
- 费用同时给出常见估计和保守上界；预算按上界约束。
- 回退遵循原 profile 策略、能力门槛与费用增幅上限。
- 新增严格配置校验、命名客户端密钥、日志脱敏、请求体限制、`/ready` 和配置热重载。
- Windows 安装自动生成客户端密钥和存储加密密钥。
- Docker 改为非 root、只读根文件系统、loopback 端口绑定和持久化数据卷。
- 新增 doctor、Windows、安全和路由文档。
- 自动测试增加到 86 项，确定性路由评估保持 11 项全通过。
- system/developer/Responses instructions 以有界约束信号参与分级，补足短续接任务的上下文。
- 增加中英文工程/执行/安全否定规则，避免英文桌面代理提示漏判。
- 明确简单任务跳过 LLM 分类器，真正含糊或 L2 以上任务才复核。
- 修复验证错误上下文不可 JSON 序列化导致 422 二次崩溃为 500。
- 增加流式确认 SSE、Responses completed 事件、取消失败释放和执行后存储重试测试。
- 日志异常堆栈额外按环境密钥与常见 token 模式脱敏。
- 修复长上下文价格阈值错误地把输出预留算作输入 token 的问题。
- 增加 `auto-quality` 连字符别名、自动 profile 推理档枚举和空消息拒绝。
- 增加旧响应路线数据库迁移、跨客户端响应 ID 隔离和 owner-bound AES-GCM AAD。
- 响应路线状态落盘失败不再把已完成上游结果变成 500，降低重复执行风险。
- 安装诊断允许尚未配置上游，正式启动与 `/ready` 仍严格要求默认 profile 可用。
- 加强运行时布尔值、附加路由字段名和标准响应字段冲突校验。

## 0.2.0

- 将任务等级、模型能力和 reasoning effort 解耦。
- 新增模型能力向量、硬能力约束、适配度和关键能力余量。
- 支持 `model@effort`、混合分类器和桌面端对话确认。
- 修复 Chat Completions 兼容请求的未知字段丢失。

## 0.1.0

- 初始 Chat Completions 自动路由 MVP。
