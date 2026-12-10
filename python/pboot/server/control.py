"""远程控制面：给一个正在跑的 pboot 发 status / reload / stop / drain。

两个刻意的设计取舍，先说清楚：

1. **命令只设标志位**，真正干活仍在 ``AbstractServer._serve_loop`` 里，和
   ``SIGHUP`` / ``SIGTERM`` 走同一条路。所以远程 reload 与 ``kill -HUP`` 的行为
   完全一致，不存在第二套状态机、也不会因为控制面和信号同时到达而打架。
2. **drain 不等于"停止接新连接还继续服务"**。pboot 的监听 socket 由每个 worker
   自己持有（``reuseport``），父进程关掉自己那份副本并不能让 worker 停止
   ``accept``。所以这里的语义是"标记进入摘除阶段 + 到点优雅停机"：真正把流量从
   这台机器上摘走，要靠注册中心/负载均衡（比如 ``pboot-client`` 的
   ``Registration.stop()`` 或网关的健康检查）配合，先摘流、再 drain。

传输是"一行一个 JSON"：请求 ``{"cmd": "status"}``，响应 ``{"ok": true, ...}``。
支持 Unix socket（推荐，文件权限就是鉴权）和 127.0.0.1 上的端口；绑非回环地址
必须配 token，否则直接拒绝启动。
"""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import json
import os
import socket
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any


COMMANDS = (
    'ping',
    'status',
    'reload',
    'reload-config',
    'reload-routes',
    'log-level',
    'hotload',
    'stop',
    'drain',
)
_MAX_REQUEST = 64 * 1024
_MAX_RESPONSE = 256 * 1024


