"""Windows scheduling chooses between a single recipient turn and the editable two-stage plan."""
from datetime import timedelta

import pytest

from companion_core import context_workspace, role_matters
from companion_core.errors import AssistantError
from companion_core.observability import current_stage
from tests_postgres.test_desktop_workspace import apply, read, save
from tests_postgres.test_qq_module import env as env
from tests_postgres.test_windows_role_matters import setup_pair
from tests_postgres.test_windows_role_tools import manager


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["send", "silence", "cached", "reordered", "purpose_off"])
async def test_recipient_route_and_final_delivery(env, scenario, record_property):
    import json

    schedule, receive = await setup_pair(env)
    api = manager(env.store, lambda: env.core.clock().timestamp())
    config = {**context_workspace.DEFAULT, "disabled": [], "templates": {"polish": "我只交付定稿。"}}
    if scenario == "reordered":
        config["order"] = list(reversed(config["order"]))
    elif scenario == "purpose_off":
        config["disabled"] = ["purpose"]
    apply(api, save(api, config), "initial")
    preview = read(api, "context.preview_config", {"scene": "private", "mode": "template", "config": config})
    prompts = {s["id"]: s["instructions"] for s in preview["stages"] if s["enabled"]}
    assert ("compose" in prompts) == (scenario not in ("purpose_off", "reordered"))
    stages = []
    original = env.model.generate

    async def model(prompt, packet, schema, *args, **kw):
        stage = current_stage().removeprefix("reply.")
        if stage in ("compose", "draft", "purpose", "polish"):
            assert prompt == prompts[stage]
            stages.append(stage)
            if stage == "purpose":
                return {"purpose": "想了解开放时间。"}
            if stage == "polish":
                assert packet == {"audience": "private", "draft": "你知道开放时间吗？",
                                  "context_selection": {"limited": False}}
                return {"text": "你知道几点开门吗？"}
            assert packet["recipient"]["id"] and "自由笔记" not in str(packet)
            if scenario in ("cached", "reordered"):
                assert packet["purpose"] == "想了解开放时间。"
            else:
                assert "purpose" not in packet
            if scenario == "cached" and stages.count("draft") == 1:
                raise AssistantError("model_temporary", "模拟写完来意后暂时离线")
            return {"send": scenario != "silence", "text": "你知道开放时间吗？"}
        if "current" in packet:
            return {"facts": []}
        result = await original(prompt, packet, schema, *args, **kw)
        if "role_activity" in packet:
            result["action"] = None
            if "开放时间" in str(packet.get("event")) + str(packet.get("backlog")):
                target = next(c for c in packet["role_activity"]["contacts"] if not c["current"])
                result.update(action={"capability": "message.reply", "arguments": {"targets": [
                    {"recipient": target["id"], "move": "question", "focus": [0]}]}},
                    matter_material=["开放时间"], continuation={"next": "end", "wake_at": None})
        return result

    env.model.generate = model
    await receive(21401, "10004", "我拿着本周的日程。", intake_only=True)
    await receive(21402, "10002", "想问开放时间。", intake_only=True)
    if scenario == "cached":
        # Finish a real split-purpose call before restarting into the Windows scheduler.
        await env.core.role.wake(env.module, schedule.runtime.cores)
        with env.store.db() as db:
            row = db.execute("SELECT * FROM role_matters").fetchone()
            assert row["status"] == "ready"
            assert role_matters.unpack(env.store, row)["steps"][0]["purpose"]["text"] == "想了解开放时间。"
        env.core.stop()
        await env.module.close()
        now = env.core.clock() + timedelta(minutes=6)
        env.core.clock = lambda: now
        env.core.start()
    for _ in range(2):
        await schedule._step("qq")
    expected = {"send": ["compose", "polish"], "silence": ["compose"],
                "cached": ["purpose", "draft", "draft", "polish"],
                "reordered": ["purpose", "draft", "polish"], "purpose_off": ["draft", "polish"]}
    assert stages == expected[scenario]
    sent = [(scope.target_id, text) for scope, text in env.provider.sent]
    assert sent == ([] if scenario == "silence" else [("10004", "你知道几点开门吗？")])
    with env.store.db() as db:
        assert db.execute("SELECT count(*) FROM core_actions").fetchone()[0] == len(sent)
    record_property("route", json.dumps({"stages": stages, "sent": sent}, ensure_ascii=False))
