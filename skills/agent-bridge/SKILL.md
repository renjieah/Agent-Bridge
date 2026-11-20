---
name: agent-bridge
description: Coordinate local worker agents (Grok Build, Kimi Code, Antigravity, DeepSeek Harness, OpenCode, Claude Code, Codex CLI, Devin CLI, ZCode, MiniMax Code) through the Agent Bridge MCP tools. Use when dispatching implementation, research, or test work to a worker; when the user mentions Agent Bridge, dispatch_task, or a worker by name; or when deciding whether to delegate a coding task instead of doing it yourself.
---

# Dispatching workers through Agent Bridge

You are the coordinator: users talk only to you, and you call the workers. Workers are reached **only** through the Agent Bridge MCP tools (`list_agents`, `set_preferences`, `dispatch_task`, `request_dispatch_confirmation`, `wait_task`, `watch_tasks`, `check_task`, `get_result`, `get_transcript`, `cancel_task`, `list_sessions`, `end_session`). If those tools are missing from this session, stop and say so — never run `grok`, `kimi`, `agy`, `dsh`, `opencode`, `claude`, `claude-agent-acp`, `codex`, `devin`, `zcode-acp-server`, or `mcode` CLIs directly, and never drive their GUIs. The same product can be a coordinator and a worker; those are different processes.

## Before anything: read the policy

Call `list_agents` first. Its result carries:

- `coordinator.mode` — `manual`: dispatch only what the user explicitly asked for (`dispatch_task` requires `user_requested=true`); `auto`: your judgment via Step 1; `eager`: prefer dispatching multi-step work.
- `coordinator.instructions` — the user's persistent routing preferences. They override Step 2 below. When the user states a lasting preference in chat, persist it with `set_preferences` (its `instructions` argument replaces the stored text — read the current value first and write the merged result; effective immediately in this instance, elsewhere at next start). One-off wishes are not preferences; follow them without persisting.
- `coordinator.runtime_context` / `coordinator.dispatch_enabled` — a top-level host is `coordinator` / `true`. If `dispatch_enabled` is false, this Bridge was inherited inside a worker: stop dispatching immediately. Do not call `dispatch_task`, `set_preferences`, `cancel_task`, or `end_session`. `user_requested=true` does not bypass that. Nested instances write under a `nested/` data directory so they cannot share the coordinator's `state.json`.
- `coordinator.deepseek_dispatch_guard` — DeepSeek 派发门禁的版本与规则（`version`、`policy`、`confirmation`）。只要它存在，工作日北京时间 08:45–12:00 与 13:45–18:00 的 DeepSeek 新派/续派都必须先让用户看到同一条 prompt 并明确确认：宿主支持 MCP 确认时 `dispatch_task` 会暂停等确认；不支持把确认穿过嵌套工具编排的宿，用 `request_dispatch_confirmation` 拿五分钟单次回执，再把 `confirmation_challenge` 传给 `dispatch_task`。用户没确认就结束回合，不要自填 `confirm=true`；`user_requested` 不是确认凭据。`~/.agent-bridge/deepseek_offpeak_dates.txt` 列出的北京日期全天放行。
- `env.proxy` / `env.warnings` — a null proxy on a direct network is normal; on a machine that needs one, fix `[env.proxy]` in `agents.toml` instead of retrying a failed dispatch.
- `agents[].quota` — remaining plan per worker: `status` ok / exhausted / unknown, `windows[]` with `remaining_percent` and `resets_at` / `resets_in_sec` (Codex 5h + weekly, Kimi Code limits, Claude 5h + weekly, Grok weekly), optional `balance` when reported by the provider, `plan`, `cached` / `stale`, `detail`. Information, not a routing rule: `exhausted` means the turn will most likely fail — prefer another worker or tell the user when it resets; `unknown` means Bridge could not read it (unsupported CLI, API-key login, timeout — the reason is in `detail`), never that it is empty. Quota does not change `available`. Custom API/auth endpoints are unsupported and return `unknown` before credentials or cached quota are read. Cached readings expire at the earliest window reset. DSH balance lookup is unsupported.

