# BRIDGE-UP：Agent Bridge 升级到上游最新 + 本地补丁入源码 + 全局回注工具

工作目录：`C:/Users/renji/Desktop/python项目临时/agent-bridge-upgrade`（`renjieah/Agent-Bridge` 的克隆，`origin`=fork，`upstream`=`FeiZhuLulu/Agent-Bridge`）。当前检出 `codex/desktop-baseline-fork`@`50aca1d`（比本机已装的 `4be88a5` 多一个 websocket 帧上限提交；比 `upstream/main`@`5560e06` 落后 8 个提交、领先 2 个）。

**绝对不要**：改动/重装本机已安装的 Bridge（`%APPDATA%/uv/tools/agent-bridge`）、`~/.agent-bridge/` 下任何文件（state.json、pids.json、agents.toml、local-patches、watchdog）、杀任何 Bridge 进程、push 到任何远端。本包只在本克隆里产出一个新分支与测试证据；安装由主线在全机空闲后做。

## 1. 要做

1. **变基到上游**：从 `codex/desktop-baseline-fork` 新建分支 `codex/upgrade-20261020`，`git rebase upstream/main`。冲突以“上游新行为 + fork 的 Desktop/baseline 能力都保留”为原则解决；每处冲突在交付里列出文件、取舍与理由。
2. **本地补丁并入源码**（不再往 site-packages 打补丁）。逐个核对 `~/.agent-bridge/local-patches/`（只读）：
   - `dispatch-time-guard/`（DeepSeek 工作日时段二次确认门禁：`dispatch_guard.py` + `apply_v3.py` 对 registry/server 的改动、`request_dispatch_confirmation` 挑战回执、`list_agents.coordinator.deepseek_dispatch_guard` 版本字段；规则与实现说明见该目录 README.md）——以独立提交并入源码，`deepseek_offpeak_dates.txt` 仍从 `~/.agent-bridge/` 读；把其测试并入 `tests/`。
   - `dsh_desktop.py.patched-20260926`（`max_size=None`）——确认 fork 的 `50aca1d` 已含；已含则跳过并写明。
   - 父目录 `apply.py` / `workspace.py` / `selfcheck_workspace.py`——逐项判断上游是否已有等价实现；已有则跳过写明，没有则以独立提交并入。
   - 读清楚现装版本里 `server.py` 暴露的全部 MCP 工具与参数（`%APPDATA%/uv/tools/agent-bridge/Lib/site-packages/agent_bridge/server.py`，只读），确保升级后**一个都不少**（含 `request_dispatch_confirmation`、`create_baseline`/`list_baselines`/`set_default_baseline`、`fork_label` 等）；交付列出前后工具表对照。
3. **全局回注工具（新功能，独立提交）**：把现在分散的三种“任务结束回到协调者会话”的做法收进 Bridge：
   - CLI 子命令 `agent-bridge watch --tasks <id[,id…]> [--host claude|codex|kimi] [--timeout 秒] [--interval 秒] [--receipt 路径]`：读 state.json（含跨实例），**一批全部终态后合并一次**；输出一行人读摘要 + JSON（每个任务 status/stop_reason/persisted/failure.prompt_may_have_been_sent/files_changed_total）；退出码 0 全部 completed / 3 有非 completed 终态 / 4 超时 / 2 参数错误。
     - `--host claude`（缺省）：不主动投递，**进程退出本身就是 Claude Code 的回注**（宿主后台命令完成通知）。逻辑参照 `E:/Realtek_RP2350/tools/orchestration/claude_bridge_watch.py`（只读）：Windows 上以 FILE_SHARE_DELETE 读 state.json、state 丢任务时退回看 `results/task_<id>.txt`、连续 N 次两边都没有才报错。
     - `--host codex`：移植 `~/.agent-bridge/watchdog/codex_bridge_watch.mjs`（只读；协议说明在同目录 `CODEX_RETURN.md`）的 app-tools 管道 `send_message_to_thread` 投递，含 `callerSource:"codex"`、收据防重投、`delivery_unconfirmed` 不重发；需要 `CODEX_APP_TOOLS_PIPE_PATH`/`CODEX_THREAD_ID`，缺失则退出 2 并说明。若 Python 实现管道协议不可靠，可保留 .mjs 并由子命令代为启动——写明取舍。
     - `--host kimi`：移植 `~/.agent-bridge/watchdog/bridge_watch.py` v3 的 REST 投递（白名单、只报一次、失败重试上限）。
   - MCP 工具 `watch_tasks(task_ids, host="claude", timeout_sec=…)`：**不阻塞**。`claude` 返回需在宿主后台运行的精确命令行（例如提示“用 Bash run_in_background 运行：agent-bridge watch --tasks …”）；`codex`/`kimi` 由服务端分离启动投递进程并返回 pid + 收据路径。
   - 文档：`skills/agent-bridge/SKILL.md` 增一节 “Return channel（不占回合地等结果）”——说明何时用 `wait_task` 循环、何时用 `watch_tasks`，各宿主用法与限制（例如 Claude 只能等本会话发起的后台命令；Codex 宿主重启后管道失效需重挂）；`ORCHESTRATION.md`/`.zh-CN.md` 相应段落同步；工具描述（MCP tool docstring）写清楚。
