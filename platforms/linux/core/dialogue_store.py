"""Dedicated local fixture transport, counters and encrypted Companion store."""

import hashlib
import json
import secrets
import uuid
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from companion_core import events, role_matters
from companion_core.contracts import ActorRef, Capability, Event, stable_key
from companion_core.postgres import PostgresStore
from companion_core.reply_authorization import ReplyAuthorizations, ReplyScope
from companion_core.schema import obj
from companion_core.storage import atomic_write

OPTIONS = {"host": "/run/postgresql", "dbname": "qiban_synthetic", "user": "qiban", "connect_timeout": 3}
ROOT = Path("/var/lib/qiban/core")
SCOPE = ReplyScope("qq", "synthetic-account", "private", "synthetic-peer")
TARGETS = (SCOPE.target_id, "synthetic-blue", "synthetic-green", "synthetic-guest")
GROUPS = ("synthetic-room", "synthetic-other-room")
ROUTE = "请问蓝组今晚排练在哪间屋，并告诉绿组：纸舟今晚会自带谱架。"
REPLY = "已收到合成会话里的登记请求。"
POLISHED_REPLY = "收到，已经帮你登记了。"
TRACE_MESSAGE = "刚才有人问「你周五回成都？」我还没定。"
PREVIEW_REPLY = "周五还没有定下来。"
PREVIEW_POLISHED = "知道了，你周五回不回成都还没定。"
RUN_KEY = "core-run:linux-synthetic"


def reply_capability():
    return Capability(
        "message.reply", "回复本地合成会话", obj({"text": {"type": "string", "maxLength": 300}})
    )


def connection():
    return psycopg.connect(**OPTIONS, row_factory=dict_row)


def open_store(*, provision=False):
    key_path = ROOT / "ledger.key"
    if provision:
        ROOT.mkdir(mode=0o700, exist_ok=True)
        with connection() as db:
            existing = db.execute("SELECT to_regclass('schema_migrations') AS name").fetchone()["name"]
        if not key_path.exists() and existing is None:
            atomic_write(key_path, secrets.token_bytes(32))
    store = PostgresStore(ROOT, OPTIONS, key_path.read_bytes())
    if provision:
        store.migrate()
        if not store.initialize()["ok"]:
            raise RuntimeError("Invalid encrypted synthetic store")
        if not store.state("linux-fixture-policy"):
            with store.lock, store.db() as db:
                policy = store.read("policy")
                store.write(
                    "policy",
                    {**policy["data"], "daily_action_limit": 1000, "daily_model_cycles": 1000},
                    policy["version"],
                    "linux-fixture",
                )
                store.set_state("linux-fixture-policy", True, db)
    return store


