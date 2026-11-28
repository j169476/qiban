"""Local deterministic receiver for the same role-request envelope as Windows."""

import asyncio
import json
from pathlib import Path

import dialogue_store as fixture

from companion_core.errors import AssistantError
from companion_core.role_wire import role_request


def request(instructions, context, schema, images=()):
    return role_request(instructions, context, schema, "qiban-linux-synthetic", images=images)


def inputs(wire):
    content = wire["input"][-1]["content"]
    return json.loads(content if isinstance(content, str) else content[0]["text"])


async def receive(wire, stage, mode, behavior):
    """A local test model may receive the actual envelope on the worker's Unix socket."""
    socket = Path("/run/qiban/fixture-model.sock")
    if not socket.is_socket():
        return answer(wire, stage, mode, behavior)
    try:
        async with asyncio.timeout(30):
            reader, writer = await asyncio.open_unix_connection(socket)
            try:
                writer.write(
                    json.dumps({"stage": stage, "request": wire}, ensure_ascii=False).encode() + b"\n"
                )
                await writer.drain()
                decision = json.loads(await reader.readline())
                if not isinstance(decision, dict):
                    raise ValueError("Expected a synthetic model decision")
                return decision
            finally:
                writer.close()
                await writer.wait_closed()
    except (OSError, ValueError, TimeoutError) as exc:
        raise AssistantError("fixture_model_unavailable", "本地合成模型未返回有效结果。") from exc


def rehearsal_text(context):
    """Deterministic rehearsal fixture. Read the same audience-scoped evidence as an external model."""
    material = context.get("matter_material", [])
    focus = [material[i] for i in context.get("focus", []) if 0 <= i < len(material)]
    if not focus:
        return ""
    item = focus[-1]
    text = item["text"]
    if text == fixture.ROUTE:
        return (
            "蓝组，今晚排练在哪间屋？" if context.get("move") == "question" else "绿组，纸舟今晚会自带谱架。"
        )
    if text == "今晚排练在二楼的杉木间。":
        return text
    if context.get("move") == "question":
        return "今晚的排练在哪间屋？"
    if "说“" in text and "”" in text:
        return text.split("告诉鹊桥", 1)[-1].split("”", 1)[0] + "”。"
    if "我会自带谱架" in text:
        anonymous = "别提" in text or "不要透露" in text
        speaker = item.get("speaker", "")
        name = (
            speaker
            if isinstance(speaker, str) and speaker and not speaker.startswith("contact-") and not anonymous
            else "有位朋友"
        )
        return f"{name}今晚会自带谱架。"
    return ""


def rehearsal_plan(context):
    activity = context.get("role_activity", {})
    choices = {item["id"] for item in activity.get("contacts", []) if not item["current"]}
    text = context.get("event", {}).get("text", "")
    waiting = activity.get("waiting", [])
    if text == "今晚排练在二楼的杉木间。" and waiting:
        recipients = [(waiting[0]["origin"], "statement")]
        continuation = {"next": "end", "wake_at": None, "matter": waiting[0]["id"]}
    else:
        recipients = [
            (fixture.contact("synthetic-blue"), "question"),
            (fixture.contact("synthetic-green"), "statement"),
        ]
        continuation = {"next": "wait" if "房间告诉我" in text else "end", "wake_at": None}
    targets = [{"recipient": who, "move": move, "focus": [0]} for who, move in recipients if who in choices]
    return {
        "action": {"capability": "message.reply", "arguments": {"targets": targets}} if targets else None,
        "matter_material": [text],
        "continuation": continuation,
    }


def answer(wire, stage, mode, behavior):
    context = inputs(wire)
    props = wire["text"]["format"]["schema"]["properties"]
    if stage == "reply.wake":
        return {"continuation": {"next": "end", "wake_at": None}}
    if "purpose" in props:
        return {"purpose": "根据本次来信和当前收件人分别沟通。"}
    if "send" in props:
        if behavior == "silent":
            return {"send": False, "text": ""}
        text = rehearsal_text(context)
        return {"send": bool(text), "text": text}
    draft, polished = (
        (fixture.PREVIEW_REPLY, fixture.PREVIEW_POLISHED)
        if mode == "trace"
        else (fixture.REPLY, fixture.POLISHED_REPLY)
    )
    if set(props) == {"text"}:
        if mode is None and "draft" in context:
            return {"text": "润色：" + context["draft"]}
        return {"text": polished if "draft" in context else draft}
    decision = {
        "note": "",
        "memories": [],
        "identity_proposals": [],
        "relationship": None,
        "action": {"capability": "message.reply", "arguments": {"text": draft}},
    }
    if mode == "anchor":
        decision["action"] = None
    if mode == "route":
        decision.update(rehearsal_plan(context))
    return {name: value for name, value in decision.items() if name in props}
