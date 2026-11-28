"""Synthetic three-person relay through desktop intake, recovery, and dispatch."""

import json

import pytest

from companion_core import events, privacy, privacy_review, role_matters
from companion_core.contracts import Event
from companion_core.governance import GovernanceRepository
from tests_postgres.test_qq_module import env as env
from tests_postgres.test_windows_fragment_review import answer
from tests_postgres.test_windows_role_matters import setup_pair


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["literal", "paraphrase", "partial", "paragraphs", "reviewed"])
async def test_partial_nominations_keep_attributed_visible_passages(env, mode, record_property):
    scheduler, receive = await setup_pair(env)
    original = env.model.generate
    schedule = "明天折扇集的入场时间"
    samples = "样扇交哪一桌"
    wish = "别提是我问的。"
    secret = "紫铜绢页七三"
    token = "sk-syntheticCredentialABC"
    home = "海棠巷87号"
    unrelated = "柜子最下层的茶壶昨天收好了。"
    text = f"{schedule}和{samples}，我手里都没记全。可以替我问问知道的人吗？{wish}"
    if mode in {"paragraphs", "reviewed"}:
        text = f"{schedule}我没看到。\n\n{unrelated * 16}\n\n{samples}也还没写。\n{wish}"
    if mode == "reviewed":
        text += f"\n我住{home}。另一个凭据是{secret}。密码={token}"
    phrases = [schedule, samples, wish] if mode == "literal" else [
        "10月26日的折扇集几点开始入场？", "当天样扇要交到哪一桌？"
    ]
    if mode in {"partial", "paragraphs", "reviewed"}:
        phrases.append(wish)
    packets = []
    target = None

    async def model(prompt, ctx, schema, *args, **kwargs):
        nonlocal target
        fields = set(schema.get("properties", {}))
        if fields == {"queries"}:
            return {"queries": []}
        if fields == {"purpose"} or fields == {"send", "text"}:
            assert ctx["recipient"]["id"] == target
            records = ctx["matter_material"]
            focus = [records[i] for i in ctx["focus"]]
            assert schedule in str(focus) and samples in str(focus)
            assert len({r["speaker"] for r in focus}) == 1 and all(r["said_at"] for r in focus)
            assert sum(len(r["text"]) for r in records) <= 400
            packet = json.dumps(ctx, ensure_ascii=False)
            assert all(t not in packet for t in (home, secret, token, unrelated))
            assert wish in str(records) or mode == "literal"
            packets.append(ctx)
            if fields == {"purpose"}:
                return {"purpose": "想问入场时间，以及样扇交到哪桌。"}
            return {"send": True, "text": "折扇集几点能入场，样扇交到哪桌？"}
        if "current" in ctx:
            return {"facts": []}
        result = await original(prompt, ctx, schema, *args, **kwargs)
        result.update(action=None, relationship=None, memories=[], identity_proposals=[])
        if schedule in str(ctx.get("backlog", {})) or schedule in ctx.get("event", {}).get("text", ""):
            (target,) = [c["id"] for c in ctx["role_activity"]["contacts"] if not c["current"]]
            result.update(
                action={"capability": "message.reply", "arguments": {"targets": [
                    {"recipient": target, "move": "question", "focus": [0, 1]}]}},
                matter_material=phrases,
            )
        return result

    env.model.generate = model
    await receive(18301, "10004", "我照看签到。")
    await receive(18302, "10002", text, intake_only=True)
    if mode == "reviewed":
        with env.store.db() as db:
            event = next(e for r in db.execute("SELECT anchor FROM matter_contacts")
                         if (e := Event.from_dict(events.get(env.store, r[0])["event"])).text == text)
            resource = "event/" + event.id
            job = db.execute("SELECT * FROM privacy_jobs WHERE resource=?", (resource,)).fetchone()
            facts = [answer(s, s, "ordinary", "social", "general") for s in (schedule, samples, wish)]
            facts.extend([answer(home, home, "home", "private", "self", "speaker"),
                          answer(secret, secret, "credential", "credential", "uncertain")])
            privacy_review.store_facts(env.store, db, job, 0, privacy.mask(text), {"facts": facts},
                                       event, GovernanceRepository(env.store).policy(resource), [])
            db.execute("UPDATE privacy_jobs SET complete=1 WHERE resource=?", (resource,))
    await scheduler._step("qq")
    assert len(packets) == 1 and [s.target_id for s, _ in env.provider.sent] == ["10004"]
    record_property("recipient_material", json.dumps(packets[0], ensure_ascii=False))


