from copy import deepcopy

import pytest
from jsonschema import Draft202012Validator

from companion_core import matter_runner, reply_pipeline, role_actions
from companion_core.context_workspace import DEFAULT
from companion_core.contracts import Capability
from companion_core.decision import DecisionService
from companion_core.schema import obj
from companion_core.structured_output import restore_optional, strict_schema


def test_selected_recipients_and_evidence_share_one_contract():
    text = obj({"text": {"type": "string", "maxLength": 300}})
    original = Capability("message.reply", "回复", text)
    contacts = {"a": {}, "b": {}}
    cap, = role_actions.capabilities([original], contacts)
    packet = reply_pipeline.project(DEFAULT, "decision", {"capabilities": [cap.as_dict()]})
    assert packet["capabilities"] == [{"name": "message.reply", "effect": "write", "description": "发送会话消息"}]
    _, spec = DecisionService.specification(packet, [cap], DEFAULT)
    args = spec["properties"]["action"]["anyOf"][1]["properties"]["arguments"]
    wake = matter_runner.wake_schema(contacts)
    assert args["anyOf"][1]["properties"]["targets"]["items"] == wake["properties"]["targets"]["items"]
    assert "intentions" not in spec["properties"] and "intentions" not in wake["properties"]
    simple = {"targets": [{"recipient": "a"}]}
    assert Draft202012Validator(args).is_valid(simple)
    strict = {"targets": [{"recipient": "a", "move": None, "focus": None}]}
    assert Draft202012Validator(strict_schema(args)).is_valid(strict) and restore_optional(strict, args) == simple
    assert not Draft202012Validator(args).is_valid({"targets": [{"recipient": "unknown"}]})
    assert not Draft202012Validator(args).is_valid({**simple, "text": "来自其他会话的草稿"})
    assert not Draft202012Validator(original.parameters).is_valid(simple)
    assert original.parameters == text


def test_empty_page_can_wake_or_resume_without_cross_recipient_parameters():
    config = {**DEFAULT, "templates": {"tools": "我保留自己写的旧例子 intentions。"}}
    activity = {"contacts": [], "waiting": [], "more_contacts": False}
    def fields():
        instructions, schema = DecisionService.specification({"role_activity": activity}, [], config)
        assert config["templates"]["tools"] in instructions
        return schema["properties"]
    props = fields()
    assert "matter_material" in props and "identity_proposals" in props and "memories" in props
    control = props["continuation"]["anyOf"][1]["properties"]
    assert "matter" not in control and "alarm" in control["next"]["enum"] and "more_contacts" not in control["next"]["enum"]
    activity.update(waiting=[{"id": "existing"}], more_contacts=True)
    control = fields()["continuation"]["anyOf"][1]["properties"]
    assert control["matter"]["enum"] == [None, "existing"] and "more_contacts" in control["next"]["enum"]
    activity.update(waiting=[{"id": "old", "bound_timer": True}], timers_only=True, more_contacts=False)
    props = fields()
    assert "matter_material" not in props
    control = props["continuation"]["anyOf"][1]["properties"]
    assert control["matter"]["enum"] == ["old"] and set(control["next"]["enum"]) == {"end", "stop", "alarm"}
    assert set(matter_runner.wake_schema({})["properties"]) == {"continuation"}
    assert "more_contacts" in matter_runner.wake_schema({}, more=True)["properties"]["continuation"]["properties"]["next"]["enum"]


def test_media_output_variants_follow_supplied_material_and_keep_original_contract():
    args = {"anyOf": [obj({"text": {"type": "string"}}), obj({"file_ids": {"type": "array"}}),
                      obj({"sticker_id": {"type": "string"}})]}
    cap = Capability("message.reply", "回复", deepcopy(args))
    end = Capability("conversation.end", "结束群聊参与", obj({}))
    choices = [cap, end]
    private, = reply_pipeline.offered(DEFAULT, choices, "private", material={})
    assert private.parameters == args["anyOf"][0]
    group = reply_pipeline.offered(DEFAULT, choices, "group", material={"files": {"items": [{"id": "f"}]}})
    assert group[0].parameters["anyOf"] == args["anyOf"][:2] and group[1] == end
    assert cap.parameters == args


@pytest.mark.asyncio
@pytest.mark.parametrize("omitted", [False, True])
async def test_budgeted_growth_contract_matches_final_evidence(omitted):
    from companion_core.context_budget import measure

    source = {"event": {"text": "平时喜欢薄荷。", "visibility": "private"},
              "private_growth": {"reflection_due": False, "experience": "甲" * (24000 if omitted else 1)},
              "expression_choices": {"合成": "示例"}, "personal_facts": {"items": []}}
    config = deepcopy(DEFAULT)
    _, initial = DecisionService.specification(source, [], config)
    assert "growth_update" in initial["properties"]
    class Model:
        async def generate(self, prompt, packet, schema, images=()):
            assert bool(packet["private_growth"].get("context_omitted")) is omitted
            props = schema["properties"]
            assert ("growth_update" in props) is not omitted
            assert {"fact_updates", "memories", "identity_proposals", "expression_signal"} <= props.keys()
            assert measure(packet, prompt, strict_schema(schema))["chars"] < 18000
            result = {"note": "", "action": None, "memories": ["这次聊到了薄荷。"], "identity_proposals": []}
            update = {"emotion": None, "interests": [], "reflection": None}
            if not omitted:
                result["growth_update"] = update
            assert Draft202012Validator(schema).is_valid(result)
            assert Draft202012Validator(schema).is_valid({**result, "growth_update": update}) is not omitted
            return result
    result = await DecisionService(Model()).decide(source, [], workspace=config, context_policy={"reply_context_chars": 18000})
    assert result["memories"] == ["这次聊到了薄荷。"]
