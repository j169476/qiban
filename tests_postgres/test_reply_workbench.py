"""Exercise the workbench through desktop management, the ordinary inbox, HTTP and the send ledger."""
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from companion_core import context_workspace, reply_pipeline
from qiban.desktop_runtime import DesktopRuntime
from qiban.desktop_siwc import KEY
from qiban.desktop_siwc_accounts import DesktopSiwcAccounts
from tests_postgres.test_desktop_management import seed_accounts
from tests_postgres.test_desktop_workspace import apply, read, save
from tests_postgres.test_desktop_workspace import desktop_store as desktop_store
from tests_postgres.test_desktop_workspace import pg_profile as pg_profile
from tests_postgres.test_desktop_workspace import service as service
from tests_postgres.test_qq_module import env as env

EXAMPLE = "刚才有人问「你周五回成都？」我还没定。"


@pytest.mark.asyncio
async def test_minimal_edited_empty_and_polished_desktop_requests(service, request, monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts" / "desktop_probe"))
    from storage_worker import desktop_models
    rows = []
    draft, polished = "我记得，你说周五还没定。", "周五还没定，我记着呢。"

    def respond(http_request):
        body = json.loads(http_request.content)
        assert set(body) == {"model", "reasoning", "store", "stream", "input", "text"}
        assert [m["role"] for m in body["input"]] in (["user"], ["developer", "user"])
        material = json.loads(body["input"][-1]["content"])
        answer = {"text": polished if "draft" in material else draft}
        receipt = {"id": "resp_" + uuid4().hex, "model": body["model"], "output": [{
            "id": "msg_" + uuid4().hex, "type": "message", "content": [{"type": "output_text", "text": json.dumps(answer)}]}]}
        rows.append({"body": body, "response": receipt})
        return httpx.Response(200, content=("data: " + json.dumps({"type": "response.completed", "response": receipt})
                                            + "\n\n").encode())

    store = service.store
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "clean-account"))
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected external process or network request")
    monkeypatch.setattr("qiban.desktop_codex.executable", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    book = seed_accounts(store)
    for account in book["accounts"].values():
        account["session"]["expires_at"] = 10000
    store.set_state(KEY, book)
    service.codex = DesktopSiwcAccounts(tmp_path / "accounts", store, clock=lambda: 1000, transport=forbidden)
    slots = desktop_models(service.codex, "siwc-validation")
    model = slots["model"]
    model.web_transport = httpx.MockTransport(respond)
    model.catalog.fetch = lambda access: [{"id": "synthetic-role", "default_effort": "low", "efforts": ["low"]}]
    runtime = DesktopRuntime(service, "workbench-111", **slots, adapters=[service.room])
    for platform in ("local", "qq", "wechat", "bilibili"):
        assert runtime.platform_model(platform) is model and runtime.model_ready(platform)
    view = read(service, "context.workspace")
    catalog = view["catalog"]
    assert [v["id"] for v in catalog if v["required"]] == ["reply"]
    evidence = []
    try:
        runtime.start("local")
        for instruction, use_polish in [("我的合成短句甲", False), ("", False), ("我的合成短句乙", True)]:
            config = {**view["active"]["config"], "disabled": [v["id"] for v in catalog if v["id"] != "reply"
                      and (not use_polish or v["id"] != "polish")],
                      "templates": {v["id"]: "未启用的标记_" + v["id"] for v in catalog},
                      "guidance": {"private": "未启用的标记_scene_user"}}
            config["templates"].update(reply=instruction, polish="我只润色已写好的这条消息。")
            count = len(rows)
            pre = read(service, "context.preview_config", {"scene": "private", "config": config, "mode": "template"})
            previews = {item["id"]: item for item in pre["stages"]}
            assert [k for k, v in previews.items() if v["enabled"]] == (["decision", "polish"] if use_polish else ["decision"])
            assert len(rows) == count
            item = save(service, config)
            view = apply(service, item, view["active"]["version"])
            read(service, "room.post", {"session": service.session_id, "text": EXAMPLE, "nonce": uuid4().hex})
            event, = await service.room.runtime_poll()
            result = await runtime.cores["local"].handle(event)
            assert result["action"]["status"] == "succeeded"
            assert (await runtime.cores["local"].handle(event))["duplicate"]
            actual = rows[count:]
            assert len(actual) == 1 + int(use_polish)
            for idx, row in enumerate(actual):
                body = row["body"]
                stage = previews["polish" if idx else "decision"]
                messages = body["input"]
                context = json.loads(messages[-1]["content"])
                expected = [{"role": "developer", "content": stage["instructions"]}] if stage["instructions"] else []
                assert messages[:-1] == expected
                # The platform-neutral preview binds its maximum when the transport is selected.
                shape = stage["request_structure"]
                assert shape["input"] == [
                    *[{"role": "developer", "content": "{{instructions}}"} for _ in expected],
                    {"role": "user", "content": "{{context}}"}]
                assert shape["output_schema"]["properties"]["text"]["maxLength"] == "{{reply_text_limit}}"
                expected_schema = json.loads(json.dumps(shape["output_schema"]).replace('"{{reply_text_limit}}"', "12000"))
                assert body["text"]["format"]["schema"] == expected_schema
                if idx:
                    assert shape["context"] == {"audience": "private", "draft": "{{draft}}"}
                    assert context == {**shape["context"], "draft": draft}
                else:
                    assert stage["instructions"] == instruction
                    assert shape["context"] == {"event": {"text": "{{event.text}}"}}
                    assert context == {"event": {"text": EXAMPLE}}
                assert "未启用的标记" not in json.dumps(body, ensure_ascii=False)
            with store.db() as db:
                recorded = db.execute("SELECT body,status FROM core_actions WHERE id=?", (result["action"]["id"],)).fetchone()
            data = store.ledger_decode("core_actions.body", recorded["body"])
            assert recorded["status"] == "succeeded" and data["arguments"]["text"] == (polished if use_polish else draft)
            turns = read(service, "context.preset_replies", {"id": item["id"], "after": None})
            assert [r["text"] for r in turns["items"]] == [data["arguments"]["text"]]
            evidence.append({"preview": [previews["decision"], previews["polish"]], "actual": actual,
                             "original": EXAMPLE, "ledger": dict(status=recorded["status"], text=data["arguments"]["text"])})
        path = request.config.getoption("--junitxml")
        if path:
            import os
            if os.getenv("QIBAN_RECORD_WORKBENCH") == "1":
                Path(path).with_suffix(".wire.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf8")
    finally:
        runtime.close()


def test_legacy_seven_slots_shuffled_copy_and_active_revision(service):
    old = {"order": list(reversed(reply_pipeline.LEGACY)), "disabled": ["summary"],
           "guidance": {"group": "保留『你说过』原文"}, "limits": {}}
    key, version = uuid4().hex, uuid4().hex
    item = {"id": key, "name": "旧用户方案", "revision": version, "config": old}
    service.store.set_state(context_workspace.PRESETS + key, item)
    service.store.set_state(context_workspace.HEAD, version)
    service.store.set_state(context_workspace.PREFIX + version, {"version": version, "config": old, "parent": "initial"})
    readback = read(service, "context.preset_read", {"id": key})
    upgraded = read(service, "context.workspace")["active"]["config"]
    assert upgraded == readback["config"]
    assert [k for k in upgraded["order"] if k in reply_pipeline.LEGACY] == old["order"]
    assert upgraded["disabled"] == ["summary", "polish"] and upgraded["guidance"] == old["guidance"]
    assert service.store.state(context_workspace.PRESETS + key) == item


def test_compiled_preview_projects_only_placeholders_and_configured_text(service, monkeypatch, request):
    import os

    from qiban import desktop_workspace

    view = read(service, "context.workspace")
    active = view["active"]
    config = {**active["config"], "disabled": [], "guidance": {"private": "我的场景示例：2030 年在成都见小禾。"},
              "templates": {"reply": "我保留用户写的 sample-contact 和「你周五回成都？」。",
                            "polish": "我按指定的稿子改。"}}
    record = service.store.read

    def read_settings(kind, *args, **kwargs):
        assert kind == "companion"
        return record(kind, *args, **kwargs)

    def forbidden(*args, **kwargs):
        pytest.fail("Template preview accessed runtime data or ran a budget simulation")

    monkeypatch.setattr(service.store, "read", read_settings)
    monkeypatch.setattr(service.store, "records", forbidden)
    monkeypatch.setattr(desktop_workspace, "budget_reports", forbidden)
    evidence = {}
    for scene in ("private", "group", "public"):
        result = read(service, "context.preview_config", {"scene": scene, "config": config, "mode": "template"})
        assert set(result) == {"scene", "stages", "source"} and result["source"] == "template"
        enabled = {s["id"]: s for s in result["stages"] if s["enabled"]}
        assert ("public_action" in enabled) == (scene == "public")
        for name, stage in enabled.items():
            structure = stage["request_structure"]
            assert structure == {"context": stage["context"], "output_schema": stage["schema"], "input": [
                {"role": "developer", "content": "{{instructions}}"}, {"role": "user", "content": "{{context}}"}]}
            assert config["templates"]["reply"] in stage["instructions"]
            packet = dict(structure["context"])
            scene_rule = packet.pop("application_reply_guidance", None)
            if scene == "private" and name in reply_pipeline.DIALOGUE:
                assert scene_rule == config["guidance"][scene]
            else:
                assert scene_rule is None
            raw = json.dumps([packet, structure["output_schema"]], ensure_ascii=False)
            assert not any(x in raw for x in ("成都", "周五", "小禾", "示例角色", "看展", "sample", "2030", "已登记的安排"))
        evidence[scene] = {name: {"instructions": s["instructions"], **s["request_structure"]}
                           for name, s in enabled.items()}
        assert enabled["decision"]["context"]["event"]["text"] == "{{event.text}}"
        assert enabled["decision"]["context"]["memory"]["records"] == "{{memory.records}}"
        assert ("personal_facts" in enabled["decision"]["context"]) == (scene == "private")
        assert enabled["polish"]["context"]["draft"] == "{{draft}}"
        assert enabled["wake"]["context"]["now"] == "{{now}}"
    # An un-applied draft can exceed the model budget and still be previewed locally.
    config["templates"]["reply"] = "长" * 8000
    config["limits"] = {"reply_context_chars": 8000}
    result = read(service, "context.preview_config", {"scene": "private", "config": config, "mode": "template"})
    assert result["stages"][0]["instructions"].find(config["templates"]["reply"]) >= 0
    assert read(service, "context.workspace")["active"] == active
    evidence_file = request.config.getoption("--junitxml")
    if evidence_file and os.getenv("QIBAN_RECORD_WORKBENCH") == "1":
        Path(evidence_file).with_suffix(".templates.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf8")


@pytest.mark.asyncio
async def test_disabled_target_draft_resumes_once_with_only_polished_text(env):
    from tests_postgres.test_windows_role_matters import setup_pair
    from tests_postgres.test_windows_role_tools import manager

    _, receive = await setup_pair(env)
    api = manager(env.store, lambda: env.core.clock().timestamp())
    config = {**context_workspace.DEFAULT, "disabled": ["draft", "purpose"]}
    view = apply(api, save(api, config), "initial")
    old = env.model.generate
    calls = []

    async def generate(prompt, packet, schema, *args, **kwargs):
        if "draft" in packet:
            calls.append("polish")
            return {"text": "给收件人的定稿"}
        if "send" in schema["properties"]:
            calls.append("draft")
            return {"send": True, "text": "收件会话草稿"}
        value = await old(prompt, packet, schema, *args, **kwargs)
        value["action"] = None
        if "合成接续" in str(packet.get("backlog", {})) + str(packet.get("event", {})):
            other = next(c["id"] for c in packet["role_activity"]["contacts"] if not c["current"])
            value.update(action={"capability": "message.reply", "arguments": {"targets": [{"recipient": other}]}},
                         continuation={"next": "end", "wake_at": None})
        return value

    env.model.generate = generate
    await receive(991, "10004", "你好", intake_only=True)
    await receive(992, "10002", "合成接续", intake_only=True)
    cores = {"qq": env.core}
    with env.store.db() as db:
        queued = db.execute("SELECT id,version FROM role_matters").fetchone()
    assert queued
    for _ in range(2):
        await env.core.role.wake(env.module, cores)
    with env.store.db() as db:
        assert db.execute("SELECT version FROM role_matters WHERE id=?", (queued["id"],)).fetchone()[0] == queued["version"]
    assert not calls and not env.provider.sent
    apply(api, save(api, {**config, "disabled": ["purpose"]}), view["active"]["version"])
    for _ in range(2):
        await env.core.role.wake(env.module, cores)
    assert calls == ["draft", "polish"]
    assert len(env.provider.sent) == 1 and "给收件人的定稿" in str(env.provider.sent[0])
    with env.store.db() as db:
        assert db.execute("SELECT status FROM role_matters WHERE id=?", (queued["id"],)).fetchone()[0] == "completed"


@pytest.mark.asyncio
async def test_bili_private_and_public_text_keep_their_own_audience(service, record_property):
    from datetime import timedelta

    from bili_assistant.engine import Engine
    from companion_core.errors import AssistantError
    from companion_core.runtime import Companion
    from qiban.desktop_bili_connector import DesktopBiliConnector
    from qiban.desktop_bili_policy import BiliRuntimeStore
    from tests_postgres.test_bili_governance import NOW, Model, Platform
    from tests_postgres.test_runtime import Host

    store = BiliRuntimeStore(service.store, "123")
    config = {**context_workspace.DEFAULT, "disabled": []}
    apply(service, save(service, config), "initial")
    video = "BV1RT4y1h7YY"
    store.set_state("context:" + video, {"owner_uid": "44", "coverage": {"kind": "subtitles"}, "title": "公开样片"})
    platform, model, host = Platform(), Model(), Host()
    private, public = "合成私信水印青芦", "公开视频水印白鹭"
    platform.incoming[0]["text"] = private
    platform.incoming[1]["text"] = private + "仅作越界控制"
    platform.incoming[2]["text"] = public + " " + video
    observed = []
    async def generate(prompt, packet, schema, *args, **options):
        if "draft" in packet:
            observed.append({"stage": "polish", **packet})
            return {"text": packet["draft"] + "的定稿"}
        event = packet["event"]
        scope = event["visibility"]
        tools = [cap["name"] for cap in packet["capabilities"]]
        observed.append({"stage": "decision", "audience": scope, "tools": tools, "text": event["text"]})
        assert ("bilibili.comment" in tools) == (scope == "public")
        assert ("bilibili.comment" in json.dumps(schema)) == (scope == "public")
        if scope == "public":
            assert private not in json.dumps(packet, ensure_ascii=False)
        if scope == "public" or "越界" in event["text"]:
            action = {"capability": "bilibili.comment", "arguments": {"bvid": video,
                      "text": (public if scope == "public" else private) + "的草稿"}}
        else:
            action = {"capability": "message.reply", "arguments": {"text": private + "的草稿"}}
        return {"action": action, "note": "", "memories": [], "identity_proposals": []}
    model.generate = generate
    now = [NOW]
    adapter = DesktopBiliConnector(Engine(store, host, platform, lambda: now[0]), account="123")
    core = Companion(store, model, host, [adapter], clock=lambda: now[0])
    core.start()
    try:
        events = {e.native_id: e for e in await adapter.runtime_poll()}
        assert (await core.handle(events["dm-11"]))["action"]["status"] == "succeeded"
        before = len(observed)
        with pytest.raises(AssistantError) as error:
            await core.handle(events["dm-22"])
        assert error.value.code == "model_output_invalid" and len(observed) == before + 1
        now[0] += timedelta(minutes=6)
        assert (await core.handle(events["reply-33"]))["action"]["status"] == "succeeded"
        assert [(kind, payload["text"]) for kind, payload in platform.sent] == [
            ("dm_reply", private + "的草稿的定稿"), ("comment", public + "的草稿的定稿")]
        assert [(item["audience"], item["draft"]) for item in observed if item["stage"] == "polish"] == [
            ("private", private + "的草稿"), ("public", public + "的草稿")]
        record_property("audiences", json.dumps(observed, ensure_ascii=False))
    finally:
        core.stop()
