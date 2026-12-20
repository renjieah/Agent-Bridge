# Agent Bridge 本机任务看板

在仓库根目录运行：

```console
uv run python dashboard/dashboard.py
```

Windows 可运行 `dashboard\run.cmd`。启动后默认打开 <http://127.0.0.1:8735/>，再次运行会打开已启动的实例。只启动服务时加 `--no-open`。服务绑定本机回环地址。

看板先显示状态文件里的任务，再在后台补齐日志和回注收据里的历史。服务运行期间，历史文件只在更新时重读。看板按任务 ID 去重，旧记录可能只留下派发或终态。

「DeepSeek 检查进度」通过 Bridge 的 MCP 工具派发一份当时的任务快照。快照覆盖所有可见的活动任务和各项目最近的终态，报告保存在 Bridge 的常规任务记录。预制提示词可在页面编辑，保存于当前浏览器。遇到 Bridge 的二次确认时，页面先显示完整请求，确认后才派发。普通看板刷新不触发检查。

默认读取 `AGENT_BRIDGE_HOME` 或 `~/.agent-bridge`。可用选项包括：

- `--home PATH` 选择 Bridge 数据目录。
- `--bridge PATH` 选择 Bridge 可执行文件。默认从 `PATH` 找 `agent-bridge`。
- `--model NAME` 选择本机可用的 DeepSeek 模型。默认 `deepseek-account/deepseek-flash`。
- `--workspace PATH` 选择检查任务的工作目录。默认是启动时的当前目录。
- `--port NUMBER` 调整本机端口。
