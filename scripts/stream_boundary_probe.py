#!/usr/bin/env python3
"""One bounded router request; stdout contains metadata only. Gate externally first.
Run: python3 scripts/stream_boundary_probe.py --live
Raw SSE, arguments, content and reasoning are never persisted.
"""
import ast
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
import urllib.request
import sys
import signal

SOURCE = Path(__file__).resolve().parents[1] / 'agent/chat_completion_helpers.py'

def boundary(text):
    rest, count = text.strip(), 0
    while rest:
        try:
            _, end = json.JSONDecoder().raw_decode(rest)
        except ValueError:
            return {'bytes': len(text.encode()), 'json_values': count, 'complete': False}
        count += 1
        rest = rest[end:].strip()
    return {'bytes': len(text.encode()), 'json_values': count, 'complete': True}

def replay(calls):
    node = next(n for n in ast.parse(SOURCE.read_text()).body if isinstance(n, ast.ClassDef) and n.name == '_ToolCallAccumulator')
    ns = {'Optional': Optional}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), 'exec'), ns)
    acc = ns['_ToolCallAccumulator']()
    for call in calls:
        c = dict(call)
        c['function'] = SimpleNamespace(**c.get('function', {}))
        acc.feed(SimpleNamespace(**c))
    return [dict(index=i, id=c['id'], name=c['function']['name'], **boundary(c['function']['arguments'])) for i, c in acc.materialize().items()]

def live():
    signal.alarm(50)
    tools = [{'type': 'function', 'function': {'name': name, 'description': 'Synthetic lookup', 'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False}}} for name in ['lookup_alpha', 'lookup_beta']]
    body = {'model': 'tier/delegation', 'messages': [{'role': 'user', 'content': 'Call lookup_alpha and lookup_beta once each now, independently in the same response. Both take empty objects. No prose.'}], 'tools': tools, 'stream': True, 'stream_options': {'include_usage': True}, 'max_tokens': 1024}
    req = urllib.request.Request('http://localhost:9099/v1/chat/completions', data=json.dumps(body).encode(), headers={'Content-Type': 'application/json'})
    calls, rows, models, finishes, usage = [], [], set(), [], None
    with urllib.request.urlopen(req, timeout=40) as response:
        headers = {k: response.headers[k] for k in ['X-Provider', 'X-Model', 'X-Request-ID'] if response.headers.get(k)}
        for line in response:
            if not line.startswith(b'data:'):
                continue
            payload = line[5:].strip()
            if payload == b'[DONE]':
                break
            data = json.loads(payload)
            if data.get('model'): models.add(data['model'])
            if data.get('usage'): usage = data['usage']
            for choice in data.get('choices', []):
                if choice.get('finish_reason'): finishes.append(choice['finish_reason'])
                for call in choice.get('delta', {}).get('tool_calls', []):
                    # Retain only tool fields needed by the actual accumulator in RAM.
                    c = {k: call[k] for k in ['index', 'id', 'type', 'function'] if k in call}
                    calls.append(c)
                    f = c.get('function', {})
                    rows.append(dict(index=c.get('index'), id=c.get('id'), name=f.get('name'), **boundary(f.get('arguments', ''))))
    return {'requested_max_tokens': 1024, 'headers': headers, 'models': sorted(models), 'finish_reason': finishes, 'usage': usage, 'deltas': rows, 'actual_accumulator_replay': replay(calls), 'upstream_capture': 'unavailable; router egress only'}

if __name__ == '__main__':
    if sys.argv[1:] != ['--live']:
        raise SystemExit('Use --live after quota gate; performs exactly one request.')
    print(json.dumps(live(), indent=2))
