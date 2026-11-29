"""MCP resources over content.py (schemas, styles, visuals) and projects.py (allowlisted project files).

Every resource is also reachable via a tool (`schema_get`, `styles_list`, `visuals_list`, `script_get`, `project_file_get`)
for clients like Claude Desktop that may not expose resources autonomously to the model.
"""
from __future__ import annotations

import json
from typing import Any

from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.mcpserver.exceptions import ResourceError, ResourceNotFoundError
from mcp.server.mcpserver.resources import DEFAULT_RESOURCE_SECURITY
from mcp_types import Resource as MCPResource

import policy
from project_tools import PNG_MAGIC, ProjectService
from projects import ProjectError

MAX_LIST_RESOURCES = 500
PROJECTS_URI_TEMPLATE = "narrate://projects/{project}/{area}/{name}"


async def read_schema(ps: ProjectService, kind: str) -> str:
    if kind not in ("script", "style"):
        raise ResourceNotFoundError(f"Unknown schema kind: {kind!r}")
    doc, res = await ps.content.schema(kind)
    if doc is None:
        raise ResourceError(f"Could not load {kind} schema ({res.error_code or 'internal'}).")
    return json.dumps(doc, ensure_ascii=True, indent=2) + "\n"


async def read_style(ps: ProjectService, name: str) -> str:
    if not policy.is_style_name(name):
        raise ResourceNotFoundError(f"Unknown style: {name!r}")
    rows, res = await ps.content.styles(None)
    if rows is None:
        raise ResourceError(f"Could not load styles ({res.error_code or 'internal'}).")
    row = next((r for r in rows if r["name"] == name), None)
    if row is None:
        raise ResourceNotFoundError(f"Unknown style: {name!r}")
    text, truncated = ps._playbook(row.get("playbook"), None)
    clean_row = {k: v for k, v in row.items() if k != "playbook"}
    return json.dumps(
        {"style": clean_row, "playbook_untrusted": text, "playbook_truncated": truncated, "untrusted": ["playbook_untrusted"]},
        ensure_ascii=True, indent=2,
    ) + "\n"


async def read_visual(ps: ProjectService, vtype: str) -> str:
    if not policy.is_visual_type(vtype):
        raise ResourceNotFoundError(f"Unknown visual type: {vtype!r}")
    types, res = await ps.content.visuals()
    if types is None:
        raise ResourceError(f"Could not load visual docs ({res.error_code or 'internal'}).")
    item = next((t for t in types if t["type"] == vtype), None)
    if item is None:
        raise ResourceNotFoundError(f"Unknown visual type: {vtype!r}")
    return json.dumps(item, ensure_ascii=True, indent=2) + "\n"


