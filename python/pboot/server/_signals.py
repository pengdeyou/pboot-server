import os
import signal
import sys
import threading

from ._pboot import WorkerSignal


def _get_signals():
    rv = [signal.SIGINT, signal.SIGTERM]
    if sys.platform == 'win32':
        rv.append(signal.SIGBREAK)
    return rv


def set_main_signals(interrupt_handler, reload_handler=None):
    for sig in _get_signals():
        signal.signal(sig, interrupt_handler)

    if reload_handler is not None and sys.platform != 'win32':
        signal.signal(signal.SIGHUP, reload_handler)


def _pthread_sigwait_signals(signal_event, loop):
    """把信号从主线程挪到一条专门的线程去等。

    为什么需要这个：worker 的主线程整天待在原生事件循环里（``py.detach``），
    Python 的信号处理函数根本没机会执行——``kill -TERM <worker>`` 于是变成
    "发了，但没人理"，父进程只能等到点 SIGKILL。``sigwait`` 是一条独立的
    系统调用，不依赖解释器回到字节码，所以能可靠地把信号接住。
    """
    signals = _get_signals()
    signal.pthread_sigmask(signal.SIG_BLOCK, signals)

    def waiter():
        while True:
            try:
                received = signal.sigwait(signals)
            except InterruptedError:  # pragma: no cover - 理论上不会发生
                continue
            signal_event.set()
            try:
                loop.call_soon_threadsafe(lambda: None)
            except Exception:  # noqa: BLE001 - loop 已经关了就算了
                pass
            if received == signal.SIGTERM:
                # 收到终止信号后再等下一个没有意义；SIGINT 保留等第二个
                break

    thread = threading.Thread(target=waiter, name='pboot-signals', daemon=True)
    thread.start()
    return thread


def set_loop_signals(loop):
    signal_event = WorkerSignal()

    def signal_handler(signum, frame):
        signal_event.set()

    # 只在真正的 worker 子进程里用 sigwait：那里主线程被原生事件循环占着，
    # 别的办法都接不住信号。进程内嵌的用法（测试、notebook）保持原样，
    # 免得把宿主自己的 Ctrl-C / SIGTERM 也吞了。
    can_sigwait = (
        sys.platform != 'win32'
        and os.environ.get('PBOOT_WORKER') == '1'
        and hasattr(signal, 'sigwait')
        and hasattr(signal, 'pthread_sigmask')
    )
    if can_sigwait:
        _pthread_sigwait_signals(signal_event, loop)
        return signal_event

    signals = _get_signals()
    try:
        for sigval in signals:
            loop.add_signal_handler(sigval, signal_handler, sigval, None)
    except NotImplementedError:
        for sigval in signals:
            signal.signal(sigval, signal_handler)

    return signal_event


def set_sync_signals():
    signal_event = WorkerSignal()

    def signal_handler(signum, frame):
        signal_event.set()

    set_main_signals(signal_handler)
    return signal_event