4. **测试**：上游原有测试全过（按仓库 README/CONTRIBUTING 的方式运行，例如 `uv run pytest`），新增：时段门禁原测试移植后全过；`watch` 子命令对伪造 state.json/results 的完成、非 completed、超时、跨实例丢失回退、`persisted=false` 提示各一条；`watch_tasks` 三种 host 的返回形状；codex/kimi 投递用本地假管道/假 HTTP 服务测，不连真宿主。

## 2. 门

- `uv run pytest`（或仓库约定的等价命令）全过，贴汇总行原文。
- 用本克隆起一个**临时**实例做冒烟：`uv run agent-bridge --help`、`uv run agent-bridge watch --help`；若能在不碰真实 `~/.agent-bridge` 的前提下（例如设置仓库支持的数据目录环境变量/参数指向 `build/smoke/`）启动 MCP server 并列出工具，贴工具清单；做不到就写明原因，不要硬起。
- 负控 1 条：临时让 `watch` 在一批里只有部分终态时就退出 → 对应测试红；恢复。

## 3. 停止条件 / 护栏

停报：变基冲突涉及你无法判定哪边是意图的语义；本地补丁与上游新实现冲突且需要取舍行为；需要碰本克隆外任何文件；同一失败两次。只写本克隆；不 push；不写 `~/.claude`；不派写文件的子智能体；不用 nohup/&（MCP 冒烟用前台并带超时）。UTF-8。结论分实测/推断。

## 4. 交付（写本文件末尾并提交到新分支）

分支名与提交列表；冲突处理表；本地补丁逐项去向表；升级前后 MCP 工具对照表；`watch`/`watch_tasks` 用法与 SKILL 新节原文；门/负控原文；安装步骤建议（给主线照做：备份、`uv tool install --force` 指向本地分支、需要重启哪些进程、回滚办法）；遗留。末尾三句：结论/读数/待裁。

## 交付

**分支**：`codex/upgrade-20261020`（基于 `upstream/main`@`5560e06`，本地；未 push）
**工作区**：`C:/Users/renji/Desktop/python项目临时/agent-bridge-upgrade`（origin=`renjieah/Agent-Bridge`，upstream=`FeiZhuLulu/Agent-Bridge`）
**边界**：只改本克隆；`%APPDATA%/uv/tools/agent-bridge` 与 `~/.agent-bridge/` 均为只读引用，未改动、未重装、未杀进程、未 push。

### 1. 分支与提交

| # | 提交 | 类型 | 内容 |
|---|---|---|---|
| 1 | `6d71b5e` | 变基重放 | fork `4be88a5`「Route DSH sessions through Desktop and support named baselines」重放到 `upstream/main` |
| 2 | `f1de2e9` | 变基重放 | fork `50aca1d`「Lift the websocket frame limit for Desktop follow streams」 |
| 3 | `8e9c408` | 新增 | DeepSeek 派发时段门禁源码化（`dispatch_guard.py` + registry/server + 测试） |
| 4 | `7530c64` | 新增 | workspace 快照护栏（主目录/盘符根拒绝、reparse point、文件/时间预算） |
| 5 | `b9151ea` | 测试 | `dispatch_task` 直调测试补传 `dispatch_confirmation` |
| 6 | `3891551` | 新增 | `agent-bridge watch` + `watch_tasks` + SKILL/ORCHESTRATION 文档 |
| 7 | 本提交 | 交付 | 本任务书与交付 |

变基前：`codex/desktop-baseline-fork`@`50aca1d`（落后 8、领先 2）。变基后：`upstream/main`@`5560e06` + 6 个提交。旧头保存在本地分支 `backup/desktop-baseline-fork-20261020`。

### 2. 冲突处理表

| 文件 | 冲突内容 | 取舍 | 理由 |
|---|---|---|---|
| `SETUP.md` | 上游新增「Worker: ZCode」「Worker: MiniMax Code」两节；fork 新增「Worker: DeepSeek Harness (DSH)」 | 三节全保留：上游两节在前，fork DSH 节在后 | 两类都是真实能力，互不替代 |
| `src/agent_bridge/adapters/base.py` | 上游 `_enforce_spawn_env`（最终 spawn env 的 `env.deny` 最后一道闸） vs fork `can_fork()` | 两个方法都保留 | 上游安全加固与 fork 分叉能力语义正交 |
| `src/agent_bridge/registry.py` | `dispatch_task` 返回 dict：上游 `persisted` vs fork `baseline_id`/`fork_label` | 三个键都返回 | 上游持久化契约与 fork baseline 标识都要保留 |
| `src/agent_bridge/server.py` | `dispatch_task` docstring：上游扩写（agy `--project`、zcode/minimax、dsh legacy/native ACP） vs fork 版（DSH Desktop/ACP、baseline/fork_label） | 以上游全文为底，补 fork 的 baseline/fork_label 段；dsh 描述合并为「Desktop Session Controller when connected, otherwise the ACP fallback (legacy demo spawn env + respawn on change, native --profile acp session/set_config_option)」 | 两端描述的是不同层（上游新 worker/ACP 细节 + fork Desktop 路由），合并后不丢信息 |