def initialize_transport():
    with connection() as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS lab_messages (
                id text PRIMARY KEY, mode text NOT NULL, occurred text NOT NULL, permit text,
                model_calls int NOT NULL DEFAULT 0, in_model boolean NOT NULL DEFAULT false,
                released boolean NOT NULL DEFAULT false);
            ALTER TABLE lab_messages ADD COLUMN IF NOT EXISTS body text NOT NULL DEFAULT '请登记这条合成会话。';
            ALTER TABLE lab_messages ADD COLUMN IF NOT EXISTS target text NOT NULL DEFAULT 'synthetic-peer';
            ALTER TABLE lab_messages ADD COLUMN IF NOT EXISTS sender text;
            ALTER TABLE lab_messages ADD COLUMN IF NOT EXISTS mention text;
            CREATE TABLE IF NOT EXISTS lab_inputs (
                id bigserial PRIMARY KEY, message text NOT NULL REFERENCES lab_messages,
                outcome text NOT NULL DEFAULT 'queued', error text, action text);
            CREATE INDEX IF NOT EXISTS lab_inputs_pending ON lab_inputs(id) WHERE outcome='queued';
            CREATE TABLE IF NOT EXISTS lab_receiver (
                seq bigserial PRIMARY KEY, message text NOT NULL REFERENCES lab_messages,
                target text NOT NULL, body text NOT NULL, receipt text NOT NULL);
            CREATE TABLE IF NOT EXISTS lab_model_requests (
                message text NOT NULL REFERENCES lab_messages, number int NOT NULL,
                payload text NOT NULL, PRIMARY KEY(message, number));
            CREATE TABLE IF NOT EXISTS lab_role_calls (
                seq bigserial PRIMARY KEY, stage text NOT NULL, target text, payload text NOT NULL);
            CREATE TABLE IF NOT EXISTS lab_target_behavior (
                target text PRIMARY KEY, behavior text NOT NULL, in_model boolean NOT NULL DEFAULT false);
            """,
            prepare=False,
        )
        db.execute("UPDATE lab_inputs SET outcome='queued' WHERE outcome='processing'")


def record_request(
    identifier, stage, instructions, context, schema, response, *, image_count, native, request
):
    payload = json.dumps(
        {
            "stage": stage,
            "instructions": instructions,
            "context": context,
            "schema": schema,
            "response": response,
            "image_count": image_count,
            "native": native,
            "request": request,
        },
        ensure_ascii=False,
    )
    with connection() as db:
        db.execute(
            "INSERT INTO lab_model_requests(message,number,payload) "
            "SELECT id,model_calls,%s FROM lab_messages WHERE id=%s",
            (payload, identifier),
        )


def target_scope(target):
    if target in GROUPS:
        return ReplyScope(SCOPE.platform, SCOPE.account_identity, "group", target)
    if target not in TARGETS:
        raise ValueError("Unknown synthetic target")
    return ReplyScope(SCOPE.platform, SCOPE.account_identity, SCOPE.kind, target)


def authorize(store, enabled, target=SCOPE.target_id):
    scope = target_scope(target)
    auth = ReplyAuthorizations(store)
    current = auth.record(scope)
    return auth.update(
        scope, enabled=enabled, expected_version=current["version"], actor="linux-fixture-admin"
    )


def submit(store, mode, target=SCOPE.target_id, *, text=None, sender=None, mention=None):
    identifier = uuid.uuid4().hex
    scope = target_scope(target)
    if scope.kind == "group":
        if sender not in TARGETS or mention is not None and mention not in TARGETS:
            raise ValueError(
                "A synthetic group message requires a known sender and optional mentioned member"
            )
    elif sender is not None or mention is not None:
        raise ValueError("Sender and mention apply only to synthetic group messages")
    body = {"trace": TRACE_MESSAGE, "route": ROUTE, "anchor": "这里是本地合成收件会话。"}.get(
        mode, "请登记这条合成会话。"
    )
    if text is not None:
        if mode not in {"anchor", "route", "trace"} or not text.strip() or len(text) > 1000:
            raise ValueError("Only anchor, route and trace accept 1 to 1,000 characters of synthetic input")
        body = text
    # Bind the actual admission version to the immutable synthetic inbound message.
    with store.lock, connection() as db:
        permit = ReplyAuthorizations(store).version(scope)
        db.execute(
            "INSERT INTO lab_messages(id,mode,occurred,permit,body,target,sender,mention) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (identifier, mode, datetime.now(timezone.utc).isoformat(), permit, body, target, sender, mention),
        )
        queue = db.execute(
            "INSERT INTO lab_inputs(message) VALUES (%s) RETURNING id", (identifier,)
        ).fetchone()
    return {"message": identifier, "input": queue["id"]}


def replay(identifier):
    with connection() as db:
        result = db.execute(
            "INSERT INTO lab_inputs(message) VALUES (%s) RETURNING id", (identifier,)
        ).fetchone()
    return {"message": identifier, "input": result["id"]}


def make_event(row):
    target = row["target"]
    scope = target_scope(target)
    thread = "fixture-private" if target == SCOPE.target_id else "fixture-" + scope.kind + "-" + target
    meta = {"target_id": target, "identity_quality": "verified"}
    if row.get("mention"):
        meta["addressed_members"] = [ActorRef("qq", row["mention"]).key]
    return Event(
        "qq",
        SCOPE.account_identity,
        row["id"],
        ActorRef("qq", row["sender"] if scope.kind == "group" else target),
        thread,
        row["occurred"],
        row["body"],
        scope.kind,
        metadata={
            "qq": meta,
            "fixture_permit": row["permit"],
        },
    )


def contact(target):
    return role_matters.contact_id(
        make_event(dict(target=target, id="anchor", occurred="", body="", permit=None))
    )


def source_message(store, job):
    if "source_event" in job:
        source = job["source_event"]
    else:
        with store.db() as db:
            row = db.execute("SELECT * FROM role_matters WHERE id=?", (job["id"],)).fetchone()
            source = role_matters.unpack(store, row)["sources"][0]["event"]
    return events.get(store, source)["event"]["native_id"]


def progress():
    with connection() as db:
        row = db.execute(
            """
            SELECT (SELECT count(*) FROM core_actions WHERE account=%s AND status='succeeded') AS confirmed,
                   (SELECT count(*) FROM core_actions WHERE account=%s AND status='uncertain') AS uncertain,
                   (SELECT count(*) FROM lab_receiver) AS submissions,
                   count(*) FILTER (WHERE outcome='denied') AS denied,
                   count(*) FILTER (WHERE outcome='duplicate') AS replays FROM lab_inputs
            """,
            (SCOPE.account_identity, SCOPE.account_identity),
        ).fetchone()
    return {"backend": "postgresql", "mode": "synthetic", **row}


def inspect_message(store, identifier):
    with connection() as db:
        record = db.execute("SELECT * FROM lab_messages WHERE id=%s", (identifier,)).fetchone()
        if not record:
            raise ValueError("Unknown synthetic message")
        inputs = db.execute(
            "SELECT id,outcome,error,action FROM lab_inputs WHERE message=%s ORDER BY id", (identifier,)
        ).fetchall()
        submitted = db.execute(
            "SELECT target,body,receipt FROM lab_receiver WHERE message=%s ORDER BY seq", (identifier,)
        ).fetchall()
        trace = {}
        if record["mode"] in ("trace", "route", "anchor"):
            requests = db.execute(
                "SELECT payload FROM lab_model_requests WHERE message=%s ORDER BY number", (identifier,)
            ).fetchall()
            trace = {
                "requests": [json.loads(r["payload"]) for r in requests],
                "received_text": [r["body"] for r in submitted],
            }
    event = make_event(record)
    dedupe = stable_key("dispatch", event.platform, event.account, event.id, "message.reply")
    with store.db() as db:
        ledger = db.execute("SELECT id,status,result FROM core_actions WHERE dedupe=?", (dedupe,)).fetchone()
        ingress = db.execute("SELECT version FROM core_events WHERE id=?", (event.id,)).fetchone()
    action = None
    if ledger:
        detail = store.ledger_decode("core_actions.result", ledger["result"]) if ledger["result"] else {}
        action = {"id": ledger["id"], "status": ledger["status"], "receipt": detail.get("receipt", {})}
    return {
        **trace,
        "message": identifier,
        "mode": record["mode"],
        "in_model": record["in_model"],
        "model_calls": record["model_calls"],
        "event": event.id,
        "event_version": ingress[0] if ingress else None,
        "processed_version": store.state("core-processed:" + event.id),
        "inputs": inputs,
        "action": action,
        "receiver": [
            {
                "target": r["target"],
                "reply_sha256": hashlib.sha256(r["body"].encode()).hexdigest(),
                "receipt": r["receipt"],
            }
            for r in submitted
        ],
    }
