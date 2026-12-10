import asyncio
import multiprocessing as mp
import os
import socket
import time
from contextlib import asynccontextmanager, closing
from functools import partial
from pathlib import Path

import pytest

from pboot.server import Pboot


def _serve(**kwargs):
    server = Pboot(f'tests.apps.{kwargs["interface"]}:app', **kwargs)
    server.serve()


@asynccontextmanager
async def _server(
    interface,
    port,
    runtime_mode,
    ws=True,
    tls=False,
    tls_proto=None,
    task_impl='asyncio',
    static_mount=False,
    static_rewrite=False,
):
    certs_path = Path.cwd() / 'tests' / 'fixtures' / 'tls'
    kwargs = {
        'interface': interface,
        'port': port,
        'loop': 'asyncio',
        'blocking_threads': 1,
        'runtime_mode': runtime_mode,
        'task_impl': task_impl,
        'websockets': ws,
    }
    if tls:
        if tls == 'private':
            kwargs['ssl_cert'] = certs_path / 'pcert.pem'
            kwargs['ssl_key'] = certs_path / 'pkey.pem'
            kwargs['ssl_key_password'] = 'foobar'  # noqa: S105
        else:
            kwargs['ssl_cert'] = certs_path / 'cert.pem'
            kwargs['ssl_key'] = certs_path / 'key.pem'

        if tls_proto:
            kwargs['ssl_protocol_min'] = tls_proto

    if static_mount:
        if static_mount is True:
            kwargs['static_path_mount'] = [Path.cwd() / 'tests' / 'fixtures' / 'static']
        else:
            kwargs['static_path_route'] = [v[0] for v in static_mount]
            kwargs['static_path_mount'] = [(Path.cwd() / 'tests' / 'fixtures' / v[1]) for v in static_mount]
        if static_rewrite:
            kwargs['static_path_dir_to_file'] = 'index.txt'

    succeeded, spawn_failures = False, 0
    # spawn 冷启动要重新 import Rust 扩展和应用模块，本机能到 3 秒以上，
    # 原来的 3 秒窗口一抖动就误报 "Cannot bind server"。
    boot_timeout = float(os.getenv('PBOOT_TEST_BOOT_TIMEOUT', '20'))
    while spawn_failures < 3:
        proc = mp.get_context('spawn').Process(target=_serve, kwargs=kwargs)
        proc.start()

        deadline = time.monotonic() + boot_timeout
        while time.monotonic() < deadline:
            try:
                await asyncio.sleep(0.05)
                sock = socket.create_connection(('127.0.0.1', port), timeout=0.05)
                sock.close()
                succeeded = True
                break
            except Exception:
                pass
        if succeeded:
            break

        proc.terminate()
        proc.join(timeout=0.05)
        if proc.is_alive():
            proc.kill()
        spawn_failures += 1

    if not succeeded:
        raise RuntimeError(f'server did not become reachable in {boot_timeout:.0f}s (spawned {spawn_failures} times)')

    try:
        yield port
    finally:
        proc.terminate()
        proc.join(timeout=1)
        if proc.is_alive():
            proc.kill()


@pytest.fixture(scope='function')
def server_port():
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as sock:
        sock.bind(('localhost', 0))
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        return sock.getsockname()[1]


@pytest.fixture(scope='function')
def asgi_server(server_port, **extras):
    return partial(_server, 'asgi', server_port, **extras)


@pytest.fixture(scope='function')
def rsgi_server(server_port, **extras):
    return partial(_server, 'rsgi', server_port, **extras)


@pytest.fixture(scope='function')
def wsgi_server(server_port):
    return partial(_server, 'wsgi', server_port)


@pytest.fixture(scope='function')
def server(server_port, request):
    return partial(_server, request.param, server_port)


@pytest.fixture(scope='function')
def server_tls(server_port, request, tls=True, **extras):
    return partial(_server, request.param, server_port, tls=tls, **extras)


@pytest.fixture(scope='function')
def server_static_files(server_port, request, static_mount=True, **extras):
    return partial(_server, request.param, server_port, static_mount=static_mount, **extras)
