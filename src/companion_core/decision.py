"""Model-independent structured decisions and evidence-based identity instructions."""
from jsonschema import ValidationError, validate

from .errors import AssistantError
from .schema import IDENTITY_PROPOSALS, obj

IDENTITY_INSTRUCTIONS = (
    "identity_proposals 仅可引用 identity_evidence 或 backlog.units 中 kind=original 的可见原文，"
    "逐字复制该事件的 version。同一事件只引用一个已提供的连续片段。"
    "quote 必须为原文连续片段，不能改字、改标点或省略中间内容。"
    "仅第一人称明确提供自己的其他平台账号可以产生 claim；转述、引用、他人的号码、昵称和头像相同不算。"
    "声明微信号时使用本人给出的原始标识；不知道微信接入账号时将 right.scope 留空。"
    "correspondence 必须针对已有 suspected 关联，双方独立消息中的具体共同经历或约定形成对应；"
    "泛泛相似爱好、语气、转发同一文本不足以确认。证据矛盾用 contradiction。"
    "身份判断不授予管理权限，也不允许把其他会话的私聊原文放进回复。"
)


SKILL_APPLICATION = (
    "先看对方这次要什么，再核对已提供的技能卡的具体做法、适用条件、局限与对方反馈。"
    "当有一种已学方法明显适合这次交流时，把该方法有辨识度的一步自然写进实际回复，用自己的话表达。"
    "对方要直接答案、拒绝这种方式或材料缺乏依据时，直接按本轮要求回应。无需报出技能卡名。"
)