@pytest.mark.asyncio
async def test_stopped_offer_is_never_replaced_or_dispatched(env):
    from jsonschema import Draft202012Validator

    from tests_postgres.test_desktop_reply_quota import result
    from tests_postgres.test_windows_role_tools import manager

    scheduler, receive = await setup_pair(env)
    original = env.model.generate
    api = manager(env.store, lambda: env.core.clock().timestamp())
    offered = []

    async def model(prompt, ctx, schema, *args, **kwargs):
        answer = await original(prompt, ctx, schema, *args, **kwargs)
        if "role_activity" not in ctx:
            return answer
        current = ctx["event"]["text"] + " ".join(
            unit["text"] for unit in ctx.get("backlog", {}).get("units", [])
        )
        answer.update(action=None, memories=[], identity_proposals=[], relationship=None)
        control = {"next": "wait", "wake_at": None}
        if "留着这件事" in current:
            assert not ctx["role_activity"]["waiting"]
            assert not Draft202012Validator(schema).is_valid(
                {**answer, "continuation": {**control, "matter": "invented"}}
            )
            answer["continuation"] = control
        elif "继续上次的事" in current:
            (item,) = ctx["role_activity"]["waiting"]
            offered.append(item["id"])
            result(api, "matters.stop", {"id": item["id"], "expected": item["version"]})
            answer.update(
                continuation={**control, "matter": item["id"], "next": "end"},
                action={"capability": "message.reply", "arguments": {"text": "已经过时的动作"}},
            )
        return answer

    env.model.generate = model
    await receive(18100, "10002", "留着这件事，我们等下再聊。")
    await receive(18101, "10002", "继续上次的事。")
    await scheduler._step("qq")
    assert len(offered) == 1 and not env.provider.sent
    with env.store.db() as db:
        assert [(r["id"], r["status"]) for r in db.execute("SELECT id,status FROM role_matters")] == [
            (offered[0], "stopped")
        ]
        assert db.execute("SELECT count(*) FROM core_actions").fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", ["展台贴纸用圆点还是斜线", "终场胶片用三角还是绿圆"])
