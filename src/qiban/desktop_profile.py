"""One desktop database, with shared identity/configuration and Bilibili activity records."""
from dataclasses import replace

from jsonschema import Draft202012Validator

from bili_assistant import schema
from bili_assistant.profiles import migrate
from bili_assistant.profiles import profile as bridge_profile
from companion_core.errors import AssistantError
from companion_core.profiles import default_profile


def _base_profile():
    common = default_profile()
    schemas = dict(common.schemas)
    bili_only = schema.SCHEMAS.keys() - schemas.keys()
    shared_variants = {kind for kind in common.collections if kind in schema.SCHEMAS
                       and schemas[kind] != schema.SCHEMAS[kind]}
    for kind in bili_only:
        schemas[kind] = schema.SCHEMAS[kind]
    for kind in shared_variants:
        schemas[kind] = {"anyOf":[schemas[kind],schema.SCHEMAS[kind]]}

    def validate(kind, data):
        if kind in bili_only:
            return schema.validate(kind,data)
        try:
            return common.validate(kind,data)
        except AssistantError:
            if kind not in shared_variants:
                raise
            return schema.validate(kind,data)

    return replace(common,schemas=schemas,validator=validate,extra_tables={"videos"},migrator=migrate)


def desktop_profile(*, linux_defaults=False):
    desktop, bridge = _base_profile(), bridge_profile()
    schemas = dict(desktop.schemas)
    # Existing bridge records and desktop backups each have settings that the
    # other product did not store. Linux can retain both sets in one document.
    for kind in desktop.config:
        left, right = desktop.schemas[kind], bridge.schemas[kind]
        properties = {**left['properties'], **right['properties']}
        for key in left['properties'].keys() & right['properties'].keys():
            if left['properties'][key] != right['properties'][key]:
                properties[key] = {'anyOf': [left['properties'][key], right['properties'][key]]}
        schemas[kind] = {'type': 'object', 'properties': properties, 'additionalProperties': False,
                         'anyOf': [{'required': left['required']}, {'required': right['required']}]}

    def validate(kind, data):
        if kind not in desktop.config:
            return desktop.validate(kind, data)
        if not isinstance(data, dict):
            raise AssistantError('invalid_data', f'{kind}: 数据不符合结构约束')
        if data.keys() <= desktop.schemas[kind]['properties'].keys() and not linux_defaults:
            # Keep local Windows validation unchanged for its own document shapes.
            return desktop.validate(kind, data)
        validator = Draft202012Validator(schemas[kind], format_checker=Draft202012Validator.FORMAT_CHECKER)
        if not validator.is_valid(data):
            raise AssistantError('invalid_data', f'{kind}: 数据不符合结构约束')
        # Preserve source-specific checks (such as action quota rules) whenever
        # the document contains the platform's full set of required properties.
        for profile in (desktop, bridge):
            schema = profile.schemas[kind]
            view = {key: value for key, value in data.items() if key in schema['properties']}
            if set(schema['required']) <= view.keys() and Draft202012Validator(schema).is_valid(view):
                profile.validate(kind, view)
        return data

    defaults = dict(desktop.defaults)
    if linux_defaults:
        for kind in desktop.config:
            defaults[kind] = {**desktop.defaults[kind], **bridge.defaults[kind]}
    return replace(desktop, schemas=schemas, defaults=defaults, validator=validate)
