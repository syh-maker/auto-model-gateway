# Auto Model Gateway 1.0.0 Audit Report

本版本从路由正确性、协议兼容、并发、流式输出、持久化、认证、安全回退、配置、Windows、Docker 和供应链进行审计。

## 自动验证结果

- 135 项 pytest 回归测试全部通过。
- 11 项确定性路由基准全部通过。
- Python 编译检查通过。
- Ruff 静态检查通过。
- Bandit 安全扫描通过，无报告项。
- `pip check` 依赖一致性通过。
- 配置重复键、NaN/Infinity、布尔数值绕过、URL/header 注入和端点能力冲突均有拒绝测试。
- Chat Completions、Responses 与 Anthropic Messages 的认证、转换、工具调用和流式输出经过接口测试。
- 熔断半开、Retry-After、队列超时、安全回退和有副作用工具状态不确定经过测试。
- SSE 首事件错误、截断流、中途错误、禁止跨模型混流和流资源终结经过测试。
- 加密确认、身份隔离、防重放、租约心跳、终态和 Responses 路线粘性经过测试。
- Windows 安装器无 BOM `.env`、独立密钥和版本检测经过静态审计。
- Docker 构建上下文通过 `.dockerignore` 排除秘密、数据库和缓存。

## 依赖验证

固定依赖组合在隔离虚拟环境中完成全部测试。GitHub CI 对 Python 3.11、3.12、3.13 执行测试、Ruff、Bandit、pip check，并单独执行 pip-audit。

本地执行环境曾因 DNS 暂时不可用而无法完成在线漏洞数据库查询，因此不能声称离线环境已获取最新漏洞库；推送 GitHub 后应确认 dependency-audit 工作流为绿色。

## 目标机器仍需验证

私有 API 权限、代理网络、客户端版本和本地模型无法由源码包预先证明。Windows 目标机必须运行：

```powershell
.\.venv\Scripts\python.exe scripts\doctor.py --online
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts\evaluate_router.py
```

随后分别从实际使用的客户端发出一个无害请求，再启用可变更工具。

## 安全边界

本项目是模型选择与代理网关，不是工具沙箱、事务协调器或模型正确性证明。生产任务仍需最小权限、备份、dry-run、人工审查、幂等和回滚。
