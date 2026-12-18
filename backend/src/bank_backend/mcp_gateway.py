"""Trusted access to the bank MCP servers, with the customer_id bound by backend code.

The MCP servers trust the ``customer_id`` argument they receive, so no model may
ever choose it. This module is the only code that talks to them:

- ``McpToolGateway.tools()`` lists a server's tools with ``customer_id`` removed
  from every input schema; models only ever see these stripped schemas.
- ``ScopedToolset.call()`` drops any ``customer_id`` a model supplied, rejects
  arguments the stripped schema does not declare, and injects the authenticated
  session's customer_id before forwarding the call.
"""

from __future__ import annotations

import copy
import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from mcp import Client
from mcp.server.mcpserver import MCPServer

from bank_backend.hooks import AgentEvent, ChatHooks
from bank_backend.telemetry import NULL_TELEMETRY, Telemetry

CUSTOMER_ID_PARAM = "customer_id"


@dataclass(frozen=True)
class CustomerScope:
    """Who a chat turn acts for. Built only from the verified JWT, never from model output."""

    customer_id: str
    session_id: str


@dataclass(frozen=True)
class ToolSpec:
    """An MCP tool as models see it: ``customer_id`` already removed from the schema."""

    name: str
    description: str
    input_schema: dict[str, Any]
    read_only: bool
    customer_scoped: bool


@dataclass
class ToolCallRecord:
    agent: str
    tool: str
    arguments: dict[str, Any]  # as the model sent them, minus any customer_id
    ok: bool
    result: dict[str, Any] | None = None
    error: str | None = None


