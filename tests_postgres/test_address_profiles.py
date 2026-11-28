"""Normal QQ ingress, current-address reads and recipient-scoped relay, without network."""

import json
from datetime import timedelta
from functools import partial

import pytest

from companion_core import context_workspace, events, matter_speakers, privacy_review, role_matters
from companion_core.contracts import ActorRef, Event
from companion_core.governance import GovernanceRepository
from companion_core.observability import current_stage
from tests.test_qq_native_normalization import IDENTITY
from tests_postgres.test_desktop_reply_quota import result
from tests_postgres.test_desktop_workspace import apply, save
from tests_postgres.test_qq_module import env as env
from tests_postgres.test_qq_module import incoming
from tests_postgres.test_windows_fragment_review import answer
from tests_postgres.test_windows_group_growth import group_settings, relationship
from tests_postgres.test_windows_role_matters import setup_pair
from tests_postgres.test_windows_role_tools import manager


def update(text, name):
    return {
        "attribute": "preferred_name",
        "quote": text.rstrip("。"),
        "value": name,
        "valid_from": None,
        "supersedes": [],
    }


def incoming_text(ctx):
    units = ctx.get("backlog", {}).get("units")
    return units[-1]["text"] if units else ctx["event"]["text"]


def reviewed_group_use(env, directory, base, seq, observer, text, label, addressed="10002", evidence="natural", anchor=None, quote=None):
    store = env.store
    env.core.clock = lambda: base + timedelta(seconds=seq - 23200)
    raw = incoming(seq, group=True, sender=observer, text=text)
    raw.update(
        peerUid="10003",
        senderUid=directory["friends"][observer],
        msgTime=str(int(env.core.clock().timestamp())),
    )
    if addressed and anchor is not None:
        raw["elements"].append(
            {
                "elementType": 7,
                "replyElement": {
                    "senderUid": addressed,
                    "senderUidStr": directory["friends"][addressed],
                    "replayMsgSeq": str(anchor),
                },
            }
        )
    elif addressed:
        raw["elements"][0]["textElement"].update(
            atType=2, atUid=addressed, atNtUid=directory["friends"][addressed]
        )
    env.module.accept_native(raw, identity=directory)
    with store.db() as db:
        rows = db.execute(
            "SELECT id FROM core_events WHERE actor=? AND deleted=0 ORDER BY occurred DESC",
            (ActorRef("qq", observer, "10001").key,),
        ).fetchall()
        event = next(
            ev for row in rows if (ev := Event.from_dict(events.get(store, row[0])["event"])).text == text
        )
        key = "event/" + event.id
        job = db.execute("SELECT * FROM privacy_jobs WHERE resource=?", (key,)).fetchone()
        privacy_review.store_facts(
            store,
            db,
            job,
            0,
            text,
            {
                "facts": [
                    answer(
                        quote or text,
                        label,
                        "name",
                        "circle",
                        evidence,
                        "speaker" if evidence == "self" else "other",
                    )
                ]
            },
            event,
            GovernanceRepository(store).policy(key),
            [],
        )
        db.execute("UPDATE privacy_jobs SET complete=1 WHERE resource=?", (key,))
        return tuple(
            db.execute(
                "SELECT id,version FROM privacy_slices WHERE resource=? AND category='name'", (key,)
            ).fetchone()
        )


