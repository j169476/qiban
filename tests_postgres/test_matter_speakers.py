"""Author labels cross a conversation boundary only on a live, unambiguous recipient projection."""
import json
from datetime import timedelta

import pytest

from companion_core import context_workspace, events, privacy_review, role_matters
from companion_core.contracts import Event
from companion_core.governance import GovernanceRepository
from companion_core.observability import current_stage
from companion_core.reply_authorization import ReplyAuthorizations, ReplyScope
from tests_postgres.test_desktop_reply_quota import result
from tests_postgres.test_desktop_workspace import apply, save
from tests_postgres.test_qq_module import env as env
from tests_postgres.test_windows_fragment_review import answer, source
from tests_postgres.test_windows_role_matters import setup_pair
from tests_postgres.test_windows_role_tools import manager


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["ordinary", "split", "anonymous", "missing", "homonym", "relayed",
                                  "correction", "during", "quote", "layers_off", "many_typed", "legacy_overflow"])
async def test_recipient_attribution(env, case, record_property):
    scheduler, receive = await setup_pair(env, ("10004", "10006"))
    store = env.store
    api = manager(store, lambda: env.core.clock().timestamp())
    if case in {"split", "layers_off"}:
        cfg = {**context_workspace.DEFAULT, "templates": {"purpose": "我先单独写下来意。"}}
        if case == "layers_off":
            cfg["disabled"] = ["relations", "polish"]
        apply(api, save(api, cfg), "initial")
    intro = "大家平时叫我纸舟。"
    raw = "青柚说「我会带琴」，我会自带谱架。" if case == "quote" else "我会自带谱架。"
    if case == "anonymous":
        raw += "问的时候别提是我托的。"
    old = env.model.generate
    role_packets = []
    name_pin = None
    addresses = {}

    def narrow():
        result(api, "privacy.correct", {"id": name_pin[0], "expected": name_pin[1], "level": "private"})

    async def model(prompt, ctx, schema, *args, **kwargs):
        stage = current_stage()
        if stage in {"reply.compose", "reply.purpose", "reply.draft"}:
            role_packets.append((stage, ctx))
            if stage == "reply.purpose":
                return {"purpose": "我准备说清携带安排。"}
            if case == "during":
                narrow()
            return {"send": True, "text": "收到携带安排。"}
        if "current" in ctx:
            return {"facts": []}
        value = await old(prompt, ctx, schema, *args, **kwargs)
        if "role_activity" in ctx:
            value["action"] = None
            if raw in str(ctx.get("backlog")) + str(ctx.get("event")):
                assert addresses["10006"].startswith("contact-")
                value.update(action={"capability": "message.reply", "arguments": {"targets": [
                    {"recipient": addresses["10006"], "move": "statement", "focus": [0]}]}},
                    matter_material=[raw], continuation={"next": "wait", "wake_at": None})
        return {k: v for k, v in value.items() if k in schema.get("properties", {})}

    env.model.generate = model
    async def seed(seq, uid, text, publish):
        await receive(seq, uid, text, intake_only=True)
        with store.db() as db:
            for contact in db.execute("SELECT id,anchor FROM matter_contacts"):
                ev = Event.from_dict(events.get(store, contact["anchor"])["event"])
                addresses[ev.actor.user_id] = contact["id"]
                if publish and (ev.actor.user_id, ev.text) == (uid, text):
                    key = "event/" + ev.id
                    job = db.execute("SELECT * FROM privacy_jobs WHERE resource=?", (key,)).fetchone()
                    privacy_review.store_facts(store, db, job, 0, text,
                        {"facts": [answer(text, text, "ordinary", "social", "general")]},
                        ev, GovernanceRepository(store).policy(key), [])
                    db.execute("UPDATE privacy_jobs SET complete=1 WHERE resource=?", (key,))
                    pin = tuple(db.execute("SELECT id,version FROM privacy_slices WHERE resource=?", (key,)).fetchone())
            return pin if publish else None

    name_pin = await seed(21500, "10002", "他转述：「大家平时叫我纸舟。」" if case == "relayed" else intro,
                          case != "missing")
    await seed(21501, "10004", intro if case == "homonym" else "我在排练。", case == "homonym")
    await seed(21502, "10006", "大家平时叫我鹊桥。", True)
    if case in {"many_typed", "legacy_overflow"}:
        def review(ev, fact):
            key = "event/" + events.ingest(store, ev)["id"]
            with store.db() as db:
                job = db.execute("SELECT * FROM privacy_jobs WHERE resource=?", (key,)).fetchone()
                privacy_review.store_facts(store, db, job, 0, ev.text, {"facts": [fact]},
                                           ev, GovernanceRepository(store).policy(key), [])
                db.execute("UPDATE privacy_jobs SET complete=1 WHERE resource=?", (key,))

        now = env.core.clock() - timedelta(days=3)
        if case == "many_typed":
            ReplyAuthorizations(store).update(ReplyScope("qq", "10001", "group", "20003"), enabled=True,
                                              expected_version=None, actor="synthetic")
            for ix, room in enumerate(("10003", "20003")):
                member = source("平时叫我小青", "10002", room, 21600 + ix, now + timedelta(days=ix))
                review(member, answer(member.text, "小青", "name", "private", "self", "speaker"))
                peer = source("小青，早。", "10004", room, 21602 + ix, now + timedelta(days=ix))
                review(peer, answer(peer.text, "小青", "name", "circle", "natural", "other"))
        for ix in range(105):
            ev = source(f"今天整理第{ix}张节目单。", "10002", "10002", 21700+ix, now + timedelta(days=2, seconds=ix),
                        "private")
            review(ev, answer(ev.text, ev.text, "ordinary", "social", "general"))
    if case == "correction":
        narrow()
    await receive(21503, "10002", raw, intake_only=True)
    env.core.stop()
    await env.module.close()
    env.core.start()
    await scheduler._step("qq")
    assert [stage for stage, _ in role_packets] == (
        ["reply.purpose", "reply.draft"] if case in {"split", "layers_off"} else ["reply.compose"])
    visible = case in {"ordinary", "split", "during", "quote", "anonymous"}
    for _, ctx in role_packets:
        assert ctx["recipient"]["id"] == addresses["10006"]
        row, = ctx["matter_material"]
        assert row["text"] == raw and row["said_at"]
        expected = "小青" if case == "many_typed" else "纸舟" if visible else addresses["10002"]
        assert row["speaker"] == expected
        assert "speaker_label" not in row
    assert [s.target_id for s, _ in env.provider.sent] == ([] if case == "during" else ["10006"])
    with store.db() as db:
        entry = db.execute("SELECT * FROM role_matters").fetchone()
        body = role_matters.unpack(store, entry)
        assert body["sources"][0]["contact"] == addresses["10002"]
        assert db.execute("SELECT count(*) FROM core_actions").fetchone()[0] == len(env.provider.sent)
        if case == "ordinary":
            sent = body["prompts"][addresses["10006"]]
            target = Event.from_dict(events.get(store, sent["source"])["event"])
            assert role_matters.scoped_text(store, target, sent) == "收到携带安排。"
            narrow()
            assert role_matters.scoped_text(store, target, sent) == ""
    record_property("recipient_packets", json.dumps(role_packets, ensure_ascii=False))
