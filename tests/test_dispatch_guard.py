"""Offline tests: no worker process, model call or live Bridge state is touched."""

# ruff: noqa: RUF003 — the guard's policy text is Chinese.

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from mcp.server.mcpserver import Elicit

from agent_bridge import dispatch_guard as guard
from agent_bridge import server
from agent_bridge.config import AgentConfig, AppConfig
from agent_bridge.models import Session
from agent_bridge.registry import Registry


class ClockTests(TestCase):
    def test_weekday_boundaries(self):
        for hour, minute, expected in [
            (8, 44, False),
            (8, 45, True),
            (11, 59, True),
            (12, 0, False),
            (13, 44, False),
            (13, 45, True),
            (17, 59, True),
            (18, 0, False),
        ]:
            with self.subTest(hour=hour, minute=minute):
                self.assertEqual(
                    guard.restricted_now(datetime(2026, 9, 17, hour, minute, tzinfo=guard.BEIJING)),
                    expected,
                )

    def test_weekends(self):
        for day in (19, 20):
            for hour in (9, 15):
                self.assertFalse(guard.restricted_now(datetime(2026, 9, day, hour, tzinfo=guard.BEIJING)))

    def test_utc_and_naive_clock(self):
        self.assertTrue(guard.restricted_now(datetime(2026, 9, 17, 0, 45, tzinfo=UTC)))
        with self.assertRaises(ValueError):
            guard.restricted_now(datetime(2026, 9, 17, 9))

    def test_offpeak_dates_file(self):
        with TemporaryDirectory() as tmp:
            dates = Path(tmp) / "deepseek_offpeak_dates.txt"
            with patch.object(guard, "OFFPEAK_FILE", dates):
                # 文件缺失：按原规则
                self.assertTrue(guard.restricted_now(datetime(2026, 9, 25, 9, 0, tzinfo=guard.BEIJING)))
                dates.write_text("# 中秋\n2026-09-25  # 全天谷时\n\n", encoding="utf-8")
                # 列出的北京日期整天放行，含 UTC 表示的同一北京日
                for hour in (9, 15):
                    self.assertFalse(guard.restricted_now(datetime(2026, 9, 25, hour, 0, tzinfo=guard.BEIJING)))
                self.assertFalse(guard.restricted_now(datetime(2026, 9, 25, 1, 0, tzinfo=UTC)))
                self.assertFalse(
                    guard.requires_confirmation("dsh", None, datetime(2026, 9, 25, 10, 0, tzinfo=guard.BEIJING))
                )
                # 未列出的工作日照旧确认
                self.assertTrue(guard.restricted_now(datetime(2026, 9, 24, 9, 0, tzinfo=guard.BEIJING)))
                self.assertTrue(guard.restricted_now(datetime(2026, 9, 28, 15, 0, tzinfo=guard.BEIJING)))

    def test_agent_and_model_detection(self):
        self.assertTrue(guard.is_deepseek("dsh", None))
        self.assertTrue(guard.is_deepseek("opencode", "deepseek-official/deepseek-flash"))
        self.assertFalse(guard.is_deepseek("claude", "claude-fable-5-1"))


class GateTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock = patch.object(guard, "restricted_now", return_value=True)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = AppConfig(
            agents={
                name: AgentConfig(name=name, protocol="acp", command=["NEVER-LAUNCH"])
                for name in ("dsh", "claude", "opencode")
            }
        )
        self.reg = Registry(
            Path(self.tmp.name), cfg, owner_pid=1, owner_create_time=1, runtime_context="coordinator",
        )
        self.reg.save = Mock()
        self.reg._run_task = AsyncMock()
        self.args = dict(agent="dsh", message="specific test task", cwd=self.tmp.name, user_requested=True)

    async def asyncTearDown(self):
        if self.reg._bg:
            await asyncio.gather(*self.reg._bg.values())

    async def test_user_requested_does_not_bypass(self):
        with self.assertRaisesRegex(PermissionError, "CONFIRMATION_REQUIRED"):
            await self.reg.dispatch_task(**self.args)
        self.assertEqual(self.reg.tasks, {})
        self.assertEqual(self.reg.sessions, {})
        self.reg.save.assert_not_called()
        self.reg._run_task.assert_not_called()

    async def test_decline_and_unavailable_host_no_mutation(self):
        for callback in (
            AsyncMock(return_value=False),
            AsyncMock(side_effect=RuntimeError("unsupported")),
            AsyncMock(side_effect=TimeoutError()),
        ):
            with self.subTest(callback=callback):
                with self.assertRaises(PermissionError):
                    await self.reg.dispatch_task(**self.args, confirm_dispatch=callback)
                self.assertEqual(self.reg.tasks, {})
                self.assertEqual(self.reg.sessions, {})

    async def test_confirm_each_dispatch(self):
        callback = AsyncMock(return_value=True)
        first = await self.reg.dispatch_task(**self.args, confirm_dispatch=callback)
        self.assertIn(first["task_id"], self.reg.tasks)
        with self.assertRaises(PermissionError):
            await self.reg.dispatch_task(**self.args)
        self.assertEqual(len(self.reg.tasks), 1)
        self.assertIn("specific test task", callback.call_args.args[0])

    async def test_resume_inherited_deepseek_model(self):
        session = Session(
            session_id="existing", agent="opencode", cwd=self.tmp.name,
            model="deepseek-official/deepseek-flash",
        )
        self.reg.sessions[session.session_id] = session
        before = session.model_dump()
        with self.assertRaises(PermissionError):
            await self.reg.dispatch_task(**{**self.args, "agent": "opencode", "session_id": "existing"})
        self.assertEqual(session.model_dump(), before)
        self.assertEqual(self.reg.tasks, {})

    async def test_other_agents_do_not_prompt(self):
        callback = AsyncMock(return_value=False)
        await self.reg.dispatch_task(**{**self.args, "agent": "claude"}, confirm_dispatch=callback)
        callback.assert_not_called()

    async def test_outside_window_does_not_prompt(self):
        with patch.object(guard, "restricted_now", return_value=False):
            callback = AsyncMock(return_value=False)
            await self.reg.dispatch_task(**self.args, confirm_dispatch=callback)
            callback.assert_not_called()

    async def test_crossing_boundary_fails_closed(self):
        with (
            patch.object(guard, "restricted_now", side_effect=[False, True]),
            self.assertRaises(PermissionError),
        ):
            await self.reg.dispatch_task(**self.args)
        self.assertEqual(self.reg.tasks, {})

    async def test_host_actions(self):
        for action, checked, expected in [
            ("accept", True, True),
            ("accept", False, False),
            ("decline", False, False),
            ("cancel", False, False),
        ]:
            ctx = SimpleNamespace(
                elicit=AsyncMock(
                    return_value=SimpleNamespace(action=action, data=guard.DispatchConfirmation(confirm=checked))
                )
            )
            self.assertEqual(await guard.host_confirmation(ctx, "prompt"), expected)

    async def test_server_uses_resolved_confirmation(self):
        ctx = SimpleNamespace()
        with patch.object(server, "_registry", return_value=self.reg):
            result = await server.dispatch_task(
                ctx=ctx,
                dispatch_confirmation=guard.DispatchConfirmation(confirm=False),
                **self.args,
            )
        self.assertFalse(result["ok"])
        self.assertEqual(self.reg.tasks, {})

    async def test_server_resolver_uses_input_required_marker(self):
        ctx = SimpleNamespace()
        with (
            patch.object(server, "_registry", return_value=self.reg),
            patch.object(server, "requires_confirmation", return_value=True),
        ):
            result = server._resolve_dispatch_confirmation(
                ctx=ctx,
                agent=self.args["agent"],
                message=self.args["message"],
                cwd=self.args["cwd"],
            )
        self.assertIsInstance(result, Elicit)
        self.assertIs(result.schema, guard.DispatchConfirmation)
        self.assertIn("specific test task", result.message)

    async def test_single_use_challenge_is_scoped(self):
        ctx = SimpleNamespace()
        scope = dict(
            agent=self.args["agent"],
            model="deepseek-official/deepseek-flash",
            cwd=self.args["cwd"],
            session_id=None,
            title="review",
            message=self.args["message"],
        )
        token = server._issue_dispatch_challenge(**scope)
        with (
            patch.object(server, "_registry", return_value=self.reg),
            patch.object(server, "requires_confirmation", return_value=True),
        ):
            result = server._resolve_dispatch_confirmation(
                ctx=ctx,
                confirmation_challenge=token,
                agent=scope["agent"],
                model=scope["model"],
                cwd=scope["cwd"],
                session_id=scope["session_id"],
                title=scope["title"],
                message=scope["message"],
            )
            replay = server._resolve_dispatch_confirmation(
                ctx=ctx,
                confirmation_challenge=token,
                agent=scope["agent"],
                model=scope["model"],
                cwd=scope["cwd"],
                session_id=scope["session_id"],
                title=scope["title"],
                message=scope["message"],
            )
        self.assertTrue(result.confirm)
        self.assertIsInstance(replay, Elicit)

        wrong = server._issue_dispatch_challenge(**scope)
        with (
            patch.object(server, "_registry", return_value=self.reg),
            patch.object(server, "requires_confirmation", return_value=True),
        ):
            mismatch = server._resolve_dispatch_confirmation(
                ctx=ctx,
                confirmation_challenge=wrong,
                agent=scope["agent"],
                model=scope["model"],
                cwd=scope["cwd"],
                session_id=scope["session_id"],
                title="different",
                message=scope["message"],
            )
        self.assertIsInstance(mismatch, Elicit)

    async def test_request_dispatch_confirmation_tool(self):
        ctx = SimpleNamespace()
        with (
            patch.object(server, "_registry", return_value=self.reg),
            patch.object(server, "requires_confirmation", return_value=False),
        ):
            outside = await server.request_dispatch_confirmation(
                ctx=ctx, agent="dsh", message="m", cwd=self.tmp.name,
            )
        self.assertEqual(outside, {"ok": True, "required": False, "challenge": None})
        with (
            patch.object(server, "_registry", return_value=self.reg),
            patch.object(server, "requires_confirmation", return_value=True),
        ):
            inside = await server.request_dispatch_confirmation(
                ctx=ctx, agent="dsh", message="m", cwd=self.tmp.name,
            )
        self.assertTrue(inside["required"])
        self.assertIn("deepseek", inside["prompt"].lower())

    async def test_confirmation_field_is_required(self):
        with self.assertRaises(ValueError):
            guard.DispatchConfirmation()


class CoordinatorStatusTests(TestCase):
    def test_coordinator_reports_guard_version(self):
        cfg = AppConfig(agents={"dsh": AgentConfig(name="dsh", protocol="acp", command=["NEVER-LAUNCH"])})
        with TemporaryDirectory() as tmp:
            reg = Registry(Path(tmp), cfg, owner_pid=1, owner_create_time=1, runtime_context="coordinator")
            status = reg.coordinator_status()
        self.assertEqual(status["deepseek_dispatch_guard"]["version"], 2)
        self.assertIn("08:45", status["deepseek_dispatch_guard"]["policy"])
        self.assertFalse(status["deepseek_dispatch_guard"]["affects_running_tasks"])
