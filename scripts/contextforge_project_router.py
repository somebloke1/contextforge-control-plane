#!/usr/bin/env python3
"""Project-selected stdio MCP tools over existing ContextForge virtual servers."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, AsyncIterator, Mapping
from urllib.parse import quote

import httpx
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import McpError

BASELINE = ("context7_local_server", "mentality_server", "noetic_state_server", "web_search_server")


def names(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", item) for item in value
    ):
        raise ValueError("services must be a list of nonempty canonical server names")
    return tuple(dict.fromkeys(value))


def read_object(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected a JSON object in {path}")
    return value


def project_root(cwd: Path) -> Path:
    cwd = cwd.expanduser().resolve(strict=True)
    if not cwd.is_dir():
        raise ValueError(f"project cwd is not a directory: {cwd}")
    git_env = {key: value for key, value in os.environ.items() if key not in {
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
    }}
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--path-format=absolute", "--git-common-dir", "--show-toplevel"],
            env=git_env, capture_output=True, text=True, timeout=10, check=False,
        )
    except FileNotFoundError:
        result = None
    if result is not None and result.returncode == 0:
        common, top = result.stdout.strip().splitlines()
        # Linked worktrees share the primary checkout's .git directory, even detached.
        return Path(common).parent if Path(common).name == ".git" else Path(top)
    for candidate in (cwd, *cwd.parents):
        if any((candidate / name).is_file() for name in (".contextforge.local.json", ".contextforge.json")):
            return candidate
    return cwd


def apply_manifest(current: tuple[str, ...], document: Mapping[str, Any]) -> tuple[str, ...]:
    service_spec = document.get("services")
    if isinstance(service_spec, dict):
        if "add" in document or "remove" in document:
            raise ValueError("do not mix nested services deltas with top-level deltas")
        return apply_manifest(current, service_spec)
    if "services" in document:
        current = names(service_spec)
    additions = names(document.get("add", []))
    removals = set(names(document.get("remove", [])))
    return tuple(name for name in dict.fromkeys((*current, *additions)) if name not in removals)


@dataclass(frozen=True)
class Selection:
    services: tuple[str, ...]
    readonly_services: frozenset[str] = frozenset()
    root: Path | None = None


def select_services(cwd: Path, env: Mapping[str, str], baseline_path: Path) -> Selection:
    if "CONTEXTFORGE_ROLE_SERVER" in env:
        role = names([env["CONTEXTFORGE_ROLE_SERVER"].strip()])
        utilities = names([item.strip() for item in env.get("CONTEXTFORGE_ALLOW_WITH_ROLE", "").split(",") if item.strip()])
        return Selection(tuple(dict.fromkeys((*role, *utilities))), frozenset(utilities) - set(role))
    override = env.get("CONTEXTFORGE_PROJECT_SERVICES")
    tokens = [item.strip() for item in override.split(",") if item.strip()] if override is not None else []
    deltas = bool(tokens) and all(item[0] in "+-" for item in tokens)
    if override is not None and not deltas:
        return Selection(names(tokens))
    current = apply_manifest(BASELINE, read_object(baseline_path)) if baseline_path.exists() else BASELINE
    root = project_root(cwd)
    for filename in (".contextforge.json", ".contextforge.local.json"):
        path = root / filename
        if path.exists():
            current = apply_manifest(current, read_object(path))
    if deltas:
        for token in tokens:
            name = names([token[1:]])[0]
            current = tuple(item for item in current if item != name) if token[0] == "-" else tuple(dict.fromkeys((*current, name)))
    return Selection(current, root=root)


def bearer(env: Mapping[str, str], token_file: Path | None) -> str:
    value = env.get("CONTEXTFORGE_BEARER_TOKEN", "").strip()
    if not value and token_file is not None:
        value = token_file.expanduser().read_text(encoding="utf-8").strip()
        if value.startswith("{"):
            value = read_object(token_file.expanduser()).get("access_token", "")
    if not isinstance(value, str):
        raise ValueError("token file access_token must be a string")
    return value.removeprefix("Bearer ").strip()


class Gateway:
    def __init__(self, base_url: str, token: str, server_ids: Mapping[str, str], *, ca_file: str | None = None, timeout: float = 120):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.server_ids = dict(server_ids)
        self.verify = ssl.create_default_context(cafile=ca_file) if ca_file else True
        self.timeout = timeout
        self._lookup_lock = asyncio.Lock()
        self._registry: list[dict[str, Any]] | None = None

    def client(self) -> httpx.AsyncClient:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        return httpx.AsyncClient(headers=headers, verify=self.verify, timeout=httpx.Timeout(self.timeout))

    async def server_id(self, service: str) -> str:
        async with self._lookup_lock:
            if service in self.server_ids:
                return self.server_ids[service]
            if self._registry is None:
                items = []
                cursor = None
                seen = set()
                async with self.client() as client:
                    while True:
                        params = {"limit": 100, "include_pagination": "true"}
                        if cursor is not None:
                            params["cursor"] = cursor
                        response = await client.get(f"{self.base_url}/servers", params=params)
                        response.raise_for_status()
                        payload = response.json()
                        page = payload.get("servers", payload.get("items", [])) if isinstance(payload, dict) else payload
                        items.extend(page)
                        cursor = payload.get("nextCursor") if isinstance(payload, dict) else None
                        if cursor is None:
                            break
                        if cursor in seen:
                            raise ValueError("repeated ContextForge registry cursor")
                        seen.add(cursor)
                self._registry = items
            matches = [item["id"] for item in self._registry if item.get("name") == service]
            if len(matches) != 1:
                raise ValueError(f"expected one virtual server named {service!r}, found {len(matches)}; supply CONTEXTFORGE_SERVER_IDS if registry listing is unavailable")
            self.server_ids[service] = matches[0]
            return matches[0]

    @asynccontextmanager
    async def session(self, service: str) -> AsyncIterator[ClientSession]:
        server_id = await self.server_id(service)
        url = f"{self.base_url}/servers/{quote(server_id, safe='')}/mcp/"
        # A request owns its SDK task groups from entry through termination.
        # No cancel scope crosses request tasks or outlives stdio shutdown.
        error = None
        async with self.client() as client:
            async with streamable_http_client(url, http_client=client) as (read, write, _):
                async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=self.timeout)) as session:
                    await session.initialize()
                    try:
                        yield session
                    except McpError as exc:
                        # Do not let anyio wrap protocol errors in an ExceptionGroup.
                        error = exc
        if error is not None:
            raise error

    async def tools(self, service: str) -> list[types.Tool]:
        tools = []
        cursor = None
        seen = set()
        async with self.session(service) as session:
            while True:
                page = await session.list_tools(params=types.PaginatedRequestParams(cursor=cursor) if cursor else None)
                tools.extend(page.tools)
                cursor = page.nextCursor
                if cursor is None:
                    return tools
                if cursor in seen:
                    raise ValueError(f"repeated tools/list cursor from {service}")
                seen.add(cursor)

    async def call(self, service: str, request: types.CallToolRequest) -> types.CallToolResult:
        async with self.session(service) as session:
            # Raw SDK request preserves upstream errors, metadata, structured content,
            # and extensions without adding client-side output schema validation.
            return await session.send_request(types.ClientRequest(request), types.CallToolResult)


class ToolRouter:
    def __init__(self, selection: Selection, gateway: Gateway, page_size: int = 100):
        if page_size < 1:
            raise ValueError("page size must be positive")
        self.selection = selection
        self.gateway = gateway
        self.page_size = page_size
        self.routes: dict[str, tuple[str, str]] = {}
        self.catalog: list[types.Tool] | None = None
        self._catalog_lock = asyncio.Lock()
        self._revision = ""

    async def load(self) -> None:
        async with self._catalog_lock:
            if self.catalog is not None:
                return
            entries = []
            for service in sorted(self.selection.services):
                seen = set()
                for tool in await self.gateway.tools(service):
                    if tool.name in seen:
                        raise ValueError(f"duplicate tool {tool.name!r} from {service}")
                    seen.add(tool.name)
                    if service in self.selection.readonly_services and not (tool.annotations and tool.annotations.readOnlyHint is True):
                        continue
                    entries.append((service, tool))
            counts: dict[str, int] = {}
            for _, tool in entries:
                counts[tool.name] = counts.get(tool.name, 0) + 1
            occupied = {name for name, count in counts.items() if count == 1}
            catalog = []
            routes = {}
            for service, tool in entries:
                name = tool.name
                if counts[name] > 1:
                    prefix = f"{service}__{name}"
                    name = prefix
                    attempt = 0
                    while name in occupied or len(name) > 64:
                        digest = hashlib.sha256(f"{service}\0{tool.name}\0{attempt}".encode()).hexdigest()[:16]
                        name = f"{prefix[:46]}__{digest}"
                        attempt += 1
                    occupied.add(name)
                routes[name] = (service, tool.name)
                catalog.append(tool.model_copy(update={"name": name}))
            self.routes = routes
            self.catalog = sorted(catalog, key=lambda tool: tool.name)
            self._revision = hashlib.sha256(json.dumps([tool.model_dump(mode="json", by_alias=True) for tool in self.catalog], sort_keys=True).encode()).hexdigest()[:16]

    async def list_tools(self, request: types.ListToolsRequest) -> types.ServerResult:
        await self.load()
        offset = 0
        cursor = request.params.cursor if request.params else None
        if cursor is not None:
            revision, separator, position = cursor.partition(":")
            if revision != self._revision or separator != ":" or not position.isdigit():
                raise McpError(types.ErrorData(code=types.INVALID_PARAMS, message="invalid router cursor"))
            offset = int(position)
            if offset <= 0 or offset >= len(self.catalog) or offset % self.page_size:
                raise McpError(types.ErrorData(code=types.INVALID_PARAMS, message="invalid router cursor offset"))
        end = offset + self.page_size
        return types.ServerResult(types.ListToolsResult(
            tools=self.catalog[offset:end],
            nextCursor=f"{self._revision}:{end}" if end < len(self.catalog) else None,
        ))

    async def call_tool(self, request: types.CallToolRequest) -> types.ServerResult:
        await self.load()
        route = self.routes.get(request.params.name)
        if route is None:
            raise McpError(types.ErrorData(code=types.INVALID_PARAMS, message=f"unknown or unselected tool: {request.params.name}"))
        service, original = route
        # The SDK retains inbound JSON-RPC envelope fields as model extras.
        # The upstream session assigns its own request ID and envelope.
        forwarded = types.CallToolRequest.model_validate(request.model_dump(by_alias=True, exclude={"id", "jsonrpc"}))
        forwarded.params.name = original
        return types.ServerResult(await self.gateway.call(service, forwarded))

    def server(self) -> Server:
        server = Server("contextforge-project-router")
        server.request_handlers[types.ListToolsRequest] = self.list_tools
        server.request_handlers[types.CallToolRequest] = self.call_tool
        return server


async def run(router: ToolRouter) -> None:
    server = router.server()
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cwd", type=Path, default=Path.cwd(), help="actual project directory (default: process CWD)")
    parser.add_argument("--baseline", type=Path, default=Path.home() / ".config/contextforge/baseline.json")
    parser.add_argument("--token-file", type=Path, help="existing session token JSON (access_token) or raw bearer file")
    parser.add_argument("--page-size", type=int, default=100)
    parser.add_argument("--describe", action="store_true", help="print selected services and exit without network access")
    args = parser.parse_args(argv)
    try:
        cwd = args.cwd.expanduser().resolve(strict=True)
        if not cwd.is_dir():
            raise ValueError(f"project cwd is not a directory: {cwd}")
        selection = select_services(cwd, os.environ, args.baseline.expanduser())
        if args.describe:
            print(json.dumps({"cwd": str(cwd), "manifest_root": str(selection.root) if selection.root else None,
                              "services": selection.services, "readonly_services": sorted(selection.readonly_services)}))
            return 0
        ids = json.loads(os.environ.get("CONTEXTFORGE_SERVER_IDS", "{}"))
        if not isinstance(ids, dict) or any(not isinstance(key, str) or not isinstance(value, str) or not value for key, value in ids.items()):
            raise ValueError("CONTEXTFORGE_SERVER_IDS must be a JSON object mapping names to nonempty server IDs")
        gateway = Gateway(os.environ.get("CONTEXTFORGE_BASE_URL", "http://127.0.0.1:4444"),
                          bearer(os.environ, args.token_file), ids, ca_file=os.environ.get("CONTEXTFORGE_CA_FILE"))
        asyncio.run(run(ToolRouter(selection, gateway, args.page_size)))
        return 0
    except (OSError, ValueError) as exc:
        print(f"contextforge-project-router: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
