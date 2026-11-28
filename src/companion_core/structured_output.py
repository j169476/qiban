"""Adapt optional JSON fields for strict transports without relaxing domain validation."""
from copy import deepcopy

from jsonschema import Draft202012Validator


def nullable(schema):
    return Draft202012Validator(schema).is_valid(None)


def strict_schema(schema):
    def visit(node):
        if isinstance(node, list):
            return [visit(item) for item in node]
        if not isinstance(node, dict):
            return node
        result = {key: visit(value) for key, value in node.items() if key not in {"uniqueItems", "default", "properties"}}
        # JSON Schema permits enum/const without type; strict model transports
        # require the type explicitly, including nested tool discriminators.
        if "type" not in result and ("const" in node or "enum" in node):
            values = [node["const"]] if "const" in node else node["enum"]
            types = []
            for value in values:
                kind = ("null" if value is None else "boolean" if isinstance(value, bool)
                        else "integer" if isinstance(value, int) else "number" if isinstance(value, float)
                        else "string" if isinstance(value, str) else "array" if isinstance(value, list)
                        else "object" if isinstance(value, dict) else None)
                if kind and kind not in types:
                    types.append(kind)
            if types:
                result["type"] = types[0] if len(types) == 1 else types
        if "properties" in node:
            result["properties"] = {name: visit(value) for name, value in node["properties"].items()}
            required = set(node.get("required", []))
            for name, value in node["properties"].items():
                # A strict provider can emit the concrete default (e.g. []).
                # Optional legacy fields without a default still travel as null.
                if name not in required and "default" not in value and not nullable(value):
                    result["properties"][name] = {"anyOf": [result["properties"][name], {"type": "null"}]}
            result["required"] = list(node["properties"])
        return result

    return visit(schema)


def restore_optional(value, schema):
    """Only transport-added nulls become absent fields; required/unknown values survive validation."""
    if not isinstance(schema, dict):
        return deepcopy(value)
    for keyword in ("anyOf", "oneOf"):
        if keyword in schema:
            for variant in schema[keyword]:
                restored = restore_optional(value, variant)
                if Draft202012Validator(variant).is_valid(restored):
                    return restored
    if isinstance(value, dict):
        properties, required = schema.get("properties", {}), set(schema.get("required", []))
        return {key: restore_optional(item, properties.get(key, {})) for key, item in value.items()
                if not (key in properties and key not in required and item is None and not nullable(properties[key]))}
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        return [restore_optional(item, schema["items"]) for item in value]
    return deepcopy(value)
