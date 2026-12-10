"""进程内数据级热加载 + 滚动换 worker 的行为。"""

from __future__ import annotations

import logging
from types import SimpleNamespace

from pboot.server.hotload import HotReloader, HotReloadError, install_builtins


class _FakeServer:
    def __init__(self) -> None:
        self.env_files = ('/tmp/not-used.env',)
        self.loads = 0
        self.log_config = None
        self.log_enabled = True
        self.log_level = None

    def _env_loader(self, files) -> None:
        self.loads += 1


# ---------------------------------------------------------------- HotReloader


def test_reload_runs_every_registered_handler_in_order() -> None:
    reloader = HotReloader(_FakeServer())
    seen: list[str] = []
    reloader.register('routes', lambda **_: seen.append('first'))
    reloader.register('routes', lambda **_: seen.append('second'))

    result = reloader.reload('routes')

    assert result['ok'] is True
    assert result['handlers'] == 2
    assert seen == ['first', 'second']
    assert reloader.stats()['routes']['count'] == 1


def test_unknown_name_lists_what_is_registered() -> None:
    reloader = HotReloader(_FakeServer())
    reloader.register('routes', lambda **_: None)

    result = reloader.reload('nope')

    assert result['ok'] is False
    assert result['error'] == 'no-handler'
    assert result['handlers'] == ['routes']


def test_handler_error_is_reported_and_stops_the_chain() -> None:
    reloader = HotReloader(_FakeServer())
    ran: list[str] = []

    def broken(**_):
        ran.append('broken')
        raise RuntimeError('boom')

    reloader.register('routes', lambda **_: ran.append('before'))
    reloader.register('routes', broken)
    reloader.register('routes', lambda **_: ran.append('after'))

    result = reloader.reload('routes')

    assert result['ok'] is False
    assert result['error'] == 'handler-error'
    assert 'RuntimeError' in result['detail']
    assert ran == ['before', 'broken']
    assert reloader.stats()['routes']['last_error'].startswith('handler-error')


def test_hot_reload_error_keeps_its_own_code() -> None:
    reloader = HotReloader(_FakeServer())

    def guarded(**_):
        raise HotReloadError('bad-level', '没这个级别')

    reloader.register('log-level', guarded)

    result = reloader.reload('log-level')

    assert result == {
        'ok': False,
        'error': 'bad-level',
        'detail': '没这个级别',
        'name': 'log-level',
        'handlers_ran': 0,
        'duration_ms': result['duration_ms'],
    }


def test_handler_that_rejects_keywords_is_reported_clearly() -> None:
    reloader = HotReloader(_FakeServer())
    reloader.register('config', lambda: None)

    result = reloader.reload('config', level='debug')

    assert result['ok'] is False
    assert result['error'] == 'bad-handler-signature'


# ---------------------------------------------------------------- 内置处理器


def test_builtin_config_handler_reloads_env_files() -> None:
    server = _FakeServer()
    reloader = HotReloader(server)
    install_builtins(reloader, server)

    result = reloader.reload('config')

    assert result['ok'] is True
    assert server.loads == 1


def test_builtin_log_level_switches_the_root_logger() -> None:
    server = _FakeServer()
    reloader = HotReloader(server)
    install_builtins(reloader, server)
    pboot_logger = logging.getLogger('_pboot')
    previous = pboot_logger.level

    try:
        result = reloader.reload('log-level', level='debug')
        assert result['ok'] is True
        assert server.log_level.value == 'debug'
        assert pboot_logger.level == logging.DEBUG
    finally:
        pboot_logger.setLevel(previous)


def test_builtin_log_level_rejects_unknown_levels() -> None:
    server = _FakeServer()
    reloader = HotReloader(server)
    install_builtins(reloader, server)

    result = reloader.reload('log-level', level='loud')

    assert result['ok'] is False
    assert result['error'] == 'bad-level'


def test_builtin_log_level_requires_a_level() -> None:
    server = _FakeServer()
    reloader = HotReloader(server)
    install_builtins(reloader, server)

    result = reloader.reload('log-level')

    assert result['ok'] is False
    assert result['error'] == 'missing-level'


def test_routes_has_no_builtin_handler_and_says_how_to_add_one() -> None:
    server = _FakeServer()
    reloader = HotReloader(server)
    install_builtins(reloader, server)

    result = reloader.reload('routes')

    assert result['ok'] is False
    assert result['error'] == 'no-handler'
    assert 'on_hot_reload' in result['hint']


# ---------------------------------------------------------------- 控制面接线


def _control_plane(server):
    from pboot.server.control import ControlPlane

    return ControlPlane(server)


def _server_with_hotload():
    server = _FakeServer()
    server.hotload = HotReloader(server)
    install_builtins(server.hotload, server)
    server.wrks = []
    server.workers = 1
    server.rolling = None
    server.pid = 1234
    return server


def test_control_reload_config_hits_the_reloader() -> None:
    server = _server_with_hotload()
    response = _control_plane(server).dispatch({'cmd': 'reload-config'})

    assert response['ok'] is True
    assert server.loads == 1


def test_control_log_level_passes_the_level_through() -> None:
    server = _server_with_hotload()
    response = _control_plane(server).dispatch({'cmd': 'log-level', 'level': 'warning'})

    assert response['ok'] is True
    assert server.log_level.value == 'warning'


def test_control_log_level_without_level_is_an_error() -> None:
    server = _server_with_hotload()

    response = _control_plane(server).dispatch({'cmd': 'log-level'})

    assert response['ok'] is False
    assert response['error'] == 'missing-level'


