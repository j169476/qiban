"""Resume one tool decision or one recipient-specific delivery on each scheduled wake."""

from dataclasses import asdict
from uuid import uuid4

from jsonschema import Draft202012Validator

from . import context_workspace, matter_speakers, privacy, reply_pipeline, role_actions
from . import role_matters as matters
from .contracts import ActionResult, stable_key
from .errors import AssistantError
from .governance import GovernedContext
from .schema import obj


def prepare(core, pinned, stage, material, schema):
    settings = context_workspace.policy(core.store.read("companion")["data"], pinned)
    return reply_pipeline.prepare(pinned["config"], stage, material, schema, settings)[:2]


async def decide(core, pinned, stage, material, schema, guard, *, packet=None):
    from .observability import stage as observe
    prompt, prepared = packet if packet is not None else prepare(core, pinned, stage, material, schema)

    def checked():
        guard()
        if context_workspace.revision(core.store)["version"] != pinned["version"]:
            raise AssistantError("context_changed", "模型资料方案已变化")

    with observe("reply." + stage):
        return await core.model(prompt, prepared, schema, guard=checked, reserve_for_replies=1)


REPLY = obj({"send": {"type": "boolean"}, "text": {"type": "string", "maxLength": 300}})
PURPOSE = obj({"purpose": {"type": "string", "maxLength": 240}})

def wake_schema(contacts, *, more=False):
    fields = {}
    if contacts:
        fields["targets"] = role_actions.target_choices(contacts, minimum=0)
    fields["continuation"] = role_actions.continuation_schema(more=more)
    return obj(fields)


def materials(core, event, body):
    store = core.store
    access = GovernedContext(store, event)
    records = []
    pins = []
    crossed = []
    for ref in body["sources"]:
        try:
            src = matters.latest(store, ref)
        except AssistantError:
            continue
        key = "event/" + src.id
        if (
            src.thread == event.thread
            and access.access.can_read(access.request, key)
            and privacy.raw_allowed(store, access.request, key)
        ):
            access.resources.add(key)
            assertion = ref.get("assertion", body["cue"] if ref == body["sources"][0] else src.text)
            text = assertion if assertion in src.text else privacy.mask(src.text)
            records.append(
                {
                    "text": privacy.mask(text)[:500],
                    "said_at": src.occurred_at,
                    "speaker": ref["contact"],
                    "source": src.id,
                }
            )
        else:
            crossed.append(key)
    if crossed:
        values, pins = privacy.project(store, event, crossed)
        records.extend(values)
        access.fragment_pins.extend(pins)
    persona = access.persona_context()
    from .matter_material import project

    working, check_working = project(store, event, body)
    if working.records:
        persona["matter_material"] = working.records
    # A configured relationship describes the role. Its owner's identifying fields are not
    # evidence for addressing someone else. A reviewed name can still enter through records.
    card = persona.get("persona", {})
    if card.get("relationship_baseline"):
        from .person_baseline import matches

        matched = event.visibility == "private" and matches(store, event.actor)
        if not matched:
            persona["persona"] = {k: v for k, v in card.items() if k != "relationship_baseline"}
        access.guards.append(lambda: _check_relationship(store, event, matched))
    query = " ".join(rec["text"] for rec in records)[-200:]
    if (
        not query
        and access.access.can_read(access.request, "event/" + event.id)
        and privacy.raw_allowed(store, access.request, "event/" + event.id)
    ):
        access.resources.add("event/" + event.id)
        query = privacy.mask(event.text)[:160]
    if query:
        persona["memory"] = access.memory(query, only_current_member=event.visibility == "group")
    from . import conversations

    target = core.conversation_scope(event)
    tid = conversations.thread_id(target["account"], target["channel"], target["key"])
    signature = access.conversation_signature(target["account"], tid)
    persona["conversation"] = access.conversation(
        target["account"],
        tid,
        query=query,
        only_sender=target["sender_uid"] if event.visibility == "group" else None,
    )
    access.freeze()

    def check():
        access.check()
        check_working()
        privacy.check_projection(store, event, pins)
        if signature != access.conversation_signature(target["account"], tid):
            raise AssistantError("context_changed", "目标会话有新进展")

    check()
    return records, persona, check, access, working


