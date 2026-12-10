"""fast_response 捷径的挂载方式：不能污染 scope["extensions"]。"""

from __future__ import annotations

import json

from pboot.server.asgi import _attach_fast_send


class _FakeProto:
    def fast_response(self, status, headers, body):  # pragma: no cover - 只探测存在
        pass


def test_fast_response_goes_to_top_level_scope_key() -> None:
    scope: dict = {'type': 'http', 'extensions': {}}
    _attach_fast_send(scope, _FakeProto())

    assert callable(scope['pboot.fast_response'])
    assert 'pboot.fast_response' not in scope['extensions']


def test_scope_stays_json_serializable() -> None:
    """回归：extensions 里放 bound method，会让任何 dump scope 的应用 500。"""
    scope: dict = {'type': 'http', 'extensions': {'http.response.pathsend': True}}
    _attach_fast_send(scope, _FakeProto())

    dumped = json.dumps(scope['extensions'])
    assert 'pboot.fast_response' not in dumped
