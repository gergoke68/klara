"""
Function calling tools for Gemini Live.
Delegates real assistant actions (calendar, email, memory, tasks) to Hermes Agent.
"""

import datetime
import json
import logging
import os
import threading
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

import httpx
from google.genai import types

from config import HermesConfig

logger = logging.getLogger(__name__)

HU_WEEKDAYS = [
    "hétfő",
    "kedd",
    "szerda",
    "csütörtök",
    "péntek",
    "szombat",
    "vasárnap",
]


def format_local_now() -> str:
    """Return accurate local date, Hungarian+English weekday, and time (default Europe/Budapest)."""
    tz_name = os.getenv("TZ", "Europe/Budapest").strip() or "Europe/Budapest"
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = datetime.timezone.utc
        tz_name = "UTC"
    now = datetime.datetime.now(tz)
    hu_day = HU_WEEKDAYS[now.weekday()]
    en_day = now.strftime("%A")
    return f"{now.strftime('%Y-%m-%d')} {hu_day} ({en_day}), {now.strftime('%H:%M:%S %Z')} [{tz_name}]"

_hermes_config: Optional[HermesConfig] = None
_hangup_callback: Optional[Callable[[], None]] = None


def configure_hermes(config: HermesConfig) -> None:
    """Configure the Hermes Agent API connection used by tools."""
    global _hermes_config
    _hermes_config = config
    if config.enabled:
        logger.info(f"Hermes tool bridge enabled -> {config.api_url}")
    else:
        logger.warning("HERMES_API_URL is not set; ask_hermes tool will be unavailable")


def configure_hangup_callback(callback: Callable[[], None]) -> None:
    """Register the SIP hangup callback invoked by end_call."""
    global _hangup_callback
    _hangup_callback = callback


def end_call(reason: str = "Conversation finished") -> str:
    """Hang up the current phone call after a brief delay so farewell audio finishes."""
    logger.info(f"Tool called: end_call(reason={reason!r})")
    if not _hangup_callback:
        return "Hangup callback is not configured."

    def _delayed_hangup() -> None:
        try:
            if _hangup_callback:
                _hangup_callback()
        except Exception as e:
            logger.error(f"Delayed hangup error: {e}")

    timer = threading.Timer(2.5, _delayed_hangup)
    timer.daemon = True
    timer.start()
    return "Call will disconnect shortly."


def ask_hermes(task: str) -> str:
    """
    Delegate a request to Hermes Agent (calendar, email, reminders, memory, web checks).

    Args:
        task: Clear description of what the user wants Hermes to check or do.

    Returns:
        Hermes' concise spoken-friendly response.
    """
    logger.info(f"Tool called: ask_hermes(task={task!r})")

    if not _hermes_config or not _hermes_config.enabled:
        return "Hermes is not connected right now. Please check HERMES_API_URL."

    url = f"{_hermes_config.api_url}/v1/chat/completions"
    headers = {"Content-Type": "application/json"}
    if _hermes_config.api_key:
        headers["Authorization"] = f"Bearer {_hermes_config.api_key}"

    payload = {
        "model": _hermes_config.model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are answering a live phone call through Klara. "
                    "Reply concisely in plain spoken sentences — no markdown, bullet lists, or raw URLs."
                ),
            },
            {"role": "user", "content": task},
        ],
    }

    try:
        with httpx.Client(timeout=_hermes_config.timeout) as client:
            resp = client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            return (content or "").strip() or "Done."
    except httpx.TimeoutException:
        logger.error("Timed out waiting for Hermes Agent")
        return "Hermes took too long to respond. Please try again in a moment."
    except Exception as e:
        logger.error(f"Hermes API call failed: {e}")
        return f"Could not reach Hermes: {e}"


def set_reminder(text: str) -> str:
    """Save a reminder via Hermes if connected, otherwise log locally."""
    logger.info(f"Tool called: set_reminder(text={text!r})")
    if _hermes_config and _hermes_config.enabled:
        return ask_hermes(f"Save this reminder for me: {text}")
    print(f"Reminder set: {text}")
    return "Reminder noted."


def get_current_time() -> str:
    """Get the current local date, weekday, and time."""
    logger.info("Tool called: get_current_time()")
    return format_local_now()


