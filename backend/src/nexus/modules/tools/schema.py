"""The JSON Schema subset Nexus accepts for tool arguments, and a validator for it (Phase 6).

A tool's ``inputSchema`` comes from its server. Nexus validates every argument object a model
produces against it **before** anything is sent, so the subset is deliberately small and fully
understood: a tool whose schema uses anything else is refused at registration
(``unsupported_tool_schema``) rather than validated loosely.

Supported: an ``object`` at the top with ``properties``, ``required`` and
``additionalProperties: false`` (always enforced, whatever the server says); property types
``string`` (``maxLength``, ``minLength``, ``enum``), ``integer`` and ``number`` (``minimum``,
``maximum``), ``boolean``, and ``array`` of those scalars (``maxItems``). ``description``,
``title`` and ``default`` are kept as documentation. No ``$ref``, combinators, patterns, formats
or nested objects.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

MAX_PROPERTIES: Final = 20
MAX_STRING: Final = 4000  # also the ceiling when a schema sets no maxLength
MAX_ITEMS: Final = 50
_DOC_KEYS: Final = frozenset({"description", "title", "default", "examples"})
_SCALARS: Final = frozenset({"string", "integer", "number", "boolean"})


class UnsupportedSchema(ValueError):  # noqa: N818 - a refusal, not an error
    pass


class InvalidArguments(ValueError):  # noqa: N818 - a refusal, not an error
    pass


def _check_scalar(name: str, spec: Mapping[str, Any], *, in_array: bool = False) -> dict[str, Any]:
    kind = spec.get("type")
    allowed = {"type", "enum", *_DOC_KEYS}
    if kind == "string":
        allowed |= {"maxLength", "minLength"}
    elif kind in ("integer", "number"):
        allowed |= {"minimum", "maximum"}
    elif kind == "boolean":
        pass
    elif kind == "array" and not in_array:
        allowed |= {"items", "maxItems"}
    else:
        raise UnsupportedSchema(f"{name}: type {kind!r}")
    extra = set(spec) - allowed
    if extra:
        raise UnsupportedSchema(f"{name}: {sorted(extra)}")
    clean = {k: v for k, v in spec.items() if k in allowed}
    if kind == "array":
        items = spec.get("items")
        if not isinstance(items, Mapping) or items.get("type") not in _SCALARS:
            raise UnsupportedSchema(f"{name}: array items")
        clean["items"] = _check_scalar(f"{name}[]", items, in_array=True)
    if "enum" in spec and (not isinstance(spec["enum"], list) or not spec["enum"]):
        raise UnsupportedSchema(f"{name}: enum")
    return clean


def normalize_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    """The schema Nexus stores and enforces; raises UnsupportedSchema."""
    if schema.get("type") != "object":
        raise UnsupportedSchema("the top level must be an object")
    extra = set(schema) - {"type", "properties", "required", "additionalProperties", "$schema",
                           *_DOC_KEYS}  # fmt: skip
    if extra:
        raise UnsupportedSchema(f"top level: {sorted(extra)}")
    properties = schema.get("properties") or {}
    if not isinstance(properties, Mapping) or len(properties) > MAX_PROPERTIES:
        raise UnsupportedSchema("properties")
    required = schema.get("required") or []
    if not isinstance(required, list) or not set(required) <= set(properties):
        raise UnsupportedSchema("required")
    clean_props: dict[str, Any] = {}
    for name, spec in properties.items():
        if not isinstance(name, str) or not isinstance(spec, Mapping):
            raise UnsupportedSchema("property")
        clean_props[name] = _check_scalar(name, spec)
    return {
        "type": "object",
        "properties": clean_props,
        "required": list(required),
        "additionalProperties": False,
    }


def _value(name: str, spec: Mapping[str, Any], value: Any) -> None:  # noqa: PLR0912 - per type
    kind = spec["type"]
    if kind == "string":
        if not isinstance(value, str):
            raise InvalidArguments(f"{name} must be a string")
        if "\x00" in value or len(value) > min(int(spec.get("maxLength", MAX_STRING)), MAX_STRING):
            raise InvalidArguments(f"{name} is too long")
        if len(value) < int(spec.get("minLength", 0)):
            raise InvalidArguments(f"{name} is too short")
    elif kind == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise InvalidArguments(f"{name} must be an integer")
    elif kind == "number":
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise InvalidArguments(f"{name} must be a number")
    elif kind == "boolean":
        if not isinstance(value, bool):
            raise InvalidArguments(f"{name} must be a boolean")
    elif kind == "array":
        if not isinstance(value, list) or len(value) > min(int(spec.get("maxItems", MAX_ITEMS)),
                                                           MAX_ITEMS):  # fmt: skip
            raise InvalidArguments(f"{name} must be a short array")
        for index, item in enumerate(value):
            _value(f"{name}[{index}]", spec["items"], item)
        return
    if kind in ("integer", "number"):
        if "minimum" in spec and value < spec["minimum"]:
            raise InvalidArguments(f"{name} is below the minimum")
        if "maximum" in spec and value > spec["maximum"]:
            raise InvalidArguments(f"{name} is above the maximum")
    if "enum" in spec and value not in spec["enum"]:
        raise InvalidArguments(f"{name} is not an allowed value")


def validate_arguments(schema: Mapping[str, Any], arguments: Any) -> dict[str, Any]:
    """Check a model's arguments against a normalized schema; raises InvalidArguments."""
    if not isinstance(arguments, dict):
        raise InvalidArguments("arguments must be an object")
    properties: Mapping[str, Any] = schema["properties"]
    unknown = set(arguments) - set(properties)
    if unknown:
        raise InvalidArguments(f"unknown arguments: {sorted(unknown)[:5]}")
    missing = set(schema["required"]) - set(arguments)
    if missing:
        raise InvalidArguments(f"missing arguments: {sorted(missing)}")
    for name, value in arguments.items():
        _value(name, properties[name], value)
    return dict(arguments)


def describe(schema: Mapping[str, Any]) -> str:
    """A compact argument description for the model's tool list."""
    parts = []
    for name, spec in schema["properties"].items():
        kind = spec["type"] if spec["type"] != "array" else f"array of {spec['items']['type']}"
        flag = "" if name in schema["required"] else " (optional)"
        parts.append(f'"{name}": <{kind}{flag}>')
    return "{" + ", ".join(parts) + "}"
