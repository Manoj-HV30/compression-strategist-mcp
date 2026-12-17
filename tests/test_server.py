"""Real official-SDK stdio integration, bounded scope and credential defenses."""
import asyncio
import json
import os
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError
import pytest

from strategist.corpus import MAX_FILE_BYTES, Workspace


def test_stdio_workflow(tmp_path):
    (tmp_path / 'one.csv').write_bytes(b'name,value\n' + b'alpha,100\nbeta,200\n' * 100)
    (tmp_path / 'two.csv').write_bytes((tmp_path / 'one.csv').read_bytes())
    (tmp_path / '.env').write_text('PRIVATE=value')
    (tmp_path / 'link.csv').symlink_to(tmp_path / 'one.csv')
    paths = ['one.csv', 'two.csv']

    async def run():
        env = dict(os.environ)
        env.pop('COMPRESSION_STRATEGIST_ALLOW_REMOTE', None)
        env.pop('SUBQ_API_KEY', None)
        params = StdioServerParameters(command=sys.executable,
            args=['-m', 'strategist.server', '--root', str(tmp_path)], env=env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
                assert {t.name for t in listed.tools} == {
                    'inspect_corpus', 'discover_relationships', 'design_strategy',
                    'benchmark_strategy', 'verify_lossless', 'estimate_savings', 'export_codec'}
                for tool in listed.tools:
                    assert tool.inputSchema['properties']['paths']['type'] == 'array'
                    assert tool.outputSchema is not None
                    assert tool.outputSchema['type'] == 'object'
                async def call(name, **kwargs):
                    result = await session.call_tool(name, kwargs)
                    assert not result.isError, result
                    assert isinstance(result.structuredContent, dict), result
                    return result.structuredContent
                profile = await call('inspect_corpus', paths=paths)
                assert profile['file_count'] == 2
                assert 'solid-lzma' in profile['strategies']
                assert 'alpha' not in json.dumps(profile)
                evidence = await call('discover_relationships', paths=paths)
                assert evidence['duplicate_groups'] == [paths]
                local = await call('design_strategy', paths=paths)
                assert local['remote_used'] is False
                assert 'dedup-lzma' in local['recommended_strategies']
                denied = await session.call_tool('design_strategy', {'paths': paths, 'allow_remote': True})
                assert denied.isError
                assert 'COMPRESSION_STRATEGIST_ALLOW_REMOTE' in denied.content[0].text
                for selected in [['.env'], ['link.csv'], ['../outside'], ['.'], []]:
                    assert (await session.call_tool('inspect_corpus', {'paths': selected})).isError
                report = await call('benchmark_strategy', paths=paths, strategies=['store', 'solid-lzma'])
                assert report['winner'] == 'solid-lzma'
                verified = await call('verify_lossless', paths=paths, strategy=report['winner'])
                assert verified['exact'] and verified['verified']
                economics = await call('estimate_savings', paths=paths, strategy=report['winner'],
                                       monthly_corpus_runs=1000, design_cost_usd=2)
                assert economics['bytes_saved_per_corpus'] > 0
                assert economics['monthly_net_savings_usd'] > 0
                assert economics['break_even_months'] > 0
                zero = await call('estimate_savings', paths=paths, strategy='store')
                assert zero['break_even_months'] is None
                assert not zero['break_even_possible']
                export = await call('export_codec', paths=paths, strategy=report['winner'], destination='codec')
                assert Path(export['archive_path']).is_file()
                assert (await session.call_tool('export_codec', {'paths': paths, 'strategy': 'store', 'destination': 'codec'})).isError
                assert (await session.call_tool('export_codec', {'paths': paths, 'strategy': 'store', 'destination': 'missing/nested'})).isError
                for argument in ['goal', 'feedback']:
                    assert (await session.call_tool('design_strategy', {'paths': paths, argument: 'LLM_' + 'x' * 32})).isError
                assert (await session.call_tool('estimate_savings', {'paths': paths, 'strategy': 'store', 'monthly_corpus_runs': -1})).isError
                resources = await session.list_resources()
                assert any(str(r.uri) == 'strategist://strategies' for r in resources.resources)
                prompts = await session.list_prompts()
                assert any(p.name == 'compression_workflow' for p in prompts.prompts)
    asyncio.run(run())


def test_scope_and_secret_defenses(tmp_path):
    ws = Workspace(tmp_path)
    (tmp_path / 'safe.txt').write_bytes(b'public text')
    assert ws.load(['safe.txt']) == {'safe.txt': b'public text'}
    with pytest.raises(ValueError, match='Duplicate'):
        ws.load(['safe.txt', 'safe.txt'])
    for value in ['/etc/passwd', '../safe.txt', 'x/../safe.txt', 'safe.txt/', './safe.txt']:
        with pytest.raises(ValueError):
            ws.load([value])
    (tmp_path / 'big').write_bytes(b'x' * (MAX_FILE_BYTES + 1))
    with pytest.raises(ValueError, match='limit'):
        ws.load(['big'])
    for secret in [b'-----BEGIN PRIVATE KEY-----', b'LLM_' + b'a' * 32, b'AKIA' + b'A' * 16,
                   b'api_key="' + b'k' * 32 + b'"', b'\"api_key\": \"' + b'k' * 32 + b'\"']:
        (tmp_path / 'suspect.txt').write_bytes(secret)
        with pytest.raises(ValueError, match='credential'):
            ws.load(['suspect.txt'])
    (tmp_path / 'source.js').write_bytes(b'Password = __nccwpck_require__; Password = decodeURIComponent; httpPassword = objectReference')
    assert ws.load(['source.js'])
    (tmp_path / 'outside').symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(OSError):
        ws.load(['outside/safe.txt'])
    if hasattr(os, 'mkfifo'):
        os.mkfifo(tmp_path / 'pipe')
        with pytest.raises(ValueError, match='regular'):
            ws.load(['pipe'])


def test_inprocess_remote_provider_success_and_consent(tmp_path, monkeypatch):
    """Exercise actual planner boundary via MCP, replacing only the paid HTTP provider."""
    import base64
    from strategist import engine, planner
    from strategist.server import create_server

    files = {'selected.txt': b'shared\n' + b'complete selected data\n' * 4000,
             'selected.bin': b'shared\n\xff\x00\xfe'}
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    (tmp_path / 'unselected.txt').write_bytes(b'not authorized for transmission')
    calls = []
    proposal = {
        'evidence': [{'id': 'e1', 'file': 'selected.txt', 'start': 0, 'end': 6, 'observation': 'shared prefix'},
                     {'id': 'e2', 'file': 'selected.bin', 'start': 0, 'end': 6, 'observation': 'shared prefix'}],
        'relationships': [{'files': list(files), 'kind': 'shared prefix', 'description': 'same first six bytes', 'evidence': ['e1', 'e2']}],
        'strategies': ['solid-zlib'],
        'novel_design': {**{key: 'Concrete ' + key for key in
                           ['name', 'rationale', 'encoder', 'decoder', 'format', 'fallback', 'validation', 'risks']},
                         'evidence': ['e1', 'e2'], 'hypotheses': ['Prefix sharing may improve compression']}}

    def provider(body, key):
        assert key == 'mock-provider-key'
        request = json.loads(body)
        data = json.loads(request['input'])
        assert data['strategies'] == engine.STRATEGIES
        assert data['goal'] == 'minimize archive bytes'
        assert data['feedback'] == 'solid-zlib won prior benchmark'
        transmitted = {row['file']: row['content'].encode() if row['encoding'] == 'utf-8'
                       else base64.b64decode(row['content']) for row in data['files']}
        assert transmitted == files  # Full selected files, including bytes beyond the profile sample.
        calls.append(request)
        return {'model': planner.MODEL, 'status': 'completed', 'usage': {'input_tokens': 50, 'output_tokens': 10, 'total_tokens': 60},
                'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(proposal)}]}]}

    monkeypatch.setattr(planner, '_request', provider)
    monkeypatch.setattr(planner.http.client, 'HTTPSConnection',
                        lambda *a, **k: pytest.fail('Live network forbidden in server tests'))
    monkeypatch.delenv('COMPRESSION_STRATEGIST_ALLOW_REMOTE', raising=False)
    monkeypatch.delenv('SUBQ_API_KEY', raising=False)
    server = create_server(tmp_path)

    async def run():
        args = {'paths': list(files), 'goal': 'minimize archive bytes',
                'feedback': 'solid-zlib won prior benchmark'}
        await server.call_tool('design_strategy', args)
        assert calls == []
        with pytest.raises(ToolError, match='COMPRESSION_STRATEGIST_ALLOW_REMOTE'):
            await server.call_tool('design_strategy', dict(args, allow_remote=True))
        monkeypatch.setenv('COMPRESSION_STRATEGIST_ALLOW_REMOTE', '1')
        with pytest.raises(ToolError, match='SUBQ_API_KEY'):
            await server.call_tool('design_strategy', dict(args, allow_remote=True))
        monkeypatch.setenv('SUBQ_API_KEY', 'mock-provider-key')
        await server.call_tool('design_strategy', args)
        assert calls == []  # Environment alone never authorizes a request.
        result = await server.call_tool('design_strategy', dict(args, allow_remote=True))
        structured = result[1] if isinstance(result, tuple) else result
        assert isinstance(structured, dict)
        assert structured['remote_used'] is True
        assert structured['proposal']['strategies'] == proposal['strategies']
        assert structured['proposal']['novel_design'] == proposal['novel_design']
        assert structured['proposal']['request_context']['scope'] == 'full_corpus'
        assert structured['proposal']['usage']['total_tokens'] == 60
        assert len(calls) == 1
    asyncio.run(run())


def test_gtfs_txt_header_recommendations(tmp_path):
    from strategist.server import create_server
    (tmp_path / 'stop_times.txt').write_bytes(
        b'trip_id,stop_id,arrival_time,departure_time,stop_sequence\r\ntrip,stop,01:00:00,01:00:00,1\r\n')
    async def run():
        result = await create_server(tmp_path).call_tool('design_strategy', {'paths': ['stop_times.txt']})
        structured = result[1] if isinstance(result, tuple) else result
        assert isinstance(structured, dict)
        assert {'savant-xz', 'csv-lzma'} <= set(structured['recommended_strategies'])
    asyncio.run(run())