`tests/test_server_tools.py` 由 git 自动合并（上游新增 ZCode/MiniMax 相关断言），随后按新增工具更新期望列表（见提交 3、6）。

### 3. 本地补丁逐项去向

| 本地补丁 | 上游是否已有等价实现 | 去向 | 说明 |
|---|---|---|---|
| `dispatch-time-guard/dispatch_guard.py` | 无 | 并入 `src/agent_bridge/dispatch_guard.py`（`8e9c408`） | `OFFPEAK_FILE` 改为 `bridge_home()/deepseek_offpeak_dates.txt`：默认仍是 `~/.agent-bridge/`，同时尊重 `AGENT_BRIDGE_HOME`；每次检查重读 |
| `dispatch-time-guard/apply_v3.py`（registry 改动） | 无 | 并入 `registry.py`（`8e9c408`） | `confirm_dispatch` 参数；锁外确认、锁内按当前时段与继承模型复核；`coordinator.deepseek_dispatch_guard`（`version=2`，与现装契约一致） |
| `dispatch-time-guard/apply_v3.py`（server 改动） | 无 | 并入 `server.py`（`8e9c408`） | conditional resolver（MCP 2026-07-28+ `InputRequiredResult`）+ `ctx.elicit()` 回落 + `request_dispatch_confirmation` 五分钟单次挑战回执（绑定完整派发参数、哈希比对） |
| `dispatch-time-guard/test_dispatch_guard.py` | 无 | `tests/test_dispatch_guard.py` | 17 项原测试 + 挑战回执/版本字段 2 项；只调整断言风格与 `datetime.UTC` |
| `dispatch-time-guard/apply.py`、`apply_v3.py` 本身 | — | 不随包发布 | 它们是往 site-packages 打补丁的安装器；源码化后重跑会二次打补丁。建议安装后归档整个 `local-patches/dispatch-time-guard` |
| `dsh_desktop.py.patched-20260926`（`max_size=None`） | 是，fork `50aca1d` 已含 | 跳过 | `src/agent_bridge/adapters/dsh_desktop.py:171` 已是 `max_size=None` |
| 父目录 `apply.py` → `workspace.py` | 部分：上游已有 junction 目录判定、`files_changed_state`、`files_outside_cwd`（E2/E3/H-06），但没有代价上限 | 合入 `7530c64`（**不整份替换**） | 保留上游新语义，补 `unsafe_root_reason`、`snapshot_budget`（`AGENT_BRIDGE_SNAPSHOT_MAX_FILES`/`MAX_SECONDS`，0 关闭）、文件条目的 reparse point 判定与 `None` 契约；`changed_since`/`merge_files_changed` 接受 `None`，registry 既有 `files_changed_state=unavailable` 分支接住 |
| 父目录 `apply.py` → `registry.py` 两处 `asyncio.to_thread` + 跳过快照 warning | 是（`d22af80`/`71eda80` 已带） | 跳过 | HEAD 中 `before = await asyncio.to_thread(snapshot_workspace, …)` 与 `merge_files_changed` 均已是 to_thread；"快照被跳过"改由上游 `files_changed_state=unavailable` 表达 |
| 父目录 `apply.py` → `codex_exec.py` `service_tier`（luna 默认 fast） | 部分：上游文件已改名 `adapters/codex.py`，且 `#35` 支持 `agents.toml config_overrides`（`exec -c` 透传） | **未移植** | 需要时可用 `config_overrides` 配 `service_tier`，不必改代码；"luna 自动 fast"这一便利语义是否还保留，留待主线裁决（见遗留） |
| `selfcheck_workspace.py` | 无 | 改写为 `tests/test_workspace_guards.py`（`7530c64`） | 原脚本是给 site-packages 补丁用的手工自检；仓库内改为 pytest 常驻断言（正常路径/预算/拒绝/None/junction），不再单独发布脚本 |

### 4. 升级前后 MCP 工具对照

升级前 = 本机现装 `agent-bridge` 0.1.0（`4be88a5` + 本地补丁），`server.py` 共 14 个工具；升级后 15 个。参数取自两侧 `server.py` 的函数签名（`ctx` 不计）。