def delivery_context(store, event, body, step, working):
    recipient = step["target"]
    # Only reviewed, socially visible recipient evidence enters this small brief.
    # Never use an incidental name from the originating conversation to label a target.
    values, pins = privacy.project(store, event, role_actions.contact_roots(store, event), limit=8)
    anchors = []
    anchor_pins = []
    with store.db() as db:
        for value, pin in zip(values, pins):
            if value["category"] not in {"ordinary", "name"}:
                continue
            row = db.execute("SELECT * FROM privacy_slices WHERE id=? AND version=?", pin).fetchone()
            if row and privacy.level(store, row, privacy.unpack(store, row)) == "social":
                anchors.append(value["text"][:120])
                anchor_pins.append(pin)
            if len(anchors) == 2:
                break
    grounded = {i for key in step.get("focus_refs", ()) for i in working.positions.get(key, ())}
    focus = [
        i
        for i, row in enumerate(working.records)
        if i in grounded or any(
            phrase and (phrase in row["text"] or row["text"] in phrase) for phrase in step.get("focus", ())
        )
    ]
    prompts = body.get("prompts", {})
    return {
        "recipient": {
            "id": recipient,
            "platform": event.platform,
            "audience": event.visibility,
            "origin": recipient == body["origin"],
            "latest_speaker": recipient == body["sources"][-1]["contact"],
            "origin_conversation": event.thread == body["sources"][0]["thread"],
            "previously_contacted": recipient in prompts
            or any(item.get("conversation") == event.thread for item in prompts.values()),
            "known_context": anchors,
        },
        "move": step.get("move", "open"),
        "focus": focus,
    }, anchor_pins


def _check_relationship(store, event, expected):
    from .person_baseline import matches

    if (event.visibility == "private" and matches(store, event.actor)) != expected:
        raise AssistantError("context_changed", "收件会话的身份关联已改变")


