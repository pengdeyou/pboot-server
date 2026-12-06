from asyncio.tasks import (
    Task as _Task,
    _enter_task as _aio_taskenter,
    _leave_task as _aio_taskleave,
    _register_task as _aio_taskreg,
)
import os
import sys
import types
from functools import partial

from ._pboot import CallbackScheduler as _BaseCBScheduler
from ._pboot import ASGIFastQueue as _ASGIQueue
from ._pboot import RSGIFastQueue as _FastQueue


def _future_watcher_wrapper(inner):
    async def future_watcher(watcher):
        try:
            await inner(watcher.scope, watcher.proto)
        except BaseException as exc:
            watcher.err(exc)
            return
        watcher.done()

    return future_watcher


class _CBSchedulerTask(_Task):
    def __init__(self, *args, **kwargs):
        _aio_taskreg(self)

    def __await__(self):
        yield self

    def done(self):
        return False

    def result(self):
        raise RuntimeError('Result is not ready.')

    def exception(self):
        return None

    def cancel(self, msg=None):
        return False

    def cancelling(self):
        return 0

    def uncancel(self):
        return 0


class _CBScheduler(_BaseCBScheduler):
    __slots__ = []

    def __init__(self, loop, cb, aio_task, aio_tenter, aio_texit):
        super().__init__()
        self._schedule_fn = _cbsched_schedule(loop, self._ctx, self._run, cb)

    def cancel(self):
        return False

    def cancelling(self):
        return 0

    def uncancel(self):
        return 0


class _CBSchedulerAIO(_BaseCBScheduler):
    __slots__ = []

    def __init__(self, loop, cb, aio_task, aio_tenter, aio_texit):
        super().__init__()
        self._schedule_fn = _cbsched_aioschedule(loop, self._ctx, cb)


def _new_cbscheduler(loop, cb, impl_asyncio=False):
    if impl_asyncio:
        _cls, _task = _CBSchedulerAIO, None
    else:
        _cls, _task = _CBScheduler, _CBSchedulerTask()
    sched = _cls(loop, cb, _task, partial(_aio_taskenter, loop), partial(_aio_taskleave, loop))
    if impl_asyncio:
        _attach_asgi_fast_queue(loop, cb)
    else:
        _attach_fast_queue(loop, cb)
    return sched


#: ``PBOOT_RSGI_EAGER=0`` 关掉「请求任务立即执行」（对比用）。
#: 3.12 起 ``Task(eager_start=True)`` 会在构造时先把协程跑到第一次挂起，
#: 省掉「进就绪队列 -> 下一轮循环再取出」这一次往返（实测 ~1.2µs/请求）。
_EAGER = os.environ.get("PBOOT_RSGI_EAGER") != "0" and sys.version_info >= (3, 12)

#: ``PBOOT_RSGI_INLINE=1`` 打开「跑完就不建 Task」（默认关，见下）。
#:
#: 精简 JSON 处理器通常一次 await 都没有：把协程直接推进到底就能处理完，
#: 连 Task 对象都不用分配（实测 100% 的 /json 请求走这条路，每请求省 0.3–1µs）。
#: 真挂起了才退回 eager Task，控制流不变。
#:
#: 默认关闭的原因是语义代价：协程的同步段这时跑在 reader 回调里而不是 Task 里，
#: 于是 ``asyncio.current_task()`` 返回 None。anyio 的 cancel scope、结构化并发
#: 这类会查当前任务的库会因此报错，所以交给用的人显式打开。
_INLINE = os.environ.get("PBOOT_RSGI_INLINE") == "1"

_CORO_TYPE = types.CoroutineType


def _attach_fast_queue(loop, cb):
    """让 RSGI 请求绕过 spawn_blocking + call_soon_threadsafe。

    reactor 线程只把请求塞进队列、往 socketpair 写 1 字节（完全不碰 GIL）；事件循环
    在自己的 reader 回调里一次取走整批、建好 watcher 再逐个 ``create_task``。一个
    进程只挂一条通道，多事件循环的进程里第二个循环会拿到 -1，自动退回默认路径。
    """
    try:
        fd = _FastQueue.init()
    except Exception:
        return
    if fd is None or fd < 0:
        return

    def _drain():
        try:
            watchers = _FastQueue.take_all()
        except Exception:
            return
        for watcher in watchers:
            try:
                coro = cb(watcher)
                if _INLINE and isinstance(coro, _CORO_TYPE):
                    # 同步就能跑完的请求（纯 JSON 响应、命中缓存的 404 之类）在
                    # 这里直接结束，一次 Task 分配、一次就绪队列往返都省掉。
                    try:
                        coro.send(None)
                    except StopIteration:
                        continue
                    except BaseException as exc:  # noqa: BLE001
                        loop.call_exception_handler(
                            {"message": "exception in RSGI request", "exception": exc}
                        )
                        continue
                if _EAGER:
                    # 就地跑到第一次挂起：整条链路的同步段（scope / Request /
                    # 路由 / 处理器前半段）当场做完，不再排一次就绪队列。
                    task = _Task(coro, loop=loop, eager_start=True)
                else:
                    task = loop.create_task(coro)
            except Exception:
                continue
            watcher.taskref(task)

    try:
        loop.add_reader(fd, _drain)
    except Exception:
        _FastQueue.disable()


def _attach_asgi_fast_queue(loop, cb):
    """让 ASGI 请求绕过 spawn_blocking + call_soon_threadsafe。

    reactor 线程只入队、写 1 字节，完全不动 GIL；事件循环在自己的 reader 回调里
    一次取走整批，建好 scope/watcher 再逐个交给事件循环。高并发下这省掉的是每个
    请求一次「blocking 线程抢 GIL -> 事件循环再抢回来」的往返。
    """
    try:
        fd = _ASGIQueue.init()
    except Exception:
        return
    if fd is None or fd < 0:
        return
    if os.environ.get("PBOOT_ASGI_DEBUG") == "1":
        print("ASGI fast queue fd=%d" % fd, flush=True)

    create_task = loop.create_task
    eager = _EAGER

    def _drain():
        try:
            watchers = _ASGIQueue.take_all()
        except Exception:
            return
        for watcher in watchers:
            try:
                coro = cb(watcher)
                if eager:
                    # 就地跑到第一次挂起：整条链路的同步段当场做完。
                    task = _Task(coro, loop=loop, eager_start=True)
                else:
                    task = create_task(coro)
            except Exception:
                continue
            watcher.taskref(task)

    try:
        loop.add_reader(fd, _drain)
    except Exception:
        _ASGIQueue.disable()


def _cbsched_schedule(loop, ctx, run, cb):
    def _schedule(watcher):
        loop.call_soon_threadsafe(run, cb(watcher), context=ctx)

    return _schedule


def _cbsched_aioschedule(loop, ctx, cb):
    def _run(coro, watcher):
        task = loop.create_task(coro)
        watcher.taskref(task)

    def _schedule(watcher):
        loop.call_soon_threadsafe(_run, cb(watcher), watcher, context=ctx)

    return _schedule