class ControlPlane:
    """把命令翻译成服务器上的标志位，不负责传输，方便单独测。"""

    def __init__(
        self,
        server: Any,
        *,
        token: str | None = None,
        drain_timeout: float = 30.0,
        clock: Any = time.monotonic,
    ) -> None:
        self.server = server
        self.token = token if token is not None else os.environ.get('PBOOT_CONTROL_TOKEN')
        self.drain_timeout = float(drain_timeout)
        self._clock = clock
        self._started = clock()
        self.reloads = 0
        self.draining = False
        self._drain_timer: threading.Timer | None = None
        self._pending_stop = False

    # ------------------------------------------------------------ 鉴权

    def authorized(self, provided: str | None) -> bool:
        if not self.token:
            return True
        if not provided:
            return False
        return hmac.compare_digest(provided, self.token)

    # ------------------------------------------------------------ 命令

    def dispatch(self, request: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(request, Mapping):
            return {'ok': False, 'error': 'bad-request'}
        if not self.authorized(request.get('token')):
            return {'ok': False, 'error': 'unauthorized'}
        command = str(request.get('cmd') or '').strip()
        handler = getattr(self, f'_cmd_{command.replace("-", "_")}', None)
        if command not in COMMANDS or handler is None:
            return {'ok': False, 'error': 'unknown-command', 'commands': list(COMMANDS)}
        try:
            return handler(request)
        except Exception as exc:  # noqa: BLE001 - 控制面不能因为一条坏命令挂掉
            return {'ok': False, 'error': 'internal-error', 'detail': str(exc)}

    def _cmd_ping(self, request: Mapping[str, Any]) -> dict[str, Any]:
        return {'ok': True, 'pong': True}

    def _cmd_status(self, request: Mapping[str, Any]) -> dict[str, Any]:
        from . import __version__

        server = self.server
        hotload = getattr(server, 'hotload', None)
        workers = []
        for idx, worker in enumerate(getattr(server, 'wrks', ())):
            try:
                pid = worker._id()
            except Exception:  # noqa: BLE001 - 刚起的 worker 可能还没有 pid
                pid = None
            try:
                alive = bool(worker.is_alive())
            except Exception:  # noqa: BLE001
                alive = False
            workers.append({'id': idx + 1, 'pid': pid, 'alive': alive})
        return {
            'ok': True,
            'version': __version__,
            'pid': getattr(server, 'pid', None) or os.getpid(),
            'uptime': round(self._clock() - self._started, 3),
            'interface': str(getattr(server, 'interface', '')).replace('Interfaces.', ''),
            'bind': {
                'address': getattr(server, 'bind_addr', None),
                'port': getattr(server, 'bind_port', None),
                'uds': str(server.bind_uds) if getattr(server, 'bind_uds', None) else None,
            },
            'workers': workers,
            'workers_configured': getattr(server, 'workers', len(workers)),
            'reloads': self.reloads,
            'respawned': len(getattr(server, 'respawned_wrks', {}) or {}),
            'draining': self.draining,
            'rolling': getattr(server, 'rolling', None),
            'hotload': hotload.stats() if hotload is not None else {},
            'metrics': (
                {'address': server.metrics_address, 'port': server.metrics_port}
                if getattr(server, 'metrics_enabled', False)
                else None
            ),
        }

    def _cmd_reload(self, request: Mapping[str, Any]) -> dict[str, Any]:
        self.server.reload_signal = True
        self._wake()
        self.reloads += 1
        return {'ok': True, 'reloads': self.reloads}

    def _cmd_reload_config(self, request: Mapping[str, Any]) -> dict[str, Any]:
        return self._hotload('config')

    def _cmd_reload_routes(self, request: Mapping[str, Any]) -> dict[str, Any]:
        return self._hotload('routes')

    def _cmd_log_level(self, request: Mapping[str, Any]) -> dict[str, Any]:
        return self._hotload('log-level', level=request.get('level'))

    def _cmd_hotload(self, request: Mapping[str, Any]) -> dict[str, Any]:
        name = str(request.get('name') or '').strip()
        if not name:
            hotload = getattr(self.server, 'hotload', None)
            return {
                'ok': False,
                'error': 'missing-name',
                'handlers': hotload.names() if hotload is not None else [],
            }
        extra = {
            key: value
            for key, value in request.items()
            if key not in {'cmd', 'token', 'name'}
        }
        return self._hotload(name, **extra)

    def _cmd_stop(self, request: Mapping[str, Any]) -> dict[str, Any]:
        # 停机要等响应写回客户端之后再做，否则连接先被关掉，对方只看到断线
        self._pending_stop = True
        return {'ok': True, 'stopping': True}

    def _cmd_drain(self, request: Mapping[str, Any]) -> dict[str, Any]:
        try:
            timeout = float(request.get('timeout', self.drain_timeout))
        except (TypeError, ValueError):
            return {'ok': False, 'error': 'bad-timeout'}
        if timeout < 0:
            return {'ok': False, 'error': 'bad-timeout'}
        self.draining = True
        # 先摘流量：注册中心/网关切掉，别让新请求再打进来
        drained = self._run_drain_hooks()
        if timeout == 0:
            self._pending_stop = True
            return {'ok': True, 'draining': True, 'stopping': True, 'drained': drained}
        if self._drain_timer is None:
            timer = threading.Timer(timeout, self._request_stop)
            timer.daemon = True
            self._drain_timer = timer
            timer.start()
        return {'ok': True, 'draining': True, 'stop_in': timeout, 'drained': drained}

    # ------------------------------------------------------------ 内部

    def _run_drain_hooks(self) -> dict[str, Any]:
        """跑 on_drain 回调（退注册中心、置网关不健康等），错误不阻断停机。"""
        hooks = list(getattr(self.server, 'hooks_drain', ()) or ())
        if not hooks:
            return {'hooks': 0}
        failed = []
        for hook in hooks:
            try:
                hook()
            except Exception as exc:  # noqa: BLE001 - 摘流失败也得继续下线
                failed.append(f'{type(exc).__name__}: {exc}')
        return {'hooks': len(hooks), 'errors': failed}

    def _hotload(self, name: str, **kwargs: Any) -> dict[str, Any]:
        hotload = getattr(self.server, 'hotload', None)
        if hotload is None:
            return {'ok': False, 'error': 'hotload-unavailable', 'name': name}
        return hotload.reload(name, **kwargs)

    def _wake(self) -> None:
        event = getattr(self.server, 'main_loop_interrupt', None)
        if event is not None:
            event.set()

    def run_pending(self) -> None:
        """传输层写完响应后再调，把挂起的停机真正发出去。"""
        if not self._pending_stop:
            return
        self._pending_stop = False
        self._request_stop()

    def _request_stop(self) -> None:
        self.draining = True
        self.server.interrupt_signal = True
        self._wake()

    def close(self) -> None:
        timer, self._drain_timer = self._drain_timer, None
        if timer is not None:
            timer.cancel()


class ControlServer:
    """把 ``ControlPlane`` 挂到 Unix socket / TCP 端口上。"""

    def __init__(
        self,
        plane: ControlPlane,
        *,
        address: str = '127.0.0.1',
        port: int = 0,
        uds: str | Path | None = None,
        timeout: float = 5.0,
    ) -> None:
        if uds is None and not _is_loopback(address) and not plane.token:
            raise ValueError(
                '控制面绑在非回环地址时必须配 token（--control-token 或 PBOOT_CONTROL_TOKEN）'
            )
        self.plane = plane
        self.address = address
        self.port = port
        self.uds = Path(uds) if uds else None
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._closed = threading.Event()

    # ------------------------------------------------------------ 生命周期

    def start(self) -> ControlServer:
        if self.uds is not None:
            with_path = self.uds
            # AF_UNIX 的路径上限是 104 字节（Linux 108），超了报的错很难懂，先拦一道
            if len(str(with_path).encode()) > 100:
                raise ValueError(
                    f'Unix socket 路径太长（{len(str(with_path).encode())} 字节，上限 104）：{with_path}；'
                    '换到 /tmp 这类短路径下'
                )
            with_path.parent.mkdir(parents=True, exist_ok=True)
            if with_path.exists():
                with_path.unlink()
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(with_path))
        else:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.address, self.port))
            self.port = sock.getsockname()[1]
        sock.listen(8)
        sock.settimeout(0.5)
        self._sock = sock
        self._thread = threading.Thread(target=self._accept_loop, name='pboot-control', daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._closed.set()
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=2)
        if self.uds is not None:
            try:
                self.uds.unlink()
            except OSError:
                pass
        self.plane.close()

    def __enter__(self) -> ControlServer:  # noqa: PYI034  # 还要支持 3.10，没有 typing.Self
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # ------------------------------------------------------------ 传输

    def _accept_loop(self) -> None:
        while not self._closed.is_set():
            sock = self._sock
            if sock is None:
                break
            try:
                conn, _peer = sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            try:
                self._handle(conn)
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def _handle(self, conn: socket.socket) -> None:
        conn.settimeout(self.timeout)
        try:
            raw = _read_line(conn)
        except TimeoutError:
            return
        except OSError:
            return
        if not raw:
            return
        try:
            request = json.loads(raw)
        except json.JSONDecodeError:
            response: dict[str, Any] = {'ok': False, 'error': 'bad-json'}
        else:
            response = self.plane.dispatch(request)
        try:
            conn.sendall(json.dumps(response, ensure_ascii=False).encode() + b'\n')
        except OSError:
            pass
        finally:
            self.plane.run_pending()


