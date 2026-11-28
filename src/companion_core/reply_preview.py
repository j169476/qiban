"""Compile a role request template without loading any runtime source or contacting a model."""
from dataclasses import fields

from . import matter_runner, reply_pipeline, role_actions
from .backlog_context import summary_schema_for
from .contracts import ActorRef, Capability, Event
from .decision import DecisionService
from .memory_maintenance import RECALL_SCHEMA
from .privacy import mask
from .reminder_runner import reminder_schema
from .schema import IDENTITY_PROPOSALS, obj
from .structured_output import strict_schema


def slot(name):
    return "{{" + name + "}}"


def _fields(prefix, names):
    return {name: slot(prefix + "." + name) for name in names}


def _templates(scene, config, public_action_schema, reply_capability):
    event = _fields("event", [field.name for field in fields(Event)] + ["id", "thread"])
    event.update(visibility=scene, actor=_fields("event.actor", [field.name for field in fields(ActorRef)]))
    recipient = _fields("recipient", ("id", "platform", "origin", "latest_speaker", "origin_conversation",
                                      "previously_contacted", "known_context"))
    recipient["audience"] = scene
    contact = slot("contacts[].id")
    contacts = {contact: {}}
    cap = reply_capability or Capability("message.reply", "发送会话消息", obj({"text": {"type": "string", "minLength": 1,
                                                                              "maxLength": 12000}}))
    offered = reply_pipeline.offered(config, role_actions.capabilities([cap], contacts)
                                     if reply_pipeline.enabled(config, "tools") else [cap], scene)
    if reply_capability is None and reply_pipeline.enabled(config, "tools"):
        # The workbench picks a scene, not a live connector or its permitted actions.
        offered.append(Capability(slot("capabilities[].name"), slot("capabilities[].description"),
                                  obj({}), slot("capabilities[].effect")))
    common = {
        "persona": slot("persona"), "foundation_memories": slot("foundation_memories"),
        "conversation": _fields("conversation", ("turns", "recalled", "summary", "truncated", "context_chars")),
        "memory": _fields("memory", ("records", "catalog", "catalog_chars", "catalog_truncated", "context_chars")),
    }
    incoming = {
        **common, "event": event, "runtime": _fields("runtime", ("read_only",)),
        "role_activity": {"contacts": [{"id": contact, "known_context": slot("contacts[].known_context")}],
                          "waiting": [{"id": slot("waiting[].id")}], "more_contacts": slot("more_contacts"),
                          "now": slot("now")},
        "capabilities": [c.as_dict() for c in offered], "identity": slot("identity"),
        "identity_evidence": slot("identity_evidence"), "person_profile": slot("person_profile"),
        "social_relations": slot("social_relations"), "relationship_updates": slot("relationship_updates"),
        "shared_expression": slot("shared_expression"), "reviewed_fragments": slot("reviewed_fragments"),
        "event_material": {"images_read": slot("event_material.images_read"),
                           "files": {"items": slot("event_material.files.items")},
                           "stickers": {"items": slot("event_material.stickers.items")}},
    }
    if scene in ("private", "public"):
        incoming["expression_choices"] = slot("expression_choices")
    if scene == "private":
        incoming.update(private_growth=slot("private_growth"), growth_evidence=slot("growth_evidence"),
                        current_emotion=slot("current_emotion"), personal_facts={"items": slot("personal_facts.items")})
    _, decision = DecisionService.specification(reply_pipeline.project(config, "decision", incoming), offered, config)
    address = {"recipient": recipient, "focus": slot("focus"), "move": slot("move"),
               "matter_material": slot("matter_material")}
    public_tools = {"wait": "这次不活动", slot("available_tools[]"): slot("available_tools[].description")}
    return {
        "decision": (incoming, decision),
        "identity": ({"candidates": slot("candidates"), "identity_evidence": slot("identity_evidence")},
                     obj({"identity_proposals": IDENTITY_PROPOSALS})),
        "recall": ({"query": slot("query")}, RECALL_SCHEMA),
        "compact": ({"units": slot("units")}, summary_schema_for(4000)),
        "wake": ({**common, "contacts": [{"id": contact}], "provided": slot("provided"),
                  "more_contacts": slot("more_contacts"), "origin": slot("origin"), "own_note": slot("own_note"),
                  "previous_result": slot("previous_result"), "audience": scene, "now": slot("now")},
                 matter_runner.wake_schema(contacts, more=True)),
        "purpose": (address, matter_runner.PURPOSE),
        "draft": ({**address, **common, "provided": slot("provided"), "purpose": slot("purpose"), "audience": scene,
                   "now": slot("now")}, matter_runner.REPLY),
        "reminder": ({**common, "clue": slot("clue"), "audience": scene, "due_at": slot("due_at"), "now": slot("now"),
                      **({"recipient": slot("recipient")} if scene == "group" else {})}, reminder_schema(scene == "group")),
        "polish": ({"draft": slot("draft"), "audience": scene}, reply_pipeline.polish_schema(
            reply_pipeline.text_limit(cap.parameters))),
        "public_wake": ({"available_tools": public_tools, "now": slot("now"), "persona": slot("persona"),
                         "foundation_memories": slot("foundation_memories")}, obj({"tool": {"enum": list(public_tools)}})),
        "public_action": ({"material": slot("material"), **common}, public_action_schema),
    }