@pytest.mark.asyncio
async def test_private_names_from_normal_decision_and_non_names(env, record_property):
    _, receive = await setup_pair(env)
    stamp = env.core.clock()
    packets = []
    original = env.model.generate
    changes = {
        "大家平时叫我纸舟。": "纸舟",
        "我叫麦团。": "麦团",
        "请叫我小a。": "小a",
        "以后叫我阿北。": "阿北",
    }

    async def model(prompt, ctx, schema, *args, **kw):
        value = await original(prompt, ctx, schema, *args, **kw)
        if "event" in ctx:
            text = incoming_text(ctx)
            packets.append((text, ctx.get("person_profile", {})))
            value["action"] = None
            if text in changes:
                value["fact_updates"] = [update(text, changes[text])]
        return value

    env.model.generate = model
    for ix, text in enumerate(
        [
            "我叫了外卖。",
            "我叫朋友明早带伞。",
            "请叫我起床。",
            "小栖, 今天忙吗？",
            "大家平时叫我纸舟。",
            "请叫我小a。",
            "最近如何？",
            "以后叫我阿北。",
            "又见面了。",
        ]
    ):
        env.core.clock = lambda i=ix: stamp + timedelta(seconds=i)
        await receive(23100 + ix, "10002", text, intake_only=True)
    assert dict(packets)["最近如何？"]["address_name"] == "小a"
    assert dict(packets)["又见面了。"]["address_name"] == "阿北"
    with env.store.db() as db:
        rows = db.execute("SELECT id FROM personal_fact_index WHERE attribute='preferred_name'").fetchall()
    facts = [env.store.read("memories", r[0])["data"]["fact"] for r in rows]
    assert sorted((f["value"], f["name_usage"]) for f in facts) == sorted(
        [("纸舟", "general"), ("小a", "private"), ("阿北", "private")]
    )
    assert next(f for f in facts if f["value"] == "阿北")["supersedes"]
    # A second person's ordinary self-introduction can be accepted by this same model stage.
    await receive(23110, "10004", "我叫麦团。", intake_only=True)
    env.core.stop()
    await env.module.close()
    env.core.clock = env.module.participation.clock = lambda: stamp + timedelta(days=45)
    env.core.start()
    await receive(23111, "10004", "还记得我吗？", intake_only=True)
    assert packets[-1][1]["address_name"] == "麦团"
    record_property("direct", json.dumps(packets, ensure_ascii=False))


