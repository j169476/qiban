"""One explicit role run, multiple connectors, durable scoped decisions and actions."""
import asyncio
import json
import uuid
from contextlib import AsyncExitStack, nullcontext
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from weakref import WeakValueDictionary

from jsonschema import validate

from . import budget, conversations, delivery, events
from .contracts import ActionResult, Event, PlatformRegistry, stable_key
from .decision import DecisionService
from .errors import AssistantError
from .identity import IdentityService
from .relationships import RelationshipUpdates
from .reply_timing import capture_reply, timed
from .reply_timing import phase as timing_phase
from .reply_timing import span as timing_span
from .storage import atomic_write, read_reply_configurations, utcnow


class Companion(RelationshipUpdates):
    def __init__(self, store, model, host, adapters=(), clock=None, *, run_key="core-run", role_requests=True):
        from .hybrid_history import HybridHistory

        self.history_ranker = HybridHistory.configured()
        from .role_runtime import RoleRuntime
        self.role = RoleRuntime(self)
        self.run_key = run_key
        self.store, self.host = store, host
        self.decisions = DecisionService(model)
        self.role_requests = role_requests
        self.platforms = PlatformRegistry(adapters)
        self.identities = IdentityService(store)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._conversation_locks = WeakValueDictionary()
        for adapter in self.platforms.all():
            if hasattr(adapter, "bind_runtime"):
                adapter.bind_runtime(self)

    def identity(self):
        return self.host.identity()

    def mode(self, required=None):
        self.guard()
        if required not in (None, "role"):
            raise AssistantError("mode_denied", "核心角色运行不能执行管理操作")
        return "role"

    def role_run(self):
        return {**self.guard(), "account": self.store.read("manifest")["data"]["account_uid"]}

    def run(self, generation=None, check_host=True):
        return {**self.guard(generation), "account": self.store.read("manifest")["data"]["account_uid"]}

    def start(self, *, read_only=False, reply_test=None):
        self.host.require_active()
        if not self.store.validate_critical()["ok"]:
            raise AssistantError("critical_state_invalid", "核心配置无效")
        accounts = sorted([a.platform, a.account] for a in self.platforms.all())
        from .reply_test import validate

        reply_test = validate(reply_test, accounts, read_only=read_only)
        with self.store.lock:
            for adapter in self.platforms.all():
                if hasattr(adapter, "validate_start"):
                    adapter.validate_start()
            old = self.store.state(self.run_key)
            if old and old["status"] == "active":
                if (old["owner"] == self.host.identity() and old["accounts"] == accounts
                        and old["read_only"] == read_only and old.get("reply_test") == reply_test
                        and not (self.store.runtime / ("core-stop-" + old["generation"])).exists()):
                    return old
                self.stop("replaced", generation=old["generation"])
            since = (old.get("pending_since", old["started_at"]) if old and old["owner"] == self.host.identity()
                     and old["accounts"] == accounts else self.clock().isoformat())
            run = {"owner": self.host.identity(), "generation": uuid.uuid4().hex, "status": "active",
                   "accounts": accounts, "read_only": read_only, "started_at": self.clock().isoformat(), "pending_since": since}
            if reply_test is not None:
                run["reply_test"] = reply_test
                run["pending_since"] = run["started_at"]
                run["deadline_at"] = (self.clock() + timedelta(minutes=10)).isoformat()
            self.store.set_state(self.run_key, run)
            return run

    def guard(self, generation=None):
        run = self.store.state(self.run_key, {})
        if run.get("status") != "active":
            raise AssistantError("not_running", "核心保持暂停，需显式启动")
        if generation and run["generation"] != generation:
            raise AssistantError("stale_generation", "旧运行已经失效")
        if run.get("deadline_at") and self.clock() >= datetime.fromisoformat(run["deadline_at"]):
            self.stop("duration_complete", generation=run["generation"])
            raise AssistantError("duration_complete", "本次运行已到指定时限，保持暂停")
        if (self.store.runtime / ("core-stop-" + run["generation"])).exists():
            raise AssistantError("run_suspended", "当前核心运行已停止")
        try:
            self.host.require_active(run["owner"])
        except AssistantError as exc:
            self.stop(exc.code, generation=run["generation"])
            raise
        if self.host.identity() != run["owner"]:
            raise AssistantError("not_owner", "只有所属运行实例可以驱动核心")
        # The host check may yield to a new owner/run in another process.
        with self.store.lock:
            current = self.store.state(self.run_key, {})
            if current.get("generation") != run["generation"]:
                raise AssistantError("stale_generation", "旧运行已经失效")
            if current.get("status") != "active" or (self.store.runtime / ("core-stop-" + run["generation"])).exists():
                raise AssistantError("run_suspended", "当前核心运行已停止")
            for adapter in self.platforms.all():
                if hasattr(adapter, "validate_run"):
                    adapter.validate_run(current)
            return current

    def interrupt_transports(self, *, generation=None):
        """Signal owned transports before callers wait for a dispatch ledger lock."""
        run = self.store.state(self.run_key, {})
        if not run or (generation and run.get("generation") != generation):
            return
        for adapter in self.platforms.all():
            if hasattr(adapter, "runtime_interrupt"):
                adapter.runtime_interrupt(run["generation"])

    def stop(self, reason="user_stop", *, generation=None):
        run = self.store.state(self.run_key, {})
        if not run or (generation and run.get("generation") != generation):
            return {"stopped": False, **run} if run else {"status": "paused", "stopped": False}
        atomic_write(self.store.runtime / ("core-stop-" + run["generation"]), reason.encode())
        # Interrupt owned transports before waiting for an in-flight submit's
        # ledger lock. The adapter binds interruption to this exact generation.
        self.interrupt_transports(generation=run["generation"])
        with self.store.lock:
            with self.store.db() as db:
                current = self.store.state(self.run_key, {}, db)
                if current.get("generation") != run["generation"]:
                    return {"stopped": False, **current}
                current.update(status="paused", reason=reason)
                self.store.set_state(self.run_key, current, db)
                db.execute("UPDATE core_actions SET status='cancelled' WHERE generation=? AND status='prepared'", (run["generation"],))
                db.execute("UPDATE core_actions SET status='uncertain' WHERE generation=? AND status='dispatching'", (run["generation"],))
            for adapter in self.platforms.all():
                if hasattr(adapter, "runtime_stopped"):
                    adapter.runtime_stopped(run["generation"])
        return current

    async def model(self, instructions, context, schema, images=(), *, native=None, guard=None, phase=None,
                    interactive=False, reserve_for_replies=0):
        checkpoint = getattr(self, "interactive_checkpoint", None)
        if checkpoint and not interactive:
            await checkpoint()
        run = self.guard()
        policy = self.store.read("policy")["data"]
        if guard:
            guard()
        budget.reserve(self.store, policy, self.clock(), leave=reserve_for_replies)

        def alive():
            self.guard(run["generation"])
            if guard:
                guard()

        from .privacy import mask
        result = await self.decisions.generate(instructions, mask(context), schema, images,
                                               store=self.store, policy=policy, native=native, role_request=self.role_requests,
                                               guard=alive, phase=phase or (lambda value: None))
        alive()
        return result

    def remaining_model_calls(self):
        self.guard()
        return budget.remaining(self.store, self.store.read("policy")["data"], self.clock())

    async def prepare_backlog(self, base, source_events, instructions, schema, *, guard, history_status=None,
                              workspace=None):
        """Trusted batch coordinator supplies the same access guard as final reply.

        Preparation does not acknowledge messages or authorize sending. Every
        summary uses the normal model budget and run/account cancellation path.
        """
        from .backlog_context import BacklogContext, snapshots

        run = self.guard()
        rows = snapshots([events.get(self.store, event.id) for event in source_events])
        expected = {row['id']:row['version'] for row in rows}
        if not rows:
            raise AssistantError('backlog_empty', '没有需要合并的消息。')
        first = Event.from_dict(rows[0]['event'])
        if [first.platform, first.account] not in run['accounts']:
            raise AssistantError('connector_scope', '积压消息账号不属于当前运行。')
        adapter = self.platforms.get(first.platform, first.account)
        settings = self.store.read('companion')

        def check():
            self.guard(run['generation'])
            guard()
            if self.store.version('companion') != settings['version']:
                raise AssistantError('context_changed', '摘要期间上下文配置已改变。')
            with self.store.db() as db:
                current = dict(db.execute('SELECT id,version FROM core_events WHERE deleted=0 AND conversation=?',
                                          (first.thread,)).fetchall())
            if any(current.get(identifier) != version for identifier,version in expected.items()):
                raise AssistantError('context_changed', '摘要期间原消息已修改或删除。')
            for row in rows:
                if hasattr(adapter, 'validate_context_event'):
                    adapter.validate_context_event(Event.from_dict(row['event']))
                elif hasattr(adapter, 'validate_event'):
                    adapter.validate_event(Event.from_dict(row['event']))

        async def generate(prompt, material, output):
            prompt, material, _ = reply_pipeline.prepare(pinned["config"], "compact", material, output, {})
            return await self.model(prompt, material, output, guard=check,
                                    interactive=bool(getattr(adapter, 'interactive', False)))

        check()
        from . import context_workspace, reply_pipeline
        pinned = workspace or context_workspace.revision(self.store)
        return await BacklogContext(self.store, generate=generate, guard=check).prepare(
            base, rows, context_workspace.policy(settings["data"], pinned), instructions, schema,
            history_status=history_status, summary_prompt=reply_pipeline.instructions(pinned["config"], "compact"),
            allow_summary=reply_pipeline.enabled(pinned["config"], "summary"))

    async def cycle(self, *, receive=True):
        from .orchestration import Stage, Workflow, run_cycle

        run = self.guard()
        workflows = []
        for adapter in self.platforms.all():
            if [adapter.platform, adapter.account] not in run["accounts"]:
                continue
            if hasattr(adapter, "workflow"):
                if receive:
                    workflows.append(adapter.workflow(self))
                elif hasattr(adapter, "backlog_workflow"):
                    workflows.append(adapter.backlog_workflow(self))
                continue

            async def collect(state, adapter=adapter):
                if receive:
                    await self._poll_adapter(adapter, run)
                state["events"] = events.pending(
                    self.store, [[adapter.platform, adapter.account]], run["pending_since"],
                    owner=run["owner"], now=self.clock().isoformat(), config_token=delivery.config_token(self.store))

            async def respond(state):
                limit = self.store.read("policy")["data"].get("items_per_cycle", 3)
                for event in state["events"][:limit]:
                    if not self.remaining_model_calls():
                        break
                    await self.handle(event)

            workflows.append(Workflow(adapter.platform, adapter.account, (
                Stage("inbox", collect, 10, "prepare"), Stage("conversation", respond, 20, requires_model=True))))
        return await run_cycle(self.store, workflows, guard=lambda: self.guard(run["generation"]),
                               remaining_model_calls=self.remaining_model_calls,
                               checkpoint=getattr(self, "interactive_checkpoint", None))

    async def _poll_adapter(self, adapter, run):
        key = stable_key("cursor", adapter.platform, adapter.account)
        cursor = self.store.state(key, {"since": run["started_at"]})
        incoming, next_cursor = await adapter.receive(cursor)
        self.guard(run["generation"])
        for event in incoming:
            if (event.platform, event.account) != (adapter.platform, adapter.account):
                raise AssistantError("connector_scope", "接入模块返回了其他账号事件")
            events.ingest(self.store, event)
        self.store.set_state(key, next_cursor)

    async def poll(self, *, receive=True):
        run = self.guard()
        for adapter in self.platforms.all():
            if not receive:
                break
            if [adapter.platform, adapter.account] not in run["accounts"]:
                continue
            # Commit every event before advancing the cursor; delivery is replay safe.
            await self._poll_adapter(adapter, run)
        # Durable inbox also supplies events collected before a crash/consumer interruption.
        from .reply_test import allows

        return [event for event in events.pending(self.store, run["accounts"], run["pending_since"], limit=100,
                              owner=run["owner"], now=self.clock().isoformat(),
                              config_token=delivery.config_token(self.store)) if allows(run, event)]

    @timed("identity.review")
    async def _identity_review(self, event, batch_events=(), config=None):
        from . import reply_pipeline
        from .governance import enabled
        if config is None:
            from .context_workspace import revision
            config = revision(self.store)["config"]

        async def generate(prompt, material, schema, **options):
            prompt, material, _ = reply_pipeline.prepare(config, "identity", material, schema, {})
            return await self.model(prompt, material, schema, **options)

        if enabled(self.store):
            if self.remaining_model_calls() < 2:
                return
            governed = self.governed_context(event)
            request = governed.authority.for_event(event, purpose="maintenance")
            return await self.identities.review(event.actor, generate, self.guard,
                                                maintenance=(governed.access, request),
                                                triggers=batch_events or (event,))
        return await self.identities.review(event.actor, generate, self.guard)

    @timed("memory.recall")
    def memory_context(self, event, *, dependencies=None):
        with self.store.db() as db:
            visible_events = dict(db.execute("SELECT id,version FROM core_events WHERE deleted=0 AND conversation=?",
                                             (event.thread,)).fetchall())
        record_sources = {}

        def visible(item):
            source = item["data"].get("source", {})
            reference = source.get("reference", "")
            if reference.startswith("event-"):
                record_sources[item["kind"], item["data"]["id"]] = reference
                return reference in visible_events
            return True

        adapter = self.platforms.get(event.platform, event.account)
        relationship_id = adapter.relationship_id(event.actor) if hasattr(adapter, "relationship_id") else event.actor.key
        context = self.store.context(event.text, uids=[relationship_id], record_filter=visible)
        if dependencies is not None:
            used = [(r["kind"], r["data"]["id"]) for r in context["records"]]
            used.extend((r["kind"], r["id"]) for r in context["catalog"])
            for key in used:
                source = record_sources.get(key)
                if source in visible_events:
                    dependencies[source] = visible_events[source]
        return context

    def conversation_scope(self, event):
        adapter = self.platforms.get(event.platform, event.account)
        values = {"account": event.account, "channel": event.platform, "key": event.thread,
                  "message_id": event.id, "sender_uid": event.actor.key, "reply_to": ""}
        if hasattr(adapter, "conversation_scope"):
            values.update(adapter.conversation_scope(event))
        return values

    def _record_reply(self, event, proposal, result, occurred_at, disclosure=None, preset_id=None):
        if result.get("status") != "succeeded":
            return
        adapter = self.platforms.get(event.platform, event.account)
        if hasattr(adapter, "reply_content"):
            content = adapter.reply_content(event, proposal["capability"], proposal["arguments"], result)
        else:
            content = proposal["arguments"].get("text") if proposal["capability"] == "message.reply" else None
        if content is None:
            return
        scope = self.conversation_scope(event)
        from .governance import record_provenance

        def index_turn(item_id):
            if disclosure:
                record_provenance(self.store, "conversation_turns", item_id, disclosure)
            if preset_id and getattr(self.store, "backend", None) == "postgres":
                with self.store.db() as db:
                    db.execute("INSERT INTO preset_reply_turns (id,preset_id,sent_at) VALUES (?,?,?)",
                               (item_id, preset_id, occurred_at))

        conversations.append(self.store, scope["account"], scope["channel"], scope["key"],
                             "action:" + result["id"], content, "assistant", event.account, "sent", utcnow(),
                             occurred_at, reply_to=scope["message_id"],
                             on_write=index_turn)

    async def handle(self, event):
        lock = self._conversation_locks.setdefault(event.thread, asyncio.Lock())
        with capture_reply(self.store, event):
            with timing_span("reply.lock_wait"):
                await lock.acquire()
            try:
                return await self._handle_serial(event)
            finally:
                lock.release()

    async def _handle_serial(self, event):
        run = self.guard()
        try:
            from .reply_trace import record_outcome, reply

            with reply(self.store, event, run):
                result = await self.role.react("message",event=event)
                record_outcome(result)
                return result
        except AssistantError as exc:
            if exc.code not in delivery.TEMPORARY:
                raise
            # Never apply an old failure's deferral to a corrected source version.
            # Paused runs remain paused; active runs may reconsider when due.
            version = sha256(json.dumps(event.as_dict(), ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            delivery.defer(self, event, version, run, exc.code)
            raise

    @timed("memory.recall")
    async def governed_memory(self, governed, event, relationship_id, run, configurations, event_version,
                              *, query=None, source_events=(), workspace=None):
        """Reuse scoped Codex query plans before ranking the authorized corpus."""
        from . import context_workspace, reply_pipeline
        from .recall_routing import resolve
        workspace = workspace or context_workspace.revision(self.store)

        sources = source_events or [event]
        pins = events.versions(self.store, (source.id for source in sources))
        lease = governed.access.lease(governed.request, ["event/" + source.id for source in sources])
        query = event.text if query is None else query

        def guard():
            self.guard(run["generation"])
            adapter = self.platforms.get(event.platform, event.account)
            if hasattr(adapter, "validate_event"):
                adapter.validate_event(event)
            for source in sources:
                if hasattr(adapter, "validate_context_event"):
                    adapter.validate_context_event(source)
            current = events.versions(self.store, {*pins, event.id})
            if any(current[key] != pinned for key, pinned in pins.items()):
                raise AssistantError("context_changed", "查询扩写期间批次来源已变化")
            governed.access.revalidate(lease)
            if event.visibility == "group":
                from .privacy import require_raw

                require_raw(self.store, governed.request, ("event/" + s.id for s in sources if s.id != event.id))
            if (current[event.id] != event_version
                    or any(self.store.version(kind) != value["version"] for kind, value in configurations.items())):
                raise AssistantError("context_changed", "查询扩写期间来源或配置已变化")

        async def generate(instructions, material, schema):
            adapter = self.platforms.get(event.platform, event.account)
            from .observability import stage

            with stage("recall.expand"):
                prompt, material, _ = reply_pipeline.prepare(workspace["config"], "recall", material, schema, {})
                return await self.model(prompt, material, schema, guard=guard,
                                        interactive=bool(getattr(adapter, "interactive", False)))

        readable = governed.repository.readable_resources(governed.access, governed.request)
        count = sum(resource.split("/", 1)[0] in self.store.profile.memory_collections for resource in readable)
        settings = configurations["companion"]["data"]
        eligible = count >= settings.get("reflection_min_memories", 6)
        history_only = False
        if not eligible and settings.get("conversation_recall_enabled", True):
            scope = self.conversation_scope(event)
            tid = conversations.thread_id(scope["account"], scope["channel"], scope["key"])
            if getattr(self.store, "backend", None) == "postgres":
                from .conversation_index import candidates

                history_count = sum("conversation_turns/" + key in readable
                                    for key in candidates(self.store, "conversation_turns", scope["account"], tid))
            else:
                from .governance import ReadView

                history_count = len(conversations.records(ReadView(self.store, readable), scope["account"], tid))
            eligible = history_count > settings.get("conversation_context_turns", 24)
            history_only = eligible
        plan = await resolve(self.store, query,
            scope="governed:" + governed.request.actor + ":" + event.thread + ":" + event.visibility + ":" + workspace["version"],
            uids=[relationship_id], eligible=eligible and reply_pipeline.enabled(workspace["config"], "recall"),
            local_history=history_only,
            remaining=self.remaining_model_calls(), generate=generate, guard=guard, clock=self.clock)
        references = [ref for ref in plan["references"] if ref["kind"] + "/" + ref["id"] in readable]
        memory = governed.memory(query, uids=[relationship_id], queries=plan["queries"], references=references)
        return memory, plan["history_aliases"]

    def governed_context(self, event):
        from .governance import GovernedContext

        return GovernedContext(self.store, event)

    def record_user_turn(self, event, governed):
        scope = self.conversation_scope(event)
        if governed:
            governed.classify_event()
        conversations.append(self.store, scope["account"], scope["channel"], scope["key"], scope["message_id"],
                             event.text, "user", scope["sender_uid"], "received", utcnow(), event.occurred_at,
                             reply_to=scope["reply_to"], attachments=event.attachments,
                             on_write=(lambda key: governed.classify_written(
                                 "conversation_turns", key, sources=["event/" + event.id])) if governed else None)

    async def respond(self, event, run):
        from . import context_workspace, reply_pipeline

        workspace = context_workspace.revision(self.store)
        config = workspace["config"]
        def uses(layer):
            return reply_pipeline.enabled(config, layer)
        from .reply_trace import point
        point("workspace", version=workspace["version"])
        timing_phase("reply.precheck")
        from .governance import enabled, resource_id
        from .reply_test import require_event

        require_event(run, event)

        if [event.platform, event.account] not in run["accounts"]:
            raise AssistantError("connector_scope", "该账号不属于当前运行")
        adapter = self.platforms.get(event.platform, event.account)
        if hasattr(adapter, "validate_event"):
            adapter.validate_event(event)
        batch = adapter.decision_batch(event) if hasattr(adapter, "decision_batch") else None
        batch_events = adapter.merged.check(batch) if batch else []
        with self.store.lock:
            with self.store.db() as db:
                current = db.execute("SELECT version,deleted FROM core_events WHERE id=?", (event.id,)).fetchone()
            if current:
                if current["deleted"]:
                    return {"ignored": True, "reason": "event_deleted"}
                version = sha256(json.dumps(event.as_dict(), ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                if current["version"] != version:
                    raise AssistantError("context_changed", "待处理事件已被更正，请重新读取最新收件")
                receipt = {"id": event.id, "version": current["version"]}
            else:
                # Direct first delivery is supported; later corrections enter through poll/ingest.
                receipt = events.ingest(self.store, event)
        if receipt.get("deleted"):
            return {"ignored": True, "reason": "event_deleted"}
        governed = self.governed_context(event) if enabled(self.store) else None
        if governed:
            governed.classify_event()
            if (getattr(self.store, "backend", None) == "postgres" and
                    not run["read_only"] and not run.get("reply_test")):
                from .role_matters import observe
                for source in batch_events if batch else [event]:
                    observe(self, source, events.get(self.store, source.id)["version"], adapter)
        scope = self.conversation_scope(event)
        for source in batch_events if batch else [event]:
            self.record_user_turn(source, self.governed_context(source) if governed else None)
        if hasattr(adapter, "recover_conversation"):
            adapter.recover_conversation(event)
        done = "core-processed:" + event.id
        if self.store.state(done) == receipt["version"]:
            if batch:
                adapter.merged.finish(batch, "recovered_terminal_receipt")
            return {"duplicate": True}
        if not delivery.eligible(self, event, receipt["version"], run, keep_pending=bool(batch)):
            return {"deferred": True, "delivery": self.store.state(delivery.key(event))}
        if getattr(adapter, "reply_quota_preflight", False) and not run["read_only"]:
            from .action_budget import require

            require(self, adapter)
        # Keep the complete batch for local receipts. Only its readable members can
        # supply raw text, query terms, matter evidence or attachment candidates.
        omitted_events = set()
        if governed and batch and event.visibility == "group":
            from .privacy import raw_allowed

            for source in batch_events:
                key = "event/" + source.id
                if source.id != event.id and (not governed.access.can_read(governed.request, key)
                                              or not raw_allowed(self.store, governed.request, key)):
                    omitted_events.add(source.id)
            batch_events = [s for s in batch_events if s.id not in omitted_events]
        if uses("relations"):
            await self._identity_review(event, batch_events, config)
        timing_phase("context.build")
        configurations = read_reply_configurations(self.store)
        persona, policy, companion = (configurations[kind] for kind in ("persona", "policy", "companion"))
        relationship_id = adapter.relationship_id(event.actor) if hasattr(adapter, "relationship_id") else event.actor.key
        relationship = (self.store.read("relationships", relationship_id)
                        if self.store.exists("relationships", relationship_id) else None)
        relationship_version = relationship["version"] if relationship else None
        memory_sources = {}
        history_ranker = self.history_ranker
        if not (uses("memory_records") or uses("catalog")):
            memory, recall_queries = {"records": [], "catalog": []}, ()
        elif governed:
            query = None
            if batch and event.visibility == "group":
                from .backlog_context import group_tail, snapshots

                selected, _selection = group_tail(snapshots([events.get(self.store, source.id) for source in batch_events]))
                query = "\n".join(unit["text"] for unit in selected)
            memory, recall_queries = await self.governed_memory(
                governed, event, relationship_id, run, configurations, receipt["version"],
                query=query, source_events=batch_events, workspace=workspace)
        else:
            memory, recall_queries = self.memory_context(event, dependencies=memory_sources), ()
        identity = ({"identity": {"actor": asdict(event.actor)}, "person_profile": {}, "dependency": None}
                    if governed else self.identities.decision_context(event.actor))
        identity_dependency = identity["dependency"]
        tid = conversations.thread_id(scope["account"], scope["channel"], scope["key"])
        indexed_conversation = governed is not None and getattr(self.store, "backend", None) == "postgres"
        conversation_signature = governed.conversation_signature(scope["account"], tid) if indexed_conversation else None
        sender = (scope["sender_uid"] if event.visibility == "group" and
                  all(source.actor == event.actor for source in batch_events) else None)

        def read_conversation():
            if not (uses("history") or uses("summary")):
                return {"turns": [], "recalled": [], "summary": None}
            options = dict(query=event.text, queries=recall_queries, ranker=history_ranker, current_sender=sender)
            if governed:
                return governed.conversation(scope["account"], tid, **options)
            return conversations.context(self.store, scope["account"], tid, **options)

        conversation = await asyncio.to_thread(read_conversation) if indexed_conversation else read_conversation()
        if indexed_conversation and governed.conversation_signature(scope["account"], tid) != conversation_signature:
            raise AssistantError("context_changed", "读取期间对话成员已经变化")
        from .reply_trace import point

        point("context", memory_records=len(memory["records"]), catalog_records=len(memory["catalog"]),
              recent_turns=len(conversation["turns"]), recalled_turns=len(conversation.get("recalled", [])),
              summary_present=bool(conversation.get("summary")),
              conversation_chars=len(json.dumps(conversation, ensure_ascii=False)))
        capabilities = [c for c in adapter.capabilities() if not run["read_only"] or c.effect == "read"]
        context = {"event": event.as_dict(), "memory": memory,
                   "conversation": conversation,
                   "identity": identity["identity"], "person_profile": identity["person_profile"],
                   "identity_evidence": [events.get(self.store, event.id)],
                   "runtime": {"read_only": run["read_only"]},
                   "relationship_updates": {"enabled": companion["data"]["auto_relationships"],
                                            "locked": bool(relationship and relationship["data"]["locked"])}}
        if uses("persona") or uses("memory_records"):
            context.update(governed.persona_context() if governed else {"persona": persona["data"]})
        from . import expression_learning, role_actions, role_matters
        activity = None
        if governed and event.platform in {"bilibili", "wechat", "qq", "local"}:
            if uses("growth"):
                context["shared_expression"] = expression_learning.context(self.store, event.text)
            if uses("growth") and (event.visibility == "private" or event.platform=="bilibili" and event.visibility=="public"):
                context["expression_choices"] = {k: v[0] for k, v in expression_learning.HABITS.items()}
            if (uses("tools") and getattr(self.store, "backend", None) == "postgres" and not run["read_only"]
                    and not run.get("reply_test")):
                try:
                    basis = role_matters.authority(self.store, event, adapter, outbound=False)
                except AssistantError:
                    basis = None
                from . import reminders
                old_timers = reminders.pending(self.store, event)
                if basis or old_timers:
                    cores = self.role.cores or {a.platform: self for a in self.platforms.all()}
                    contacts, cursor, choices, pins = role_actions.destinations(self, event, cores) if basis else ({}, None, [], [])
                    waiting = role_matters.waiting(self.store, event, governed) if basis else []
                    for item in waiting:
                        if item["origin"] not in contacts:
                            item.pop("origin")
                    waiting.extend({"id":r["id"], "version":r["version"], "wake_at":r["due_at"], "bound_timer":True}
                                   for r in old_timers)
                    activity = contacts, cursor, waiting
                    context["role_activity"] = {"contacts": choices, "more_contacts": bool(cursor),
                                                "waiting": waiting, "now": self.clock().isoformat()}
                    if not basis:
                        context["role_activity"]["timers_only"] = True
                    capabilities = role_actions.capabilities(capabilities, contacts)
                    governed.fragment_pins.extend(pins)
                    if pins:
                        governed.guards.append(lambda deps=pins: role_actions.privacy.check_projection(self.store, event, deps))
            if uses("memory_records") and getattr(self.store,"backend",None)=="postgres":
                from .privacy import check_projection, project
                fragments, pins = project(self.store,event)
                if fragments:
                    context["reviewed_fragments"] = fragments
                    governed.fragment_pins.extend(pins)
                    governed.guards.append(lambda: check_projection(self.store,event,pins))
        context_workspace.apply_guidance(context, workspace, event.visibility)
        relation = context.get("persona", {}).get("relationship_baseline", {})
        person_bound = relation.get("target") == "person"
        if person_bound:
            from .person_baseline import matches
            person_match = matches(self.store, event.actor)
            context["event"]["relationship_context"] = {
                "is_owner": person_match, "identity_basis": "selected_person",
                "meaning": "只指当前消息发送者。基础关系是管理员设定，不是互动历史，不授予权限，也不适用于群内其他发送者。"}
        facts = None
        if governed and event.visibility == "private" and uses("memory_records"):
            from .temporal_facts import PersonalFacts

            facts = PersonalFacts(governed, event, self.clock)
            context["personal_facts"] = facts.context()
            if uses("relations"):
                from .address_names import LABEL, usage
                names = {}
                for item in context["personal_facts"]["items"]:
                    if item["attribute"] != "preferred_name" or item["status"] not in {"active", "disputed"}:
                        continue
                    rank = item.get("name_usage") or usage(item["quote"], "private")
                    names.setdefault(rank, set()).add(item["value"])
                candidates = names.get("private", names.get("general", set()))
                # An omitted conflicting header must not make the displayed subset look unique.
                visible_name_ids = {item["id"] for item in context["personal_facts"]["items"]
                                    if item["attribute"] == "preferred_name"}
                complete = all(header["id"] in visible_name_ids for header in facts.headers
                               if header["attribute"] == "preferred_name"
                               and facts.states[header["id"]] in {"active", "disputed"})
                if complete and len(candidates) == 1:
                    value = next(iter(candidates))
                    if LABEL.fullmatch(value):
                        context["person_profile"]["address_name"] = value
        if (governed and event.visibility == "group" and uses("relations")
                and getattr(self.store, "backend", None) == "postgres"):
            from . import matter_speakers
            from .address_names import direct_use

            known = {role_matters.contact_id(source): source for source in (batch_events or (event,))}
            mentioned = set(event.metadata.get(event.platform, {}).get("addressed_members", ()))
            with self.store.db() as db:
                addressee = direct_use(self.store, event, db, receipt["version"])
            if addressee:
                mentioned.add(addressee[0])
            if mentioned:
                with self.store.db() as db:
                    for row in db.execute("SELECT DISTINCT ON(actor) id FROM core_events WHERE deleted=0 AND "
                                          "conversation=? AND actor=ANY(?) ORDER BY actor,occurred DESC,id LIMIT 12",
                                          (event.thread, sorted(mentioned)[:12])):
                        member = Event.from_dict(events.get(self.store, row["id"])["event"])
                        known[role_matters.contact_id(member)] = member
            labels, pins, check_names = matter_speakers.projection(
                self.store, event, [{"speaker": k} for k in known], known=known, governed=governed)
            if labels:
                context["person_profile"]["group_names"] = [
                    {"actor": known[k].actor.as_dict(), **(v if isinstance(v, dict) else {"name": v})}
                    for k, v in labels.items()]
                governed.fragment_pins.extend(pins)
                governed.guards.append(check_names)
        growth = None
        if governed and event.visibility == "private" and uses("growth"):
            from .interaction_growth import InteractionGrowth

            growth = InteractionGrowth(self, governed, event)
            context.update(growth.context())
        if governed:
            if uses("relations") and getattr(self.store, "backend", None) == "postgres":
                from .relations import RelationService

                graph = RelationService(governed.repository, governed.authority).query(governed.request, event.actor.key)
                if event.visibility=="public":
                    graph={**graph,"claims":[{k:v for k,v in claim.items() if k in
                           {"id","subject","object","declarer","status","hop"}} for claim in graph["claims"]]}
                context["social_relations"] = graph
                for claim in graph["claims"]:
                    governed.resources.add("relation/" + claim["id"])
                    governed.resources.update("actor/" + claim[key] for key in ("subject", "object"))
            if batch:
                governed.resources.update("event/" + source.id for source in batch_events)
            governed.freeze()
            from .reply_trace import sources

            sources(governed.lease.versions, roots=governed.lease.roots)

        class Budgeted:
            async def generate(_, instructions, material, schema, images=(), **options):
                if facts:
                    facts.supplied(material)
                extra = {"interactive": True} if getattr(adapter, "interactive", False) else {}
                from .observability import stage

                with stage("reply.generate"):
                    return await self.model(instructions, material, schema, images, guard=check_context, **extra)

        memory_versions = {(item["kind"], item["data"]["id"]): item["version"] for item in memory["records"]}
        # Catalog summaries are also model evidence, including partial excerpts.
        # Freeze only the sources actually supplied, not the rest of the library.
        memory_versions.update({(item["kind"], item["id"]): item["version"] for item in memory["catalog"]})

        def check_context():
            self.guard(run["generation"])
            if batch:
                for source in adapter.merged.check(batch):
                    adapter.validate_context_event(source)
            if hasattr(adapter, "validate_event"):
                adapter.validate_event(event)
            if governed:
                governed.check()
            if person_bound and matches(self.store, event.actor) != person_match:
                raise AssistantError("context_changed", "基础关系的账号关联已变化，请重新生成")
            if growth:
                growth.check()
            if facts:
                facts.check()
            current = read_reply_configurations(self.store)
            if any(current[k]["version"] != value["version"] for k, value in configurations.items()):
                raise AssistantError("context_changed", "决策期间配置已经变化")
            if self.store.version("relationships", relationship_id) != relationship_version:
                raise AssistantError("context_changed", "决策期间关系档案已经变化")
            if events.versions(self.store, (event.id,))[event.id] != receipt["version"]:
                raise AssistantError("context_changed", "决策期间原始事件已经变化")
            from .governance import verify_record_versions

            verify_record_versions(self.store, memory_versions)
            if memory_sources:
                with self.store.db() as db:
                    current_sources = dict(db.execute(
                        "SELECT id,version FROM core_events WHERE deleted=0 AND conversation=?", (event.thread,)
                    ).fetchall())
                if any(current_sources.get(source) != version for source, version in memory_sources.items()):
                    raise AssistantError("context_changed", "决策期间记忆来源已经变化或移出当前会话")
            current_conversation = (governed.conversation_signature(scope["account"], tid) if indexed_conversation else
                                    read_conversation())
            if current_conversation != (conversation_signature if indexed_conversation else conversation):
                raise AssistantError("context_changed", "决策期间对话或摘要已经变化")
            if not governed:
                self.identities.verify_context(identity_dependency)

        async with AsyncExitStack() as material_scope:
            images = ()
            finalize_images = None
            if (uses("files") or uses("stickers")) and hasattr(adapter, "decision_material"):
                media_options = {"omitted_events": omitted_events} if omitted_events else {}
                provider = (adapter.room_decision_material(event, conversation, guard=check_context)
                            if hasattr(adapter, "room_decision_material") else adapter.decision_material(
                                event, guard=check_context, **media_options))
                material = await material_scope.enter_async_context(provider)
                context["event_material"] = material["context"]
                images = material["images"] if uses("files") else ()
                finalize_images = material.get("finalize_images") if uses("files") and uses("history") else None
                check_context()
            prepared_report = None

            async def prepare_context(material, instructions, schema):
                nonlocal prepared_report
                # Raw batch text is supplied once through the bounded composer.
                # Do not duplicate it in the anchor or recent-turn material.
                from copy import deepcopy

                material = deepcopy(material)
                material["event"]["text"] = "（本轮消息正文见 backlog，身份／事实引文仍须核对原始事件。）"
                material["identity_evidence"] = []
                message_ids = {self.conversation_scope(source)["message_id"] for source in batch_events}
                for key in ("turns", "recalled"):
                    material["conversation"][key] = [turn for turn in material["conversation"].get(key, [])
                        if turn.get("data", turn).get("message_id") not in message_ids]
                prepared, report = await self.prepare_backlog(reply_pipeline.project(config, "decision", material),
                    batch_events, instructions, schema, guard=check_context, history_status=batch.get("history_status"),
                    workspace=workspace)
                prepared_report = report
                return prepared, report

            claim_sources = {}
            visible_history = []

            async def context_ready(material):
                from copy import deepcopy

                check_context()
                if finalize_images:
                    finalize_images(material)
                for section in ("turns", "recalled"):
                    for turn in material.get("conversation", {}).get(section, ()):
                        data = turn.get("data", turn)
                        if data.get("speaker") == "user" and data.get("source", {}).get("reference"):
                            visible_history.append((data["id"], turn.get("version"), data["source"]["reference"], data["content"]))
                for unit in material.get("backlog", {}).get("units", ()):
                    if unit["kind"] == "original" and "version" in unit and (event.visibility == "private" or unit["id"] == event.id):
                        claim_sources.setdefault((unit["id"], unit["version"]), []).append(unit["text"])
                if hasattr(adapter, 'decision_context_ready'):
                    adapter.decision_context_ready(event, material)
                if not batch:
                    return
                report = {**prepared_report, 'media_budget': deepcopy(material.get('event_material', {}).get('media_budget'))}
                report['image_sources'] = deepcopy(material.get('event_material', {}).get('image_sources', []))
                excerpts = material.get('event_material', {}).get('attachment_text')
                if excerpts:
                    report['attachment_text'] = {**deepcopy(excerpts), 'items': [
                        {**{k: deepcopy(v) for k, v in item.items() if k != 'units'},
                         'units': [{k: deepcopy(v) for k, v in unit.items() if k != 'text'} for unit in item['units']]}
                        for item in excerpts['items']]}
                adapter.merged.prepared(batch, report)

            timing_phase("decision.prepare_and_generate")
            capabilities = reply_pipeline.offered(config, capabilities, event.visibility,
                                                  material=context.get("event_material", {}))
            context["capabilities"] = [c.as_dict() for c in capabilities]
            result = await DecisionService(Budgeted()).decide(context, capabilities, images=images,
                context_policy=context_workspace.policy(companion["data"], workspace), prepare_context=prepare_context if batch else None,
                context_ready=context_ready, workspace=config)
        proposal = result["action"]
        if (uses("polish") and proposal and proposal["capability"] in {"message.reply", "bilibili.comment"}
                and proposal["arguments"].get("text", "").strip()):
            if hasattr(adapter, "guard_reply_commit"):
                adapter.guard_reply_commit(event)
            arguments = proposal["arguments"]
            allowed = next(c for c in adapter.capabilities() if c.name == proposal["capability"])
            validate(arguments, allowed.parameters)
            arguments["text"] = await reply_pipeline.polish(self, config, context_workspace.policy(companion["data"], workspace),
                arguments["text"], event.visibility, check_context, maximum=reply_pipeline.text_limit(allowed.parameters),
                interactive=bool(getattr(adapter, "interactive", False)))
            validate(arguments, allowed.parameters)
        timing_phase("result.persist_memory")
        # PostgreSQL commits derived content, ACLs and dedupe receipts together.
        # A failed permission recheck rolls back the whole local update batch.
        with self.store.lock, (self.store.db() if governed else nullcontext()):
            check_context()
            if governed and (activity or "shared_expression" in context):
                with self.store.db() as db:
                    action = result["action"]
                    targets = (action["arguments"].get("targets", []) if action
                               and action["capability"] == "message.reply" else [])
                    if targets:
                        # A target-only choice is never dispatched by the original platform reply adapter.
                        result["action"] = None
                    if activity and (targets or result.get("continuation")):
                        contacts, cursor, waiting = activity
                        sources = [(s, events.get(self.store, s.id)["version"]) for s in batch_events
                                   if s.thread == event.thread and s.actor == event.actor] if batch else [(event, receipt["version"])]
                        if sources:
                            try:
                                role_actions.commit(self, event, receipt["version"], targets, result.get("continuation"),
                                                    contacts, cursor, waiting, db, sources, governed.proof(),
                                                    result.get("matter_material"), visible_history)
                            except AssistantError as error:
                                if error.code not in {"edit_conflict","matter_scope","role_alarm_time","reminder_time","reminder_state"}:
                                    raise
                                result["action"] = None
                    if uses("growth") and (event.visibility == "private" or event.platform=="bilibili" and event.visibility=="public"):
                        expression_learning.observe(self.store, event.platform, event.thread, event.id,
                                                    event.text, db, result.get("expression_cue"))
                        from .expression_patterns import record
                        record(self.store, event.id, result.get("expression_signal"), db)
            claims = result["identity_proposals"]
            if batch:
                claims = [p for p in claims if all(any(ref["quote"] in text for text in
                          claim_sources.get((ref["event_id"], ref["version"]), ())) for ref in p["evidence"])]
            self.identities.apply_model(claims, allowed_evidence={key[0] for key in claim_sources} if batch else {event.id},
                                        allowed_kinds={"claim"})
            if (result.get("relationship") and context.get("event_material", {}).get("mode") != "voluntary"
                    and companion["data"]["auto_relationships"]
                    and not (relationship and relationship["data"]["locked"])
                    and (not governed or not relationship or governed.access.can_read(
                        governed.request, resource_id("relationships", relationship_id)))):
                from .people import bind_relationship
                from .provenance import routine_update

                update = result["relationship"]
                with (routine_update(self.store, resource_id("relationships", relationship_id))
                      if governed else nullcontext()):
                    changed = self.relationship(relationship_id, "", update["delta"], event.id,
                                                update["impression"], update["facts"])
                    relationship_version = changed["version"]
                    bind_relationship(self.store, event.actor, relationship_id)
                    if governed:
                        governed.classify_written("relationships", relationship_id, personal=True)
                        governed.rebase_written("relationships", relationship_id, changed["version"])
                if ("relationships", relationship_id) in memory_versions:
                    memory_versions["relationships", relationship_id] = changed["version"]
            if facts:
                fact_result = facts.save_incoming(result.get("fact_updates", []))
                point("facts_commit", **fact_result)
            for index, content in enumerate(result["memories"]):
                item_id = stable_key("memory", event.id, index)
                if not self.store.exists("memories", item_id):
                    self.store.write("memories", {
                        "schema_version": 1, "id": item_id, "kind": "experience", "content": content,
                        "source": {"type": "interaction", "recorded_at": event.occurred_at, "reference": event.id},
                        "confidence": "observed", "tags": [], "locked": False,
                    }, None, "core-decision", item_id)
                    if governed:
                        governed.classify_written("memories", item_id, personal=True)
            if growth:
                growth.save(result.get("growth_update"), result["memories"], receipt["version"])
            # Rebase only after verifying and applying our own updates under the same lock.
            if not governed:
                identity_dependency = self.identities.decision_context(event.actor)["dependency"]
        point("memory_commit", memories=len(result["memories"]), facts=fact_result["written"] if facts else 0,
              facts_proposed=len(result.get("fact_updates", [])))
        timing_phase("delivery.dispatch")
        action = await self.dispatch(event, result["action"], context_guard=check_context, preset_id=workspace["preset"]["id"],
                                      retry_unsent=True, disclosure=governed.proof() if governed else None) if result["action"] else None
        timing_phase("delivery.finalize")
        with self.store.lock:
            if action and action["status"] == "cancelled" and action.get("error") in delivery.TEMPORARY:
                delivery.defer(self, event, receipt["version"], run, action["error"])
            else:
                # Persist confirmed/uncertain outcomes even if the run was paused
                # while the remote call completed; never replay an ambiguous send.
                delivery.finish(self, event, receipt["version"], run)
                if batch:
                    adapter.merged.finish(batch, action["status"] if action else "no_action")
                    if hasattr(adapter, "finish_batch"):
                        adapter.finish_batch(event, action)
        return {"decision": result, "action": action}

    async def dispatch(self, event, proposal, *, context_guard=None, retry_unsent=False, disclosure=None, preset_id=None,
                       operator_retry_cancelled=False):
        run = self.guard()
        from .reply_test import require_event

        require_event(run, event)
        if [event.platform, event.account] not in run["accounts"]:
            raise AssistantError("connector_scope", "该账号不属于当前运行")
        adapter = self.platforms.get(event.platform, event.account)
        capabilities = {c.name: c for c in adapter.capabilities()}
        capability = capabilities.get(proposal["capability"])
        if not capability:
            raise AssistantError("unknown_capability", "平台没有声明该能力")
        if run["read_only"] and capability.effect != "read":
            raise AssistantError("action_disabled", "本次运行只读")
        validate(proposal["arguments"], capability.parameters)
        if context_guard:
            context_guard()
        # Native target fields are validated by the connector; event scope is frozen by the core.
        key = stable_key("dispatch", event.platform, event.account, event.id, capability.name)
        quota_key = None
        with self.store.lock, self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT * FROM core_actions WHERE dedupe=?", (key,)).fetchone()
            # An explicit operator retry can revisit a confirmed no-submit. The
            # model's ordinary retries remain limited to recognized transient causes.
            if previous and previous["status"] == "cancelled" and (
                    operator_retry_cancelled or retry_unsent and delivery.retryable(previous, self.store)):
                db.execute("UPDATE core_actions SET dedupe=? WHERE id=? AND status='cancelled'",
                           (key + ":retired:" + previous["id"], previous["id"]))
                previous = None
            if not previous:
                if hasattr(adapter, "guard_reply_commit"):
                    adapter.guard_reply_commit(event)
                if not getattr(adapter, "manages_action_quota", False):
                    from .action_budget import require

                    allowance = require(self, adapter, db)
                    quota_key = allowance["key"]
                    self.store.set_state(quota_key, allowance["used"] + 1, db)
                action_id = uuid.uuid4().hex
                created = self.clock().isoformat()
                body = {"event": event.as_dict(), "arguments": proposal["arguments"]}
                if preset_id:
                    body["preset_id"] = preset_id
                if disclosure:
                    body["disclosure"] = disclosure
                db.execute("INSERT INTO core_actions VALUES (?,?,?,?,?,?,?,?,?,?)", (
                    action_id, key, run["generation"], event.platform, event.account, capability.name,
                    self.store.ledger_encode("core_actions.body", body), "dispatching", None, created))
                if getattr(self.store, 'backend', None) == 'postgres':
                    from .source_retention import action_refs

                    action_refs(db, action_id, body)
        if previous:
            result = {**(self.store.ledger_decode("core_actions.result", previous["result"]) if previous["result"] else {}), "id": previous["id"],
                      "status": previous["status"], "duplicate": True}
            if "history_pruned" in previous.keys() and previous["history_pruned"]:
                return result
            body = self.store.ledger_decode("core_actions.body", previous["body"])
            self._record_reply(Event.from_dict(body["event"]),
                               {"capability": previous["capability"], "arguments": body["arguments"]},
                               result, previous["created"], body.get("disclosure"), body.get("preset_id"))
            return result
        policy_version = self.store.read("policy")["version"]

        def guard():
            try:
                self.guard(run["generation"])
                if self.store.read("policy")["version"] != policy_version:
                    raise AssistantError("policy_changed", "派发前策略发生变化")
                if context_guard:
                    context_guard()
            except AssistantError:
                raise AssistantError("core_before_send_cancelled", "派发前运行或策略发生变化") from None

        try:
            guard()
            with timing_span("platform.execute"):
                outcome = await adapter.execute(capability.name, {**proposal["arguments"], "_event": event.as_dict(),
                                                                  "_retry_unsent": retry_unsent,
                                                                  "_disclosure": disclosure}, guard=guard)
            if not isinstance(outcome, ActionResult):
                outcome = ActionResult("uncertain", error="invalid_connector_result")
        except AssistantError as exc:
            # Only connectors know whether a rejected operation had any side effect.
            outcome = ActionResult("cancelled" if exc.code == "core_before_send_cancelled" else "uncertain", error=exc.code)
        except Exception:
            outcome = ActionResult("uncertain", error="transport_or_unknown")
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE core_actions SET status=?,result=? WHERE id=?", (
                outcome.status, self.store.ledger_encode("core_actions.result", asdict(outcome)), action_id))
            if outcome.status == "cancelled" and quota_key is not None:
                # The connector guarantees no remote side effect on cancellation.
                # Keep uncertain receipts charged, but do not spend an allowance
                # solely because the last guard observed a pause/config change.
                self.store.set_state(quota_key, max(0, self.store.state(quota_key, 0, db) - 1), db)
        result = {"id": action_id, **asdict(outcome)}
        self._record_reply(event, proposal, result, created, disclosure, preset_id)
        return result