| 工具 | 升级前参数 | 升级后参数 | 变化 |
|---|---|---|---|
| `list_agents` | — | — | 不变 |
| `set_preferences` | mode, instructions | mode, instructions | 不变 |
| `dispatch_task` | agent, message, cwd, session_id, model, effort, title, user_requested, request_id, baseline, fork_label, confirmation_challenge（`dispatch_confirmation` 为 resolver 注入，客户端 schema 不可见） | 同左 | 一致 |
| `request_dispatch_confirmation` | agent, message, cwd, session_id, model, title | 同左 | 不变 |
| `create_baseline` | session_id, name, description, user_requested | 同左 | 不变 |
| `list_baselines` | cwd, agent | 同左 | 不变 |
| `set_default_baseline` | cwd, baseline_id, agent | 同左 | 不变 |
| `wait_task` | task_id, timeout_sec | 同左 | 不变 |
| `check_task` | task_id | 同左 | 不变 |
| `get_result` | task_id, cursor, max_chars | 同左 | 不变 |
| `get_transcript` | session_id, offset, limit, kinds | 同左 | 不变 |
| `cancel_task` | task_id | 同左 | 不变 |
| `list_sessions` | active_only | 同左 | 不变 |
| `end_session` | session_id | 同左 | 不变 |
| `watch_tasks` | — | task_ids, host, timeout_sec, interval_sec, receipt, session_id, thread | **新增** |

结论：升级后**一个不少**（原 14 个全部保留、参数一致），另加 `watch_tasks`。冒烟实测 `tools/list` 15 个，见第 6 节。

### 5. `watch` / `watch_tasks` 用法与 SKILL 新节原文

CLI：

```
agent-bridge watch --tasks <id[,id…]> [--host claude|codex|kimi] [--timeout 秒] [--interval 秒] [--receipt 路径]
                   [--state state.json] [--results-dir dir] [--cwd 项目目录]
                   [--thread CODEX_THREAD_ID] [--session KIMI_SESSION_ID] [--max-missing N]
```

- 输出：一行 `BRIDGE_WATCH_DONE` / `BRIDGE_WATCH_TIMEOUT` / `BRIDGE_WATCH_LOST` 摘要 + 一行 JSON；`tasks[]` 每项含 `status` / `stop_reason` / `persisted` / `failure.prompt_may_have_been_sent` / `files_changed_total`，另有 `delivery`、`receipt`、`notices`。
- 退出码：`0` 全部 completed；`3` 有非 completed 终态；`4` 超时；`2` 参数错误、state 与 results 连续 `--max-missing` 次都找不到、或投递失败。
- `claude`（缺省）：不主动投递，进程退出即宿主后台命令完成通知；`codex`：分离进程 + app-tools 管道 `send_message_to_thread`（`callerSource:"codex"`）；`kimi`：分离进程 + REST 投递到 `--session`。
- `--receipt`：`codex`/`kimi` 不给则默认 `~/.agent-bridge/watch/<host>-<batch-hash>.json`；同一路径第二次执行直接拒绝（防重复投递）。

MCP：`watch_tasks(task_ids, host="claude", timeout_sec=600, interval_sec=2, receipt=None, session_id=None, thread=None)`，**不阻塞**；`claude` 返回 `run_in_background.command`，`codex`/`kimi` 返回 `pid` + `receipt`。

SKILL 新节原文（`skills/agent-bridge/SKILL.md`）：

