"""Linux worker. The transport endpoint and model are deterministic, local fixtures."""

import asyncio
import fcntl
import json
import uuid
from contextlib import closing
from contextvars import ContextVar

import dialogue_store as fixture
import jobs
import local_role_model
from service import Service

from companion_core import delivery, events
from companion_core.contracts import ActionResult, Event, stable_key
from companion_core.errors import AssistantError
from companion_core.observability import current_stage
from companion_core.reply_authorization import ReplyAuthorizations
from companion_core.runtime import Companion


class Host:
    def __init__(self, instance):
        self.instance = instance

    def identity(self):
        return self.instance

    def require_active(self, owner=None):
        if owner is not None and owner != self.instance:
            raise AssistantError("stale_runtime", "Inactive synthetic worker")


class Model:
    # Correlate fixture calls outside the prompt; a minimal request need not contain an event ID.
    message = ContextVar("linux_fixture_message")

    async def generate(self, instructions, context, output_schema, images=(), **options):
        identifier = self.message.get(None)
        mode = None
        if identifier:
            with fixture.connection() as db:
                mode = db.execute(
                    "UPDATE lab_messages SET model_calls=model_calls+1,in_model=true WHERE id=%s "
                    "RETURNING mode",
                    (identifier,),
                ).fetchone()["mode"]
        if mode == "hold":
            for _ in range(300):
                with fixture.connection() as db:
                    if db.execute("SELECT released FROM lab_messages WHERE id=%s", (identifier,)).fetchone()[
                        "released"
                    ]:
                        break
                await asyncio.sleep(0.1)
            else:
                raise RuntimeError("Fixture model gate timed out")
        wire = local_role_model.request(instructions, context, output_schema, images)
        stage = current_stage()
        target = next(
            (t for t in fixture.TARGETS if fixture.contact(t) == context.get("recipient", {}).get("id")), None
        )
        behavior = None
        if target and stage in ("reply.compose", "reply.draft"):
            for _ in range(300):
                with fixture.connection() as db:
                    row = db.execute(
                        "UPDATE lab_target_behavior SET in_model=true WHERE target=%s RETURNING behavior",
                        (target,),
                    ).fetchone()
                behavior = row["behavior"] if row else None
                if behavior != "hold":
                    break
                await asyncio.sleep(0.1)
            else:
                raise RuntimeError("Synthetic recipient model gate timed out")
        reply = await local_role_model.receive(wire, stage, mode, behavior)
        if mode in ("trace", "route", "anchor"):
            fixture.record_request(
                identifier,
                current_stage(),
                instructions,
                context,
                output_schema,
                reply,
                image_count=len(images),
                native=options.get("native"),
                request=wire,
            )
        if identifier is None:
            with fixture.connection() as db:
                db.execute(
                    "INSERT INTO lab_role_calls(stage,target,payload) VALUES (%s,%s,%s)",
                    (stage, target, json.dumps({"request": wire, "response": reply}, ensure_ascii=False)),
                )
        return reply


class Transport:
    platform, account = "qq", fixture.SCOPE.account_identity

    def __init__(self, store):
        self.store = store
        self.permissions = ReplyAuthorizations(store)

    def capabilities(self):
        return [fixture.reply_capability()]

    def validate_event(self, event):
        target = event.metadata.get("qq", {}).get("target_id")
        if (
            event.account != self.account
            or event.platform != self.platform
            or event.actor.user_id not in fixture.TARGETS
            or not (
                event.visibility == "private"
                and target == event.actor.user_id
                or event.visibility == "group"
                and target in fixture.GROUPS
                and event.conversation == "fixture-group-" + target
            )
        ):
            raise AssistantError("connector_scope", "Unexpected synthetic conversation")
        self.permissions.check(fixture.target_scope(target), event.metadata["fixture_permit"])

    async def execute(self, capability, arguments, *, guard):
        event = Event.from_dict(arguments["_event"])
        return await self.submit(event, arguments["text"], event.native_id, guard)

    async def deliver_reminder(self, event, text, attempt, job, *, guard):
        try:
            return await self.submit(
                event, text, fixture.source_message(self.store, job), guard, scheduled=True
            )
        except TimeoutError:
            return ActionResult("uncertain", error="receipt_unknown")

    async def submit(self, event, text, identifier, guard, *, scheduled=False):
        self.validate_event(event)
        # Hold the same lock as actual revocation until the independent receiver commits its submission.
        scope = fixture.target_scope(event.metadata["qq"]["target_id"])
        with self.permissions.submission(scope, event.metadata["fixture_permit"]):
            guard()
            receipt = uuid.uuid4().hex
            with fixture.connection() as receiver:
                if scheduled:
                    row = receiver.execute(
                        "SELECT behavior AS mode FROM lab_target_behavior WHERE target=%s", (scope.target_id,)
                    ).fetchone()
                else:
                    row = receiver.execute(
                        "SELECT mode FROM lab_messages WHERE id=%s", (identifier,)
                    ).fetchone()
                mode = row["mode"] if row else "confirm"
                receiver.execute(
                    "INSERT INTO lab_receiver(message,target,body,receipt) VALUES (%s,%s,%s,%s)",
                    (identifier, scope.target_id, text, receipt),
                )
        if mode == "interrupt":
            # Independent durable receiver has accepted; the acceptance harness restarts us at this point.
            await asyncio.sleep(60)
            raise TimeoutError("fixture receipt withheld")
        if mode == "lost":
            raise TimeoutError("fixture receipt lost")
        return ActionResult("succeeded", {"id": receipt})


