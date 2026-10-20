"""DeepSeek dispatch confirmation policy. No worker or persistent-state side effects."""

# ruff: noqa: RUF001, RUF003 — the policy text is shown to users in Chinese.

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pydantic import BaseModel, Field, StrictBool

from agent_bridge.paths import bridge_home

BEIJING = timezone(timedelta(hours=8), "Asia/Shanghai")
POLICY = (
    "工作日（周一至周五）北京时间 08:45–12:00、13:45–18:00，DeepSeek 每次新派/续派均需用户二次确认；"
    "用户在 deepseek_offpeak_dates.txt 列出的节假日（北京日期）除外"
)
Confirm = Callable[[str], Awaitable[bool]]
# 用户按日指定的节假日（DeepSeek 全天谷时）。每行一个 YYYY-MM-DD（北京日期），# 后为注释。
# 每次检查时重读，新增日期无需重启 Bridge；文件缺失或读失败时视为无例外日（按原规则确认）。
OFFPEAK_FILE = bridge_home() / "deepseek_offpeak_dates.txt"


def offpeak_dates(path: Path | None = None) -> set[str]:
    try:
        text = (path or OFFPEAK_FILE).read_text(encoding="utf-8")
    except OSError:
        return set()
    dates = set()
    for line in text.splitlines():
        entry = line.split("#", 1)[0].strip()
        if entry:
            dates.add(entry)
    return dates


def is_deepseek(agent: str, model: str | None) -> bool:
    return agent.lower() in {"dsh", "deepseek"} or "deepseek" in (model or "").lower()


def restricted_now(now: datetime | None = None) -> bool:
    current = now or datetime.now(BEIJING)
    if current.tzinfo is None:
        raise ValueError("dispatch guard requires a timezone-aware clock")
    current = current.astimezone(BEIJING)
    if current.date().isoformat() in offpeak_dates():
        return False
    minute = current.hour * 60 + current.minute
    return current.weekday() < 5 and (525 <= minute < 720 or 825 <= minute < 1080)


def requires_confirmation(agent: str, model: str | None, now: datetime | None = None) -> bool:
    return is_deepseek(agent, model) and restricted_now(now)


class DispatchConfirmation(BaseModel):
    confirm: StrictBool = Field(
        title="确认本次 DeepSeek 派发",
        description="仅授权当前显示的这一次派发；不授权后续任务。",
    )


def confirmation_prompt(
    *,
    model: str,
    cwd: str,
    session_id: str | None,
    title: str | None,
    message: str,
) -> str:
    return (
        POLICY + "。是否确认本次派发？\n"
        f"操作：{'续派' if session_id else '新派'}\n模型：{model}\n"
        f"项目：{cwd}\n会话：{session_id or '新会话'}\n"
        f"标题：{title or '未提供'}\n任务：{message}"
    )


async def host_confirmation(ctx, prompt: str) -> bool:
    """Only an affirmative host elicitation result counts; no tool boolean bypass."""
    result = await ctx.elicit(message=prompt, schema=DispatchConfirmation)
    return result.action == "accept" and result.data.confirm is True


async def check_dispatch(
    *,
    agent: str,
    model: str | None,
    cwd: str,
    session_id: str | None,
    title: str | None,
    message: str,
    confirm: Confirm | None,
) -> bool:
    if not requires_confirmation(agent, model):
        return False
    if confirm is None:
        raise PermissionError("DEEPSEEK_CONFIRMATION_REQUIRED: " + POLICY + "；本次未派发。")
    prompt = confirmation_prompt(
        model=model or agent,
        cwd=cwd,
        session_id=session_id,
        title=title,
        message=message,
    )
    try:
        accepted = await asyncio.wait_for(confirm(prompt), timeout=120)
    except Exception as exc:
        raise PermissionError(
            "DEEPSEEK_CONFIRMATION_REQUIRED: 宿主未完成二次确认（拒绝、超时或不支持确认）；本次未派发。"
        ) from exc
    if accepted is not True:
        raise PermissionError("DEEPSEEK_CONFIRMATION_DENIED: 用户未确认；本次未派发。")
    return True