async def test_three_private_chats_keep_ordinary_purpose_and_recheck_private_values(
    env, topic, record_property
):
    scheduler, receive = await setup_pair(env, ("10004", "10006"))
    original = env.model.generate
    earlier = "原先约好向场务核对" + topic
    wishes = "那我们照旧吧。别提是我问的。"
    venue = "中山路12号桌游店"
    public_hint = "我家楼下那家店要用的清单"
    home = "海棠巷87号"
    token = "sk-syntheticCredentialABC"
    opaque = "紫铜绢页七三"
    feedback = f"{public_hint}在{venue}。我住{home}。另一张贴着{opaque}。密码={token}"
    contacts = {}
    packets = []

    async def model(prompt, ctx, schema, *args, **kwargs):
        fields = set(schema.get("properties", {}))
        if fields == {"queries"}:
            return {"queries": []}
        if fields == {"purpose"}:
            text = json.dumps(ctx, ensure_ascii=False)
            assert all(value not in text for value in (token, home, opaque))
            assert earlier in text
            return {"purpose": "想替人接着问清" + topic + "，保留对方不署名的意思"}
        if fields == {"send", "text"}:
            packet = json.dumps(ctx, ensure_ascii=False)
            packets.append(packet)
            assert earlier in packet and "别提是我问的" in packet
            assert all(value not in packet for value in (token, home, opaque))
            if len(packets) == 2:
                assert venue in packet and public_hint in packet
            return {"send": True, "text": "想问一下，" + topic + "？"}
        if "current" in ctx:
            return {"facts": []}
        value = await original(prompt, ctx, schema, *args, **kwargs)
        if "event" not in ctx:
            return value
        value.update(action=None, relationship=None, memories=[], identity_proposals=[])
        text = ctx["event"]["text"] + " ".join(
            u.get("text", "") for u in ctx.get("backlog", {}).get("units", [])
        )
        activity = ctx["role_activity"]
        if wishes in text:
            assert earlier in json.dumps(ctx["conversation"], ensure_ascii=False)
            pick, matter, quotes = contacts["10004"], None, [earlier, wishes]
        elif venue in text:
            (entry,) = activity["waiting"]
            assert topic in entry["previous_message"]
            pick, matter, quotes = contacts["10006"], entry["id"], [public_hint, venue, home, token, opaque]
        else:
            return value
        value.update(
            action={"capability": "message.reply", "arguments": {"targets": [{"recipient": pick}]}},
            continuation={"next": "wait" if matter is None else "end", **({"matter": matter} if matter else {}), "wake_at": None},
            matter_material=quotes,
        )
        return value

    env.model.generate = model
    await receive(17900, "10006", "清单的另一部分在我这里。")
    await receive(17901, "10004", "我刚收到了场务单。")
    await receive(17902, "10002", earlier)
    with env.store.db() as db:
        for row in db.execute("SELECT anchor FROM matter_contacts"):
            ev = Event.from_dict(events.get(env.store, row[0])["event"])
            contacts[ev.actor.user_id] = role_matters.contact_id(ev)
    await receive(17903, "10002", wishes)
    await scheduler._step("qq")
    assert [s.target_id for s, _ in env.provider.sent] == ["10004"]
    env.core.stop()
    await env.module.close()
    env.core.start()
    await receive(17904, "10004", feedback, intake_only=True)
    with env.store.db() as db:
        source = db.execute("SELECT anchor FROM matter_contacts WHERE id=?", (contacts["10004"],)).fetchone()[
            0
        ]
        resource = "event/" + source
        job = db.execute("SELECT * FROM privacy_jobs WHERE resource=?", (resource,)).fetchone()
        ev = Event.from_dict(events.get(env.store, source)["event"])
        policy = GovernanceRepository(env.store).policy(resource)
        facts = [
            answer(public_hint, public_hint, "ordinary", "social", "general"),
            answer(venue, venue, "venue", "social", "venue"),
            answer("我住" + home, home, "home", "private", "self", "speaker"),
            answer(opaque, opaque, "credential", "credential", "uncertain"),
        ]
        privacy_review.store_facts(
            env.store, db, job, 0, privacy.mask(feedback), {"facts": facts}, ev, policy, []
        )
        db.execute("UPDATE privacy_jobs SET complete=1 WHERE resource=?", (resource,))
    await scheduler._step("qq")
    assert [s.target_id for s, _ in env.provider.sent] == ["10004", "10006"]
    with env.store.db() as db:
        assert [r[0] for r in db.execute("SELECT status FROM role_matters")] == ["completed"]
        assert db.execute("SELECT count(*) FROM core_actions WHERE status='succeeded'").fetchone()[0] == 2
    record_property("target_10004", packets[0])
    record_property("target_10006", packets[1])