def strip_customer_id(schema: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """Return a copy of a tool input schema without ``customer_id``, and whether it had one."""
    stripped = copy.deepcopy(dict(schema))
    properties = dict(stripped.get("properties") or {})
    had_param = properties.pop(CUSTOMER_ID_PARAM, None) is not None
    stripped["properties"] = properties
    required = [name for name in stripped.get("required") or [] if name != CUSTOMER_ID_PARAM]
    if required:
        stripped["required"] = required
    else:
        stripped.pop("required", None)
    stripped["additionalProperties"] = False
    return stripped, had_param


def _to_spec(tool: Any) -> ToolSpec:
    schema, had_param = strip_customer_id(tool.input_schema or {"type": "object"})
    annotations = tool.annotations
    read_only = bool(annotations and annotations.read_only_hint) and not bool(
        annotations and annotations.destructive_hint
    )
    return ToolSpec(
        name=tool.name,
        description=tool.description or "",
        input_schema=schema,
        read_only=read_only,
        customer_scoped=had_param,
    )


class McpToolGateway:
    """One bank MCP server, reached over streamable HTTP (or in-process in tests)."""

    def __init__(self, name: str, target: str | MCPServer, *, read_timeout_seconds: float = 30.0) -> None:
        self.name = name
        self._target = target
        self._read_timeout = read_timeout_seconds

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[GatewaySession]:
        """Open a client session for one sub-agent run; enter and exit it in the same task."""
        async with Client(self._target, read_timeout_seconds=self._read_timeout) as client:
            yield GatewaySession(self.name, client)


class GatewaySession:
    def __init__(self, server: str, client: Client) -> None:
        self.server = server
        self._client = client

    async def tools(self) -> list[ToolSpec]:
        specs: list[ToolSpec] = []
        cursor: str | None = None
        while True:
            page = await self._client.list_tools(cursor=cursor)
            specs.extend(_to_spec(tool) for tool in page.tools)
            cursor = page.next_cursor
            if not cursor:
                return specs

    async def call_raw(self, name: str, arguments: dict[str, Any]) -> Any:
        return await self._client.call_tool(name, arguments)


@dataclass
class ScopedToolset:
    """The tools one sub-agent may use in one turn, bound to the session's customer."""

    agent: str
    session: GatewaySession
    specs: list[ToolSpec]
    scope: CustomerScope
    hooks: ChatHooks
    calls: list[ToolCallRecord] = field(default_factory=list)
    telemetry: Telemetry = field(default=NULL_TELEMETRY, repr=False)

    def spec(self, name: str) -> ToolSpec | None:
        return next((spec for spec in self.specs if spec.name == name), None)

    async def call(self, name: str, arguments: Mapping[str, Any] | None) -> ToolCallRecord:
        """Run a tool for the bound customer and return the record (also kept in ``calls``)."""
        args = dict(arguments or {})
        supplied_customer = args.pop(CUSTOMER_ID_PARAM, None)
        if supplied_customer is not None:
            self._authz_event("model_supplied_customer_id_dropped", name, ok=False)
        record = await self._call(name, args)
        self.calls.append(record)
        return record

    async def _call(self, name: str, args: dict[str, Any]) -> ToolCallRecord:
        spec = self.spec(name)
        if spec is None:
            self._authz_event("tool_denied", name, ok=False)
            return ToolCallRecord(self.agent, name, args, ok=False, error=f"Tool {name!r} is not available.")
        allowed = set(spec.input_schema.get("properties", {}))
        unknown = sorted(set(args) - allowed)
        if unknown:
            return ToolCallRecord(
                self.agent, name, args, ok=False, error=f"Unknown argument(s) for {name}: {', '.join(unknown)}."
            )
        forwarded = {**self._restore_values(args), CUSTOMER_ID_PARAM: self.scope.customer_id}
        # The span records ``args``, which never include a customer_id (``forwarded`` is only sent to the server).
        with self.telemetry.tool_call(self.scope, self.agent, self.session.server, name, args) as span:
            try:
                result = await self.session.call_raw(name, forwarded)
            except Exception as exc:  # transport failures become a tool error the model can report
                record = ToolCallRecord(self.agent, name, args, ok=False, error=f"{name} failed: {type(exc).__name__}.")
                span.finish(ok=False, error_type=type(exc).__name__)
                self._tool_event(record)
                return record
            if result.is_error:
                text = " ".join(getattr(block, "text", "") for block in result.content).strip()
                record = ToolCallRecord(self.agent, name, args, ok=False, error=text or f"{name} failed.")
                span.finish(ok=False, error_type="tool_error")
            else:
                data = result.structured_content if isinstance(result.structured_content, dict) else None
                if data is None:
                    data = {"text": " ".join(getattr(block, "text", "") for block in result.content)}
                record = ToolCallRecord(self.agent, name, args, ok=True, result=data)
                span.finish(ok=True)
        self._tool_event(record)
        return record

    def _restore_values(self, value: Any) -> Any:
        """Models only know placeholders for PII; the MCP server needs the real value in a search term."""
        if isinstance(value, str):
            return self.hooks.filter_text(value, stage="tool_input", agent=self.agent)
        if isinstance(value, dict):
            return {k: self._restore_values(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._restore_values(v) for v in value]
        return value

    def model_text(self, record: ToolCallRecord) -> str:
        """What the model reads back for a tool call (passes through the redaction hook)."""
        text = json.dumps(record.result) if record.ok else f"Error: {record.error}"
        return self.hooks.filter_text(text, stage="model_input", agent=self.agent)

    def _tool_event(self, record: ToolCallRecord) -> None:
        self.hooks.record(
            AgentEvent(
                kind="tool_call",
                agent=self.agent,
                name=record.tool,
                session_id=self.scope.session_id,
                customer_id=self.scope.customer_id,
                ok=record.ok,
                detail={"server": self.session.server, "arguments": record.arguments},
            )
        )

    def _authz_event(self, decision: str, tool: str, *, ok: bool) -> None:
        self.hooks.record(
            AgentEvent(
                kind="authorization",
                agent=self.agent,
                name=decision,
                session_id=self.scope.session_id,
                customer_id=self.scope.customer_id,
                ok=ok,
                detail={"tool": tool},
            )
        )