> ## Return channel（不占回合地等结果）
>
> `wait_task` 和 `watch_tasks` 是两条通道，按"下一步是否立刻要用结果"选：
>
> - **`wait_task` 循环**：下一步就在本回合内依赖结果（要接着改代码、跑构建、回答用户）。超时不是失败，继续调；每次 `timeout_sec` 压在宿主 MCP 工具超时之下（见上表）。
> - **`watch_tasks`**：一批任务已经派发出去，本回合不需要它们的返回值，只是要在全部结束后收到一次"回来取结果"的提醒。它**不阻塞**，立刻返回命令或 pid，把等待留给宿主后台命令，因此不占回合、也不受 `tool_timeout_sec` 限制。
>
> `watch_tasks(task_ids, host="claude", timeout_sec=600)` 的行为：
>
> - **合并语义**：一批任务**全部**到终态后才输出一次合并报告（人读一行 + JSON，每个任务带 `status` / `stop_reason` / `persisted` / `failure.prompt_may_have_been_sent` / `files_changed_total`）。只有部分终态时进程不退出，继续等。
> - **退出码**（CLI 同）：`0` 全部 completed；`3` 有非 completed 终态；`4` 超时；`2` 参数错误、任务在 state 与结果文件里都连续找不到、或投递失败。
> - **跨实例**：读全机 `state.json`，所以兄弟实例派发的任务也能等；`state.json` 被别的实例清掉时退回看 `results/task_<id>.txt`，文件出现即按完成处理（`persisted=false`，提示你自己复核）。
>
> 各宿主用法与限制：
>
> - **Claude Code（`host="claude"`，缺省）**：返回值里的 `run_in_background.command` 就是完整命令行（`agent-bridge watch --tasks … --host claude`）。用 Bash 的 `run_in_background=true` 跑它，不要轮询输出，也不要再开第二个。**进程退出本身就是宿主回注**——后台命令完成通知会把控制权交回你，不需要任何消息注入。限制：只能等**本会话发起**的后台命令；换会话或宿主重启后要重新发起。
> - **Codex（`host="codex"`）**：服务端分离启动 watcher，返回 `pid` 与 `receipt`。watcher 在全部终态后通过 codex-app-tools 管道调 `send_message_to_thread`（`callerSource:"codex"`）把合并通知投回本线程。需要 `CODEX_APP_TOOLS_PIPE_PATH` 与 `CODEX_THREAD_ID`（在 Codex 宿主里天然存在，缺失时工具直接报错）。限制：收据路径单次——同一批不会重复投递；连接中断/响应超时记 `delivery_unconfirmed` 且**不自动重发**；Codex 宿主重启后旧管道失效，要从新宿主环境重新发起并换新收据。
> - **Kimi Code（`host="kimi"`）**：服务端分离启动 watcher，全部终态后 POST 到本机 Kimi server 的 `/api/v1/sessions/{session_id}/prompts`，投递进 `session_id` 指定的活会话（忙时由 server 排队）。必须显式给 `session_id`（Bridge 不知道你当前的 Kimi 会话 id；从宿主上下文或会话列表里取）。限制：失败最多重试 3 次；收据单次、失败记 `failed`；`prompt_id` 由任务集合决定，server 侧会去重。
>
> 使用要点：
>
> - 同一批任务只启动一个 watcher；重复启动会因收据路径冲突被拒绝。
> - 收到回注只是"结果可取"的信号：仍要 `get_result` 取全文，再用自己的 `git status` / `git diff` 和测试复核，不要把 worker 自述当验收。
> - `watch_tasks` 返回的 `receipt` 是排障凭据：`watching` / `sending` / `host_accepted`（Codex）/ `delivered`（Kimi）/ `delivery_unconfirmed` / `failed` / `completed`（Claude 显式给收据时）。
> - 命令行等价形式：`agent-bridge watch --tasks task_a,task_b --host claude --timeout 600 --interval 2 [--receipt 路径]`。

### 6. 门与负控（原文）

**6.1 全量测试与静态检查**

```
$ uv run --extra dev pytest -q
768 passed, 11 subtests passed in 67.74s (0:01:07)

$ uv run --extra dev ruff check .
All checks passed!

$ uv run --extra dev mypy
Success: no issues found in 43 source files
```

（变基完成、尚未加新功能时为 `712 passed`；新增测试 = 门禁 19 + workspace 护栏 8 + watch 22 + watch_tasks 7 = 56。）

**6.2 冒烟（CLI + 临时 MCP 实例）**

```
$ uv run agent-bridge --help
  ...
  agent-bridge watch --tasks task_a,task_b [--host claude|codex|kimi]
                               wait for tasks off-turn; one merged report on exit
  ...
  Return channel (off-turn waiting):
    agent-bridge watch --tasks task_abc,task_def --host claude --timeout 600
    ...
    Exit codes: 0 every task completed, 3 a terminal task is not completed,
    4 timeout, 2 bad arguments / lost tasks / delivery failure.
```

```
$ uv run agent-bridge watch --help
usage: agent-bridge watch [-h] --tasks TASKS [--host {claude,codex,kimi}]
                          [--timeout TIMEOUT] [--interval INTERVAL]
                          [--receipt RECEIPT] [--state STATE]
                          [--results-dir RESULTS_DIR] [--cwd CWD]
                          [--thread THREAD] [--session SESSION]
                          [--max-missing MAX_MISSING]
```

MCP server（前台、45 秒看门狗；`AGENT_BRIDGE_HOME=<克隆>/build/smoke/home`、`AGENT_BRIDGE_SKIP_SKILL=1`，不碰真实 `~/.agent-bridge`）：

```
initialize: 2025-11-25 {'name': 'agent-bridge', 'version': ''}
tool_count: 15
cancel_task, check_task, create_baseline, dispatch_task, end_session, get_result,
get_transcript, list_agents, list_baselines, list_sessions,
request_dispatch_confirmation, set_default_baseline, set_preferences, wait_task, watch_tasks
```

只创建了 `build/smoke/home/{logs,results,transcripts}`（无文件、无 skill 写入）；完整工具参数在 `build/smoke/tools.out`（`build/` 已 gitignore）。

**6.3 负控 1 条**

把 `run_watch` 的 `if not pending:` 临时改成 `if not pending or rows:`（一批里只要部分终态就退出）：

```
$ uv run --extra dev pytest tests/test_watch.py::test_running_task_times_out -q
E  AssertionError: assert 0 == 4
1 failed in 0.43s
```

`git checkout -- src/agent_bridge/watch.py` 恢复后：

