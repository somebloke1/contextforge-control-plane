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
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, AsyncIterator, Iterable, Mapping
from urllib.parse import quote

import httpx
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import McpError

BASELINE = ("context7_local_server", "mentality_server", "noetic_state_server", "web_search_server")
PROJECT_SCOPED_PREFIXES = ("serena_", "serena-", "codegraph_", "codegraph-")


class ServiceNotFoundError(LookupError):
    """Raised when a canonical ContextForge virtual server name is absent or ambiguous."""


def is_project_scoped(service_name: str) -> bool:
    return service_name.startswith(PROJECT_SCOPED_PREFIXES)


def is_degradable_discovery_error(exc: BaseException) -> bool:
    if isinstance(exc, BaseExceptionGroup):
        return bool(exc.exceptions) and all(is_degradable_discovery_error(sub) for sub in exc.exceptions)
    return isinstance(exc, (httpx.HTTPError, McpError, OSError, TimeoutError, ServiceNotFoundError))


def _sanitize_error(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup):
        parts = [_sanitize_error(sub) for sub in exc.exceptions]
        text = "; ".join(p for p in parts if p)
    else:
        text = f"{type(exc).__name__}: {exc}"
    text = re.sub(r"(?i)bearer\s+\S+", "Bearer <redacted>", text)
    return text[:240]


def _emit_warning(payload: Mapping[str, Any]) -> None:
    print(json.dumps(payload, sort_keys=True), file=sys.stderr, flush=True)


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


def project_context(cwd: Path) -> tuple[Path, Path, bool]:
    cwd = cwd.expanduser().resolve(strict=True)
    if not cwd.is_dir():
        raise ValueError(f"project cwd is not a directory: {cwd}")
    git_env = {key: value for key, value in os.environ.items() if key not in {
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
    }}
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir", "--show-toplevel"],
            env=git_env, capture_output=True, text=True, timeout=10, check=False,
        )
    except FileNotFoundError:
        result = None
    if result is not None and result.returncode == 0:
        git_dir, common, top = (Path(line).resolve() for line in result.stdout.strip().splitlines())
        # Comparing --git-dir and --git-common-dir detects both standard and --separate-git-dir linked worktrees.
        is_linked_worktree = git_dir != common
        manifest_root = common.parent if common.name == ".git" else top
        return manifest_root, top, is_linked_worktree
    for candidate in (cwd, *cwd.parents):
        if any((candidate / name).is_file() for name in (".contextforge.local.json", ".contextforge.json")):
            return candidate, candidate, False
    return cwd, cwd, False


def project_root(cwd: Path) -> Path:
    return project_context(cwd)[0]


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
    blocked_project_scoped: tuple[str, ...] = ()
    strict_discovery: bool = True
    worktree_root: Path | None = None


def select_services(cwd: Path, env: Mapping[str, str], baseline_path: Path) -> Selection:
    if "CONTEXTFORGE_ROLE_SERVER" in env:
        role = names([env["CONTEXTFORGE_ROLE_SERVER"].strip()])
        utilities = names([item.strip() for item in env.get("CONTEXTFORGE_ALLOW_WITH_ROLE", "").split(",") if item.strip()])
        return Selection(tuple(dict.fromkeys((*role, *utilities))), frozenset(utilities) - set(role), strict_discovery=True)
    override = env.get("CONTEXTFORGE_PROJECT_SERVICES")
    tokens = [item.strip() for item in override.split(",") if item.strip()] if override is not None else []
    deltas = bool(tokens) and all(item[0] in "+-" for item in tokens)
    if override is not None and not deltas:
        return Selection(names(tokens), strict_discovery=True)
    base = apply_manifest(BASELINE, read_object(baseline_path)) if baseline_path.exists() else BASELINE
    current = base
    manifest_root, wt_root, is_linked = project_context(cwd)
    blocked: tuple[str, ...] = ()
    if is_linked:
        primary_tracked = manifest_root / ".contextforge.json"
        if primary_tracked.exists():
            current = apply_manifest(current, read_object(primary_tracked))
        if manifest_root != wt_root:
            primary_local = manifest_root / ".contextforge.local.json"
            if primary_local.exists():
                current = apply_manifest(current, read_object(primary_local))
        base_set = set(base)
        blocked = tuple(name for name in current if is_project_scoped(name) and name not in base_set)
        if blocked:
            blocked_set = set(blocked)
            current = tuple(name for name in current if name not in blocked_set)
        wt_local = wt_root / ".contextforge.local.json"
        if wt_local.exists():
            current = apply_manifest(current, read_object(wt_local))
    else:
        for filename in (".contextforge.json", ".contextforge.local.json"):
            path = manifest_root / filename
            if path.exists():
                current = apply_manifest(current, read_object(path))
    if deltas:
        for token in tokens:
            name = names([token[1:]])[0]
            current = tuple(item for item in current if item != name) if token[0] == "-" else tuple(dict.fromkeys((*current, name)))
    if blocked:
        selected_set = set(current)
        blocked = tuple(name for name in blocked if name not in selected_set)
    strict_discovery = env.get("CONTEXTFORGE_STRICT_DISCOVERY") == "1"
    return Selection(
        current,
        root=manifest_root,
        blocked_project_scoped=blocked,
        strict_discovery=strict_discovery,
        worktree_root=wt_root if is_linked else None,
    )