@pytest.mark.asyncio
@pytest.mark.parametrize("quoted", [False, True], ids=["mention", "native_reply"])
async def test_group_observers_subject_audience_rename_and_revoke(env, record_property, quoted):
    store = env.store
    scheduler, receive = await setup_pair(env, ("10004", "10006", "10008"))
    group_settings(env, True, True)
    relationship(env, ActorRef("qq", "10002", "10001"), 85)
    api = manager(store, lambda: env.core.clock().timestamp())
    base = env.core.clock()
    directory = {
        **IDENTITY,
        "friends": {**IDENTITY["friends"], **{uid: "u_peer_" + uid for uid in ("10004", "10006", "10008")}},
    }
    captured = []
    ids = {}
    original = env.model.generate

    async def model(prompt, ctx, schema, *args, **kw):
        if set(schema.get("properties", {})) == {"text"}:
            captured.append(("minimal", ctx))
            return {"text": "收到。"}
        if current_stage() == "reply.compose":
            captured.append(("relay", ctx))
            speaker = ctx["matter_material"][0]["speaker"]
            return {
                "send": True,
                "text": ("一位朋友" if speaker.startswith("contact-") else speaker) + "带谱架。",
            }
        if "current" in ctx:
            return {"facts": []}
        out = await original(prompt, ctx, schema, *args, **kw)
        if "event" in ctx:
            text = incoming_text(ctx)
            captured.append(("inbox", ctx))
            out["action"] = None
            if text == "请叫我小a。":
                out["fact_updates"] = [update(text, "小a")]
            if text == "我带谱架。":
                out.update(
                    action={
                        "capability": "message.reply",
                        "arguments": {
                            "targets": [
                                {"recipient": ids[peer], "move": "statement", "focus": [0]}
                                for peer in ("10004", "10008")
                            ]
                        },
                    },
                    matter_material=[text],
                    continuation={"next": "end", "wake_at": None},
                )
        return out

    env.model.generate = model
    for i, uid in enumerate(("10002", "10004", "10006", "10008")):
        await receive(23200 + i, uid, "请叫我小a。" if i == 0 else "我在。", intake_only=True)
        with store.db() as db:
            for row in db.execute("SELECT id,anchor FROM matter_contacts"):
                ev = Event.from_dict(events.get(store, row["anchor"])["event"])
                ids[ev.actor.user_id] = row["id"]

    group_use = partial(reviewed_group_use, env, directory, base)

    def nickname():
        return [
            r["name"]
            for r in captured[-1][1].get("person_profile", {}).get("group_names", [])
            if r["actor"]["user_id"] == "10002"
        ]

    await receive(23209, "10002", "我已经到了。", group=True, intake_only=True)
    group_use(23210, "10004", "你替我问问大周。", "大周", anchor=23209 if quoted else None)
    group_use(23211, "10006", "有人说「大周，来一下」。", "大周")
    await receive(23212, "10002", "问候大家。", group=True, intake_only=True)
    assert nickname() == []
    group_use(23213, "10004", "大A , 今天带展签吗？", "大A", anchor=23209 if quoted else None, quote="大A")
    group_use(23214, "10006", "大A， 前台有展签。", "大A", anchor=23209 if quoted else None, quote="大A")
    await receive(23215, "10002", "在群里怎么叫我？", group=True, intake_only=True)
    assert nickname() == ["大A"] and "小a" not in json.dumps(captured[-1], ensure_ascii=False)
    assert all(
        text not in json.dumps(captured[-1], ensure_ascii=False) for text in ("今天带展签", "前台有展签")
    )
    with store.db() as db:
        records = [
            events.get(store, r[0])["event"] for r in db.execute("SELECT id FROM core_events WHERE deleted=0")
        ]
    for ev in records:
        if ev["text"].startswith("大A"):
            assert store.state("merged-consumed:" + ev["id"])["coverage"] == "omitted"
    # A bare vocative can refer to an already identified member; it is not a new witness.
    bare_pin = group_use(23217, "10004", "大A , 还有两张票。", "大A", addressed=None)
    from companion_core import privacy

    with store.db() as db:
        bare = db.execute("SELECT * FROM privacy_slices WHERE id=?", (bare_pin[0],)).fetchone()
        material = privacy.unpack(store, bare)
        assert (
            material["address_subject"] == ActorRef("qq", "10002", "10001").key
            and len(material["address_pins"]) == 2
        )
    await receive(23216, "10002", "我带谱架。", group=True, intake_only=True)
    for _ in range(2):
        await scheduler._step("qq")
    delivered = [(s.target_id, t) for s, t in env.provider.sent]
    with store.db() as db:
        diagnostic = [
            (
                r["status"],
                role_matters.unpack(store, r).get("last_result"),
                role_matters.unpack(store, r).get("failures"),
            )
            for r in db.execute("SELECT * FROM role_matters")
        ]
    assert ("10004", "大A带谱架。") in delivered and ("10008", "一位朋友带谱架。") in delivered, (
        diagnostic,
        [s for s, _ in captured],
    )
    for stage, packet in captured:
        if stage == "relay":
            assert all(
                v not in json.dumps(packet, ensure_ascii=False) for v in ("小a", "今天带展签", "前台有展签")
            )
    await receive(23218, "10006", "大A, 下周一起去吗？", group=True, intake_only=True)
    assert incoming_text(captured[-1][1]) == "大A, 下周一起去吗？"
    assert nickname() == ["大A"]
    group_use(23220, "10004", "A队，帮忙核一下。", "A队")
    await receive(23221, "10002", "新称呼一致了吗？", group=True, intake_only=True)
    assert nickname() == []
    pin = group_use(23222, "10006", "A队，清单放桌上了。", "A队")
    await receive(23223, "10002", "再问一次。", group=True, intake_only=True)
    assert nickname() == ["A队"]
    result(api, "privacy.correct", {"id": pin[0], "expected": pin[1], "level": "private"})
    await receive(23224, "10002", "收紧后呢？", group=True, intake_only=True)
    assert nickname() == []
    # A shared spelling alone cannot identify another member; an ambiguous audience gets no label.
    group_use(23225, "10006", "A队，今天又见面了。", "A队")
    group_use(23226, "10004", "A队，先开个会。", "A队", addressed="10008")
    await receive(23227, "10002", "这群有谁同名？", group=True, intake_only=True)
    assert nickname() == []
    group_use(23230, "10002", "在这个群里请叫我青A。", "青A", addressed=None, evidence="self", quote="青A")
    await receive(23231, "10002", "我到了。", group=True, intake_only=True)
    assert nickname() == ["青A"]
    cfg = {
        **context_workspace.DEFAULT,
        "disabled": [x for x in context_workspace.DEFAULT["order"] if x != "reply"],
    }
    apply(api, save(api, cfg), "initial")
    with store.db() as db:
        row = db.execute("SELECT anchor FROM matter_contacts WHERE id=?", (ids["10002"],)).fetchone()
        target = Event.from_dict(events.get(store, row[0])["event"])
    assert matter_speakers.resolve(store, target, [role_matters.contact_id(target)]) == ({}, [])
    await receive(23228, "10002", "大家在吗？", group=True, intake_only=True)
    assert captured[-1][0] == "minimal"
    assert all(
        label not in json.dumps(captured[-1], ensure_ascii=False) for label in ("小a", "大A", "A队", "青A")
    )
    record_property("packets", json.dumps(captured, ensure_ascii=False))