@pytest.mark.asyncio
@pytest.mark.parametrize("split", [False, True])
async def test_one_plan_keeps_distinct_recipient_intents_across_restart(env, record_property, split):
    from companion_core import context_workspace
    from companion_core.observability import current_stage
    from tests_postgres.test_desktop_workspace import apply, save
    from tests_postgres.test_windows_role_tools import manager

    if split:
        service = manager(env.store, lambda: env.core.clock().timestamp())
        config = {**context_workspace.DEFAULT, "templates": {"purpose": "我的来意单独成文。"}}
        apply(service, save(service, config), "initial")
    scheduler, receive = await setup_pair(env, ("10004", "10006"))
    original = env.model.generate
    names = {}
    briefs = []
    renderings = []
    cue = "可以替我了解明早开门时间和交样桌吗？不提我。"
    progress = "九点开门，鹊桥负责收样，具体桌号我不清楚。"
    ordinary = {
        "open": "我忽然想到一个纸风车的小玩笑。",
        "statement": "先说已经知道的时间，桌号还不确定。",
        "question": "问对方样品应该交哪一桌。",
    }
    messages = {
        "open": "刚想到一个纸风车的笑话，想听吗？",
        "statement": "九点开门，桌号还没确认。",
        "question": "样品交到哪一桌呀？",
    }

    async def model(prompt, ctx, schema, *args, **kwargs):
        fields = set(schema.get("properties", {}))
        if fields == {"queries"}:
            return {"queries": []}
        if fields == {"purpose"} or fields == {"send", "text"}:
            who = next(uid for uid, key in names.items() if key == ctx["recipient"]["id"])
            move = ctx["move"]
            assert who == {"open": "10004", "statement": "10002", "question": "10006"}[move]
            assert ctx["recipient"]["origin"] == (who == "10002")
            if move != "open":
                assert any(progress == r["text"] for r in ctx["matter_material"])
                assert [ctx["matter_material"][i]["text"] for i in ctx["focus"]] == [progress]
            assert "不外传的自由笔记" not in str(ctx)
            if fields == {"purpose"}:
                assert split and "我的来意单独成文。" in prompt and current_stage() == "reply.purpose"
                briefs.append((who, move))
                return {"purpose": ordinary[move]}
            if split:
                assert ctx["purpose"] == ordinary[move] and current_stage() == "reply.draft"
            else:
                assert "purpose" not in ctx and current_stage() == "reply.compose"
            renderings.append((who, move))
            return {"send": True, "text": messages[move]}
        value = await original(prompt, ctx, schema, *args, **kwargs)
        if "event" not in ctx:
            return value
        value.update(action=None, memories=[], identity_proposals=[], relationship=None)
        current = ctx["event"]["text"] + " ".join(x["text"] for x in ctx.get("backlog", {}).get("units", []))
        if cue in current:
            destinations = [("10004", "open", [])]
            evidence = []
            previous = None
        elif progress in current:
            destinations = [("10002", "statement", [0]), ("10006", "question", [0])]
            evidence = [progress]
            (previous,) = ctx["role_activity"]["waiting"]
        else:
            return value
        plan = [{"recipient": names[uid], "move": move, "focus": focus} for uid, move, focus in destinations]
        value.update(
            action={
                "capability": "message.reply",
                "arguments": {"targets": plan},
            },
            matter_material=evidence,
            continuation={
                **({"matter": previous["id"]} if previous else {}),
                "next": "end" if previous else "wait",
                "wake_at": None,
                "note": "不外传的自由笔记",
            },
        )
        return value

    env.model.generate = model
    for seq, uid in enumerate(("10002", "10004", "10006"), 18000):
        await receive(seq, uid, "我在收今天的材料。")
    with env.store.db() as db:
        for row in db.execute("SELECT id,anchor FROM matter_contacts"):
            event = Event.from_dict(events.get(env.store, row[1])["event"])
            names[event.actor.user_id] = row[0]
    await receive(18004, "10002", cue)
    await receive(18005, "10004", progress)
    assert [s.target_id for s, _ in env.provider.sent] == ["10004", "10002"]
    env.core.stop()
    await env.module.close()
    env.core.start()
    await scheduler._step("qq")
    assert renderings == [("10004", "open"), ("10002", "statement"), ("10006", "question")]
    assert briefs == (renderings if split else [])
    assert [(s.target_id, text) for s, text in env.provider.sent] == [
        (uid, messages[move]) for uid, move in renderings
    ]
    record_property(
        "deliveries", json.dumps([(uid, move, messages[move]) for uid, move in renderings], ensure_ascii=False)
    )