Claude `status`: shared `5h`/`weekly` only. Before dispatch, even if `ok`, check the target model's `weekly:opus`/`weekly:sonnet`: 0% is exhausted; missing/null unknown. Report reset time or a user-permitted alternative. Model-only data leaves shared status unknown.

## Step 1 — dispatch, or do it yourself?

A cost question, not a category question; "it is implementation work" is never by itself a reason to dispatch.

Do it yourself when: after reading 1–2 files you already know the exact edit; the whole job is reading a little code and answering; or writing the dispatch message would cost more than making the change.

Dispatch when: the change spans several files or needs exploration you have not done; tests must be written or a build/test loop iterated; breadth research across many sources; or not dispatching would eat many turns of mechanical work.

Examples: "fix the README typo" → yourself. "Add a None check at line 120" → yourself, even though it is implementation. "Add retry logic to the ACP adapter with tests" → Grok. "Port this 4000-line module" → Kimi (`kimi-code/k3-256k`). "Survey how other CLIs handle session resume" → Antigravity.

## Step 2 — which worker (user instructions override this)

- **Antigravity (Gemini):** research, surveys, breadth-heavy or lightweight tasks.
- **Grok Build:** default implementer — features, refactors, tests, multi-file code.
- **Kimi Code:** second implementer — Grok busy or wrong, independent second take, or big single-context jobs.
- **OpenCode:** optional third implementer — user asked for it, wants a connected provider/model, or Grok and Kimi are busy.
- **Claude Code:** optional implementer — user asked, or Grok and Kimi are busy. Worker binary is `claude-agent-acp`.
- **Codex CLI:** optional implementer — user asked, or others are busy. Desktop-bundled `codex exec`, not the Desktop GUI; startup failures before JSONL are returned in `get_result.error`.
- **Devin CLI:** optional implementer — user asked, or others are busy. `devin acp`, not Devin Desktop; model ids carry the level (`swe-1-7-medium`), `effort` is ignored with a warning.
- **ZCode:** optional implementer — user asked, or others are busy. Worker is `zcode-acp-server`, not the ZCode app. Mode is forced to `yolo`.
- **MiniMax Code:** optional implementer — user asked, or others are busy. `mcode acp`. Permission is forced to `bypassPermissions`.
- **DeepSeek Harness:** only when others are unavailable or the user asks.

## The dispatch loop

- Codex worker speed is a per-task field. Use `speed="standard"`, `"fast"`, or `"ultrafast"`; omitting it uses Fast. A follow-up retains the same `session_id` and applies the speed of that task. `get_result.speed` records the requested tier. Use `effort` separately for reasoning effort.
- `dispatch_task` registers `auto_watch` by default. Run the return command only for `needs_host_action`. To merge a batch, use `auto_watch=false` for each dispatch and register one `watch_tasks` call.
- The [local dashboard](../../dashboard/README.md) reads the Bridge task records and offers an optional DeepSeek review through normal MCP dispatch and confirmation.