@pytest.mark.asyncio
async def test_group_address_options_at_normal_model_and_delivery_boundaries(env, record_property):
    from companion_core.errors import AssistantError

    scheduler, receive = await setup_pair(env, ("10004", "10006", "10008"))
    group_settings(env, True, True)
    store, base = env.store, env.core.clock()
    relationship(env, ActorRef("qq", "10002", "10001"), 85)
    api = manager(store, lambda: env.core.clock().timestamp())
    directory = {**IDENTITY, "friends": {**IDENTITY["friends"],
                 **{uid: "u_peer_" + uid for uid in ("10004", "10006", "10008")}}}
    review = partial(reviewed_group_use, env, directory, base)
    original = env.model.generate
    packets, contacts = [], {}
    options = [{"name": "小A", "usage": "本人在该群认可的称呼"},
               {"name": "大A", "usage": "多位群友在该群实际使用的称呼"}]

    async def model(prompt, ctx, schema, *args, **kwargs):
        if current_stage() == "reply.compose":
            speaker = ctx["matter_material"][0]["speaker"]
            packets.append(("compose", ctx))
            return {"send": True, "text": "大A会带画架。" if isinstance(speaker, dict) else "有人会带画架。"}
        if "current" in ctx:
            return {"facts": []}
        result = await original(prompt, ctx, schema, *args, **kwargs)
        if "event" in ctx:
            packets.append(("incoming", ctx))
            result["action"] = None
            text = incoming_text(ctx)
            if text == "私聊请叫我小a。":
                result["fact_updates"] = [update(text, "小a")]
            if text == "画架我带。":
                result.update(action={"capability": "message.reply", "arguments": {"targets": [
                    {"recipient": contacts[peer], "move": "statement", "focus": [0]} for peer in ("10004", "10008")]}},
                    matter_material=[text], continuation={"next": "end", "wake_at": None})
            if text == "我回来了。":
                result["action"] = {"capability": "message.reply", "arguments": {"text": "小A，欢迎回来。"}}
        return result

    env.model.generate = model
    for seq, uid in enumerate(("10002", "10004", "10006", "10008"), start=23200):
        await receive(seq, uid, "私聊请叫我小a。" if uid == "10002" else "我在。", intake_only=True)
    with store.db() as db:
        for row in db.execute("SELECT id,anchor FROM matter_contacts"):
            actor = Event.from_dict(events.get(store, row["anchor"])["event"]).actor
            contacts[actor.user_id] = row["id"]
    review(23210, "10004", "大A, 展签在我这儿。", "大A", quote="大A")
    review(23211, "10006", "大A，等你回来。", "大A", quote="大A")
    self_pin = review(23212, "10002", "在这个群里你也可以叫我小A。", "小A",
                      addressed=None, evidence="self", quote="小A")
    start = len(packets)
    await receive(23213, "10002", "我回来了。", group=True, intake_only=True)
    assert len(packets) == start + 1
    group_row, = [r for r in packets[-1][1]["person_profile"]["group_names"] if r["actor"]["user_id"] == "10002"]
    assert group_row == {"actor": ActorRef("qq", "10002", "10001").as_dict(), "address_options": options}
    assert (env.provider.sent[-1][0].target_id, env.provider.sent[-1][1]) == ("10003", "小A，欢迎回来。")
    # An already identified bare vocative can use either alias; it cannot become a new independent vote.
    for ix, name in enumerate(("大A", "小A"), start=23214):
        pin = review(ix, "10004", name + "，帮我看一下。", name, addressed=None, quote=name)
        with store.db() as db:
            row = db.execute("SELECT * FROM privacy_slices WHERE id=?", (pin[0],)).fetchone()
            from companion_core import privacy
            assert privacy.unpack(store, row)["address_pins"]
    await receive(23216, "10002", "画架我带。", group=True, intake_only=True)
    env.core.stop()
    await env.module.close()
    env.core.start()
    for _ in range(2):
        await scheduler._step("qq")
    stages = [ctx for stage, ctx in packets if stage == "compose"]
    assert len(stages) == 2
    friend, outsider = stages
    assert friend["matter_material"][0]["speaker"] == {"address_options": options}
    assert outsider["matter_material"][0]["speaker"].startswith("contact-")
    assert all(ctx["matter_material"][0]["text"] == "画架我带。" for ctx in stages)
    assert all(label not in json.dumps(outsider, ensure_ascii=False) for label in ("小a", "小A", "大A"))
    assert all(label not in json.dumps(friend, ensure_ascii=False) for label in ("小a", "展签在我这儿"))
    assert [(s.target_id, text) for s, text in env.provider.sent[-2:]] == [
        ("10004", "大A会带画架。"), ("10008", "有人会带画架。")]
    with store.db() as db:
        body = role_matters.unpack(store, db.execute("SELECT * FROM role_matters").fetchone())
    sent = body["prompts"][contacts["10004"]]
    target = Event.from_dict(events.get(store, sent["source"])["event"])
    assert role_matters.scoped_text(store, target, sent) == "大A会带画架。"
    speaker = body["sources"][0]["contact"]
    _, pins, check = matter_speakers.projection(store, target, [{"speaker": speaker}])
    assert len(pins) == 3
    result(api, "privacy.correct", {"id": self_pin[0], "expected": self_pin[1], "level": "private"})
    with pytest.raises(AssistantError, match="变化"):
        check()
    assert role_matters.scoped_text(store, target, sent) == ""
    assert matter_speakers.resolve(store, target, [speaker])[0] == {speaker: "大A"}
    group = Event.from_dict(events.get(store, body["sources"][0]["event"])["event"])
    only_here = "只在群里可以叫我小A。"
    scoped = review(23217, "10002", only_here, "小A", addressed=None, evidence="self", quote="小A")
    assert matter_speakers.resolve(store, group, [speaker])[0][speaker] == {"address_options": options}
    assert matter_speakers.resolve(store, target, [speaker])[0] == {speaker: "大A"}
    with store.db() as db:
        source_ref = db.execute("SELECT resource FROM privacy_slices WHERE id=?", (scoped[0],)).fetchone()[0]
    source = Event.from_dict(events.get(store, source_ref[6:])["event"])
    from companion_core.address_names import local_passage
    assert local_passage(store, source, target, only_here)
    assert not privacy.project(store, target, [source_ref])[0]
    assert privacy.project(store, group, [source_ref])[0]
    review(23218, "10002", "在群里以后改叫我竹青。", "竹青", addressed=None, evidence="self", quote="竹青")
    distinct = matter_speakers.resolve(store, group, [speaker])[0][speaker]["address_options"]
    assert [item["name"] for item in distinct] == ["竹青", "大A"]
    review(23219, "10002", "在群里也可以叫我大A。", "大A", addressed=None, evidence="self", quote="大A")
    assert matter_speakers.resolve(store, target, [speaker])[0] == {speaker: "大A"}
    review(23220, "10002", "在群里以后改叫我小禾。", "小禾", addressed=None, evidence="self", quote="小禾")
    assert matter_speakers.resolve(store, target, [speaker])[0] == {speaker: "小禾"}
    review(23221, "10002", "在群里只叫我青禾。", "青禾", addressed=None, evidence="self", quote="青禾")
    assert matter_speakers.resolve(store, target, [speaker])[0] == {speaker: "青禾"}
    review(23222, "10002", "在群里可以叫我青禾。", "青禾", addressed=None, evidence="self", quote="青禾")
    assert matter_speakers.resolve(store, group, [speaker])[0] == {speaker: "青禾"}
    record_property("group_and_recipient_packets", json.dumps([group_row, *stages], ensure_ascii=False))