def get_tool_declarations(include_consult: bool = True) -> list[types.FunctionDeclaration]:
    """Build Gemini 3.8 Live non-blocking function declarations."""
    decls = [
        types.FunctionDeclaration(
            name="ask_hermes",
            description=(
                "Ask the user's personal AI assistant Hermes to check calendars, schedule or modify meetings, "
                "read or draft emails, check on ongoing tasks/watchlists, search the web, or recall personal memory. "
                "Use this for any real-world action or personal information lookup."
            ),
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "task": {
                        "type": "STRING",
                        "description": "Clear, complete description of what Hermes should look up or do.",
                    }
                },
                "required": ["task"],
            },
        ),
        types.FunctionDeclaration(
            name="set_reminder",
            description="Save a reminder for the user.",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "text": {
                        "type": "STRING",
                        "description": "What the user wants to be reminded about, including any time/date.",
                    }
                },
                "required": ["text"],
            },
        ),
        types.FunctionDeclaration(
            name="get_current_time",
            description="Get the current date, time, and timezone.",
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {},
                "required": [],
            },
        ),
        types.FunctionDeclaration(
            name="end_call",
            description=(
                "Hang up the current phone call. STRICT RULE: On a normal call with the user, ONLY call this "
                "when the user explicitly says goodbye or asks you to hang up. On an outbound call with a specific goal, "
                "ONLY call this after you have completed the goal AND finished saying goodbye. Never call this mid-conversation."
            ),
            behavior="NON_BLOCKING",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "reason": {
                        "type": "STRING",
                        "description": "Brief reason the call is ending (e.g., 'Caller said goodbye' or 'Goal completed').",
                    }
                },
                "required": ["reason"],
            },
        ),
    ]

    if include_consult:
        decls.append(
            types.FunctionDeclaration(
                name="consult_call",
                description=(
                    "Put the current caller on hold, call another person or extension via 3CX to ask them something "
                    "or get an answer, hang up that second call when done, then resume this call and report back. "
                    "Tell the user you are putting them on hold for a moment right as you call this tool."
                ),
                behavior="NON_BLOCKING",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "target": {
                            "type": "STRING",
                            "description": "The person's name, 3CX extension number, or phone number to call.",
                        },
                        "goal": {
                            "type": "STRING",
                            "description": "What to ask or tell the other person on the call.",
                        },
                    },
                    "required": ["target", "goal"],
                },
            )
        )

    return decls


TOOL_FUNCTIONS: dict[str, Callable[..., str]] = {
    "ask_hermes": ask_hermes,
    "set_reminder": set_reminder,
    "get_current_time": get_current_time,
    "end_call": end_call,
}


def report_call_summary(direction: str, peer: str, goal: Optional[str], transcript: list[str]) -> None:
    """Send the completed call transcript to Hermes so it can remember and summarize it."""
    if not _hermes_config or not _hermes_config.enabled or not transcript:
        return

    lines = [
        f"Phone call ended ({direction}, peer: {peer or 'unknown'}).",
    ]
    if goal:
        lines.append(f"Original goal: {goal}")
    lines.append("Transcript:")
    lines.extend(transcript)
    lines.append(
        "\nPlease note the key outcome in memory, remember any new caller Name <-> Extension mapping "
        "from the peer header for future outbound calls, and if this was an important call or had a goal, "
        "briefly notify the user with the result."
    )
    summary_prompt = "\n".join(lines)
    logger.info("Sending post-call transcript summary to Hermes...")
    resp = ask_hermes(summary_prompt)
    logger.info(f"Hermes post-call ack: {resp[:200]}")


def execute_tool(name: str, args: dict[str, Any]) -> str:
    """Execute a tool by name with the given arguments."""
    if name not in TOOL_FUNCTIONS:
        error_msg = f"Unknown tool: {name}"
        logger.error(error_msg)
        raise ValueError(error_msg)

    func = TOOL_FUNCTIONS[name]
    logger.debug(f"Executing tool {name} with args: {args}")

    try:
        result = func(**args)
        logger.debug(f"Tool {name} returned: {result}")
        return result
    except Exception as e:
        error_msg = f"Tool {name} failed: {e}"
        logger.error(error_msg)
        return json.dumps({"error": str(e)})
