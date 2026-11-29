"""The tool registry types: one ToolSpec per tool, and the argument pre-check derived from its input schema.

The advertised input schema and the check in server.NarrateServer.call_tool both come from `ToolSpec.schema`; there is no
second table to keep in step. The check is deliberately terse: it never echoes the rejected value (it can be a 256 KB script).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from jsonschema import Draft202012Validator
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel

Handler = Callable[[Any, dict, Any], Awaitable[Any]]  # (runtime, validated arguments, SDK Context or None) -> CallToolResult


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    schema: dict[str, Any]        # JSON Schema of the arguments object (additionalProperties false)
    annotations: ToolAnnotations
    handler: Handler
    envelope: type[BaseModel]     # the advertised outputSchema

    def validator(self) -> Draft202012Validator:
        return Draft202012Validator(self.schema)


def _loc(path) -> str:
    return ".".join(str(p) for p in path) or "arguments"


def _describe(err) -> str:
    """One short message per schema violation, from the schema's own constraint, never from the rejected value."""
    where, v, sch = _loc(err.absolute_path), err.validator, err.schema
    if v == "type":
        return f"{where} must be of type {sch.get('type')}"
    if v == "enum":
        return f"{where} must be one of {', '.join(map(str, sch.get('enum', [])))[:200]}"
    if v == "const":
        return f"{where} must be {sch.get('const')!r}"
    if v == "pattern":
        return f"{where} has the wrong format"
    if v in ("minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems", "minProperties", "maxProperties"):
        return f"{where} violates {v} {sch.get(v)}"
    if v == "additionalProperties":
        if isinstance(err.instance, dict) and isinstance(sch.get("properties"), dict):
            extra = sorted(str(k) for k in err.instance if k not in sch["properties"])
            allowed = sorted(str(k) for k in sch["properties"])
            if extra:
                return f"{where} has unknown fields: {', '.join(extra)[:80]} (allowed: {', '.join(allowed)[:120]})"
        return f"{where} has unknown fields"
    if v == "required":
        if isinstance(err.instance, dict) and isinstance(sch.get("required"), list):
            missing = sorted(str(k) for k in sch["required"] if k not in err.instance)
            if missing:
                return f"{where} is missing required fields: {', '.join(missing)[:80]}"
        return f"{where} is missing required fields"
    return f"{where} is invalid ({v})"


def _sort_key(err) -> tuple[int, str]:
    path = list(err.absolute_path)
    return (len(path), str(path))


def precheck(spec: ToolSpec, arguments: Any, validator: Draft202012Validator | None = None) -> str | None:
    """None when the arguments fit the spec's schema, else a short message (the caller wraps it as invalid_params)."""
    if not isinstance(arguments, dict):
        return "arguments must be an object"
    props = spec.schema.get("properties", {})
    extra = sorted(str(k) for k in arguments if k not in props)
    if extra:
        return f"unknown arguments: {', '.join(extra)[:80]}"
    def nullable(k: str) -> bool:
        t = props.get(k, {}).get("type")
        return t == "null" or (isinstance(t, list) and "null" in t)

    missing = [k for k in spec.schema.get("required", []) if k not in arguments or (arguments[k] is None and not nullable(k))]
    if missing:
        return f"missing required arguments: {', '.join(missing)}"
    errs = sorted((validator or spec.validator()).iter_errors(arguments), key=_sort_key)
    if not errs:
        return None
    if errs[0].validator == "oneOf" and isinstance(spec.schema.get("oneOf"), list):
        kind = arguments.get("kind")
        if isinstance(kind, str):
            variant = next(
                (v for v in spec.schema["oneOf"] if ((v.get("properties") or {}).get("kind") or {}).get("const") == kind),
                None,
            )
            if variant is not None:
                v_errs = sorted(Draft202012Validator(variant).iter_errors(arguments), key=_sort_key)
                if v_errs:
                    return f"{_describe(v_errs[0])} (for kind={kind!r})"[:240]
    return _describe(errs[0])[:240]


# ---- results shared by every tool module ----

class ErrorModel(BaseModel):
    code: str
    message: str
    detail: str | None = None


class DataEnvelope(BaseModel):
    """The envelope of the project tools: `data` is tool specific; an error may still carry `data` (e.g. the check result)."""
    ok: bool
    data: dict[str, Any] | None = None
    error: ErrorModel | None = None


def _json_text(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def error_result(code: str, message: str, detail: str | None = None, data: dict | None = None) -> CallToolResult:
    body: dict[str, Any] = {"ok": False, "error": {"code": code, "message": message, "detail": detail}}
    if data is not None:
        body["data"] = data
    text = f"Error [{code}]: {message}"
    if detail and detail not in message:
        text += f"\nDetail (untrusted tool output): {detail}"
    if data is not None:
        text += "\n" + _json_text(data)
    return CallToolResult(content=[TextContent(type="text", text=text)], structured_content=body, is_error=True)


def ok_result(text: str, data: dict) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=f"{text}\n{_json_text(data)}")], structured_content={"ok": True, "data": data})