@pytest.mark.asyncio
async def test_indexed_public_intro_survives_ordinary_history(env):
    from tests_postgres.test_windows_fragment_review import source

    _, receive = await setup_pair(env)
    store = env.store
    original = env.model.generate
    text = "大家平时叫我纸舟。"

    async def model(prompt, ctx, schema, *args, **kwargs):
        out = await original(prompt, ctx, schema, *args, **kwargs)
        if "event" in ctx:
            out["action"] = None
            if incoming_text(ctx) == text:
                out["fact_updates"] = [update(text, "纸舟")]
        return out

    env.model.generate = model
    await receive(23501, "10002", text, intake_only=True)
    await receive(23502, "10004", "在这里。", intake_only=True)

    def review(ev):
        key = "event/" + events.ingest(store, ev)["id"]
        with store.db() as db:
            job = db.execute("SELECT * FROM privacy_jobs WHERE resource=?", (key,)).fetchone()
            privacy_review.store_facts(
                store,
                db,
                job,
                0,
                ev.text,
                {"facts": [answer(ev.text, ev.text, "ordinary", "social", "general")]},
                ev,
                GovernanceRepository(store).policy(key),
                [],
            )
            db.execute("UPDATE privacy_jobs SET complete=1 WHERE resource=?", (key,))
            return tuple(
                db.execute("SELECT id,version FROM privacy_slices WHERE resource=?", (key,)).fetchone()
            )

    with store.db() as db:
        contacts = [
            Event.from_dict(events.get(store, r[0])["event"])
            for r in db.execute("SELECT anchor FROM matter_contacts")
        ]
        assert (
            db.execute(
                "SELECT count(*) FROM personal_fact_index WHERE attribute='preferred_name'"
            ).fetchone()[0]
            == 1
        )
    own = next(e for e in contacts if e.text == text)
    target = next(e for e in contacts if e.text != text)
    pin = review(own)
    for i in range(105):
        review(
            source(
                f"我整理了第{i}页笔记。",
                "10002",
                "10002",
                23600 + i,
                env.core.clock() + timedelta(seconds=i),
                "private",
            )
        )
    speaker = role_matters.contact_id(own)
    assert matter_speakers.resolve(store, target, [speaker])[0] == {speaker: "纸舟"}
    api = manager(store, lambda: env.core.clock().timestamp())
    result(api, "privacy.correct", {"id": pin[0], "expected": pin[1], "level": "private"})
    assert matter_speakers.resolve(store, target, [speaker]) == ({}, [])