```
$ uv run --extra dev pytest tests/test_watch.py::test_running_task_times_out -q
1 passed in 0.21s
```

### 7. 安装步骤建议（给主线）

1. 备份（只读复制，不动运行中的进程）：
   - `Copy-Item -Recurse "$env:APPDATA\uv\tools\agent-bridge" "$env:USERPROFILE\.agent-bridge\patch-backup-<日期>-preupgrade2"`
   - 再备份 `~/.agent-bridge/state.json`、`pids.json`。
2. 等全机空闲：所有任务终态、所有协调者关闭（`agent-bridge upgrade` 检测到兄弟实例会拒绝）。**不要**手动 kill Bridge；关宿主即可。
3. 安装本分支（克隆已检出 `codex/upgrade-20261020`）：

   ```
   uv tool install --force "C:\Users\renji\Desktop\python项目临时\agent-bridge-upgrade"
   ```

   （等价：`cd` 到克隆后 `uv tool install --force .`，或 `uv tool install --force --from <克隆> agent-bridge`。）
4. 验证：`agent-bridge --version`（仍 0.1.0）、`agent-bridge watch --help`；启动任一协调者后 `list_agents` 应出现 `coordinator.deepseek_dispatch_guard.version=2`，`tools/list` 含 `watch_tasks`。
5. 需要重启的进程：所有持有 Bridge MCP 连接的宿主（Claude Code / Codex / Kimi Code / ZCode / Cursor / Grok Build / DSH / Devin）——Bridge 是宿主按需拉起的 stdio 进程，关掉宿主即换新代码；运行中的 worker 会话本身不受影响。
6. 回滚：
   - 首选：把第 1 步备份的 `agent-bridge` 目录整体覆盖回 `%APPDATA%\uv\tools\agent-bridge`；
   - 或重装远端旧分支：`uv tool install --force "agent-bridge @ git+https://github.com/renjieah/Agent-Bridge.git@codex/desktop-baseline-fork"`（该远端 ref 仍停在 `50aca1d`，不含本次源码化补丁，门禁/回注会丢）。
7. 安装后归档 `~/.agent-bridge/local-patches`，不要重跑 `apply.py`/`apply_v3.py`（会二次打补丁）。

### 8. 遗留

1. **Codex/Kimi 真宿主回注未验证**：codex 管道用 socketpair + 假 `pipe_request` 测过协议与信封，kimi 用本地假 HTTP 服务测过重试/去重；真实 Codex 宿主与真实 Kimi 会话需在全机空闲后各做一次人工回注（看收据 `host_accepted`/`delivered` 与目标会话是否真的收到）。
2. **codex 管道实现取舍**：按任务书允许的"Python 不可靠就保留 .mjs"评估后选了 Python——长度前缀 JSON-RPC 核心只有几行，`pipe_request` 用守护线程做 15s 超时；未做 Codex 宿主重启后的自动重挂（收据会停在 `delivery_unconfirmed`，需换新收据重新发起）。
3. **`service_tier` 本地补丁未移植**：上游 `#35` 的 `config_overrides` 可覆盖同一需求；"luna 默认 fast"是否还要保留为默认行为，需主线/用户裁决。
4. **ORCHESTRATION.md 字数预算**：为放"返回通道"一节从 10500 提到 11500（`tests/test_docs.py` 内注明）。若不接受，可把该节压缩成一句指针并调回 10500。
5. `watch` 默认 `--timeout 600`、`--interval 2`；长任务请在发起时显式给大超时（Claude 宿主后台命令不受 600s MCP 限制）。
6. 本分支**未 push**；`backup/desktop-baseline-fork-20261020` 与 `build/smoke/`（gitignore）只在本地。
7. `test_docs.py` 的预算常量、`test_request_id.py` 的直调参数是本次有意修改的既有测试（原因分别见上）。

### 9. 结论 / 读数 / 待裁

**结论（实测）**：变基到 `upstream/main@5560e06` 完成，四处冲突均按"上游新行为 + fork Desktop/baseline 能力都保留"合并；DeepSeek 门禁与 workspace 护栏已进源码，`agent-bridge watch` 与 `watch_tasks` 已实现并带 3 种宿主投递；全量测试、静态检查、CLI/MCP 冒烟与负控全部通过，未安装、未 push、未碰 `~/.agent-bridge`。

**读数（实测）**：`768 passed, 11 subtests passed`；`ruff` 全过、`mypy` 43 文件无问题；MCP 工具 15 个（原 14 个一个不少 + `watch_tasks`）；6 个提交（2 个变基重放 + 4 个新增/测试）+ 本交付提交。

**待裁**：codex/kimi 的真宿主回注验证、`service_tier` 是否仍需移植、ORCHESTRATION 字数预算，需主线在全机空闲安装后决定。

---

## 返修1（2026-10-20 主线验收追加）