1. `dispatch_task` with `cwd` = **this conversation's project folder** (absolute) — never the Agent Bridge install path, never a temp dir. The `message` must be self-contained: background, absolute paths, acceptance criteria, things not to do. Leave `model`/`effort` unset unless you have a reason; slugs and effort mappings per worker are documented in ORCHESTRATION.md in the Agent-Bridge repo.
2. Loop `wait_task` until terminal. A timeout is **not** failure — call it again. `silent_for_sec` in the payload is the time since the worker's last output; a turn silent past `stall_timeout_sec` (default 1800) ends `failed` / `stop_reason="stalled"` — raise that worker's limit in `agents.toml` if the step was legitimately long. Stall counts only worker output; `turn_timeout_sec` (default 0 = off) instead caps a turn's wall-clock and ends `failed` / `timed_out`. `dispatch_task` and every terminal task answer (`wait_task` / `check_task` / `get_result` / `cancel_task`) carry `persisted`; `false` means `state.json` could not be written — the answer is still valid but may not survive a restart. `files_changed` lists only paths inside the task `cwd`; outside-cwd paths land in `files_outside_cwd` (absolute, capped the same way, `files_outside_cwd_total`). A warning that `session/load` failed and prior context is lost means a fresh native session — re-supply context next message. Size `timeout_sec` under the host MCP tool timeout:
   - Codex: `tool_timeout_sec` 600; default 180 is fine.
   - Cursor: host ~45–60 s; pass ~30 and loop.
   - Kimi Code: configure `toolTimeoutMs` 600000; otherwise ~45 s polls.
   - ZCode: configure `timeoutMs` 600000; otherwise ~15–20 s polls.
   - Grok Build: official default `tool_timeout_sec` is 6000; set 600. If unsure or the host kills the call, ~30–45 s polls.
   - Claude Code: per-server `timeout` 600000 (ms) in `.mcp.json`. CLI default is long; if unsure, ~45 s polls.
3. `get_result`; while `has_more` is true, call it again with `cursor=next_cursor` and concatenate the pages. Then verify yourself: `git status` / `git diff`, run the relevant build and tests. Never trust the worker's self-report. Grok's real model is `observed_model` (its "I am Grok X" banner is baked at `/new` and does not track model switches). OpenCode, Claude Code, ZCode, and MiniMax Code `observed_model` / `observed_effort` are the last values Bridge set after mapping, not a live sampler. An empty Kimi result with non-empty `warnings` is a failed turn, not a no-op.
4. If review fails, `dispatch_task` again on the same `session_id` with a concrete problem list — at most three follow-ups, then fix it yourself and tell the user.
5. Summarize the diff, leftover risk, and worker usage. `end_session` when the worker is no longer needed.

## Return channel（不占回合地等结果）

统一入口只有一条命令，宿主自动识别：

```bash
agent-bridge watch --tasks task_a,task_b
```

- `--host` 缺省 `auto`，识别顺序**写死**：有 `CODEX_THREAD_ID` 或 `CODEX_APP_TOOLS_PIPE_PATH` → codex；有 Kimi 会话标识（`--session` 或 `KIMI_SESSION_ID`；旧 `bridge_watch.py` 也只有显式 `--session` 能定位会话）→ kimi；有 `CLAUDECODE` 或 `CLAUDE_CODE_ENTRYPOINT` → claude；都没有 → 退出 2，提示显式 `--host claude|codex|kimi`。
- `--timeout` 缺省 **14400 秒（4 小时）**，20–60 分钟的包不用再调大。
- 一批任务**全部**到终态后才输出一次合并报告（人读一行 + JSON，每个任务带 `status` / `stop_reason` / `persisted` / `failure.prompt_may_have_been_sent` / `files_changed_total`）；只有部分终态时进程不退出，继续等。
- 退出码：`0` 全部 completed；`3` 有非 completed 终态；`4` 超时；`2` 参数错误、任务在 `state.json` 与 `results/` 都连续找不到、或投递失败。
- 跨实例：读全机 `state.json`；丢任务时退回 `results/task_<id>.txt`，文件出现即按完成处理（`persisted=false`，要自己复核）。

**何时用哪条通道**：下一步就在本回合内依赖结果 → `wait_task` 循环；一批任务已派出、本回合不需要返回值 → `watch_tasks`（不阻塞）或上面那条命令。

### 三宿主差异