@pytest.mark.asyncio
async def test_group_history_narrowed_during_generation_prevents_delivery(env):
    from companion_core.errors import AssistantError

    _, receive = await setup_pair(env)
    base = env.core.clock()
    raw = incoming(23900, group=True, text="大A，暂存的展架在这里。")
    raw.update(peerUid="10003", senderUid=IDENTITY["friends"]["10002"], msgTime=str(int(base.timestamp())))
    env.module.accept_native(raw, identity=IDENTITY)
    with env.store.db() as db:
        source = Event.from_dict(
            events.get(env.store, db.execute("SELECT id FROM core_events").fetchone()[0])["event"]
        )
    original = env.model.generate
    sent_to_model = []

    async def model(prompt, ctx, schema, *args, **kwargs):
        value = await original(prompt, ctx, schema, *args, **kwargs)
        if "event" in ctx:
            assert any(source.text in u["text"] for u in ctx["backlog"]["units"])
            sent_to_model.append(source.text)
            key = "event/" + source.id
            with env.store.db() as db:
                job = db.execute("SELECT * FROM privacy_jobs WHERE resource=?", (key,)).fetchone()
                privacy_review.store_facts(
                    env.store,
                    db,
                    job,
                    0,
                    source.text,
                    {"facts": []},
                    source,
                    GovernanceRepository(env.store).policy(key),
                    [],
                )
                db.execute("UPDATE privacy_jobs SET complete=1 WHERE resource=?", (key,))
        return value

    env.model.generate = model
    env.core.clock = lambda: base + timedelta(seconds=1)
    with pytest.raises(AssistantError) as exc:
        await receive(23901, "10002", "展架准备好了吗？", group=True, intake_only=True)
    assert exc.value.code == "context_changed" and sent_to_model == [source.text]
    assert env.provider.sent == []
