"""Authenticated desktop operations for the real reply context workbench."""
from companion_core import context_workspace as workspace
from companion_core.context_budget import pack
from companion_core.decision import DecisionService
from companion_core.errors import AssistantError
from companion_core.structured_output import strict_schema

from . import desktop_context_presets, desktop_context_sources

FIELDS = {
    **desktop_context_presets.FIELDS, **desktop_context_sources.FIELDS,
    "workspace.capabilities": set(), "context.workspace": set(),
    "context.preview_config": {"scene", "config"},
    "context.history": {"after"},
}


def operate(manager, request, op, args):
    from . import desktop_learning

    manager.authority.require(request, administrator=True)
    store = manager.store
    if op == "workspace.capabilities":
        result = {"operations": sorted(FIELDS.keys() | desktop_learning.FIELDS.keys()),
                  "context_routes": ["local", "qq", "wechat", "bili_private", "bilibili"],
                  "context_scope": "installation", "preview_source": "template",
                  "trace_detail": "reply_trace.detail", "learning_index": "background_on_demand"}
    elif op.startswith("learning."):
        result = desktop_learning.operate(manager, request, op, args)
    elif op in desktop_context_sources.FIELDS:
        result = desktop_context_sources.operate(manager, request, op, args)
    elif op in desktop_context_presets.FIELDS:
        result = desktop_context_presets.operate(manager, request, op, args)
    elif op == "context.workspace":
        result = workspace.state(store)
    elif op == "context.history":
        items = []
        item = workspace.revision(store, args["after"])
        if args["after"] is not None and item["parent"] is not None:
            item = workspace.revision(store, item["parent"])
        while len(items) < 25:
            items.append({key: value for key, value in item.items() if key != "config"})
            if item["parent"] is None:
                break
            item = workspace.revision(store, item["parent"])
        result = {"items": items, "after": items[-1]["version"] if items[-1]["parent"] else None}
    elif op == "context.preview_config":
        from companion_core import reply_preview
        scene = args["scene"]
        if scene not in workspace.SCENES:
            raise AssistantError("workspace_config", "请选择一个可用场景")
        mode = args.get("mode", "combined")
        if mode not in ("template", "budget", "combined"):
            raise AssistantError("workspace_config", "请选择预览或预算试算")
        workspace.validate_effective(store, args["config"])
        draft = {"version": "preview", "config": workspace.pipeline.upgrade(args["config"])}
        result = {"source": "template" if mode == "template" else "synthetic", "scene": scene}
        if mode != "budget":
            from bili_assistant.cognition import DECISION_SCHEMA
            from companion_codex.plan_web import role_input
            result["stages"] = reply_preview.stages(draft["config"], scene, public_action_schema=DECISION_SCHEMA,
                                                   combine_recipients=True)
            for stage in result["stages"]:
                if stage["enabled"]:
                    stage["request_structure"]["input"] = role_input(
                        "{{instructions}}" if stage["instructions"] else "", "{{context}}")
        if mode != "template":
            result["reports"] = budget_reports(store, scene, draft)
            result["excluded"] = [] if scene == "private" else [{"layer": "personal_facts", "reason": "private_scope"}]
    else:
        raise AssistantError("invalid_operation", "未知操作")
    manager.authority.require(request, administrator=True)
    return result


def budget_reports(store, scene, draft):
    context = {"event": {"text": "我们上次聊到哪儿了？", "visibility": scene},
               "runtime": {"read_only": False}, "conversation": {"turns": [], "recalled": [],
               "summary": {"content": "一起讨论过看展的计划。"}}}
    if scene == "private":
        context["personal_facts"] = {"items": [{"id": "demo-name", "attribute": "preferred_name",
                                                 "status": "active", "value": "小禾"}]}
    reports = {}
    settings = store.read("companion")["data"]
    for name, record in (("active", workspace.revision(store)), ("draft", draft)):
        material = dict(context)
        workspace.apply_guidance(material, record, scene)
        instructions, schema = DecisionService.specification(material, [], record["config"])
        _, reports[name] = pack(material, workspace.policy(settings, record), instructions, strict_schema(schema))
    return reports