def read_project_resource(ps: ProjectService, project: str, area: str, name: str) -> ReadResourceContents:
    if not policy.is_project_name(project):
        raise ResourceNotFoundError(f"Unknown project: {project!r}")
    target = policy.parse_resource_target(area, name)
    if target is None:
        raise ResourceNotFoundError(f"Unknown project resource: {area}/{name}")
    parts, canonical, mime = target
    cap = policy.MAX_RESOURCE_PNG_BYTES if area == "review" else policy.MAX_RESOURCE_TEXT_BYTES
    try:
        raw = ps.store.read(project, parts, cap)
    except ProjectError as e:
        if e.code == "not_found":
            raise ResourceNotFoundError(e.message) from None
        raise ResourceError(e.message) from None
    if raw is None:
        raise ResourceNotFoundError(f"Missing project file: {area}/{canonical}")
    if area == "review":
        if not raw.startswith(PNG_MAGIC):
            raise ResourceError(f"{canonical} is not a valid PNG image.")
        return ReadResourceContents(content=raw, mime_type="image/png", meta={"untrusted": True})
    if b"\x00" in raw:
        raise ResourceError(f"{canonical} contains NUL bytes and cannot be read as text.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ResourceError(f"{canonical} is not valid UTF-8 text.") from None
    return ReadResourceContents(content=text, mime_type=mime, meta={"untrusted": True})


def list_all_resources(ps: ProjectService) -> list[MCPResource]:
    """Static schemas plus allowlisted files across valid projects (never public/, .locks/, or MP4/WAV)."""
    out: list[MCPResource] = [
        MCPResource(uri="narrate://schema/script", name="script-schema", title="Script JSON Schema",
                    description="JSON Schema for explainer-video scripts (including local visuals).",
                    mime_type="application/schema+json"),
        MCPResource(uri="narrate://schema/style", name="style-schema", title="Style JSON Schema",
                    description="JSON Schema for explainer-video audience styles.",
                    mime_type="application/schema+json"),
    ]
    try:
        names, _ = ps.store.list_projects()
    except ProjectError:
        return out

    def add(uri: str, name: str, mime: str, desc: str) -> None:
        if len(out) < MAX_LIST_RESOURCES:
            out.append(MCPResource(uri=uri, name=name, description=desc, mime_type=mime, meta={"untrusted": True}))

    for proj in names:
        if len(out) >= MAX_LIST_RESOURCES:
            break
        try:
            with ps.store.open_project(proj):
                pass
        except ProjectError:
            continue
        with_err = lambda fn, *args: _safe_list(fn, *args)
        for sid in with_err(ps.store.list_area_files, proj, ("scripts",), ".json", policy.is_script_id):
            add(f"narrate://projects/{proj}/scripts/{sid}.json", f"{proj}/scripts/{sid}.json", "application/json", "Video script (untrusted data)")
        for tid in with_err(ps.store.list_area_files, proj, ("transcripts",), ".md", policy.is_script_id):
            add(f"narrate://projects/{proj}/transcripts/{tid}.md", f"{proj}/transcripts/{tid}.md", "text/markdown", "Scene transcript (untrusted data)")
        for area, fname, mime, desc in (
            ("ledger", "ledger.json", "application/json", "Fact ledger (untrusted data)"),
            ("source", "source.txt", "text/plain", "Normalized source transcript (untrusted data)"),
            ("report", "report.md", "text/markdown", "Fact coverage report (untrusted data)"),
        ):
            try:
                if ps.store.exists(proj, (fname,)):
                    add(f"narrate://projects/{proj}/{area}/{fname}", f"{proj}/{fname}", mime, desc)
            except ProjectError:
                continue
        for rid in with_err(ps.store.list_area_files, proj, ("out", "review"), ".png", policy.is_script_id):
            add(f"narrate://projects/{proj}/review/{rid}.png", f"{proj}/review/{rid}.png", "image/png", "Review contact sheet PNG")
    return out


def _safe_list(fn: Any, *args: Any) -> list[str]:
    try:
        return fn(*args)
    except ProjectError:
        return []


def register(server: Any, ps: ProjectService) -> Any:
    """Register the 4 resource URI templates on `server` and return the project resource template for MIME-aware reads."""

    @server.resource("narrate://schema/{kind}", name="narrate-schema", title="JSON Schema",
                     description="Script or style JSON Schema from the CLI.", mime_type="application/schema+json",
                     security=DEFAULT_RESOURCE_SECURITY)
    async def schema_res(kind: str) -> str:
        return await read_schema(ps, kind)

    @server.resource("narrate://styles/{name}", name="narrate-style", title="Audience style",
                     description="Style definition and playbook text (untrusted data).", mime_type="application/json",
                     security=DEFAULT_RESOURCE_SECURITY)
    async def style_res(name: str) -> str:
        return await read_style(ps, name)

    @server.resource("narrate://visuals/{type}", name="narrate-visual", title="Visual type",
                     description="Fields, rules, and capabilities of one visual type.", mime_type="application/json",
                     security=DEFAULT_RESOURCE_SECURITY)
    async def visual_res(type: str) -> str:
        return await read_visual(ps, type)

    @server.resource(PROJECTS_URI_TEMPLATE, name="narrate-project-file", title="Project file",
                     description="Allowlisted project file (scripts, transcripts, ledger, source, report, review PNG).",
                     security=DEFAULT_RESOURCE_SECURITY)
    def project_res(project: str, area: str, name: str) -> str:
        return ""  # handled dynamically by NarrateServer.read_resource so per-area MIME types apply

    return server._resource_manager._templates[PROJECTS_URI_TEMPLATE]
