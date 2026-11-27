from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from unittest import mock

import httpx
from mcp import types
from mcp.shared.exceptions import McpError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import contextforge_project_router as router


def tool(name, **kwargs):
    return types.Tool(name=name, inputSchema={'type': 'object'}, **kwargs)


def call(name, **kwargs):
    return types.CallToolRequest(params=types.CallToolRequestParams(name=name, **kwargs))


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.baseline = self.root / 'baseline.json'

    def write(self, name, value, root=None):
        (root or self.root).joinpath(name).write_text(json.dumps(value))

    def select(self, env=None, cwd=None):
        return router.select_services(cwd or self.root, env or {}, self.baseline)

    def git(self, *args):
        return subprocess.run(['git', *map(str, args)], cwd=self.root, check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_baseline_and_composed_precedence(self):
        self.assertEqual(router.BASELINE, self.select().services)
        self.write('baseline.json', {'services': ['base', 'keep']})
        self.write('.contextforge.json', {'add': ['tracked'], 'remove': ['base']})
        self.write('.contextforge.local.json', {'add': ['local'], 'remove': ['keep']})
        self.assertEqual(('tracked', 'local'), self.select().services)
        self.assertEqual(('local', 'session'), self.select({'CONTEXTFORGE_PROJECT_SERVICES': '-tracked,+session'}).services)
        self.assertEqual(('only',), self.select({'CONTEXTFORGE_PROJECT_SERVICES': 'only,only'}).services)
        self.assertEqual((), self.select({'CONTEXTFORGE_PROJECT_SERVICES': ''}).services)

    def test_manifest_replacement_and_nested_deltas(self):
        self.write('.contextforge.json', {'services': ['tracked']})
        self.write('.contextforge.local.json', {'services': ['local'], 'add': ['extra'], 'remove': ['local']})
        self.assertEqual(('extra',), self.select().services)
        self.write('.contextforge.local.json', {'services': {'add': ['extra'], 'remove': ['tracked']}})
        self.assertEqual(('extra',), self.select().services)

    def test_role_never_reads_manifests_baseline_or_session_overrides(self):
        for name in ('baseline.json', '.contextforge.json', '.contextforge.local.json'):
            self.root.joinpath(name).write_text('invalid json')
        selection = self.select({'CONTEXTFORGE_ROLE_SERVER': 'noetic_impl_qa',
                                 'CONTEXTFORGE_PROJECT_SERVICES': 'noetic_state_server',
                                 'CONTEXTFORGE_ALLOW_WITH_ROLE': 'web_search_server,noetic_impl_qa'})
        self.assertEqual(('noetic_impl_qa', 'web_search_server'), selection.services)
        self.assertEqual(frozenset({'web_search_server'}), selection.readonly_services)
        self.assertIsNone(selection.root)
        with self.assertRaises(ValueError):
            self.select({'CONTEXTFORGE_ROLE_SERVER': ''})

    def test_replacement_override_skips_invalid_lower_layers(self):
        self.root.joinpath('.contextforge.json').write_text('invalid')
        self.assertEqual(('selected',), self.select({'CONTEXTFORGE_PROJECT_SERVICES': 'selected'}).services)

    def test_invalid_configuration_fails_closed(self):
        for document in ({'services': 'not-a-list'}, {'add': ['']}, {'remove': [4]}):
            self.write('.contextforge.json', document)
            with self.assertRaises(ValueError):
                self.select()
        with self.assertRaises(ValueError):
            self.select({'CONTEXTFORGE_PROJECT_SERVICES': 'valid,+mixed'})

    def test_no_git_nested_manifest_and_explicit_cwd(self):
        self.write('.contextforge.json', {'services': ['project']})
        nested = self.root / 'a' / 'b'
        nested.mkdir(parents=True)
        self.assertEqual(self.root, self.select(cwd=nested).root)
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch('builtins.print') as output:
            self.assertEqual(0, router.main(['--cwd', str(nested), '--baseline', str(self.baseline), '--describe']))
            self.assertEqual(str(nested), json.loads(output.call_args.args[0])['cwd'])
            self.assertEqual(['project'], json.loads(output.call_args.args[0])['services'])

    def test_git_worktree_uses_primary_not_linked_manifest_even_detached(self):
        primary = self.root / 'primary'
        primary.mkdir()
        self.git('init', primary)
        self.git('-C', primary, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '--allow-empty', '-m', 'initial')
        self.write('.contextforge.json', {'services': ['primary']}, primary)
        linked = self.root / 'linked'
        self.git('-C', primary, 'worktree', 'add', '--detach', linked)
        self.write('.contextforge.json', {'services': ['wrong']}, linked)
        nested = linked / 'nested'
        nested.mkdir()
        with mock.patch.dict(os.environ, {'GIT_DIR': '/invalid', 'GIT_WORK_TREE': '/invalid'}):
            selection = self.select(cwd=nested)
        self.assertEqual(primary, selection.root)
        self.assertEqual(('primary',), selection.services)
        self.assertEqual(primary, self.select(cwd=primary).root)

    def test_bearer_env_and_existing_session_file(self):
        token_path = self.root / 'token'
        token_path.write_text('{"access_token":"cached-session"}')
        self.assertEqual('cached-session', router.bearer({}, token_path))
        self.assertEqual('explicit', router.bearer({'CONTEXTFORGE_BEARER_TOKEN': 'Bearer explicit'}, token_path))
        token_path.write_text('Bearer raw')
        self.assertEqual('raw', router.bearer({}, token_path))

    def test_stdio_process_exits_cleanly_on_eof_without_network(self):
        env = dict(os.environ)
        env.pop('CONTEXTFORGE_ROLE_SERVER', None)
        env['CONTEXTFORGE_PROJECT_SERVICES'] = ''
        request = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': '2025-11-25', 'capabilities': {},
            'clientInfo': {'name': 'eof-test', 'version': '1'}}}
        result = subprocess.run([sys.executable, str(Path(router.__file__).resolve()), '--cwd', str(self.root)],
                                input=json.dumps(request) + '\n', env=env, capture_output=True,
                                text=True, timeout=5)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual('', result.stderr)
        self.assertEqual(1, json.loads(result.stdout)['id'])


