"""远程控制面：命令分发、鉴权、以及真的走一遍 Unix socket。"""

from __future__ import annotations

import json
import pathlib
import tempfile
import threading
from types import SimpleNamespace

import pytest

from pboot.server.control import ControlPlane, ControlServer, request


class FakeWorker:
    def __init__(self, pid: int, alive: bool = True) -> None:
        self.pid = pid
        self.alive = alive

    def _id(self) -> int:
        return self.pid

    def is_alive(self) -> bool:
        return self.alive


def fake_server(**overrides):
    server = SimpleNamespace(
        pid=4242,
        interface='Interfaces.RSGI',
        bind_addr='127.0.0.1',
        bind_port=8000,
        bind_uds=None,
        workers=2,
        wrks=[FakeWorker(101), FakeWorker(102, alive=False)],
        respawned_wrks={},
        metrics_enabled=False,
        main_loop_interrupt=threading.Event(),
        reload_signal=False,
        interrupt_signal=False,
    )
    for key, value in overrides.items():
        setattr(server, key, value)
    return server


def test_status_reports_workers_and_binding() -> None:
    plane = ControlPlane(fake_server())
    response = plane.dispatch({'cmd': 'status'})

    assert response['ok'] is True
    assert response['pid'] == 4242
    assert response['interface'] == 'RSGI'
    assert response['bind'] == {'address': '127.0.0.1', 'port': 8000, 'uds': None}
    assert response['workers'] == [
        {'id': 1, 'pid': 101, 'alive': True},
        {'id': 2, 'pid': 102, 'alive': False},
    ]
    assert response['reloads'] == 0
    assert response['draining'] is False


def test_reload_sets_flag_and_wakes_loop() -> None:
    server = fake_server()
    plane = ControlPlane(server)

    response = plane.dispatch({'cmd': 'reload'})

    assert response == {'ok': True, 'reloads': 1}
    assert server.reload_signal is True
    assert server.main_loop_interrupt.is_set() is True
    assert plane.reloads == 1


def test_stop_sets_interrupt() -> None:
    server = fake_server()
    plane = ControlPlane(server)
    response = plane.dispatch({'cmd': 'stop'})

    assert response == {'ok': True, 'stopping': True}
    assert server.interrupt_signal is False
    plane.run_pending()
    assert server.interrupt_signal is True
    assert server.main_loop_interrupt.is_set() is True


def test_drain_with_zero_timeout_stops_immediately() -> None:
    server = fake_server()
    plane = ControlPlane(server)
    response = plane.dispatch({'cmd': 'drain', 'timeout': 0})

    assert response == {
        'ok': True,
        'draining': True,
        'stopping': True,
        'drained': {'hooks': 0},
    }
    # 停机要等响应写回客户端后才真正发出
    assert server.interrupt_signal is False
    plane.run_pending()
    assert server.interrupt_signal is True


def test_drain_with_timeout_defers_the_stop() -> None:
    server = fake_server()
    plane = ControlPlane(server, drain_timeout=3600)
    response = plane.dispatch({'cmd': 'drain'})

    assert response == {
        'ok': True,
        'draining': True,
        'stop_in': 3600.0,
        'drained': {'hooks': 0},
    }
    assert plane.draining is True
    assert server.interrupt_signal is False
    plane.close()
    assert plane._drain_timer is None


def test_drain_rejects_negative_timeout() -> None:
    response = ControlPlane(fake_server()).dispatch({'cmd': 'drain', 'timeout': -1})
    assert response == {'ok': False, 'error': 'bad-timeout'}


def test_drain_runs_teardown_hooks_before_stopping() -> None:
    server = fake_server()
    order: list[str] = []
    server.hooks_drain = [
        lambda: order.append('deregister'),
        lambda: order.append('unhealthy'),
    ]

    plane = ControlPlane(server)
    response = plane.dispatch({'cmd': 'drain', 'timeout': 0})

    assert order == ['deregister', 'unhealthy']
    assert response['drained'] == {'hooks': 2, 'errors': []}


