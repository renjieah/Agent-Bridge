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

`wait_task` 和 `watch_tasks` 是两条通道，按"下一步是否立刻要用结果"选：

- **`wait_task` 循环**：下一步就在本回合内依赖结果（要接着改代码、跑构建、回答用户）。超时不是失败，继续调；每次 `timeout_sec` 压在宿主 MCP 工具超时之下（见上表）。
- **`watch_tasks`**：一批任务已经派发出去，本回合不需要它们的返回值，只是要在全部结束后收到一次"回来取结果"的提醒。它**不阻塞**，立刻返回命令或 pid，把等待留给宿主后台命令，因此不占回合、也不受 `tool_timeout_sec` 限制。

`watch_tasks(task_ids, host="claude", timeout_sec=600)` 的行为：

- **合并语义**：一批任务**全部**到终态后才输出一次合并报告（人读一行 + JSON，每个任务带 `status` / `stop_reason` / `persisted` / `failure.prompt_may_have_been_sent` / `files_changed_total`）。只有部分终态时进程不退出，继续等。
- **退出码**（CLI 同）：`0` 全部 completed；`3` 有非 completed 终态；`4` 超时；`2` 参数错误、任务在 state 与结果文件里都连续找不到、或投递失败。
- **跨实例**：读全机 `state.json`，所以兄弟实例派发的任务也能等；`state.json` 被别的实例清掉时退回看 `results/task_<id>.txt`，文件出现即按完成处理（`persisted=false`，提示你自己复核）。

各宿主用法与限制：

- **Claude Code（`host="claude"`，缺省）**：返回值里的 `run_in_background.command` 就是完整命令行（`agent-bridge watch --tasks … --host claude`）。用 Bash 的 `run_in_background=true` 跑它，不要轮询输出，也不要再开第二个。**进程退出本身就是宿主回注**——后台命令完成通知会把控制权交回你，不需要任何消息注入。限制：只能等**本会话发起**的后台命令；换会话或宿主重启后要重新发起。
- **Codex（`host="codex"`）**：服务端分离启动 watcher，返回 `pid` 与 `receipt`。watcher 在全部终态后通过 codex-app-tools 管道调 `send_message_to_thread`（`callerSource:"codex"`）把合并通知投回本线程。需要 `CODEX_APP_TOOLS_PIPE_PATH` 与 `CODEX_THREAD_ID`（在 Codex 宿主里天然存在，缺失时工具直接报错）。限制：收据路径单次——同一批不会重复投递；连接中断/响应超时记 `delivery_unconfirmed` 且**不自动重发**；Codex 宿主重启后旧管道失效，要从新宿主环境重新发起并换新收据。
- **Kimi Code（`host="kimi"`）**：服务端分离启动 watcher，全部终态后 POST 到本机 Kimi server 的 `/api/v1/sessions/{session_id}/prompts`，投递进 `session_id` 指定的活会话（忙时由 server 排队）。必须显式给 `session_id`（Bridge 不知道你当前的 Kimi 会话 id；从宿主上下文或会话列表里取）。限制：失败最多重试 3 次；收据单次、失败记 `failed`；`prompt_id` 由任务集合决定，server 侧会去重。

使用要点：

- 同一批任务只启动一个 watcher；重复启动会因收据路径冲突被拒绝。
- 收到回注只是"结果可取"的信号：仍要 `get_result` 取全文，再用自己的 `git status` / `git diff` 和测试复核，不要把 worker 自述当验收。
- `watch_tasks` 返回的 `receipt` 是排障凭据：`watching` / `sending` / `host_accepted`（Codex）/ `delivered`（Kimi）/ `delivery_unconfirmed` / `failed` / `completed`（Claude 显式给收据时）。
- 命令行等价形式：`agent-bridge watch --tasks task_a,task_b --host claude --timeout 600 --interval 2 [--receipt 路径]`。

ACP failures retain string `error` plus optional `failure`. If `failure.prompt_may_have_been_sent` is true or evidence is missing, do not blindly replay; false is not proof of safe retry. Bridge never auto-retries prompts. See SETUP.md for diagnostic fields.

For optional retry deduplication, send a UUID `request_id` on the first `dispatch_task` call, then retry with the same ID and original arguments; keep `session_id` omitted if it was originally omitted. Adding an ID only on retry cannot deduplicate the first call. Identical retries reuse the task (`reused=true`) only within the same Bridge instance while the task is retained. Different arguments are rejected, and normal dispatch validation still applies. Restart, another instance, or task pruning loses the binding; this does not guarantee exactly-once worker side effects.

`check_task` / `get_result` on a task owned by another Bridge instance answer from `state.json` (`from_state: true`, `silent_for_sec: null`); `wait_task` / `cancel_task` still require the owning instance.