def _runtime_bounds(schema, stage, has_capability):
    """Replace only bounds set by a live budget, contact page or transport capability."""
    if isinstance(schema, list):
        for item in schema:
            _runtime_bounds(item, stage, has_capability)
    if not isinstance(schema, dict):
        return
    props = schema.get("properties", {})
    if props.get("capability", {}).get("const") == slot("capabilities[].name"):
        props["arguments"] = slot("capabilities[].parameters")
    if "maxItems" in props.get("targets", {}):
        props["targets"]["maxItems"] = slot("contacts.count")
    if "maxLength" in props.get("text", {}):
        if stage == "compact":
            props["text"]["maxLength"] = slot("summary_text_limit")
        elif not has_capability and stage in ("decision", "polish") and props["text"]["maxLength"] == 12000:
            props["text"]["maxLength"] = slot("reply_text_limit")
    for value in schema.values():
        _runtime_bounds(value, stage, has_capability)


def _slot_paths(value, path):
    if isinstance(value, dict):
        for key, field in value.items():
            if key != "application_reply_guidance":
                yield from _slot_paths(field, path + "." + key)
    elif isinstance(value, list):
        for i, field in enumerate(value):
            yield from _slot_paths(field, f"{path}[{i}]")
    elif isinstance(value, str) and value.startswith("{{") and value.endswith("}}"):
        yield path


def stages(config, scene, settings=None, *, public_action_schema=None, reply_capability=None, combine_recipients=False):
    """The templates describe pre-delivery material. Actual sizes are known only at runtime."""
    templates = _templates(scene, config, public_action_schema, reply_capability)
    result = []
    labels = dict(reply_pipeline.STAGES)
    if combine_recipients and reply_pipeline.can_compose(config, scene):
        draft, schema = templates["draft"]
        templates["compose"] = ({k: v for k, v in draft.items() if k != "purpose"}, schema)
        labels["compose"] = "收件人的来意与正文"
        labels["purpose"] = "整理来意（分段执行时）"
        labels["draft"] = "收件会话正文（已有来意或分段执行时）"
    for stage, label in labels.items():
        material, schema = templates[stage]
        active = (schema is not None and (stage == "compose" or reply_pipeline.stage_enabled(config, stage))
                  and (not stage.startswith("public_") or scene == "public"))
        context, output, prompt = {}, {}, ""
        if active:
            prompt = reply_pipeline.instructions(config, stage)
            if stage not in ("identity", "recall", "compact"):
                material["context_selection"] = {"limited": slot("context_selection.limited")}
            context = mask(reply_pipeline.stage_material(config, stage, material))
            output = strict_schema(schema)
            _runtime_bounds(output, stage, reply_capability is not None)
        result.append({"id": stage, "label": label, "enabled": active, "instructions": prompt,
                       "request_structure": {"context": context, "output_schema": output},
                       "context": context, "schema": output,
                       "runtime_slots": [*_slot_paths(context, "context"), *_slot_paths(output, "schema")]})
    return result