class FakeGateway:
    def __init__(self, catalogs):
        self.catalogs = catalogs
        self.listed = []
        self.calls = []
        self.result = types.CallToolResult(content=[types.TextContent(type='text', text='ok')],
                                          structuredContent={'answer': 42}, _meta={'source': 'upstream'})
        self.error = None

    async def tools(self, service):
        self.listed.append(service)
        return self.catalogs[service]

    async def call(self, service, request):
        self.calls.append((service, request))
        if self.error:
            raise self.error
        return self.result


class RoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_lazy_selection_and_guessed_unselected_calls(self):
        gateway = FakeGateway({'selected': [tool('visible')], 'hidden': [tool('secret')]})
        instance = router.ToolRouter(router.Selection(('selected',)), gateway)
        self.assertEqual([], gateway.listed)
        with self.assertRaises(McpError):
            await instance.call_tool(call('secret'))
        self.assertEqual(['selected'], gateway.listed)
        self.assertEqual([], gateway.calls)
        await instance.call_tool(call('visible', arguments={'x': 1}))
        self.assertEqual('selected', gateway.calls[0][0])
        self.assertEqual({'x': 1}, gateway.calls[0][1].params.arguments)

    async def test_collisions_preserve_unique_names_schemas_and_extensions(self):
        original = tool('same', outputSchema={'type': 'object'}, title='Title', custom='extension')
        gateway = FakeGateway({'a': [original, tool('a__same')], 'b': [tool('same')]})
        instance = router.ToolRouter(router.Selection(('b', 'a')), gateway)
        await instance.load()
        names = [item.name for item in instance.catalog]
        self.assertEqual(3, len(set(names)))
        self.assertIn('a__same', names)
        alias = next(name for name, route in instance.routes.items() if route == ('a', 'same'))
        self.assertNotEqual('a__same', alias)
        exposed = next(item for item in instance.catalog if item.name == alias)
        self.assertEqual(original.model_dump(exclude={'name'}), exposed.model_dump(exclude={'name'}))
        await instance.call_tool(call(alias, arguments=None, _meta={'progressToken': 'p', 'custom': True}, extra='value'))
        self.assertEqual('same', gateway.calls[0][1].params.name)
        self.assertEqual('p', gateway.calls[0][1].params.meta.progressToken)
        self.assertEqual('value', gateway.calls[0][1].params.model_extra['extra'])
        second = router.ToolRouter(router.Selection(('a', 'b')), gateway)
        await second.load()
        self.assertEqual(instance.routes, second.routes)

    async def test_long_collision_aliases_are_bounded(self):
        gateway = FakeGateway({'a' * 80: [tool('x')], 'b' * 80: [tool('x')]})
        instance = router.ToolRouter(router.Selection(tuple(gateway.catalogs)), gateway)
        await instance.load()
        self.assertTrue(all(len(name) <= 64 for name in instance.routes))

    async def test_role_utilities_require_explicit_readonly_annotation(self):
        gateway = FakeGateway({'role': [tool('role_write')], 'utility': [
            tool('read', annotations=types.ToolAnnotations(readOnlyHint=True)),
            tool('write', annotations=types.ToolAnnotations(readOnlyHint=False)), tool('unknown')]})
        instance = router.ToolRouter(router.Selection(('role', 'utility'), frozenset({'utility'})), gateway)
        await instance.load()
        self.assertEqual({'role_write', 'read'}, set(instance.routes))
        for name in ('write', 'unknown'):
            with self.assertRaises(McpError):
                await instance.call_tool(call(name))
        self.assertEqual([], gateway.calls)

    async def test_results_and_rpc_errors_are_preserved(self):
        gateway = FakeGateway({'a': [tool('x')]})
        instance = router.ToolRouter(router.Selection(('a',)), gateway)
        for is_error in (False, True):
            gateway.result.isError = is_error
            actual = await instance.call_tool(call('x'))
            self.assertIs(gateway.result, actual.root)
        error = McpError(types.ErrorData(code=-32042, message='upstream error', data={'custom': 1}))
        gateway.error = error
        with self.assertRaises(McpError) as caught:
            await instance.call_tool(call('x'))
        self.assertIs(error, caught.exception)

    async def test_pagination_empty_and_invalid_cursors(self):
        gateway = FakeGateway({'a': [tool('c'), tool('a'), tool('b')]})
        instance = router.ToolRouter(router.Selection(('a',)), gateway, page_size=2)
        first = (await instance.list_tools(types.ListToolsRequest())).root
        self.assertEqual(['a', 'b'], [item.name for item in first.tools])
        last = (await instance.list_tools(types.ListToolsRequest(params=types.PaginatedRequestParams(cursor=first.nextCursor)))).root
        self.assertEqual(['c'], [item.name for item in last.tools])
        self.assertIsNone(last.nextCursor)
        for cursor in ('bad', 'bad:2', f'{instance._revision}:0', f'{instance._revision}:999'):
            with self.assertRaises(McpError):
                await instance.list_tools(types.ListToolsRequest(params=types.PaginatedRequestParams(cursor=cursor)))
        empty = router.ToolRouter(router.Selection(()), FakeGateway({}))
        self.assertEqual([], (await empty.list_tools(types.ListToolsRequest())).root.tools)
        self.assertEqual([], empty.gateway.listed)

    async def test_failed_discovery_is_atomic_and_concurrent_discovery_runs_once(self):
        gateway = FakeGateway({'a': [tool('x')], 'b': [tool('y'), tool('y')]})
        instance = router.ToolRouter(router.Selection(('a', 'b')), gateway)
        with self.assertRaises(ValueError):
            await instance.load()
        self.assertEqual({}, instance.routes)
        self.assertIsNone(instance.catalog)
        gateway.catalogs['b'] = [tool('y')]
        gateway.listed.clear()
        await asyncio.gather(instance.load(), instance.load())
        self.assertEqual(['a', 'b'], gateway.listed)

    async def test_server_exposes_tools_only(self):
        instance = router.ToolRouter(router.Selection(()), FakeGateway({}))
        capabilities = instance.server().create_initialization_options().capabilities
        self.assertIsNotNone(capabilities.tools)
        self.assertIsNone(capabilities.resources)
        self.assertIsNone(capabilities.prompts)


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_upstream_pagination_and_raw_call(self):
        requests = []
        session = mock.AsyncMock()
        session.list_tools.side_effect = [types.ListToolsResult(tools=[tool('first')], nextCursor='next'),
                                         types.ListToolsResult(tools=[tool('last')])]
        result = types.CallToolResult(content=[], structuredContent={'value': 5})
        session.send_request.return_value = result

        @asynccontextmanager
        async def connection(service):
            requests.append(service)
            yield session

        gateway = router.Gateway('http://unused', '', {'selected': 'id'})
        with mock.patch.object(gateway, 'session', connection):
            self.assertEqual(['first', 'last'], [item.name for item in await gateway.tools('selected')])
            self.assertEqual('next', session.list_tools.call_args.kwargs['params'].cursor)
            request = call('first', arguments={'value': 3}, _meta={'custom': 'preserved'})
            self.assertIs(result, await gateway.call('selected', request))
            self.assertEqual(request, session.send_request.call_args.args[0].root)
            session.call_tool.assert_not_called()
        self.assertEqual(['selected', 'selected'], requests)

    async def test_repeated_upstream_cursor_fails(self):
        session = mock.AsyncMock()
        session.list_tools.return_value = types.ListToolsResult(tools=[], nextCursor='repeat')
        @asynccontextmanager
        async def connection(service):
            yield session
        gateway = router.Gateway('http://unused', '', {})
        with mock.patch.object(gateway, 'session', connection), self.assertRaises(ValueError):
            await gateway.tools('selected')

    async def test_registry_lookup_uses_bearer_and_only_reads(self):
        requests = []
        def respond(request):
            requests.append(request)
            self.assertEqual('Bearer session', request.headers['Authorization'])
            self.assertEqual('GET', request.method)
            return httpx.Response(200, json={'items': [{'name': 'a', 'id': 'id-a'}]})
        gateway = router.Gateway('http://gateway', 'session', {})
        def client():
            return httpx.AsyncClient(headers={'Authorization': 'Bearer session'}, transport=httpx.MockTransport(respond))
        with mock.patch.object(gateway, 'client', client):
            self.assertEqual('id-a', await gateway.server_id('a'))
            self.assertEqual('id-a', await gateway.server_id('a'))
        self.assertEqual(1, len(requests))
        with mock.patch.object(gateway, 'client', side_effect=AssertionError('must not query registry')):
            self.assertEqual('id-a', await gateway.server_id('a'))

    async def test_registry_pagination_and_explicit_id_bypass(self):
        cursors = []
        def respond(request):
            cursor = request.url.params.get('cursor')
            cursors.append(cursor)
            if cursor is None:
                return httpx.Response(200, json={'servers': [{'name': 'first', 'id': '1'}], 'nextCursor': 'page2'})
            return httpx.Response(200, json={'servers': [{'name': 'last', 'id': '2'}], 'nextCursor': None})
        gateway = router.Gateway('http://gateway', '', {'pinned': 'pinned-id'})
        def client():
            return httpx.AsyncClient(transport=httpx.MockTransport(respond))
        with mock.patch.object(gateway, 'client', client):
            self.assertEqual('pinned-id', await gateway.server_id('pinned'))
            self.assertEqual([], cursors)
            self.assertEqual('2', await gateway.server_id('last'))
            self.assertEqual('1', await gateway.server_id('first'))
            self.assertEqual([None, 'page2'], cursors)


class TransportIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import socket
        import threading
        import uvicorn
        from mcp.server.lowlevel import Server
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

        self.requests = []
        self.upstream = Server('test-upstream')

        async def list_tools(request):
            self.requests.append(('list', request))
            if request.params and request.params.cursor:
                return types.ServerResult(types.ListToolsResult(tools=[tool('fail')]))
            return types.ServerResult(types.ListToolsResult(tools=[tool('echo', custom='kept')], nextCursor='second'))

        async def call_tool(request):
            self.requests.append(('call', request))
            if request.params.name == 'fail':
                raise McpError(types.ErrorData(code=-32077, message='exact protocol error', data={'detail': True}))
            return types.ServerResult(types.CallToolResult(content=[types.TextContent(type='text', text='ok')],
                structuredContent={'received': request.params.arguments}, isError=True, _meta={'preserved': True}))

        self.upstream.request_handlers[types.ListToolsRequest] = list_tools
        self.upstream.request_handlers[types.CallToolRequest] = call_tool
        manager = StreamableHTTPSessionManager(self.upstream, json_response=True)
        ready = threading.Event()
        self.headers = []

        async def app(scope, receive, send):
            if scope['type'] == 'lifespan':
                async with manager.run():
                    await receive()
                    await send({'type': 'lifespan.startup.complete'})
                    ready.set()
                    await receive()
                    await send({'type': 'lifespan.shutdown.complete'})
            else:
                self.headers.append(dict(scope['headers']))
                if scope['method'] == 'GET':
                    # POST carries all tool responses; decline the optional SSE channel.
                    await send({'type': 'http.response.start', 'status': 405, 'headers': []})
                    await send({'type': 'http.response.body', 'body': b''})
                else:
                    await manager.handle_request(scope, receive, send)

        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        self.port = sock.getsockname()[1]
        self.http = uvicorn.Server(uvicorn.Config(app, log_level='critical', lifespan='on'))
        self.thread = threading.Thread(target=self.http.run, kwargs={'sockets': [sock]}, daemon=True)
        self.thread.start()
        self.assertTrue(await asyncio.to_thread(ready.wait, 5))
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.script = Path(router.__file__).resolve()

    async def asyncTearDown(self):
        self.http.should_exit = True
        await asyncio.to_thread(self.thread.join, 5)
        self.assertFalse(self.thread.is_alive())
        self.temp.cleanup()

    async def test_real_stdio_http_pagination_metadata_errors_and_close(self):
        from mcp.client.stdio import StdioServerParameters, stdio_client
        from mcp import ClientSession
        self.root.joinpath('.contextforge.json').write_text('{"services":["selected"]}')
        env = dict(os.environ)
        for key in ('CONTEXTFORGE_ROLE_SERVER', 'CONTEXTFORGE_PROJECT_SERVICES', 'CONTEXTFORGE_ALLOW_WITH_ROLE'):
            env.pop(key, None)
        env.update(CONTEXTFORGE_BASE_URL=f'http://127.0.0.1:{self.port}',
                   CONTEXTFORGE_BEARER_TOKEN='test-session', CONTEXTFORGE_SERVER_IDS='{"selected":"selected-id"}')
        params = StdioServerParameters(command=sys.executable, args=[str(self.script), '--cwd', str(self.root), '--page-size', '1'],
                                      env=env, cwd=self.root.parent)
        with tempfile.TemporaryFile(mode='w+') as errlog:
            async with stdio_client(params, errlog=errlog) as (read, write):
                async with ClientSession(read, write) as session:
                    init = await session.initialize()
                    self.assertIsNotNone(init.capabilities.tools)
                    self.assertIsNone(init.capabilities.resources)
                    first = await session.list_tools()
                    second = await session.list_tools(params=types.PaginatedRequestParams(cursor=first.nextCursor))
                    self.assertEqual(['echo', 'fail'], [item.name for item in first.tools + second.tools])
                    self.assertEqual('kept', first.tools[0].model_extra['custom'])
                    result = await session.call_tool('echo', {'x': 3}, meta={'custom': 'forwarded'})
                    self.assertTrue(result.isError)
                    self.assertEqual({'received': {'x': 3}}, result.structuredContent)
                    self.assertEqual({'preserved': True}, result.meta)
                    with self.assertRaises(McpError) as caught:
                        await session.call_tool('fail')
                    self.assertEqual(-32077, caught.exception.error.code)
                    self.assertEqual({'detail': True}, caught.exception.error.data)
                    before = len(self.requests)
                    with self.assertRaises(McpError):
                        await session.call_tool('hidden-guessed')
                    self.assertEqual(before, len(self.requests))
            errlog.seek(0)
            self.assertNotIn('Traceback', errlog.read())
        forwarded = next(request for kind, request in self.requests if kind == 'call' and request.params.name == 'echo')
        self.assertEqual('forwarded', forwarded.params.meta.model_extra['custom'])
        self.assertTrue(all(headers.get(b'authorization') == b'Bearer test-session' for headers in self.headers))
        self.assertGreaterEqual(sum(b'mcp-session-id' in headers for headers in self.headers), 3)


if __name__ == '__main__':
    unittest.main()
