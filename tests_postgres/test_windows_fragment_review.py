"""Synthetic material enters the same event store, review worker and recipient projections as desktop."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from companion_core import events, privacy, privacy_review
from companion_core.contracts import ActorRef, Event
from companion_core.reply_authorization import ReplyAuthorizations, ReplyScope
from qiban.desktop_scheduler import DesktopScheduler
from qiban.desktop_tasks import TaskBarrier
from tests_postgres.test_qq_module import env as env
from tests_postgres.test_qq_module import handle, incoming

pytestmark = pytest.mark.asyncio


def source(text, who, room, seq, time, visibility="group", addressed=()):
    return Event(
        "qq",
        "10001",
        str(seq),
        ActorRef("qq", who, "10001"),
        visibility + ":" + room,
        time.isoformat(),
        text,
        visibility,
        metadata={
            "qq": {"target_id": room, "addressed_members": list(addressed), "identity_quality": "verified"}
        },
    )


def answer(quote, value, category, level, evidence, subject="none", **extra):
    return (
        dict(
            quote=quote,
            value=value,
            category=category,
            level=level,
            evidence=evidence,
            subject=subject,
            until=None,
        )
        | extra
    )


async def reviewed(env, ev, facts):
    ref = events.ingest(env.store, ev)
    key = "event/" + ref["id"]

    async def classify(prompt, material, schema, *args, **kwargs):
        assert material["current"] == privacy.mask(ev.text)
        assert "sk-testCredential12345678" not in str(material)
        return {"facts": facts}

    env.model.generate = classify
    await privacy_review.tick(env.core)
    with env.store.db() as db:
        assert db.execute("SELECT complete FROM privacy_jobs WHERE resource=?", (key,)).fetchone()[0]
    return key


async def test_invited_house_shop_itinerary_credential_and_later_correction(env):
    now = datetime.now(timezone.utc)
    a, b, c = "10002", "10004", "10005"
    room = "10003"

    def dm(who, topic):
        return source(topic, who, who, topic + who, now, "private")

    ab = ActorRef("qq", b, "10001")
    ev = source("春和棋馆在春和路18号。周五我要去那里。密码=sk-testCredential12345678", a, room, 1, now)
    venue = answer("春和棋馆在春和路18号", "春和路18号", "venue", "social", "venue")
    itinerary = answer("周五我要去那里", "周五", "itinerary", "private", "self", "speaker")
    too_broad = answer("春和棋馆在春和路18号。周五我要去那里", "", "ordinary", "social", "general")
    key = await reviewed(env, ev, [venue, itinerary, too_broad])
    values, pins = privacy.project(env.store, dm(b, "棋馆在哪里"), [key])
    assert [r["text"] for r in values] == ["春和路18号"]
    public = Event(
        "bilibili",
        "123",
        "p",
        ActorRef("bilibili", "333"),
        "comment:x",
        now.isoformat(),
        "棋馆在哪里",
        "public",
    )
    assert privacy.project(env.store, public, [key]) == ([], [])
    home = source("纠正一下，春和路18号其实是我家", a, room, 2, now + timedelta(seconds=1))
    await reviewed(env, home, [answer(home.text, "春和路18号", "home", "private", "self", "speaker")])
    assert not privacy.project(env.store, dm(b, "棋馆在哪里"), [key])[0]
    from companion_core.errors import AssistantError

    with pytest.raises(AssistantError):
        privacy.check_projection(env.store, dm(b, "棋馆在哪里"), pins)
    for seq, person in enumerate((b, c), 3):
        await reviewed(env, source("你好", person, room, seq, now), [])
    invitation = "周六桌游邀请你来春和路18号"
    ev = source(invitation, a, room, 7, now, addressed=[ab.key])
    fact = answer(
        invitation,
        "春和路18号",
        "meeting",
        "circle",
        "invitation",
        occasion="周六桌游",
        until=(now + timedelta(days=1)).isoformat(),
    )
    invited = await reviewed(env, ev, [fact])
    assert privacy.project(env.store, dm(b, "周六桌游在哪"), [invited])[0]
    for target in (
        dm(c, "周六桌游在哪"),
        dm(b, "下周围棋赛在哪"),
        source("周六桌游在哪", c, room, 9, now),
        public,
    ):
        assert not privacy.project(env.store, target, [invited])[0]
    expired = source(invitation, a, room, 8, now, addressed=[ab.key])
    key = await reviewed(env, expired, [{**fact, "until": (now - timedelta(seconds=1)).isoformat()}])
    assert not privacy.project(env.store, dm(b, "周六桌游在哪"), [key])[0]


async def test_natural_names_across_distinct_circles_and_forwarding(env):
    now = datetime.now(timezone.utc)
    auth = ReplyAuthorizations(env.store)
    auth.update(
        ReplyScope("qq", "10001", "group", "20003"), enabled=True, expected_version=None, actor="fixture"
    )
    outsider = source("你好", "10009", "10009", 900, now, "private")
    for ix, room in enumerate(["10003", "20003"]):
        base = now + timedelta(days=ix)
        intro = source("平时叫我小青", "10002", room, 20 + ix, base)
        key = await reviewed(env, intro, [answer(intro.text, "小青", "name", "private", "self", "speaker")])
        copy = source("转发：平时叫我小青", "10008", room, 40 + ix, base)
        await reviewed(env, copy, [answer("平时叫我小青", "小青", "name", "social", "self", "speaker")])
        assert not privacy.project(env.store, outsider, [key])[0]
        natural = source("小青，该你落子了", "10004" if ix == 0 else "10006", room, 30 + ix, base)
        await reviewed(env, natural, [answer(natural.text, "小青", "name", "circle", "natural", "other")])
        if ix == 0:
            assert not privacy.project(env.store, outsider, [key])[0]
    assert [r["text"] for r in privacy.project(env.store, outsider, [key])[0]] == ["小青"]


async def test_edited_source_invalidates_saved_summary_and_recipient_pins(env):
    from companion_core.errors import AssistantError
    from companion_core.governance import GovernedContext
    from tests_postgres.test_desktop_reply_quota import result
    from tests_postgres.test_windows_role_tools import manager

    now = datetime.now(timezone.utc)
    first = source("公开活动周六开门", "10002", "10002", 710, now, "private")
    other = source("请记下本次答复", "10004", "10004", 711, now, "private")
    auth = ReplyAuthorizations(env.store)
    auth.update(
        ReplyScope("qq", "10001", "private", "10004"), enabled=True, expected_version=None, actor="fixture"
    )
    key = await reviewed(env, first, [answer(first.text, "周六", "ordinary", "social", "general")])
    events.ingest(env.store, other)
    values, pins = privacy.project(env.store, other, [key])
    assert [v["text"] for v in values] == [first.text]
    governed = GovernedContext(env.store, other)
    governed.classify_event()
    governed.fragment_pins.extend(pins)
    governed.freeze()
    doc = {
        "schema_version": 1,
        "id": "derived",
        "kind": "experience",
        "content": first.text,
        "confidence": "observed",
        "locked": False,
        "tags": [],
        "source": {"type": "interaction", "reference": other.id, "recorded_at": other.occurred_at},
    }
    env.store.write("memories", doc, None, "fixture", "derived")
    governed.classify_written("memories", "derived", personal=True)
    assert privacy.raw_allowed(env.store, governed.request, "memories/derived")
    api = manager(env.store, lambda: now.timestamp())
    row = result(api, "privacy.list", {"after": None, "id": pins[0][0]})["items"][0]
    result(api, "privacy.correct", {"id": row["id"], "expected": row["version"], "level": "private"})
    with pytest.raises(AssistantError):
        privacy.check_projection(env.store, other, pins)
    assert not privacy.raw_allowed(env.store, governed.request, "memories/derived")
    assert not any(entry["data"]["id"] == "derived" for entry in governed.memory(first.text)["records"])
    edit = source("已改期，只有我知道新时间", "10002", "10002", 710, now, "private")
    events.ingest(env.store, edit)
    assert privacy.project(env.store, other, [key]) == ([], [])


async def test_review_only_claims_jobs_inside_current_account(env):
    from dataclasses import replace

    from companion_core.governance import GovernanceRepository

    now = datetime.now(timezone.utc)
    foreign = Event(
        "bilibili", "304", "foreign", ActorRef("bilibili", "302"), "dm:x", now.isoformat(), "私密异账号文本"
    )
    events.ingest(env.store, foreign)
    # An archive may point at its source through the policy instead of an event reference.
    resource = "memories/foreign-archive"
    env.store.write(
        "memories",
        {
            "schema_version": 1,
            "id": "foreign-archive",
            "kind": "experience",
            "content": "合成资料",
            "source": {"type": "interaction", "reference": "archive", "recorded_at": foreign.occurred_at},
            "confidence": "observed",
            "tags": [],
            "locked": False,
        },
        None,
        "fixture",
        "foreign-archive",
    )
    repo = GovernanceRepository(env.store)
    policy = repo.policy(resource)
    repo.set_policy(
        replace(
            policy,
            version="archive-source",
            classification="public",
            audience="public",
            conversation=foreign.thread,
        ),
        policy.version,
        "fixture",
    )
    await privacy_review.tick(env.core)
    with env.store.db() as db:
        for key in (resource, "event/" + foreign.id):
            assert tuple(
                db.execute(
                    "SELECT cursor_pos,due,complete FROM privacy_jobs WHERE resource=?", (key,)
                ).fetchone()
            ) == (0, 0, 0)


async def test_turn_review_reads_authored_fields_and_keeps_source_versions(env, record_property):
    import json

    from companion_core.errors import AssistantError
    from companion_core.governance import GovernedContext
    from tests_postgres.test_desktop_reply_quota import result
    from tests_postgres.test_windows_role_tools import manager

    now = env.core.clock()
    literal_id = "event-" + "4" * 40
    materials = []

    async def classify(prompt, material, schema, *args, **kwargs):
        materials.append(material)
        return {"facts": [answer(material["current"], "", "ordinary", "social", "general")]}

    env.model.generate = classify
    store = env.store
    private = source(literal_id, "10002", "10002", 501, now, "private")
    group = source(literal_id, "10002", "10003", 502, now)

    def archive(ev):
        events.ingest(store, ev)
        env.core.record_user_turn(ev, GovernedContext(store, ev))
        with store.db() as db:
            return db.execute("SELECT derived FROM source_dependencies WHERE source=? "
                              "AND derived LIKE 'conversation_turns/%'", ("event/" + ev.id,)).fetchone()[0]

    async def process(key):
        # Schedule this document next so the assertion measures just its own review.
        with store.db() as db:
            db.execute("UPDATE privacy_jobs SET due=CASE WHEN resource=? THEN 0 ELSE ? END",
                       (key, now.timestamp() + 3600))
        await privacy_review.tick(env.core)

    keys = [archive(private), archive(group)]
    for ev, key in zip((private, group), keys):
        assert privacy.source(store, key)[0] == ev.text
        await process("event/" + ev.id)
        await process(key)
        with store.db() as db:
            assert db.execute("SELECT complete FROM privacy_jobs WHERE resource=?", (key,)).fetchone()[0]
    assert materials == [{"current": literal_id, "previous": []}] * 4

    def turn_slice(key):
        with store.db() as db:
            return db.execute("SELECT * FROM privacy_slices WHERE resource=?", (key,)).fetchone()

    personal, shared = (turn_slice(key) for key in keys)
    assert personal["id"] != shared["id"]
    assert privacy.unpack(store, personal)["visibility"] == "private"
    assert privacy.unpack(store, shared)["visibility"] == "group"
    api = manager(store, lambda: now.timestamp())
    result(api, "privacy.correct", {"id": personal["id"], "expected": personal["version"], "level": "private"})
    assert turn_slice(keys[0])["level"] == "private" and turn_slice(keys[1])["level"] == "social"
    kind, identifier = keys[0].split("/")
    record = store.read(kind, identifier)
    update = store.write(kind, {**record["data"], "content": "编辑后的原话"}, record["version"], "fixture", identifier)
    assert turn_slice(keys[0]) is None
    assert privacy.source(store, keys[0])[2] == privacy.TURN_TEXT_VERSION + update["version"]
    await process(keys[0])
    assert materials[-1] == {"current": "编辑后的原话", "previous": []}
    with pytest.raises(AssistantError, match="变化"):
        privacy.check_projection(store, private, [(personal["id"], personal["version"])])
    events.forget(store, private.id)
    assert not privacy.project(store, private, [keys[0]])[0]
    before = len(materials)
    with store.db() as db:
        privacy.invalidate(db, keys[0])
    await process(keys[0])
    assert len(materials) == before
    assert turn_slice(keys[1])["version"] == shared["version"]
    record_property("review_inputs", json.dumps(materials, ensure_ascii=False))


async def test_review_upgrade_restarts_old_turn_cursor_and_skips_routing_only(env):
    store = env.store
    ev = source("附件说明", "10002", "10002", 512, env.core.clock(), "private")
    events.ingest(store, ev)
    env.core.record_user_turn(ev, env.core.governed_context(ev))
    item, = store.records("conversation_turns")[0]
    kind, identifier = "conversation_turns", item["data"]["id"]
    resource = kind + "/" + identifier
    edited = store.write(kind, {**item["data"], "content": "", "attachments": [
        {"kind": "link_card", "url": "https://example.invalid/fixture", "title": "", "bvid": ""}
    ]}, item["version"], "fixture", identifier)
    with store.db() as db:
        db.execute("UPDATE privacy_jobs SET source_version=?,cursor_pos=214,complete=1 WHERE resource=?",
                   (edited["version"], resource))
    privacy.repair(store, env.core.clock().timestamp())
    with store.db() as db:
        assert tuple(db.execute("SELECT cursor_pos,complete,source_version FROM privacy_jobs WHERE resource=?",
                                (resource,)).fetchone()) == (0, 0, privacy.TURN_TEXT_VERSION + edited["version"])
        db.execute("UPDATE privacy_jobs SET due=? WHERE resource<>?", (env.core.clock().timestamp() + 3600, resource))

    async def unexpected(*args, **kwargs):
        pytest.fail("routing metadata reached the model")

    env.model.generate = unexpected
    await privacy_review.tick(env.core)
    with store.db() as db:
        assert tuple(db.execute("SELECT cursor_pos,complete FROM privacy_jobs WHERE resource=?",
                                (resource,)).fetchone()) == (0, 1)
        assert not db.execute("SELECT 1 FROM privacy_slices WHERE resource=?", (resource,)).fetchone()
    fields = {**edited["data"], "attachments": [{**edited["data"]["attachments"][0], "title": ev.text}]}
    store.write(kind, fields, edited["version"], "fixture", identifier)
    assert privacy.source(store, resource)[0] == ev.text


async def test_legacy_narrowed_turn_stays_private_when_metadata_changes_its_quote(env):
    from companion_core.governance import GovernanceRepository

    store, now = env.store, env.core.clock()
    ev = source("本周活动周六开始", "10002", "10002", 520, now, "private")
    events.ingest(store, ev)
    env.core.record_user_turn(ev, env.core.governed_context(ev))
    item, = store.records("conversation_turns")[0]
    key = "conversation_turns/" + item["data"]["id"]
    version = item["version"]
    policy = GovernanceRepository(store).policy(key)
    # Snapshot of a completed pre-upgrade job whose manually narrowed quote included metadata.
    old_quote = ev.text + "\nreceived"
    with store.db() as db:
        db.execute("UPDATE privacy_jobs SET source_version=?,cursor_pos=260,complete=1 WHERE resource=?", (version, key))
        privacy_review.store_facts(store, db, {"resource": key, "source_version": version}, 0, old_quote,
                                   {"facts": [answer(old_quote, "", "ordinary", "social", "general")]}, ev, policy, [])
        old = db.execute("SELECT * FROM privacy_slices WHERE resource=?", (key,)).fetchone()
        db.execute("INSERT INTO privacy_corrections VALUES(?,?,?)", (key, old["fingerprint"], "private"))
        db.execute("UPDATE privacy_slices SET status='corrected',level='private' WHERE id=?", (old["id"],))
    assert not privacy.live_source(store, old, privacy.unpack(store, old))
    privacy.repair(store, now.timestamp())
    with store.db() as db:
        assert not db.execute("SELECT id FROM privacy_slices WHERE resource=?", (key,)).fetchone()
        db.execute("UPDATE privacy_jobs SET due=? WHERE resource<>?", (now.timestamp() + 3600, key))
    materials = []

    async def widen(*args, **kwargs):
        materials.append(args[1])
        return {"facts": [answer(ev.text, "", "ordinary", "social", "general")]}

    env.model.generate = widen
    await privacy_review.tick(env.core)
    privacy.repair(store, now.timestamp() + 121)
    await privacy_review.tick(env.core)
    assert materials == [{"current": ev.text, "previous": []}]
    with store.db() as db:
        new = db.execute("SELECT * FROM privacy_slices WHERE resource=?", (key,)).fetchone()
        assert new["fingerprint"] != old["fingerprint"]
        assert (new["status"], new["level"]) == ("corrected", "private")
        assert tuple(db.execute("SELECT source_version,cursor_pos,complete FROM privacy_jobs WHERE resource=?",
                                (key,)).fetchone()) == (privacy.TURN_TEXT_VERSION + version, len(ev.text), 1)


async def test_shared_fact_from_archived_turn_reaches_only_authorized_recipient(env):
    from companion_core.governance import AdminService, GovernedContext
    from tests_postgres.test_provenance import request

    store, now = env.store, env.core.clock()
    alice = source("公开棋会周六九点开始", "10002", "10002", 560, now, "private")
    bob = source("公开棋会几点开始", "10004", "10004", 561, now, "private")
    events.ingest(store, alice)
    origin = GovernedContext(store, alice)
    env.core.record_user_turn(alice, origin)
    turn, = store.records("conversation_turns")[0]
    archive = "conversation_turns/" + turn["data"]["id"]
    root = "event/" + alice.id
    admin = AdminService(store)
    operator = request(admin, administrator=True)
    admin.classify(operator, resource=archive, expected=admin.repository.policy(archive).version,
                   classification="personal", owners=[alice.actor.key], conversation=alice.thread, sources=[root])
    fact = "memories/published-schedule"
    doc = {"schema_version": 1, "id": "published-schedule", "kind": "experience", "content": alice.text,
           "source": {"type": "interaction", "reference": alice.id, "recorded_at": alice.occurred_at},
           "confidence": "observed", "locked": False, "tags": []}
    store.write("memories", doc, None, "fixture", doc["id"])
    origin.classify_written("memories", doc["id"], personal=True, sources=[archive])
    grant = admin.authorize(operator, owner=alice.actor.key, grantee=bob.actor.key, resources=[root, archive, fact])
    with store.db() as db:
        for key in (root, archive, fact):
            job = db.execute("SELECT * FROM privacy_jobs WHERE resource=?", (key,)).fetchone()
            privacy_review.store_facts(store, db, job, 0, alice.text,
                                       {"facts": [answer(alice.text, "", "ordinary", "social", "general")]},
                                       alice, admin.repository.policy(key), [])
            db.execute("UPDATE privacy_jobs SET complete=1 WHERE resource=?", (key,))
    target = GovernedContext(store, bob)
    assert not privacy.raw_allowed(store, target.request, archive)
    assert privacy.raw_allowed(store, target.request, fact)
    public, _ = privacy.project(store, bob, [fact])
    assert len(public) == 1 and public[0]["text"] == alice.text
    assert set(public[0]) == {"text", "source", "category", "said_at"}
    assert all(value not in str(public) for value in (
        alice.id, alice.thread, alice.actor.key, turn["data"]["thread_id"], turn["data"]["message_id"]))
    admin.revoke(operator, grant["id"])
    assert privacy.project(store, bob, [fact]) == ([], [])


async def test_empty_and_authored_growth_review_from_normal_reply(env, record_property):
    import json

    from tests_postgres.test_desktop_reply_quota import result
    from tests_postgres.test_windows_role_tools import manager

    store, now = env.store, env.core.clock()
    await handle(env, incoming(1201, text="棋会散场了"))
    assert len(env.provider.sent) == 1
    saved, = store.records("interaction_growth")[0]
    doc = saved["data"]
    key = "interaction_growth/" + doc["id"]
    inspected = []

    async def inspect(prompt, packet, schema, *args, **kwargs):
        inspected.append(packet)
        return {"facts": [answer(text, "", "ordinary", "social", "general") for text in packet["current"].splitlines()]}

    env.model.generate = inspect
    with store.db() as db:
        db.execute("UPDATE privacy_jobs SET due=? WHERE resource<>?", (now.timestamp() + 3600, key))
    await privacy_review.tick(env.core)
    with store.db() as db:
        assert tuple(db.execute("SELECT source_version,cursor_pos,complete FROM privacy_jobs WHERE resource=?", (key,)).fetchone()) == (
            privacy.GROWTH_TEXT_VERSION + saved["version"], 0, 1)
        assert not db.execute("SELECT 1 FROM privacy_slices WHERE resource=?", (key,)).fetchone()
    assert not inspected
    texts = ["欣慰", "听见了收场时的掌声", "桌游", "耐心", "慢点说", "可以再试", "今天大家都留下帮忙", "有人整理棋盘"]
    state = {**doc["state"], "emotion": {"label": texts[0], "reason": texts[1], "valence": 0.2, "arousal": 0.3,
             "updated_at": now.isoformat(), "account_uid": doc["account"], "event_id": doc["source"]["reference"],
             "day": now.date().isoformat(), "change_today": 0.1},
             "interests": {texts[2]: 0.4}, "traits": [texts[3]], "speech_habits": [texts[4]], "opinions": [texts[5]],
             "reflection": texts[6], "reflection_day": now.date().isoformat(),
             "pending_experiences": [{"content": texts[7], "event_id": doc["source"]["reference"], "excerpt": False}]}
    changed = store.write("interaction_growth", {**doc, "state": state}, saved["version"], "fixture", doc["id"])
    await privacy_review.tick(env.core)
    assert inspected == [{"current": "\n".join(texts), "previous": []}]
    with store.db() as db:
        job = db.execute("SELECT complete,source_version FROM privacy_jobs WHERE resource=?", (key,)).fetchone()
        assert tuple(job) == (1, privacy.GROWTH_TEXT_VERSION + changed["version"])
        item = next(r for r in db.execute("SELECT * FROM privacy_slices WHERE resource=?", (key,))
                    if privacy.unpack(store, r)["text"] == texts[1])
    api = manager(store, lambda: now.timestamp())
    result(api, "privacy.correct", {"id": item["id"], "expected": item["version"], "level": "private"})
    for elapsed in (61, 123):
        privacy.repair(store, now.timestamp() + elapsed)
        await privacy_review.tick(env.core)
    assert len(inspected) == 1
    with store.db() as db:
        assert tuple(db.execute("SELECT status,level FROM privacy_slices WHERE id=?", (item["id"],)).fetchone()) == (
            "corrected", "private")
    events.forget(store, doc["source"]["reference"])
    with store.db() as db:
        privacy.invalidate(db, key)
    await privacy_review.tick(env.core)
    assert len(inspected) == 1 and len(env.provider.sent) == 1
    record_property("growth_review_inputs", json.dumps(inspected, ensure_ascii=False))


@pytest.mark.parametrize("shared_worker", [False, True])
async def test_slow_review_does_not_hold_platform_intake(env, shared_worker):
    await handle(env, incoming(1100, text="我要参加一场合成活动"))
    tasks = TaskBarrier()
    runtime = SimpleNamespace(store=env.store, cores={"qq": env.core}, tasks=tasks)
    scheduler = DesktopScheduler(runtime, tick=0.01)
    started = asyncio.Event()
    replied = asyncio.Event()
    release = asyncio.Event()
    original = env.model.generate
    capacity = asyncio.Semaphore(1)
    if shared_worker:
        env.model.capacity = capacity

    async def run(prompt, context, schema, *args, **kw):
        if "current" in context:
            if shared_worker:
                async with capacity:
                    started.set()
                    await release.wait()
            else:
                started.set()
                await release.wait()
            return {"facts": []}
        replied.set()
        if shared_worker:
            async with capacity:
                return await original(prompt, context, schema, *args, **kw)
        return await original(prompt, context, schema, *args, **kw)

    env.model.generate = run
    work = asyncio.create_task(scheduler._privacy_work())
    try:
        await asyncio.wait_for(started.wait(), 5)
        env.module.accept(incoming(1101, text="第二条合成问题"))
        await asyncio.wait_for(scheduler._step("qq"), 5)
        assert replied.is_set() and len(env.provider.sent) == 2
        assert not release.is_set()
    finally:
        release.set()
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)
    assert scheduler.review_job is None