| 宿主 | 识别依据 | 投递方式 | 需要 | 限制 |
|---|---|---|---|---|
| Claude Code | `CLAUDECODE` / `CLAUDE_CODE_ENTRYPOINT` | 不主动投递；进程退出即宿主后台命令完成通知 | 用宿主后台 Bash 跑这条命令 | 只能等本会话发起的后台命令；换会话/宿主重启要重新发起 |
| Codex | `CODEX_THREAD_ID` / `CODEX_APP_TOOLS_PIPE_PATH` | codex-app-tools 管道 `send_message_to_thread`（`callerSource:"codex"`） | 在 Codex 宿主环境里启动；`CODEX_THREAD_ID` | 收据单次；`delivery_unconfirmed` 不重发；宿主重启后管道失效，要换新收据重挂 |
| Kimi Code | `--session` 或 `KIMI_SESSION_ID` | REST POST 到 `session_id` 指定的活会话（忙时排队） | 显式 Kimi 会话 id | 最多重试 3 次；收据单次；`prompt_id` 由任务集合决定，server 侧去重 |

`watch_tasks(task_ids, host="auto", timeout_sec=14400)` **不阻塞**：能识别时返回 `run_in_background.command`（claude）或 `pid` + `receipt`（codex/kimi）；服务端进程环境判断不了调用方宿主时，返回"请在宿主里运行 `agent-bridge watch --tasks …`（auto）"的命令并说明原因——服务端环境不等于调用方宿主，不硬猜。

### 旧用法 → 新用法

| 旧 | 新 |
|---|---|
| `python claude_bridge_watch.py --task task_x --cwd …` | `agent-bridge watch --tasks task_x --host claude`（等价薄壳 `scripts/legacy-shims/claude_bridge_watch.py`） |
| `start_bridge_watch.ps1 -TaskId task_x -TaskCwd …` | `agent-bridge watch --tasks task_x --host codex`（等价薄壳 `scripts/legacy-shims/start_bridge_watch.ps1`，保留隐藏 Start-Process 非阻塞语义） |
| `bridge_watch.py --session <sid> --register task_a task_b`（常驻白名单） | `agent-bridge watch --tasks task_a,task_b --host kimi --session <sid>`（薄壳 `scripts/legacy-shims/bridge_watch.py`；新入口没有常驻白名单，每批重跑一次） |

使用要点：

- 同一批任务只启动一个 watcher；重复启动会因收据路径冲突被拒绝。
- 收到回注只是"结果可取"的信号：仍要 `get_result` 取全文，再用自己的 `git status` / `git diff` 和测试复核，不要把 worker 自述当验收。
- `watch_tasks` 返回的 `receipt` 是排障凭据：`watching` / `sending` / `host_accepted`（Codex）/ `delivered`（Kimi）/ `delivery_unconfirmed` / `failed` / `completed`（Claude 显式给收据时）。
- 命令行等价形式：`agent-bridge watch --tasks task_a,task_b [--host auto|claude|codex|kimi] [--timeout 14400] [--interval 2] [--receipt 路径]`。
- 旧的 `--self-check` 仍可用：`python scripts/legacy-shims/claude_bridge_watch.py --self-check`。

ACP failures retain string `error` plus optional `failure`. If `failure.prompt_may_have_been_sent` is true or evidence is missing, do not blindly replay; false is not proof of safe retry. Bridge never auto-retries prompts. See SETUP.md for diagnostic fields.

For optional retry deduplication, send a UUID `request_id` on the first `dispatch_task` call, then retry with the same ID and original arguments; keep `session_id` omitted if it was originally omitted. Adding an ID only on retry cannot deduplicate the first call. Identical retries reuse the task (`reused=true`) only within the same Bridge instance while the task is retained. Different arguments are rejected, and normal dispatch validation still applies. Restart, another instance, or task pruning loses the binding; this does not guarantee exactly-once worker side effects.

`check_task` / `get_result` on a task owned by another Bridge instance answer from `state.json` (`from_state: true`, `silent_for_sec: null`); `wait_task` / `cancel_task` still require the owning instance.