def bearer(env: Mapping[str, str], token_file: Path | None) -> str:
    value = env.get("CONTEXTFORGE_BEARER_TOKEN", "").strip()
    if not value and token_file is not None:
        value = token_file.expanduser().read_text(encoding="utf-8").strip()
        if value.startswith("{"):
            value = read_object(token_file.expanduser()).get("access_token", "")
    if not isinstance(value, str):
        raise ValueError("token file access_token must be a string")
    return value.removeprefix("Bearer ").strip()


class _BoundedDeleteAsyncClient(httpx.AsyncClient):
    """AsyncClient that caps session-teardown DELETE requests independently of call timeout."""

    def __init__(self, *args: Any, delete_timeout: float = 1.0, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._delete_timeout = delete_timeout

    async def request(self, method: str, url: httpx.URL | str, **kwargs: Any) -> httpx.Response:
        if method.upper() == "DELETE" and ("timeout" not in kwargs or kwargs["timeout"] is httpx.USE_CLIENT_DEFAULT):
            kwargs["timeout"] = httpx.Timeout(self._delete_timeout)
        return await super().request(method, url, **kwargs)


class Gateway:
    def __init__(self, base_url: str, token: str, server_ids: Mapping[str, str], *, ca_file: str | None = None,
                 timeout: float = 120, discovery_timeout: float = 10.0, cleanup_timeout: float = 1.0):
        if discovery_timeout <= 0:
            raise ValueError("discovery timeout must be positive")
        if cleanup_timeout <= 0:
            raise ValueError("cleanup timeout must be positive")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.server_ids = dict(server_ids)
        self._pinned_server_ids = frozenset(server_ids.keys())
        self.verify = ssl.create_default_context(cafile=ca_file) if ca_file else True
        self.timeout = timeout
        self.discovery_timeout = discovery_timeout
        self.cleanup_timeout = cleanup_timeout
        self._lookup_lock = asyncio.Lock()
        self._registry: list[dict[str, Any]] | None = None

    def client(self) -> httpx.AsyncClient:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        return _BoundedDeleteAsyncClient(
            headers=headers,
            verify=self.verify,
            timeout=httpx.Timeout(self.timeout),
            delete_timeout=min(self.cleanup_timeout, self.discovery_timeout, self.timeout),
        )

    async def invalidate_discovered(self, services: Iterable[str] | None = None) -> None:
        async with self._lookup_lock:
            self._registry = None
            targets = list(self.server_ids.keys()) if services is None else list(services)
            for service in targets:
                if service not in self._pinned_server_ids:
                    self.server_ids.pop(service, None)

    async def server_id(self, service: str) -> str:
        known = self.server_ids.get(service)
        if known is not None:
            return known
        async with self._lookup_lock:
            known = self.server_ids.get(service)
            if known is not None:
                return known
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
                raise ServiceNotFoundError(
                    f"expected one virtual server named {service!r}, found {len(matches)}; "
                    "supply CONTEXTFORGE_SERVER_IDS if registry listing is unavailable"
                )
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
        # One outer timeout covers both server_id lookup (including lock wait) and pagination.
        async with asyncio.timeout(self.discovery_timeout):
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


@dataclass(frozen=True)
class _CatalogSnapshot:
    routes: dict[str, tuple[str, str]]
    catalog: list[types.Tool]
    revision: str


class ToolRouter:
    def __init__(self, selection: Selection, gateway: Gateway, page_size: int = 100, retry_interval_s: float = 5.0):
        if page_size < 1:
            raise ValueError("page size must be positive")
        if retry_interval_s < 0:
            raise ValueError("retry interval must be non-negative")
        self.selection = selection
        self.gateway = gateway
        self.page_size = page_size
        self.retry_interval_s = retry_interval_s
        self._snapshot: _CatalogSnapshot | None = None
        self._service_tools: dict[str, list[types.Tool]] = {}
        self._degraded: set[str] = set()
        self._last_probe: float = 0.0
        self._init_lock = asyncio.Lock()
        self._probe_lock = asyncio.Lock()

    @property
    def routes(self) -> dict[str, tuple[str, str]]:
        return self._snapshot.routes if self._snapshot is not None else {}

    @property
    def catalog(self) -> list[types.Tool] | None:
        return self._snapshot.catalog if self._snapshot is not None else None

    @property
    def _revision(self) -> str:
        return self._snapshot.revision if self._snapshot is not None else ""

    async def _invalidate_gateway(self, services: Iterable[str] | None = None) -> None:
        invalidate = getattr(self.gateway, "invalidate_discovered", None)
        if invalidate is not None:
            await invalidate(services)

    async def _fetch_service(self, service: str) -> tuple[str, list[types.Tool]]:
        seen: set[str] = set()
        filtered: list[types.Tool] = []
        for tool in await self.gateway.tools(service):
            if tool.name in seen:
                raise ValueError(f"duplicate tool {tool.name!r} from {service}")
            seen.add(tool.name)
            if service in self.selection.readonly_services and not (tool.annotations and tool.annotations.readOnlyHint is True):
                continue
            filtered.append(tool)
        return service, filtered

    @staticmethod
    def _build_snapshot(service_tools: Mapping[str, list[types.Tool]]) -> _CatalogSnapshot:
        entries: list[tuple[str, types.Tool]] = []
        for service in sorted(service_tools):
            for tool in service_tools[service]:
                entries.append((service, tool))
        counts: dict[str, int] = {}
        for _, tool in entries:
            counts[tool.name] = counts.get(tool.name, 0) + 1
        occupied = {name for name, count in counts.items() if count == 1}
        catalog: list[types.Tool] = []
        routes: dict[str, tuple[str, str]] = {}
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
        sorted_catalog = sorted(catalog, key=lambda tool: tool.name)
        revision = hashlib.sha256(
            json.dumps([tool.model_dump(mode="json", by_alias=True) for tool in sorted_catalog], sort_keys=True).encode()
        ).hexdigest()[:16]
        return _CatalogSnapshot(routes=routes, catalog=sorted_catalog, revision=revision)

    async def load(self) -> None:
        if self._snapshot is not None:
            return
        async with self._init_lock:
            if self._snapshot is not None:
                return
            if not self.selection.services:
                self._snapshot = self._build_snapshot({})
                return
            services = sorted(self.selection.services)
            outcomes = await asyncio.gather(*(self._fetch_service(svc) for svc in services), return_exceptions=True)
            ok_tools: dict[str, list[types.Tool]] = {}
            failed: list[tuple[str, BaseException]] = []
            for svc, outcome in zip(services, outcomes):
                if isinstance(outcome, BaseException):
                    if not is_degradable_discovery_error(outcome):
                        await self._invalidate_gateway()
                        raise outcome
                    failed.append((svc, outcome))
                else:
                    ok_tools[svc] = outcome[1]
            if failed and (self.selection.strict_discovery or not ok_tools):
                await self._invalidate_gateway()
                raise failed[0][1]
            for svc, exc in failed:
                _emit_warning({
                    "event": "service_degraded",
                    "service": svc,
                    "error_type": type(exc).__name__,
                    "message": _sanitize_error(exc),
                })
            self._service_tools = ok_tools
            self._degraded = {svc for svc, _ in failed}
            self._last_probe = time.monotonic()
            self._snapshot = self._build_snapshot(ok_tools)

    async def _maybe_recover(self) -> None:
        if not self._degraded:
            return
        if (time.monotonic() - self._last_probe) < self.retry_interval_s:
            return
        if self._probe_lock.locked():
            return
        async with self._probe_lock:
            if not self._degraded:
                return
            if (time.monotonic() - self._last_probe) < self.retry_interval_s:
                return
            targets = sorted(self._degraded)
            await self._invalidate_gateway(targets)
            outcomes = await asyncio.gather(*(self._fetch_service(svc) for svc in targets), return_exceptions=True)
            self._last_probe = time.monotonic()
            recovered: dict[str, list[types.Tool]] = {}
            still_degraded: set[str] = set()
            for svc, outcome in zip(targets, outcomes):
                if isinstance(outcome, BaseException):
                    if not is_degradable_discovery_error(outcome):
                        raise outcome
                    still_degraded.add(svc)
                else:
                    recovered[svc] = outcome[1]
            if recovered:
                merged = dict(self._service_tools)
                merged.update(recovered)
                new_snapshot = self._build_snapshot(merged)
                self._service_tools = merged
                self._degraded = still_degraded
                self._snapshot = new_snapshot
            else:
                self._degraded = still_degraded

    async def list_tools(self, request: types.ListToolsRequest) -> types.ServerResult:
        if self._snapshot is None:
            await self.load()
        else:
            await self._maybe_recover()
        snap = self._snapshot
        offset = 0
        cursor = request.params.cursor if request.params else None
        if cursor is not None:
            revision, separator, position = cursor.partition(":")
            if revision != snap.revision or separator != ":" or not position.isdigit():
                raise McpError(types.ErrorData(code=types.INVALID_PARAMS, message="invalid router cursor"))
            offset = int(position)
            if offset <= 0 or offset >= len(snap.catalog) or offset % self.page_size:
                raise McpError(types.ErrorData(code=types.INVALID_PARAMS, message="invalid router cursor offset"))
        end = offset + self.page_size
        return types.ServerResult(types.ListToolsResult(
            tools=snap.catalog[offset:end],
            nextCursor=f"{snap.revision}:{end}" if end < len(snap.catalog) else None,
        ))

    async def call_tool(self, request: types.CallToolRequest) -> types.ServerResult:
        snap = self._snapshot
        if snap is None:
            await self.load()
            snap = self._snapshot
        route = snap.routes.get(request.params.name)
        if route is None and self._degraded:
            await self._maybe_recover()
            snap = self._snapshot
            route = snap.routes.get(request.params.name)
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
            print(json.dumps({
                "cwd": str(cwd),
                "manifest_root": str(selection.root) if selection.root else None,
                "services": selection.services,
                "readonly_services": sorted(selection.readonly_services),
                "blocked_project_scoped": list(selection.blocked_project_scoped),
                "strict_discovery": selection.strict_discovery,
            }))
            return 0
        if selection.blocked_project_scoped:
            _emit_warning({
                "event": "blocked_project_scoped_in_worktree",
                "services": list(selection.blocked_project_scoped),
                "worktree_root": str(selection.worktree_root) if selection.worktree_root else None,
                "manifest_root": str(selection.root) if selection.root else None,
            })
        ids = json.loads(os.environ.get("CONTEXTFORGE_SERVER_IDS", "{}"))
        if not isinstance(ids, dict) or any(not isinstance(key, str) or not isinstance(value, str) or not value for key, value in ids.items()):
            raise ValueError("CONTEXTFORGE_SERVER_IDS must be a JSON object mapping names to nonempty server IDs")
        discovery_timeout = float(os.environ.get("CONTEXTFORGE_DISCOVERY_TIMEOUT", "10.0"))
        retry_interval_s = float(os.environ.get("CONTEXTFORGE_RETRY_INTERVAL", "5.0"))
        gateway = Gateway(
            os.environ.get("CONTEXTFORGE_BASE_URL", "http://127.0.0.1:4444"),
            bearer(os.environ, args.token_file),
            ids,
            ca_file=os.environ.get("CONTEXTFORGE_CA_FILE"),
            discovery_timeout=discovery_timeout,
        )
        asyncio.run(run(ToolRouter(selection, gateway, args.page_size, retry_interval_s=retry_interval_s)))
        return 0
    except (OSError, ValueError) as exc:
        print(f"contextforge-project-router: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