**起点**：`HEAD=e66f7e4`、`git status` 干净（开工前已确认）。本轮在同一分支追加提交，不 amend、不 push；仍未安装、未改动 `~/.agent-bridge` 与已装 Bridge。

**提交**：

| 提交 | 内容 |
|---|---|
| `ea41b0d` | 返修1：auto 识别、4h 默认超时、三份旧脚本薄壳、文档与测试 |
| 本提交 | 交付追加「返修1」 |

### R1.1 统一入口与 auto 识别

`agent-bridge watch --host` 缺省改为 `auto`；识别顺序**写死**（`detect_host()`，每条都有测试）：

| 顺序 | 宿主 | 判据 | 依据 |
|---|---|---|---|
| 1 | codex | `CODEX_THREAD_ID` 或 `CODEX_APP_TOOLS_PIPE_PATH` | 旧 `start_bridge_watch.ps1` 就把 `-ThreadId` 缺省成 `CODEX_THREAD_ID`；旧 `codex_bridge_watch.mjs` 强制要求 `CODEX_APP_TOOLS_PIPE_PATH`，两者都是 Codex 注入给子进程的 |
| 2 | kimi | `--session` 或 `KIMI_SESSION_ID` | 只读翻旧 `~/.agent-bridge/watchdog/bridge_watch.py`：它定位会话的唯一入口是显式 `--session session_<uuid>`（`KIMI_HOME` 只用于找本机 server 与 token），并没有宿主注入的会话 id 变量。因此不拿 `KIMI_HOME`/server 实例是否存在来猜（那会让装了 Kimi 的 Claude/Codex 机器误判），只用显式会话标识；`KIMI_SESSION_ID` 作为脚本化约定写进帮助与文档 |
| 3 | claude | `CLAUDECODE` 或 `CLAUDE_CODE_ENTRYPOINT` | Claude Code 给每个子进程注入 `CLAUDECODE=1`，并带 `CLAUDE_CODE_ENTRYPOINT`；任一即可 |
| — | 无 | 都没有 | 退出 2，提示显式 `--host claude|codex|kimi` |

- 优先级固定 codex → kimi → claude；同时存在多组变量时取前者（测试覆盖）。
- JSON 输出新增 `requested_host` / `auto_detected`，人读行打印**解析后**的 `host=`。
- `watch_tasks(host="auto")`：服务端能判断时沿用第 6 节行为（claude 返回后台命令，codex/kimi 分离启动 + pid/收据）；判断不了时**不硬猜**，返回 `run_in_background.command`（`--host auto`）+ `resolved_host: null` + 原因说明，让调用方在宿主里执行同一条命令，由宿主环境自行识别。判断依据：host 拉起的 stdio MCP server 是宿主子进程，会继承 `CODEX_*`/`CLAUDECODE`，可视为可靠；Kimi 没有宿主侧会话 id 变量，服务端通常无法判断，正好走返回命令这条路径。

### R1.2 超时缺省

`--timeout` 缺省 600 → **14400 秒（4 小时）**；`watch_tasks` 的 `timeout_sec` 缺省同步为 14400。`--help`、`agent-bridge --help`、SKILL、ORCHESTRATION 双语同步。`--interval` 仍默认 2 秒。

### R1.3 旧脚本迁移（仓库内薄壳，不写仓库外）

新增 `scripts/legacy-shims/`，三份薄壳都只做参数映射后 `os.execv` / `Start-Process` 转调新入口（部署由主线做）：

| 薄壳 | 旧参数 → 新入口 |
|---|---|
| `claude_bridge_watch.py` | `--task`→`--tasks`；`--cwd`/`--timeout`/`--interval`/`--max-missing` 原样转发；`--self-check`→新入口 `--self-check`（离线自检，打印 `SELF_CHECK_OK`） |
| `start_bridge_watch.ps1` | `-TaskId`→`--tasks`；`-TaskCwd`→`--cwd`；`-ThreadId`→`--thread`；`-TimeoutSec`→`--timeout`；`-PollIntervalMs`→`--interval`（毫秒÷1000）；保留 `Start-Process -WindowStyle Hidden -PassThru` 非阻塞语义；新增 `-DryRun` 只打印命令（测试用） |
| `bridge_watch.py` | `--session`→`--session`；`--register t1 t2`→`--tasks t1,t2 --host kimi`；`--interval`/`--timeout` 转发；`--state` 转发；`--workdir`/`--once` 接受但为 no-op。**新入口没有常驻白名单模式**：旧「注册后常驻 watcher」改为「每个批次跑一次」，文档写明替代用法 |

### R1.4 说明文档

