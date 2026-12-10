"""进程内数据级热加载：配置、路由表、日志级别。

只处理"换数据"，不碰"换代码"——改代码仍然走 ``reload``（滚动换 worker）。
这两件事的区别很实在：

* 数据（配置、路由表、限流规则、灰度比例、日志级别）在进程内是一份可变引用，
  原子替换一下就在下个请求生效，没有停机、没有窗口。
* 代码没法在 CPython 里安全地原地替换。``importlib.reload`` 只换 ``sys.modules``
  里的引用，栈上正在跑的旧帧还是旧代码，两代类定义混用会出很诡异的 bug。所以
  代码更新只能起新进程。

用法：

    server.on_hot_reload('routes')(lambda: app.router.replace(build_routes()))

    # 远程
    python -m pboot.server.control reload-routes --socket /run/pboot/app.sock
    python -m pboot.server.control log-level --level debug --socket ...
    python -m pboot.server.control hotload --name routes --socket ...

同一个名字可以挂多个处理函数，按注册顺序执行；任何一个抛异常，后面的不执行，
返回值里带上失败的那一步。所有执行都在控制面线程里串行化，不会两个 reload 打架。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any


class HotReloadError(Exception):
    """处理函数主动报的可读错误，``code`` 会原样进响应。"""

    def __init__(self, code: str, message: str = '') -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


class HotReloader:
    """按名字注册的可变状态刷新器。"""

    def __init__(self, server: Any) -> None:
        self.server = server
        self._handlers: dict[str, list[Callable[..., Any]]] = {}
        self._stats: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------ 注册

    def register(self, name: str, handler: Callable[..., Any]) -> Callable[..., Any]:
        if not callable(handler):
            raise TypeError(f'hot reload handler for {name!r} must be callable')
        self._handlers.setdefault(name, []).append(handler)
        return handler

    def unregister(self, name: str, handler: Callable[..., Any] | None = None) -> None:
        if handler is None:
            self._handlers.pop(name, None)
            return
        handlers = self._handlers.get(name) or []
        self._handlers[name] = [item for item in handlers if item is not handler]

    def names(self) -> list[str]:
        return sorted(self._handlers)

    def has(self, name: str) -> bool:
        return bool(self._handlers.get(name))

    # ------------------------------------------------------------ 执行

    def reload(self, name: str, **kwargs: Any) -> dict[str, Any]:
        handlers = list(self._handlers.get(name) or ())
        if not handlers:
            return {
                'ok': False,
                'error': 'no-handler',
                'name': name,
                'handlers': self.names(),
                'hint': (
                    "用 server.on_hot_reload('routes')(fn) 注册；"
                    '内置的只有 config 与 log-level'
                ),
            }

        started = time.perf_counter()
        ran = 0
        with self._lock:
            try:
                for handler in handlers:
                    handler(**kwargs)
                    ran += 1
            except HotReloadError as exc:
                return self._failed(name, exc.code, exc.message, ran, started)
            except TypeError as exc:
                # 最常见的接错：handler 不收 **kwargs，却收到了参数
                return self._failed(name, 'bad-handler-signature', str(exc), ran, started)
            except Exception as exc:  # noqa: BLE001 - 控制面不能因为业务 handler 挂掉
                return self._failed(name, 'handler-error', f'{type(exc).__name__}: {exc}', ran, started)

            duration = round((time.perf_counter() - started) * 1000, 2)
            stats = self._stats.setdefault(name, {'count': 0})
            stats.update(
                {
                    'count': stats.get('count', 0) + 1,
                    'last_duration_ms': duration,
                    'last_error': None,
                    'last_at': time.time(),
                }
            )
            return {'ok': True, 'name': name, 'handlers': ran, 'duration_ms': duration}

    def reload_all(self) -> dict[str, Any]:
        results = {name: self.reload(name) for name in self.names()}
        failed = [name for name, item in results.items() if not item.get('ok')]
        return {'ok': not failed, 'failed': failed, 'results': results}

    def stats(self) -> dict[str, dict[str, Any]]:
        return {name: dict(self._stats.get(name, {})) for name in self.names()}

    def _failed(
        self, name: str, code: str, detail: str, ran: int, started: float
    ) -> dict[str, Any]:
        duration = round((time.perf_counter() - started) * 1000, 2)
        stats = self._stats.setdefault(name, {'count': 0})
        stats.update(
            {
                'last_duration_ms': duration,
                'last_error': f'{code}: {detail}',
                'last_at': time.time(),
            }
        )
        return {
            'ok': False,
            'error': code,
            'detail': detail,
            'name': name,
            'handlers_ran': ran,
            'duration_ms': duration,
        }


# ---------------------------------------------------------------- 内置处理器


def install_builtins(reloader: HotReloader, server: Any) -> None:
    """挂上 config / log-level 两个内置名字。"""

    def reload_config(**_kwargs: Any) -> None:
        loader = getattr(server, '_env_loader', None)
        if loader is not None:
            loader(server.env_files)

    def set_log_level(level: Any = None, **_kwargs: Any) -> Any:
        from .log import LogLevels, configure_logging

        if not level:
            raise HotReloadError('missing-level', 'log-level 需要 level 参数，例如 debug')
        try:
            value = LogLevels(str(level).lower())
        except ValueError as exc:
            allowed = ', '.join(item.value for item in LogLevels)
            raise HotReloadError('bad-level', f'未知日志级别 {level!r}，可选：{allowed}') from exc
        configure_logging(value, getattr(server, 'log_config', None), getattr(server, 'log_enabled', True))
        server.log_level = value
        # 只影响 master：worker 的日志级别在 fork/spawn 时就定死了，
        # 要统一得靠 reload 滚动换 worker（新 worker 读新的 --log-level 或 set_log_level）。
        return {'level': value.value}

    reloader.register('config', reload_config)
    reloader.register('log-level', set_log_level)