def _read_line(conn: socket.socket) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = conn.recv(4096)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if b'\n' in chunk:
            break
        if total > _MAX_REQUEST:
            raise ValueError('request too large')
    return b''.join(chunks).strip()


def _is_loopback(address: str) -> bool:
    if address in ('localhost', ''):
        return True
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


def request(
    command: str,
    *,
    uds: str | Path | None = None,
    host: str = '127.0.0.1',
    port: int | None = None,
    token: str | None = None,
    read_timeout: float = 5.0,
    **extra: Any,
) -> dict[str, Any]:
    """客户端：发一条命令，返回服务器的响应 dict。"""
    payload: dict[str, Any] = {'cmd': command, **extra}
    token = token if token is not None else os.environ.get('PBOOT_CONTROL_TOKEN')
    if token:
        payload['token'] = token
    body = json.dumps(payload, ensure_ascii=False).encode() + b'\n'

    if uds is not None:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(read_timeout)
        try:
            client.connect(str(uds))
            client.sendall(body)
            raw = _read_line(client)
        finally:
            client.close()
    else:
        if port is None:
            raise ValueError('要么给 uds，要么给 port')
        client = socket.create_connection((host, port), timeout=read_timeout)
        try:
            client.sendall(body)
            raw = _read_line(client)
        finally:
            client.close()

    if not raw:
        raise ConnectionError('control server closed the connection without a response')
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConnectionError(f'control server sent something that is not JSON: {raw[:200]!r}') from exc


def main(argv: list[str] | None = None) -> int:
    """``python -m pboot.server.control status --socket /tmp/pboot.sock``"""
    parser = argparse.ArgumentParser(prog='pboot.server.control', description='管理一个跑着的 pboot')
    parser.add_argument('command', choices=list(COMMANDS), help='要发的命令')
    parser.add_argument('--socket', dest='uds', help='控制面的 Unix socket 路径')
    parser.add_argument('--host', default='127.0.0.1', help='控制面地址（默认 127.0.0.1）')
    parser.add_argument('--port', type=int, help='控制面端口')
    parser.add_argument('--token', help='控制面 token（也可以用 PBOOT_CONTROL_TOKEN）')
    parser.add_argument('--timeout', type=float, default=None, help='drain 的停机宽限（秒）')
    parser.add_argument('--level', help='log-level 的目标级别（debug/info/warning/error/critical）')
    parser.add_argument('--name', help='hotload 的处理器名字')
    ns = parser.parse_args(argv)

    if ns.uds is None and ns.port is None:
        parser.error('缺少 --socket 或 --port')

    extra: dict[str, Any] = {}
    if ns.command == 'drain' and ns.timeout is not None:
        extra['timeout'] = ns.timeout
    if ns.command == 'log-level' and ns.level:
        extra['level'] = ns.level
    if ns.command == 'hotload' and ns.name:
        extra['name'] = ns.name

    try:
        response = request(ns.command, uds=ns.uds, host=ns.host, port=ns.port, token=ns.token, **extra)
    except (OSError, ConnectionError) as exc:
        print(f'连不上控制面：{exc}', file=sys.stderr)
        return 2

    print(json.dumps(response, ensure_ascii=False, indent=2))
    return 0 if response.get('ok') else 1


__all__ = ['COMMANDS', 'ControlPlane', 'ControlServer', 'main', 'request']


if __name__ == '__main__':  # pragma: no cover
    raise SystemExit(main())
