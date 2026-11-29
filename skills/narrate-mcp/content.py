"""Content the CLI computes and that does not change while the server runs: the JSON Schemas and the visual-type docs.

Cached per server (not read from the committed `schema/` files, which describe only the built-in visuals: the CLI's output also
reflects the user's local visuals). A failed call is never cached.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from cli import CliResult, CliRunner

SCHEMA_TIMEOUT_S = 90.0


class Content:
    def __init__(self, cli: CliRunner):
        self._cli = cli
        self._schemas: dict[str, dict] = {}
        self._visuals: list[dict] | None = None
        self._styles: list[dict] | None = None
        self._lock = asyncio.Lock()

    async def schema(self, kind: str) -> tuple[dict | None, CliResult | None]:
        """(JSON Schema, None) or (None, the failed CliResult). kind: script | style."""
        async with self._lock:
            if kind in self._schemas:
                return self._schemas[kind], None
            res = await self._cli.explainer("schema", *(["--style"] if kind == "style" else []), timeout=SCHEMA_TIMEOUT_S)
            doc = _json_object(res)
            if doc is None:
                return None, res
            self._schemas[kind] = doc
            return doc, None

    async def styles(self, project_wd: str | None = None) -> tuple[list[dict] | None, CliResult | None]:
        """Style rows from `styles --json`. Global styles (no project) are cached per server; project-local calls run uncached."""
        if project_wd is not None:
            res = await self._cli.explainer("styles", "--json", f"--workdir={project_wd}", timeout=SCHEMA_TIMEOUT_S)
            rows = _style_list(_json_object(res))
            return (rows, None) if rows is not None else (None, res)
        async with self._lock:
            if self._styles is not None:
                return self._styles, None
            res = await self._cli.explainer("styles", "--json", timeout=SCHEMA_TIMEOUT_S)
            rows = _style_list(_json_object(res))
            if rows is None:
                return None, res
            self._styles = rows
            return rows, None

    async def visuals(self) -> tuple[list[dict] | None, CliResult | None]:
        """Docs of every visual type (the `visual-docs` helper), in docs order."""
        async with self._lock:
            if self._visuals is not None:
                return self._visuals, None
            res = await self._cli.tsx("visual-docs", timeout=SCHEMA_TIMEOUT_S)
            doc = _json_object(res)
            types = doc.get("types") if doc else None
            if not isinstance(types, list) or not all(isinstance(t, dict) and isinstance(t.get("type"), str) for t in types):
                return None, res
            self._visuals = types
            return types, None


def _style_list(doc: dict[str, Any] | None) -> list[dict] | None:
    rows = doc.get("styles") if doc else None
    if not isinstance(rows, list):
        return None
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("name"), str)]


def _json_object(res: CliResult) -> dict[str, Any] | None:
    if not res.ok:
        return None
    try:
        doc = json.loads(res.stdout)
    except (ValueError, RecursionError):
        return None
    return doc if isinstance(doc, dict) else None
