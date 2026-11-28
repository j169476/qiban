"""Application reply settings. Revisions are immutable; each reply pins one."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from uuid import NAMESPACE_OID, uuid4, uuid5

from . import reply_pipeline as pipeline
from .context_budget import PROPERTIES
from .errors import AssistantError

HEAD = "reply-workspace:head"
PREFIX = "reply-workspace:version:"
PRESETS = "reply-workspace:preset:"
DEFAULT_PRESET = {"id": "default", "name": "默认", "revision": "initial"}
SCENES = ("private", "group", "public")
LAYERS = pipeline.LEGACY  # Existing budget priority slots.
DEFAULT = {"guidance": {}, "limits": {}, "order": list(pipeline.CATALOG), "disabled": ["polish"]}


def revision(store, version=None, db=None):
    version = store.state(HEAD, "initial", db) if version is None else version
    if version == "initial":
        return {"version": version, "parent": None, "config": deepcopy(DEFAULT), "at": None, "actor": None,
                "preset": DEFAULT_PRESET.copy()}
    if not isinstance(version, str) or len(version) != 32:
        raise AssistantError("workspace_version", "找不到该配置版本")
    record = store.state(PREFIX + version, None, db)
    if record is None:
        raise AssistantError("workspace_version", "找不到该配置版本")
    if "preset" not in record:
        record = {**record, "preset": {"id": uuid5(NAMESPACE_OID, PREFIX + version).hex,
                                      "name": "升级前方案", "revision": version}}
    return {**record, "config": pipeline.upgrade(record["config"])}


def validate_config(value):
    if not isinstance(value, dict) or set(value) - {"disabled", "templates"} != {"guidance", "limits", "order"}:
        raise AssistantError("workspace_config", "配置字段有误")
    guidance, limits, order = value["guidance"], value["limits"], value["order"]
    disabled = value.get("disabled", [])
    templates = value.get("templates", {})
    if (not isinstance(disabled, list) or
            any(not isinstance(v, str) or v not in pipeline.CATALOG or v == "reply" for v in disabled)
            or len(set(disabled)) != len(disabled)):
        raise AssistantError("workspace_config", "停用的资料层有误")
    if (not isinstance(guidance, dict) or set(guidance) - set(SCENES)
            or any(not isinstance(v, str) or len(v) > 2000 for v in guidance.values())
            or not isinstance(limits, dict) or set(limits) - set(PROPERTIES)
            or not isinstance(templates, dict) or set(templates) - pipeline.CATALOG.keys()
            or any(not isinstance(v, str) or len(v) > 8000 for v in templates.values())
            or not isinstance(order, list) or not all(isinstance(v, str) for v in order)
            or len(set(order)) != len(order) or set(order) not in (set(LAYERS), set(pipeline.CATALOG))):
        raise AssistantError("workspace_config", "场景说明、预算或资料顺序有误")
    for key, number in limits.items():
        if type(number) is not int or not PROPERTIES[key]["minimum"] <= number <= PROPERTIES[key]["maximum"]:
            raise AssistantError("workspace_config", "预算超出可用范围")


def state(store, db=None):
    active = revision(store, db=db)
    return {"active": active, "scenes": list(SCENES), "layers": list(LAYERS),
            "catalog": list(pipeline.CATALOG.values()),
            "stages": [{"id": k, "label": v} for k, v in pipeline.STAGES.items()]}


@contextmanager
def editing(store, args, authorize):
    with store.lock, store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        authorize()
        if store.state("desktop-last-restore", {}, db).get("status") == "assets_pending":
            raise AssistantError("restore_pending", "资料正在恢复")
        view = state(store, db)
        if "base" in args and args["base"] != view["active"]["version"]:
            raise AssistantError("edit_conflict", "当前方案已变更，请重新加载")
        yield db, view


def validate_effective(store, config):
    from .context_budget import DEFAULTS
    validate_config(config)
    effective = {**DEFAULTS, **store.read("companion")["data"], **config["limits"]}
    if effective["reply_context_tokens"] <= effective["reply_output_reserve"]:
        raise AssistantError("workspace_config", "输出预留必须小于总预算")


def apply_preset(store, db, view, preset, actor):
    config = preset["config"]
    validate_effective(store, config)
    identity = {k: preset[k] for k in DEFAULT_PRESET}
    head = view["active"]["version"]
    changed = sorted(k for k in set(config) | set(view["active"]["config"])
                     if config.get(k) != view["active"]["config"].get(k))
    if changed or view["active"]["preset"] != identity:
        version = uuid4().hex
        store.set_state(PREFIX + version, {"version": version, "parent": head, "config": config,
                        "actor": actor, "at": datetime.now(timezone.utc).isoformat(),
                        "action": "apply_preset", "changed": changed, "preset": identity}, db)
        head = version
        store.set_state(HEAD, head, db)
    return state(store, db)


def import_previous_settings(store, db):
    active = revision(store, db=db)
    preset = active["preset"]
    if preset["id"] != "default" and not store.state(PRESETS + preset["id"], db=db):
        store.set_state(PRESETS + preset["id"], {**preset, "config": active["config"]}, db)
    old_key = "reply-workspace:draft"
    draft = store.state(old_key, db=db)
    if draft:
        if pipeline.upgrade(draft["config"]) != active["config"]:
            identifier = uuid4().hex
            store.set_state(PRESETS + identifier, {"id": identifier, "name": "升级前草稿",
                            "revision": uuid4().hex, "config": draft["config"]}, db)
        db.execute("DELETE FROM state WHERE key=?", (old_key,))


def policy(settings, pinned):
    config = pipeline.upgrade(pinned["config"])
    return {**settings, **config["limits"], "workspace_order": [k for k in config["order"] if k in LAYERS],
            "workspace_disabled": config.get("disabled", []), "workspace_version": pinned["version"]}


def apply_guidance(context, pinned, visibility):
    text = pinned["config"]["guidance"].get(visibility)
    if text:
        context["application_reply_guidance"] = text
