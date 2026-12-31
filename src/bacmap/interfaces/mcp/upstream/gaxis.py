"""gaxis upstream adapter: expose the gaxis MCP server as ``bacmap_chart_*`` tools.

Enabled by environment (unset ⇒ no tools, bacmap behaves exactly as before):


    BACMAP_GAXIS_URL=http://127.0.0.1:8770/mcp
    BACMAP_GAXIS_TOKEN=<token from gaxis>





Design constraints (see gaxis AGENTS.md, ADR-03/ADR-05):
  * thin: no paper/chart business logic lives here, only mapping and gating;
  * fail-closed: a tool whose data class exceeds the profile ceiling is never
    registered at all, and a second check runs at call time;
  * bacmap habit: handlers return JSON strings, errors are ``{"error": ...}``;
  * no cache: reproduction is expensive, caching belongs to the knowledge base.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
import types as _types
from functools import reduce
from ipaddress import ip_address
from operator import or_
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from gaxis.client import DEFAULT_URL, GaxisClient
from gaxis.errors import GaxisError
from gaxis.models.tools import TOOL_SPECS, ToolSpec
from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, Field, create_model

from bacmap.interfaces.mcp.profiles import ProfileSpec
from bacmap.tools.spec import DataClass

_logger = logging.getLogger(__name__)

RANK = {"D0": 0, "D1": 1, "D2": 2, "D3": 3, "D4": 4}


def is_exposable_spec(spec: Any) -> bool:
    """Fail-closed: only side-effect-free, offline specs may be exposed."""
    side_effects = getattr(spec, "side_effects", None)
    needs_network = getattr(spec, "needs_network", None)
    if not isinstance(side_effects, (list, tuple, set)) or side_effects:
        return False
    return needs_network is False


def _schema_options(node: dict[str, Any]) -> list[dict[str, Any]] | None:
    for key in ("anyOf", "oneOf"):
        raw = node.get(key)
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, dict)]
    return None


def _field_constraints(schema: dict[str, Any]) -> dict[str, Any]:
    source = dict(schema)
    options = _schema_options(schema)
    if options:
        for option in options:
            if option.get("type") == "null":
                continue
            for key, value in option.items():
                if key not in ("type", "title", "description", "default") and key not in source:
                    source[key] = value
    mapping = {
        "exclusiveMinimum": "gt",
        "minimum": "ge",
        "exclusiveMaximum": "lt",
        "maximum": "le",
        "minLength": "min_length",
        "maxLength": "max_length",
        "minItems": "min_length",
        "maxItems": "max_length",
        "pattern": "pattern",
    }
    constraints: dict[str, Any] = {}
    for src_key, field_key in mapping.items():
        value = source.get(src_key)
        if value is not None:
            constraints[field_key] = value
    return constraints


def _schema_to_type(  # noqa: C901
    node: dict[str, Any],
    defs: dict[str, Any],
    *,
    hint: str,
    cache: dict[str, Any],
    building: frozenset[str] = frozenset(),
) -> Any:
    ref = node.get("$ref")
    if isinstance(ref, str):
        if not ref.startswith("#/$defs/"):
            return Any
        def_name = ref.rsplit("/", 1)[-1]
        if def_name in cache:
            return cache[def_name]
        if def_name in building:
            return Any
        target = defs.get(def_name)
        if not isinstance(target, dict):
            return Any
        result = _schema_to_type(
            target,
            defs,
            hint=def_name,
            cache=cache,
            building=building | {def_name},
        )
        cache[def_name] = result
        return result

    options = _schema_options(node)
    if options is not None:
        variants: list[Any] = []
        nullable = False
        base = {
            key: value
            for key, value in node.items()
            if key not in ("anyOf", "oneOf", "default")
        }
        for option in options:
            if option.get("type") == "null":
                nullable = True
                continue
            merged = {**base, **option}
            variant = _schema_to_type(
                merged, defs, hint=hint, cache=cache, building=building
            )
            if variant not in variants:
                variants.append(variant)
        if not variants:
            result_type: Any = Any
        elif len(variants) == 1:
            result_type = variants[0]
        else:
            result_type = reduce(or_, variants)
        if nullable:
            result_type = result_type | None
        return result_type

    if "const" in node:
        return Literal[node["const"]]
    enum = node.get("enum")
    if isinstance(enum, list) and enum:
        if all(isinstance(item, (str, int, float, bool, type(None))) for item in enum):
            return Literal[tuple(enum)]
        return Any

    raw_type = node.get("type")
    if isinstance(raw_type, list):
        nullable = "null" in raw_type
        variants = [
            _schema_to_type(
                {**node, "type": item},
                defs,
                hint=hint,
                cache=cache,
                building=building,
            )
            for item in raw_type
            if item != "null"
        ]
        if not variants:
            result_type = type(None) if nullable else Any
        elif len(variants) == 1:
            result_type = variants[0]
        else:
            result_type = reduce(or_, variants)
        if nullable and result_type is not type(None):
            result_type = result_type | None
        return result_type

    json_type = raw_type if isinstance(raw_type, str) else None
    if json_type is None and isinstance(node.get("properties"), dict):
        json_type = "object"

    if json_type == "string":
        return str
    if json_type == "number":
        return float
    if json_type == "integer":
        return int
    if json_type == "boolean":
        return bool
    if json_type == "null":
        return type(None)
    if json_type == "array":
        items = node.get("items")
        if isinstance(items, dict):
            item_type = _schema_to_type(
                items, defs, hint=f"{hint}_item", cache=cache, building=building
            )
        else:
            item_type = Any
        return _types.GenericAlias(list, (item_type,))
    if json_type == "object":
        properties = node.get("properties")
        if isinstance(properties, dict) and properties:
            required = {
                str(name) for name in (node.get("required") or []) if isinstance(name, str)
            }
            fields: dict[str, Any] = {}
            for prop_name, prop_schema in properties.items():
                if not isinstance(prop_name, str) or not isinstance(prop_schema, dict):
                    continue
                field_type = _schema_to_type(
                    prop_schema,
                    defs,
                    hint=f"{hint}_{prop_name}",
                    cache=cache,
                    building=building,
                )
                constraints = _field_constraints(prop_schema)
                description = prop_schema.get("description")
                if prop_name in required:
                    default: Any = ...
                elif "default" in prop_schema:
                    default = prop_schema.get("default")
                else:
                    default = None
                    field_type = field_type | None
                if isinstance(description, str) and description:
                    constraints["description"] = description
                fields[prop_name] = (field_type, Field(default, **constraints))
            model_name = re.sub(r"\W", "_", hint) or "GaxisInput"
            model = create_model(model_name, **fields)
            doc = node.get("description")
            if isinstance(doc, str) and doc:
                model.__doc__ = doc
            return model
        additional = node.get("additionalProperties")
        if isinstance(additional, dict):
            value_type = _schema_to_type(
                additional,
                defs,
                hint=f"{hint}_value",
                cache=cache,
                building=building,
            )
            return _types.GenericAlias(dict, (str, value_type))
        return dict[str, Any]
    return Any


def _input_model(spec: ToolSpec) -> type[BaseModel]:
    """JSON Schema -> pydantic model preserving types, enums, bounds and docs."""
    schema = spec.input_schema if isinstance(spec.input_schema, dict) else {}
    defs = schema.get("$defs")
    if not isinstance(defs, dict):
        defs = {}
    cache: dict[str, Any] = {}
    model = _schema_to_type(
        schema,
        defs,
        hint=f"{re.sub(r'\\W', '_', spec.name)}Input",
        cache=cache,
    )
    if isinstance(model, type) and issubclass(model, BaseModel):
        return model
    return create_model(f"{re.sub(r'\\W', '_', spec.name)}Input")


def build_upstream(
    profile: ProfileSpec, *, home: Path | None = None
) -> GaxisUpstream | None:
    """Read BACMAP_GAXIS_* and build the adapter for this profile (None ⇒ disabled)."""
    import os

    url = (os.environ.get("BACMAP_GAXIS_URL") or "").strip()
    if not url:
        return None
    token = (os.environ.get("BACMAP_GAXIS_TOKEN") or "").strip() or None
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if parsed.scheme not in {"http", "https"} or not host:
        _logger.warning(
            "gaxis upstream disabled: %r must be an http(s) URL with a host",
            url,
        )
        return None
    if not _local_or_private(host):
        if os.environ.get("BACMAP_GAXIS_ALLOW_REMOTE") != "1":
            _logger.warning(
                "gaxis upstream disabled: %r is not loopback/private; "
                "set BACMAP_GAXIS_ALLOW_REMOTE=1 only for D0-D1 public chart services",
                host,
            )
            return None
        if profile.max_data_class > DataClass.D1:
            _logger.warning(
                "gaxis upstream disabled: remote endpoint %r is only allowed at D0-D1",
                host,
            )
            return None
    return GaxisUpstream(
        url=url,
        token=token,
        max_data_class=profile.max_data_class.name,
        home=home,
    )


def _local_or_private(host: str) -> bool:
    """只允许回环/私网/链路本地地址；公网端点需显式开关且限 D0-D1。"""
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    addresses = {str(info[4][0]).split("%", 1)[0] for info in infos}
    if not addresses:
        return False
    for raw in addresses:
        try:
            ip = ip_address(raw)
        except ValueError:
            return False
        if ip.is_unspecified or not (ip.is_loopback or ip.is_private or ip.is_link_local):
            return False
    return True


class GaxisUpstream:
    """Maps one gaxis server into the tools visible under a bacmap profile."""

    def __init__(
        self,
        *,
        url: str = DEFAULT_URL,
        token: str | None = None,
        max_data_class: str = "D1",
        prefix: str = "bacmap_chart_",
        timeout_s: float = 600.0,
        home: Path | None = None,
    ) -> None:
        self.url = url
        self.token = token
        self.max_data_class = max_data_class
        self.prefix = prefix
        self.timeout_s = timeout_s
        self._home = Path(home) if home is not None else None
        if max_data_class not in RANK:
            raise ValueError(f"unknown data class {max_data_class!r}")

    def visible_specs(self) -> list[ToolSpec]:
        return [spec for spec in TOOL_SPECS if self.allows(spec)]

    def allows(self, spec: ToolSpec) -> bool:
        if not is_exposable_spec(spec):
            return False
        return RANK[str(spec.data_class)] <= RANK[self.max_data_class]

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        """Call one gaxis tool by its bare name; always returns a JSON string."""
        upstream_name = name.removeprefix(self.prefix)
        spec = next((s for s in TOOL_SPECS if s.name == upstream_name), None)
        if spec is None:
            return json.dumps({"error": f"unknown gaxis tool {upstream_name!r}"})
        if not is_exposable_spec(spec):
            return json.dumps(
                {
                    "error": (
                        f"{spec.name} is not exposed through MCP "
                        "(it has side effects or needs network access)"
                    )
                }
            )
        if RANK[str(spec.data_class)] > RANK[self.max_data_class]:
            return json.dumps(
                {
                    "error": (
                        f"{spec.name} is {spec.data_class}, above the profile ceiling "
                        f"{self.max_data_class}"
                    )
                }
            )
        path_err = await asyncio.to_thread(self._validate_path_arguments, arguments)
        if path_err is not None:
            return json.dumps({"error": path_err}, ensure_ascii=False)
        try:
            await asyncio.to_thread(self.preflight)
        except OSError as exc:
            return json.dumps({"error": f"gaxis unreachable at {self.url}: {exc}"})
        try:
            async with GaxisClient(self.url, token=self.token, timeout_s=self.timeout_s) as client:
                payload = await client.call_tool(upstream_name, arguments)
        except GaxisError as exc:
            return json.dumps({"error": exc.message, **exc.as_dict()}, ensure_ascii=False)
        except Exception as exc:
            return json.dumps({"error": f"gaxis unreachable at {self.url}: {exc}"})
        return json.dumps(payload, ensure_ascii=False)

    def _validate_path_arguments(self, arguments: dict[str, Any]) -> str | None:
        from pathlib import Path

        from bacmap.agent.sandbox.access import (
            InputPathError,
            reject_protected_home_path,
            validate_input_path,
        )
        from bacmap.config import BACMAP_HOME

        path_keys = ("data_path", "schema_path", "query_image_path")
        candidates: list[tuple[str, str]] = []
        for key in path_keys:
            raw = arguments.get(key)
            if raw is not None and str(raw).strip():
                candidates.append((key, str(raw).strip()))
        raw_inputs = arguments.get("inputs")
        if isinstance(raw_inputs, dict):
            for k, v in raw_inputs.items():
                if isinstance(v, str) and v.strip():
                    candidates.append((f"inputs.{k}", v.strip()))
        home_root = (
            self._home.resolve() if self._home is not None else Path(BACMAP_HOME).resolve()
        )
        for key, text in candidates:
            if RANK[self.max_data_class] < RANK["D2"]:
                return (
                    f"{key} host file path is not allowed under "
                    f"{self.max_data_class} MCP profile"
                )
            try:
                resolved = validate_input_path(text)
                reject_protected_home_path(resolved, home_root)
            except InputPathError as exc:
                detail = str(exc)
                if RANK[self.max_data_class] < RANK["D4"]:
                    from bacmap.interfaces.mcp.server import _scrub_mcp_host_paths

                    detail = _scrub_mcp_host_paths(detail, home_root)
                return f"rejected {key}: {detail}"
        return None

    def preflight(self, timeout_s: float = 2.0) -> None:
        """Cheap TCP probe: an unreachable gaxis must fail cleanly, not inside anyio teardown."""
        parsed = urlparse(self.url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=timeout_s):
            return

    def call_sync(self, name: str, arguments: dict[str, Any]) -> str:
        """Sync wrapper for bacmap's sync tool handlers."""
        return asyncio.run(self.call(name, arguments))

    def _handler(self, spec: ToolSpec, tool_name: str) -> Any:
        async def handler(params: Any) -> str:
            return await self.call(tool_name, params.model_dump(exclude_none=True))

        # The MCP SDK reads the runtime annotation to build the JSON Schema.
        handler.__annotations__["params"] = _input_model(spec)
        handler.__name__ = re.sub(r"\W", "_", tool_name)
        handler.__doc__ = f"[gaxis/{spec.data_class}] {spec.summary}"
        return handler

    def register(
        self, server: MCPServer, *, specs: list[ToolSpec] | None = None
    ) -> list[str]:
        registered: list[str] = []
        candidates = self.visible_specs() if specs is None else specs
        for spec in candidates:
            if not self.allows(spec):
                continue
            tool_name = f"{self.prefix}{spec.name}"
            description = f"[gaxis/{spec.data_class}] {spec.summary}"
            server.tool(name=tool_name, description=description)(self._handler(spec, tool_name))
            registered.append(tool_name)
        return registered