def test_drain_hook_failure_does_not_block_shutdown() -> None:
    server = fake_server()

    def broken():
        raise RuntimeError('registry down')

    server.hooks_drain = [broken]

    plane = ControlPlane(server)
    response = plane.dispatch({'cmd': 'drain', 'timeout': 0})

    assert response['ok'] is True
    assert response['drained']['hooks'] == 1
    assert response['drained']['errors'] == ['RuntimeError: registry down']
    plane.run_pending()
    assert server.interrupt_signal is True


def test_token_is_required_when_configured() -> None:
    plane = ControlPlane(fake_server(), token='s3cret')

    assert plane.dispatch({'cmd': 'status'}) == {'ok': False, 'error': 'unauthorized'}
    assert plane.dispatch({'cmd': 'status', 'token': 'wrong'}) == {'ok': False, 'error': 'unauthorized'}
    assert plane.dispatch({'cmd': 'status', 'token': 's3cret'})['ok'] is True


def test_unknown_command_lists_the_known_ones() -> None:
    response = ControlPlane(fake_server()).dispatch({'cmd': 'rm -rf /'})
    assert response['ok'] is False
    assert response['error'] == 'unknown-command'
    assert response['commands'] == [
        'ping',
        'status',
        'reload',
        'reload-config',
        'reload-routes',
        'log-level',
        'hotload',
        'stop',
        'drain',
    ]


def test_control_plane_refuses_non_loopback_without_token() -> None:
    plane = ControlPlane(fake_server())
    with pytest.raises(ValueError, match='token'):
        ControlServer(plane, address='0.0.0.0', port=9700)


@pytest.fixture
def short_dir():
    """AF_UNIX 路径上限 104 字节，pytest 的 tmp_path 经常超，改用 /tmp 下的短目录。"""
    import shutil
    import tempfile

    path = tempfile.mkdtemp(prefix='pbctl-', dir='/tmp')
    try:
        yield pathlib.Path(path)
    finally:
        shutil.rmtree(path, ignore_errors=True)


def test_unix_socket_round_trip(short_dir) -> None:
    server = fake_server()
    plane = ControlPlane(server, token='tok')
    uds = short_dir / 'c.sock'
    control = ControlServer(plane, uds=uds).start()
    try:
        assert uds.exists()
        pong = request('ping', uds=uds, token='tok')
        assert pong == {'ok': True, 'pong': True}

        status = request('status', uds=uds, token='tok')
        assert status['ok'] is True and status['pid'] == 4242

        denied = request('status', uds=uds, token='nope')
        assert denied == {'ok': False, 'error': 'unauthorized'}
    finally:
        control.stop()

    assert not uds.exists()


def test_tcp_round_trip_on_loopback() -> None:
    server = fake_server()
    control = ControlServer(ControlPlane(server), port=0).start()
    try:
        response = request('reload', port=control.port)
        assert response['ok'] is True
        assert server.reload_signal is True
    finally:
        control.stop()


def test_bad_json_is_answered_not_crashed(short_dir) -> None:
    import socket

    control = ControlServer(ControlPlane(fake_server()), uds=short_dir / 'c.sock').start()
    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(5)
        client.connect(str(short_dir / 'c.sock'))
        client.sendall(b'{not json\n')
        raw = client.recv(4096)
        client.close()
        assert json.loads(raw) == {'ok': False, 'error': 'bad-json'}
    finally:
        control.stop()

def test_reload_keeps_a_pending_stop_signal_wakeup() -> None:
    """reload 过程中来了 stop，事件不能被 clear 掉，否则主循环睡死。"""
    from pboot.server.server.common import AbstractServer

    server = object.__new__(AbstractServer)
    server.workers = 1
    server.reload_signal = True
    server.interrupt_signal = True
    server.respawned_wrks = {}
    server.hooks_reload = []
    server.main_loop_interrupt = threading.Event()
    server.main_loop_interrupt.set()
    server.env_files = ()
    server.respawn_interval = 0
    server._env_loader = lambda *args, **kwargs: None
    server._respawn_workers = lambda *args, **kwargs: []

    server._reload(None, None)

    assert server.reload_signal is False
    assert server.main_loop_interrupt.is_set() is True