async def tick(core, adapter, cores, *, combine_recipients=False):
    store = core.store
    run = core.guard()
    if run["read_only"] or run.get("reply_test"):
        return
    pinned = context_workspace.revision(store)
    if not reply_pipeline.enabled(pinned["config"], "tools"):
        return
    claimed = matters.claim(core, adapter.platform, adapter.account, pinned["config"])
    if not claimed:
        return
    identifier, attempt, version, body = claimed
    now = core.clock().timestamp()
    submitted = False

    def guard():
        core.guard(run["generation"])
        matters.latest(store, body["sources"][-1])
        _, _, _, basis = matters.resolve(cores, store, body["origin"], outbound=False)
        if basis != body["permission"]:
            raise AssistantError("matter_scope", "原会话许可已经改变")
        with store.db() as db:
            matters.owned(db, identifier, attempt, version)

    try:
        guard()
        if not body["steps"] or body["new_input"]:
            latest = matters.latest(store, body["sources"][-1])
            planner, _, _, _ = matters.resolve(cores, store, matters.contact_id(latest), outbound=False)
            records, persona, scope_check, planner_access, _ = materials(planner, latest, body)
            contacts, cursor, choices, pins = role_actions.destinations(
                planner, latest, cores, body.get("after_contact", "")
            )
            note = body.get("alarm_note")
            own_note = ""
            if note and note.get("contact") == matters.contact_id(latest):
                own_note = matters.scoped_text(store, latest, note, planner_access)
            planner_access.fragment_pins.extend(pins)
            planner_access.freeze()

            def plan_guard():
                guard()
                scope_check()
                privacy.check_projection(store, latest, pins)

            plan = await decide(
                planner, pinned, "wake",
                dict(
                    **persona,
                    provided=records,
                    contacts=choices,
                    more_contacts=bool(cursor),
                    origin=body["origin"],
                    own_note=own_note,
                    audience=latest.visibility,
                    previous_result=body.get("last_result"),
                    now=core.clock().isoformat(),
                ),
                wake_schema(contacts, more=bool(cursor)),
                guard=plan_guard,
            )
            with store.lock, store.db() as db:
                db.execute("BEGIN IMMEDIATE")
                plan_guard()
                row = matters.owned(db, identifier, attempt, version, for_update=True)
                role_actions.set_plan(
                    body,
                    plan.get("targets", []),
                    contacts,
                    plan["continuation"],
                    cursor,
                    now,
                    timer=bool(body.get("wake_at")) and not body["new_input"],
                    note=role_actions.memo(store, latest, planner_access.proof(), plan["continuation"]),
                    extracts=[r["text"] for r in persona.get("matter_material", ())],
                )
                body["failures"] = 0
                matters.advance(store, row, body, now, db)
            return
        step = body["steps"][0]
        sender, transport, event, basis = matters.resolve(cores, store, step["target"])
        if basis != step["basis"]:
            raise AssistantError("matter_scope", "收件会话许可已经改变")
        generation = sender.guard()["generation"]
        records, persona, scope_check, access, working = materials(sender, event, body)
        address, address_pins = delivery_context(store, event, body, step, working)
        persona.update(address)
        access.fragment_pins.extend(address_pins)
        named_records = [*working.records, *records]
        if event.visibility == "private":
            named_records.append({"speaker": step["target"]})
        labels, name_pins, check_speakers = matter_speakers.projection(store, event, named_records, governed=access)
        access.fragment_pins.extend(name_pins)
        if labels:
            access.freeze()
            if event.visibility == "private" and step["target"] in labels:
                # Preserve the stable target in the action and decorate only the model's audience brief.
                label = labels[step["target"]]
                persona["recipient"] = {**address["recipient"],
                                       **(label if isinstance(label, dict) else {"address_name": label})}
            if working.records:
                persona["matter_material"] = matter_speakers.display(working.records, labels)
            records = matter_speakers.display(records, labels)
        working_snapshot = {
            "working_sources": body.get("working_sources", []),
            "working_fragments": body.get("working_fragments", []),
            "evidence": working.footprint(),
        }

        def send_guard():
            guard()
            sender.guard(generation)
            _, _, anchor, current = matters.resolve(cores, store, step["target"])
            if anchor.id != event.id or current != basis:
                raise AssistantError("context_changed", "收件会话已有新进展")
            scope_check()
            if delivery_context(store, event, body, step, working) != (address, address_pins):
                raise AssistantError("context_changed", "收件会话的可用依据已变化")
            check_speakers()

        if event.visibility == "group":
            from .group_modes import initiative_slot
            from .reminders import scope_for

            with store.lock, store.db() as db:
                db.execute("BEGIN IMMEDIATE")
                send_guard()
                row = matters.owned(db, identifier, attempt, version, for_update=True)
                available = initiative_slot(store, scope_for(store, event), sender.clock(), db, reserve=True)
                if available > now:
                    matters.update(store, row, body, "ready", available, db=db)
                    return
        legacy_key = stable_key("role-chat-purpose", step["id"], address, address_pins, working.signature, pinned["version"])
        name_signature = matter_speakers.signature(labels, name_pins) if labels else None
        purpose_key = stable_key(legacy_key, name_signature) if labels else legacy_key
        cached = step.get("purpose", {})
        needs_brief = (reply_pipeline.enabled(pinned["config"], "purpose") and body.get("form_purpose")
                       and cached.get("signature") not in (legacy_key, purpose_key))
        draft_material = dict(**persona, provided=records, audience=event.visibility)
        combined = None
        if needs_brief and combine_recipients and reply_pipeline.can_compose(pinned["config"], event.visibility):
            try:
                draft_material["now"] = sender.clock().isoformat()
                combined = prepare(sender, pinned, "compose", draft_material, REPLY)
            except AssistantError as error:
                # Locally retry the original split when the combined fixed input cannot fit.
                if error.code != "context_budget":
                    raise
        if needs_brief and combined is None:
            # The portable generation receives only the source-bound working
            # material. The previous model's draft and private inputs stay local.
            material = {**address, "recipient":persona["recipient"], "matter_material": persona.get("matter_material", [])}
            brief = await decide(sender, pinned, "purpose", material, PURPOSE, send_guard)
            with store.lock, store.db() as db:
                db.execute("BEGIN IMMEDIATE")
                send_guard()
                matters.owned(db, identifier, attempt, version, for_update=True)
                step["purpose"] = {"text": privacy.mask(brief["purpose"]).strip(), "signature": purpose_key}
                db.execute(
                    "UPDATE role_matters SET body=? WHERE id=?",
                    (matters.pack(store, identifier, body), identifier),
                )
        if step.get("purpose", {}).get("signature") in (legacy_key, purpose_key):
            draft_material["purpose"] = step["purpose"]["text"]
        if combined is None:
            draft_material["now"] = sender.clock().isoformat()

        result = await decide(
            sender, pinned, "compose" if combined is not None else "draft", draft_material, REPLY,
            guard=send_guard, packet=combined,
        )
        text = privacy.mask(result["text"]).strip()
        if result["send"] and text and not (event.visibility == "group" and "@" in text):
            text = await reply_pipeline.polish(sender, pinned["config"], context_workspace.policy(
                store.read("companion")["data"], pinned), text, event.visibility, send_guard, maximum=300)
        with store.lock, store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            send_guard()
            row = matters.owned(db, identifier, attempt, version, for_update=True)
            body["action"] = "chat"
            body["recipient"] = step["target"]
            if not result["send"] or not text or event.visibility == "group" and "@" in text:
                body["steps"].pop(0)
                body["last_result"] = "skipped"
                matters.advance(store, row, body, now, db)
                return
            capability = next((cap for cap in transport.capabilities() if cap.name == "message.reply"), None)
            if capability is None or capability.effect == "read":
                raise AssistantError("matter_scope", "收件会话不再支持普通发送")
            if not Draft202012Validator(capability.parameters).is_valid({"text": text}):
                raise AssistantError("model_output_invalid", "正文不符合收件平台的发送约束")
            disclosure = working.disclosure(access.proof())
            journal = dict(
                event=event.as_dict(), arguments={"text": text}, matter=identifier, disclosure=disclosure
            )
            db.execute(
                "INSERT INTO core_actions(id,dedupe,generation,platform,account,capability,body,status,created) "
                "VALUES(?,?,?,?,?,'message.reply',?,'dispatching',?)",
                (
                    attempt,
                    step["id"],
                    generation,
                    event.platform,
                    event.account,
                    store.ledger_encode("core_actions.body", journal),
                    sender.clock().isoformat(),
                ),
            )
            from .source_retention import action_refs

            action_refs(db, attempt, journal)
            db.execute(
                "INSERT INTO matter_watches VALUES(?,?) ON CONFLICT DO NOTHING", (identifier, step["target"])
            )
        submitted = True
        receipt = await transport.deliver_reminder(event, text, attempt, {"id": identifier}, guard=send_guard)
        if not isinstance(receipt, ActionResult):
            receipt = ActionResult("uncertain")
        with store.lock, store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE core_actions SET status=?,result=? WHERE id=?",
                (receipt.status, store.ledger_encode("core_actions.result", asdict(receipt)), attempt),
            )
            row = db.execute("SELECT * FROM role_matters WHERE id=? FOR UPDATE", (identifier,)).fetchone()
            delivery = {"succeeded": "sent", "cancelled": "cancelled", "failed": "cancelled"}.get(
                receipt.status, "uncertain"
            )
            if row["status"] == "processing" and row["attempt"] == attempt:
                body = matters.unpack(store, row)
                from . import delivery as deliveries

                deferred = receipt.status == "cancelled" and receipt.error in deliveries.TEMPORARY | {
                    "reply_quota_exhausted",
                    "qq_provider_unavailable",
                }
                retries = step.get("unsent", 0)
                if deferred and retries < deliveries.MAX_DEFERRALS and not body.get("new_input"):
                    reason = "quota_exhausted" if receipt.error == "reply_quota_exhausted" else receipt.error
                    due = max(
                        now + 300,
                        deliveries.retry_at(sender.clock(), store.read("policy")["data"], reason).timestamp(),
                    )
                    body["steps"][0].update(
                        unsent=retries + 1, id=stable_key("role-unsent", step["id"], retries + 1)
                    )
                    matters.update(store, row, body, "ready", due, db=db)
                    return
                body["steps"].pop(0)
                body["last_result"] = delivery
                if delivery == "sent":
                    body["recipient"] = step["target"]
                    body.setdefault("prompts", {})[step["target"]] = {
                        "text": text,
                        "pins": disclosure["privacy"],
                        "disclosure": access.proof()["pins"],
                        "working": working_snapshot,
                        **({"speaker_proof": {"speakers": sorted(labels), "signature": name_signature}}
                           if labels else {}),
                        "source": event.id,
                        "conversation": event.thread,
                        "revision": matters.events.get(store, event.id)["version"],
                    }
                    matters.advance(store, row, body, now, db, delivery)
                else:
                    matters.update(
                        store,
                        row,
                        body,
                        "uncertain" if delivery == "uncertain" else "stopped",
                        0,
                        delivery=delivery,
                        db=db,
                    )
            elif row["status"] == "stopped":
                db.execute(
                    "UPDATE role_matters SET delivery=?,version=? WHERE id=?",
                    (delivery, uuid4().hex, identifier),
                )
                matters.touch(db, identifier)
        if receipt.status == "succeeded":
            sender._record_reply(
                event,
                {"capability": "message.reply", "arguments": {"text": text}},
                {"id": attempt, "status": "succeeded"},
                sender.clock().isoformat(),
                disclosure,
            )
    except AssistantError as exc:
        with store.lock, store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM role_matters WHERE id=? AND status='processing' AND attempt=?",
                (identifier, attempt),
            ).fetchone()
            if not row:
                return
            body = matters.unpack(store, row)
            if submitted:
                db.execute(
                    "UPDATE core_actions SET status='uncertain' WHERE id=? AND status='dispatching'",
                    (attempt,),
                )
                matters.update(store, row, body, "uncertain", 0, delivery="uncertain", db=db)
            elif body.get("pending_plan"):
                matters.advance(store, row, body, now, db)
            elif exc.code == "role_alarm_time":
                body.update(steps=[], wake_at=None, next="wait", action="wait", new_input=False)
                matters.advance(store, row, body, now, db)
            elif exc.code in {"matter_scope", "reply_not_authorized", "access_denied", "unknown_evidence"}:
                matters.update(store, row, body, "stopped", 0, db=db)
            else:
                if exc.code == "model_quota":
                    from .delivery import retry_at

                    wake = retry_at(core.clock(), store.read("policy")["data"], exc.code).timestamp()
                elif body["new_input"]:
                    wake = now
                else:
                    retries = body.get("failures", 0) + 1
                    body["failures"] = retries
                    if retries >= 3:
                        body.update(steps=[], next="wait", wake_at=None, action="wait")
                        matters.advance(store, row, body, now, db)
                        return
                    wake = now + 300 * retries
                matters.update(store, row, body, "ready", wake, db=db)