def test_control_hotload_needs_a_name() -> None:
    server = _server_with_hotload()
    response = _control_plane(server).dispatch({'cmd': 'hotload'})

    assert response['ok'] is False
    assert response['error'] == 'missing-name'


def test_control_hotload_calls_a_custom_handler() -> None:
    server = _server_with_hotload()
    hits: list[str] = []
    server.hotload.register('limiter', lambda **_: hits.append('ok'))

    response = _control_plane(server).dispatch({'cmd': 'hotload', 'name': 'limiter'})

    assert response['ok'] is True
    assert hits == ['ok']


def test_status_reports_hotload_stats_and_rolling_state() -> None:
    server = _server_with_hotload()
    server.hotload.register('routes', lambda **_: None)
    server.hotload.reload('routes')
    server.rolling = {'active': True, 'index': 1, 'done': 1, 'total': 4, 'failed': []}
    server.interface = 'rsgi'
    server.bind_addr = '127.0.0.1'
    server.bind_port = 8000
    server.bind_uds = None
    server.metrics_enabled = False

    status = _control_plane(server).dispatch({'cmd': 'status'})

    assert status['hotload']['routes']['count'] == 1
    assert status['rolling']['total'] == 4


# ---------------------------------------------------------------- 滚动换 worker


class _Worker:
    def __init__(self, *, dies: bool = False) -> None:
        self.idx = 0
        self.dies = dies
        self.interrupt_by_parent = False
        self.killed = False
        self.alive = True
        self.timeouts: list[float | None] = []

    def start(self) -> None:
        if self.dies:
            self.alive = False

    def terminate(self) -> None:
        self.alive = False

    def kill(self) -> None:
        self.killed = True
        self.alive = False

    def is_alive(self) -> bool:
        return self.alive

    def join(self, timeout=None) -> None:
        self.timeouts.append(timeout)


def _rolling_server(grace: float):
    from pboot.server.server.common import AbstractServer

    server = object.__new__(AbstractServer)
    server.workers_kill_timeout = None
    server.workers_rollout_grace = grace
    server.wrks = []
    server.respawned_wrks = {}
    server.rolling = None
    server.interrupt_children = []
    server._metrics = SimpleNamespace(
        incr_spawn=lambda *a, **k: None, incr_respawn_err=lambda *a, **k: None
    )
    return server


def test_rollout_keeps_the_old_worker_when_the_new_one_dies() -> None:
    server = _rolling_server(grace=0.1)
    old = _Worker()
    server.wrks = [old]
    server._spawn_worker = lambda **kwargs: _Worker(dies=True)

    outcome = server._respawn_workers([0], spawn_target=None, target_loader=None)

    assert outcome == {'replaced': [], 'kept': [0]}
    assert server.wrks[0] is old
    assert old.is_alive() is True  # 旧的没被杀掉
    assert server.respawned_wrks == {}


def test_rollout_swaps_when_the_new_worker_survives_the_grace_period() -> None:
    server = _rolling_server(grace=0.05)
    old = _Worker()
    server.wrks = [old]
    server._spawn_worker = lambda **kwargs: _Worker()

    outcome = server._respawn_workers([0], spawn_target=None, target_loader=None)

    assert outcome == {'replaced': [0], 'kept': []}
    assert server.wrks[0] is not old
    assert old.is_alive() is False
    assert server.rolling is None


def test_rollout_reports_progress_while_running() -> None:
    server = _rolling_server(grace=0.2)
    server.wrks = [_Worker(), _Worker()]
    seen: list[dict] = []
    original = server._wait_worker_ready

    def spy(wrk, grace):
        seen.append(dict(server.rolling or {}))
        return original(wrk, grace)

    server._wait_worker_ready = spy
    server._spawn_worker = lambda **kwargs: _Worker()

    server._respawn_workers([0, 1], spawn_target=None, target_loader=None)

    assert [item['index'] for item in seen] == [0, 1]
    assert [item['total'] for item in seen] == [2, 2]


# ---------------------------------------------------------------- 就绪握手


class _ReadyPipe:
    def __init__(self, *, ready: bool = True) -> None:
        self.ready = ready
        self.received = 0

    def poll(self, timeout: float) -> bool:
        return self.ready

    def recv_bytes(self) -> bytes:
        self.received += 1
        return b'1'


def _mp_server_with_pipe(pipe, *, alive: bool = True):
    from pboot.server.server.mp import MPServer

    server = object.__new__(MPServer)
    server._ready_rx = {0: pipe}
    server.workers_rollout_grace = 5.0
    return server, _Worker(dies=not alive)


def test_mp_readiness_returns_as_soon_as_the_worker_reports() -> None:
    import time as _time

    pipe = _ReadyPipe()
    server, worker = _mp_server_with_pipe(pipe)

    started = _time.monotonic()
    assert server._wait_worker_ready(worker, 5.0) is True
    assert _time.monotonic() - started < 0.5
    assert pipe.received == 1


def test_mp_readiness_fails_fast_when_the_worker_dies() -> None:
    server, worker = _mp_server_with_pipe(_ReadyPipe(ready=False))
    worker.alive = False

    assert server._wait_worker_ready(worker, 5.0) is False


def test_mp_readiness_without_a_pipe_falls_back_to_liveness() -> None:
    from pboot.server.server.mp import MPServer

    server = object.__new__(MPServer)
    server._ready_rx = {}
    worker = _Worker()

    assert server._wait_worker_ready(worker, 0.05) is True