def test_reload_clears_wakeup_when_no_stop_is_pending() -> None:
    from pboot.server.server.common import AbstractServer

    server = object.__new__(AbstractServer)
    server.workers = 1
    server.reload_signal = True
    server.interrupt_signal = False
    server.respawned_wrks = {}
    server.hooks_reload = []
    server.main_loop_interrupt = threading.Event()
    server.main_loop_interrupt.set()
    server.env_files = ()
    server.respawn_interval = 0
    server._env_loader = lambda *args, **kwargs: None
    server._respawn_workers = lambda *args, **kwargs: []

    server._reload(None, None)

    assert server.main_loop_interrupt.is_set() is False


class _StuckWorker:
    """收不到 SIGTERM 的 worker，模拟 RSGI worker 在 Rust 里等事件的状态。"""

    def __init__(self, idx: int = 0) -> None:
        self.idx = idx
        self.alive = True
        self.killed = False
        self.timeouts: list[float | None] = []

    def start(self) -> None:
        pass

    def terminate(self) -> None:
        pass

    def join(self, timeout=None) -> None:
        self.timeouts.append(timeout)
        if self.killed:
            self.alive = False

    def is_alive(self) -> bool:
        return self.alive

    def kill(self) -> None:
        self.killed = True
        self.alive = False


def _bare_server(cls, kill_timeout):
    server = object.__new__(cls)
    server.workers_kill_timeout = kill_timeout
    server.workers_rollout_grace = 0.0
    server.wrks = []
    server.respawned_wrks = {}
    server.rolling = None
    server.interrupt_children = []
    server._metrics = SimpleNamespace(
        incr_spawn=lambda *a, **k: None, incr_respawn_err=lambda *a, **k: None
    )
    return server


def test_stop_workers_never_waits_forever_when_timeout_is_unset() -> None:
    """默认没有 workers_kill_timeout 时也必须兜底 kill，否则 remote stop 会永久挂住。"""
    from pboot.server.server.common import AbstractServer

    server = _bare_server(AbstractServer, None)
    stuck = _StuckWorker()
    server.wrks = [stuck]

    server._stop_workers()

    assert stuck.timeouts[0] == AbstractServer.DEFAULT_WORKERS_KILL_TIMEOUT
    assert stuck.killed is True


def test_respawn_workers_bounds_the_wait_for_the_old_worker() -> None:
    from pboot.server.server.common import AbstractServer

    server = _bare_server(AbstractServer, None)
    old = _StuckWorker()
    server.wrks = [old]
    server._spawn_worker = lambda **kwargs: _StuckWorker(idx=kwargs['idx'])

    server._respawn_workers([0], spawn_target=None, target_loader=None)

    assert old.timeouts[0] == AbstractServer.DEFAULT_WORKERS_KILL_TIMEOUT
    assert old.killed is True
    assert server.wrks[0] is not old


def test_drain_over_the_socket_answers_before_stopping() -> None:
    """回归：drain 曾经先把服务停掉，客户端只拿到断线/EAGAIN。"""
    from pboot.server.control import ControlServer, request

    sock_path = pathlib.Path(tempfile.mkdtemp(prefix='pbc', dir='/tmp')) / 'ctl.sock'
    server = fake_server()
    seen: list[str] = []
    server.hooks_drain = [lambda: seen.append('bye')]
    plane = ControlPlane(server)
    ctl = ControlServer(plane, uds=sock_path)
    ctl.start()
    try:
        response = request('drain', uds=sock_path, timeout=0)  # timeout 是 drain 自己的，不是 socket 的
    finally:
        ctl.stop()

    assert response['ok'] is True
    assert response['drained'] == {'hooks': 1, 'errors': []}
    assert seen == ['bye']
    assert server.interrupt_signal is True