- `skills/agent-bridge/SKILL.md` 的 Return channel 改为：**统一入口一条命令** → auto 识别顺序 → **三宿主差异表**（识别依据/投递方式/需要/限制）→ **旧用法→新用法对照表** → 使用要点；标题仍是「Return channel（不占回合地等结果）」。
- `ORCHESTRATION.md` / `.zh-CN.md` 的对应段落同步为统一入口 + 三宿主一句话 + 旧脚本薄壳行，并写明 14400 秒缺省；英文 11364 字符（预算 11500 已按裁定放宽，`tests/test_docs.py` 注释保留）。
- `README.md`：工具表加 `watch_tasks` 一行，并各加一行入口说明（中英双语）。

### R1.5 待裁裁定

- **`service_tier` 不移植**：上游 `[agents.codex] config_overrides` 已能把任意 `-c` 参数传给 `codex exec`。SETUP.md 的 Codex 小节补了示例 `config_overrides = ['service_tier="fast"']`，并写明与原补丁的差异（每 Worker 配置，而非"luna 自动 fast"）。旧补丁不再进源码。
- **ORCHESTRATION 字数预算 11500 接受**：`tests/test_docs.py` 已是 11500，当前 11364。

### R1.6 门（原文）

```
$ uv run --extra dev pytest -q
784 passed, 11 subtests passed in 68.89s (0:01:08)

$ uv run --extra dev ruff check .
All checks passed!

$ uv run --extra dev mypy
Success: no issues found in 43 source files
```

（新增 16 项：auto 识别/CLI 5 + watch_tasks auto/形状 5 + 三份薄壳映射 6。）

**负控（auto 忽略 codex 环境变量）**：把 `CODEX_HOST_ENV` 临时改成 `()` 后：

```
$ uv run --extra dev pytest tests/test_watch.py::test_detect_host_fixed_order_and_signals \
    tests/test_watch.py::test_cli_auto_codex_delivers_and_defaults_receipt -q
FAILED ... test_detect_host_fixed_order_and_signals - Assert...
FAILED ... test_cli_auto_codex_delivers_and_defaults_receipt
E       assert 2 == 0
2 failed in 0.11s
```

恢复 `CODEX_HOST_ENV` 后：

```
2 passed in 0.06s
```

**auto 冒烟**（临时 `build/smoke/auto/state.json`，无真实 home）：

```
$ $env:CLAUDECODE='1'; uv run agent-bridge watch --tasks task_auto --state ... --results-dir ...
BRIDGE_WATCH_DONE host=claude tasks=1 completed=1 not_completed=0 persisted=1/1 elapsed_sec=0
{"ok": true, "host": "claude", "requested_host": "auto", "auto_detected": true, ..., "exit_code": 0}
auto-exit=0

$ （清空 CLAUDECODE/CODEX_*/KIMI_SESSION_ID 后同命令）
BRIDGE_WATCH_ERROR cannot auto-detect the host: ... Pass --host claude|codex|kimi.
undetected-exit=2
```

**薄壳冒烟**：

```
$ uv run python scripts/legacy-shims/claude_bridge_watch.py --self-check
SELF_CHECK_OK   （exit 0）

$ uv run python scripts/legacy-shims/bridge_watch.py --session session_x
bridge_watch.py: error: --register task_<id> [...] is required: ... no persistent watchlist ...（exit 2）

$ pwsh -File scripts/legacy-shims/start_bridge_watch.ps1 -TaskId task_ab12 -TaskCwd . -ThreadId thread-1 -TimeoutSec 3600 -PollIntervalMs 2000 -DryRun
...\agent-bridge.exe watch --tasks task_ab12 --host codex --thread thread-1 --timeout 3600 --interval 2 --cwd "..."
```

### R1.7 遗留

1. Kimi 仍只能靠显式会话标识 auto；如果后续 Kimi Code 版本导出会话 id 环境变量，把它加进 `KIMI_SESSION_ENV` 即可（当前故意不猜 `KIMI_HOME`）。
2. 三份薄壳只进仓库，未部署到仓库外；部署前 `agent-bridge` 必须已是本分支版本（PATH 上的旧版没有 `watch` 子命令，PS1 薄壳会解析到旧版而失败）。
3. codex/kimi 真宿主回注验证仍待全机空闲后做一次。
4. 第 5 节中 `host` 缺省、`--timeout` 缺省、工具默认值以本节为准（第 5 节是返修前快照）。

**结论（实测）**：统一入口 auto 识别、14400 秒缺省、三份旧脚本薄壳、双语说明与 service_tier 裁定均已完成；全量 784 项测试、ruff、mypy 与 auto/薄壳冒烟通过，负控按预期转红后恢复，未安装、未 push、未碰 `~/.agent-bridge`。

**读数（实测）**：`784 passed, 11 subtests passed`；新增 16 项测试；MCP 工具仍 15 个（`watch_tasks` 的 `host` 缺省改为 `auto`）；本轮 2 个提交（`ea41b0d` + 本交付）；ORCHESTRATION.md 11364 字符。

**待裁**：Kimi 会话 id 的宿主侧环境变量（有则接入 auto）、薄壳部署位置与旧脚本退役节奏、codex/kimi 真宿主回注验证，留给主线安装时决定。