class DecisionService:
    def __init__(self, model):
        self.model = model

    async def generate(self, instructions, context, output_schema, images=(), *, role_request=False, **options):
        generate = getattr(self.model, "generate_role", self.model.generate) if role_request else self.model.generate
        result = await generate(instructions, context, output_schema, images, **options)
        value = result.get("result") if options.get("native") and isinstance(result, dict) else result
        if isinstance(context, dict) and context.get("runtime", {}).get("read_only") and isinstance(value, dict):
            action = value.get("action")
            allowed = {c["name"] for c in context.get("capabilities", []) if c.get("effect") == "read"}
            if isinstance(action, dict) and action.get("capability") not in allowed:
                # A stale/model-ignored capability must not turn valid read-only learning into
                # an endlessly retried inbox item. All other output still passes the schema.
                value = {**value, "action": None}
                result = {**result, "result": value} if options.get("native") else value
        try:
            validate(value, output_schema)
        except ValidationError:
            raise AssistantError("model_output_invalid", "模型结果未通过核心结构校验") from None
        return result

    @staticmethod
    def specification(context, capabilities, config=None):
        from . import reply_pipeline as pipeline
        from .context_workspace import DEFAULT
        from .interaction_growth import UPDATE
        from .temporal_facts import UPDATES

        config = config or DEFAULT
        instructions = pipeline.instructions(config, "decision")
        if all(not pipeline.enabled(config, key) for key in ("tools", "growth", "relations", "memory_records")):
            cap = next((c for c in capabilities if c.name == "message.reply"), None)
            maximum = pipeline.text_limit(cap.parameters) if cap else 4000
            return instructions, obj({"text": {"type": "string", "maxLength": maximum}})
        if not pipeline.enabled(config, "tools"):
            capabilities = [c for c in capabilities if c.name == "message.reply"]
        variants = [obj({"capability": {"const": c.name}, "arguments": c.parameters}) for c in capabilities]
        schema = obj({
            "note": {"type": "string", "maxLength": 2000},
            "action": {"anyOf": [{"type": "null"}, *variants]},
            "memories": {"type": "array", "maxItems": 3, "items": {"type": "string", "maxLength": 4000}},
            "identity_proposals": IDENTITY_PROPOSALS,
        })
        schema["properties"]["relationship"] = {"anyOf": [{"type": "null"}, obj({
            "delta": {"type": "integer", "minimum": -3, "maximum": 3},
            "impression": {"type": "string", "maxLength": 2000},
            "facts": {"type": "array", "items": {"type": "string", "maxLength": 400}, "maxItems": 6},
        })]}
        if "personal_facts" in context:
            schema["properties"]["fact_updates"] = UPDATES
        schema["properties"]["growth_update"] = {"anyOf": [{"type": "null"}, UPDATE]}
        from . import expression_learning, expression_patterns
        if context.get("expression_choices"):
            schema["properties"]["expression_cue"] = {"enum": [None, *expression_learning.HABITS]}
            schema["properties"]["expression_signal"] = expression_patterns.OPTIONAL
        if activity := context.get("role_activity"):
            from .role_actions import continuation_schema
            schema["properties"]["continuation"] = {"anyOf":[{"type":"null"},
                continuation_schema(activity.get("waiting", ()), more=activity.get("more_contacts"),
                                    timers_only=activity.get("timers_only", False))]}
            if not activity.get("timers_only"):
                schema["properties"]["matter_material"] = {"type":"array","maxItems":5,"default":[],
                    "items":{"type":"string","minLength":1,"maxLength":200}}
        for layer, properties in (("memory_records", ("memories", "fact_updates")),
                                  ("relations", ("relationship", "identity_proposals")),
                                  ("growth", ("growth_update", "expression_signal", "expression_cue"))):
            if not pipeline.enabled(config, layer):
                for name in properties:
                    schema["properties"].pop(name, None)
                    if name in schema["required"]:
                        schema["required"].remove(name)
        return instructions, schema

    async def decide(self, context, capabilities, *, context_policy=None, workspace=None, prepare_context=None, context_ready=None, **options):
        from . import reply_pipeline as pipeline
        from .context_workspace import DEFAULT

        config = workspace or DEFAULT
        selected = pipeline.project(config, "decision", context)
        instructions, schema = self.specification(selected, capabilities, config)
        # D23: attachment bodies must not consume the chat summarizer's input
        # or trigger additional summary calls. Pack their excerpts only after
        # the existing chat/persona/memory allocation is complete.
        from copy import deepcopy

        from .reply_trace import CURRENT, point
        from .structured_output import strict_schema

        context = deepcopy(context)
        attachment_texts = context.get('event_material', {}).pop('attachment_texts', [])
        files = context.get('event_material', {}).pop('files', None)
        stickers = context.get('event_material', {}).pop('stickers', None)
        if attachment_texts:
            from .media_text import install_notice

            install_notice(context, attachment_texts)
        if prepare_context is not None:
            context, batch_report = await prepare_context(context, instructions, strict_schema(schema))
            point('backlog_context', coverage=batch_report['coverage'],
                  source_count=len(batch_report['sources']), summary_calls=batch_report['summary_calls'],
                  summaries_reused=batch_report['summaries_reused'],
                  selection=batch_report.get('selection'), history_status=batch_report.get('history_status'))
        if attachment_texts:
            context.setdefault('event_material', {})['attachment_texts'] = attachment_texts
        if stickers is not None:
            context.setdefault('event_material', {})['stickers'] = stickers
        if files is not None:
            context.setdefault('event_material', {})['files'] = files
        instructions, context, report = pipeline.prepare(config, "decision", context, schema, context_policy,
                                                          explain=CURRENT.get() is not None)
        # Budget selection can drop every file/sticker or the evidence for a growth update.
        # The final contract only shrinks after packing; no second model call or larger packet.
        available = pipeline.offered(config, capabilities, context.get("event", {}).get("visibility"),
                                     material=context.get("event_material", {}))
        if available != capabilities:
            _, schema = self.specification(context, available, config)
            if "capabilities" in context:
                names = {cap.name for cap in available}
                context["capabilities"] = [tool for tool in context["capabilities"] if tool["name"] in names]
        growth_omitted = context.get("private_growth", {}).get("context_omitted")
        if growth_omitted:
            schema["properties"].pop("growth_update", None)
        if available != capabilities or growth_omitted:
            from .context_budget import measure
            report["after"] = measure(context, instructions, strict_schema(schema))
        point("context_budget", **report)
        if context_ready is not None:
            await context_ready(context)
        result = await self.generate(instructions, context, schema, **options)
        if "action" not in schema["properties"]:
            text = result["text"].strip()
            reply = text and any(c.name == "message.reply" and c.effect != "read" for c in capabilities)
            result = {"note": "", "action": {"capability": "message.reply", "arguments": {"text": text}} if reply else None}
        result.setdefault("memories", [])
        result.setdefault("identity_proposals", [])
        if context.get("private_growth", {}).get("context_omitted") and result.get("growth_update"):
            raise AssistantError("model_output_invalid", "未提供成长依据时不能生成成长更新")
        return result