class DialogueService(Service):
    def __init__(self, sqlite, store):
        super().__init__(sqlite)
        self.store = store
        self.transport = Transport(store)
        self.core = Companion(store, Model(), Host(self.instance), [self.transport], run_key=fixture.RUN_KEY)

    def dispatch(self, req, negotiated):
        response, negotiated = super().dispatch(req, negotiated)
        if response["ok"] and req["operation"] == "runtime.status":
            result = response["result"]
            platforms = result["platforms"]
            result["platforms"] = {**platforms, "local": {**platforms["local"], "reason": "会客室尚未接入。"}}
            result["synthetic_dialogue"] = fixture.progress()
        return response, negotiated

    def recover_uncertain(self, event, version):
        """Finish a prior ambiguous submission without asking for another decision."""
        key = stable_key("dispatch", event.platform, event.account, event.id, "message.reply")
        with self.store.lock, self.store.db() as db:
            if self.store.state("core-processed:" + event.id, db=db) == version:
                return None  # Normal replay goes through Companion's own receipt check.
            prior = db.execute(
                "SELECT id,body,generation FROM core_actions WHERE dedupe=? AND status='uncertain'", (key,)
            ).fetchone()
            if not prior:
                return None
            run = self.core.guard()
            body = self.store.ledger_decode("core_actions.body", prior["body"])
            if prior["generation"] == run["generation"] or Event.from_dict(body["event"]) != event:
                return None
            delivery.finish(self.core, event, version, run, reason="receipt_unknown")
            return {"action": {"id": prior["id"], "status": "uncertain"}}

    async def process(self):
        with fixture.connection() as db:
            row = db.execute(
                "SELECT i.id AS input,m.* FROM lab_inputs i JOIN lab_messages m ON m.id=i.message "
                "WHERE i.outcome='queued' ORDER BY i.id LIMIT 1"
            ).fetchone()
            if not row:
                return
            db.execute("UPDATE lab_inputs SET outcome='processing' WHERE id=%s", (row["input"],))
        event = fixture.make_event(row)
        error, action_id = None, None
        token = Model.message.set(event.native_id)
        try:
            self.transport.validate_event(event)
            received = events.ingest(self.store, event)
            result = self.recover_uncertain(event, received["version"]) or await self.core.handle(event)
            action = result.get("action") or {}
            action_id = action.get("id")
            outcome = "duplicate" if result.get("duplicate") else action.get("status", "no_action")
        except AssistantError as exc:
            error = exc.code
            outcome = "denied" if error == "reply_not_authorized" else "failed"
        finally:
            Model.message.reset(token)
        with fixture.connection() as db:
            db.execute(
                "UPDATE lab_inputs SET outcome=%s,error=%s,action=%s WHERE id=%s",
                (outcome, error, action_id, row["input"]),
            )

    def active(self):
        run = self.store.state(fixture.RUN_KEY, {})
        return run.get("status") == "active" and run.get("owner") == self.instance

    def resume_if_requested(self):
        if self.store.state("linux-role-resume"):
            with self.store.lock:
                if self.store.state("linux-role-resume") and not self.store.state("linux-role-paused"):
                    self.store.set_state("linux-role-resume", None)
                    self.core.start()

    async def consume(self):
        while True:
            self.resume_if_requested()
            if self.active():
                await self.process()
                if self.active():
                    try:
                        await self.core.role.wake(self.transport, {"qq": self.core}, combine_recipients=True)
                    except AssistantError:
                        # An independent stop can win the race between the active check and claim.
                        if self.active():
                            raise
            await asyncio.sleep(0.2)

    async def run(self):
        with self.store.lock:
            if not self.store.state("linux-role-paused"):
                self.core.start()
        consumer = asyncio.create_task(self.consume())
        status = asyncio.create_task(super().run())
        try:
            done, _ = await asyncio.wait((status, consumer), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in (consumer, status):
                task.cancel()
            await asyncio.gather(consumer, status, return_exceptions=True)
            self.core.stop()


if __name__ == "__main__":
    with open("/var/lib/qiban/worker.lock", "a") as lock, closing(jobs.connect()) as sqlite:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        store = fixture.open_store(provision=True)
        try:
            fixture.initialize_transport()
            asyncio.run(DialogueService(sqlite, store).run())
        finally:
            store.database.close()
