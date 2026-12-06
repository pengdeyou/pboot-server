//! ASGI 请求的「无 GIL 投递」快速通道。
//!
//! 默认路径是：reactor 线程 ``spawn_blocking`` -> blocking 线程拿 GIL 建 scope/watcher ->
//! ``loop.call_soon_threadsafe`` 写 self-pipe -> 事件循环醒来跑协程。每请求一次线程交接，
//! 高并发下 blocking 线程和事件循环抢同一把 GIL，实测吃掉六成吞吐。
//!
//! 这里改成：reactor 线程只把 (protocol, request parts, body) 塞进队列、往 socketpair 写
//! 1 字节（完全不碰 GIL），事件循环在 ``add_reader`` 回调里一次取走整批、自己建 scope 和
//! watcher。请求侧的 GIL 交接就没了；代价是每个进程只能有一个这样的事件循环。

use hyper::http::request::Parts;
use pyo3::prelude::*;
use std::{
    os::fd::{AsRawFd, RawFd},
    os::unix::net::UnixStream,
    sync::{
        Arc, Mutex, OnceLock,
        atomic::{AtomicBool, Ordering},
    },
};

use super::{
    callbacks::CallbackWatcherHTTP,
    io::ASGIHTTPProtocol as HTTPProtocol,
    utils::build_scope_http,
};
use crate::{http::HTTPProto, net::SockAddr};

pub(crate) struct Pending {
    proto: HTTPProtocol,
    req: Parts,
    server: SockAddr,
    client: SockAddr,
    scheme: HTTPProto,
}

impl Pending {
    #[inline]
    pub(crate) fn new(
        proto: HTTPProtocol,
        req: Parts,
        server: SockAddr,
        client: SockAddr,
        scheme: HTTPProto,
    ) -> Self {
        Self { proto, req, server, client, scheme }
    }
}

pub(crate) struct FastQueue {
    items: Mutex<Vec<Pending>>,
    writer: UnixStream,
    reader: UnixStream,
    /// Python 侧注册 reader 失败时置 false，退回 spawn_blocking，避免请求卡死。
    enabled: AtomicBool,
    /// 事件循环「已被叫醒、还没来取货」：批量到达时 N 个请求只写 1 次。
    waking: AtomicBool,
}

static QUEUE: OnceLock<Arc<FastQueue>> = OnceLock::new();

#[inline]
pub(crate) fn handle() -> Option<&'static Arc<FastQueue>> {
    let queue = QUEUE.get()?;
    if queue.enabled.load(Ordering::Relaxed) {
        Some(queue)
    } else {
        None
    }
}

impl FastQueue {
    #[inline]
    pub(crate) fn push(&self, item: Pending) {
        {
            // 锁内只做一次 push，锁外才写 socket，尽量缩短 reactor 线程的临界区。
            let mut items = self.items.lock().unwrap();
            items.push(item);
        }
        self.wake();
    }

    #[inline]
    fn wake(&self) {
        if self.waking.swap(true, Ordering::AcqRel) {
            return;
        }
        let byte = 0u8;
        unsafe {
            libc::write(self.writer.as_raw_fd(), (&byte as *const u8).cast(), 1);
        }
    }

    fn take_all(&self) -> Vec<Pending> {
        let mut buf = [0u8; 128];
        loop {
            let n =
                unsafe { libc::read(self.reader.as_raw_fd(), buf.as_mut_ptr().cast(), buf.len()) };
            if n <= 0 {
                break;
            }
        }
        let mut out = Vec::new();
        loop {
            let mut items = self.items.lock().unwrap();
            if items.is_empty() {
                break;
            }
            out.append(&mut items);
        }
        // 熄灯必须在「最后一次搬空之后」：熄灯前入队、并且看见灯还亮着而跳过写字节的
        // 请求，只能靠下面这次补搬带走，否则它就永远等不到唤醒。
        self.waking.store(false, Ordering::Release);
        let mut items = self.items.lock().unwrap();
        if !items.is_empty() {
            out.append(&mut items);
        }
        drop(items);
        out
    }
}

/// 建好队列并返回读端的 fd（交给 Python 侧 ``loop.add_reader``）。
fn asgi_fast_init() -> PyResult<RawFd> {
    if let Some(queue) = QUEUE.get() {
        // 同一进程里出现第二个事件循环：这条通道只属于第一个循环，继续用会把请求
        // 错投过去。整条关掉，两边都回到 spawn_blocking。
        queue.enabled.store(false, Ordering::Relaxed);
        return Ok(-1);
    }
    if std::env::var("PBOOT_ASGI_QUEUE")
        .is_ok_and(|v| matches!(v.as_str(), "0" | "off" | "no" | "false"))
    {
        return Ok(-1);
    }
    let (writer, reader) =
        UnixStream::pair().map_err(|err| pyo3::exceptions::PyOSError::new_err(err.to_string()))?;
    writer
        .set_nonblocking(true)
        .map_err(|err| pyo3::exceptions::PyOSError::new_err(err.to_string()))?;
    reader
        .set_nonblocking(true)
        .map_err(|err| pyo3::exceptions::PyOSError::new_err(err.to_string()))?;
    let fd = reader.as_raw_fd();
    let queue = Arc::new(FastQueue {
        items: Mutex::new(Vec::with_capacity(64)),
        writer,
        reader,
        enabled: AtomicBool::new(true),
        waking: AtomicBool::new(false),
    });
    if QUEUE.set(queue).is_err() {
        return Ok(-1);
    }
    Ok(fd)
}

#[pyclass(module = "pboot_server._pboot")]
pub(crate) struct ASGIFastQueue;

#[pymethods]
impl ASGIFastQueue {
    /// Python 侧注册 reader 失败时调用：关掉快速通道，后续请求回到 spawn_blocking。
    #[staticmethod]
    fn disable() {
        if let Some(queue) = QUEUE.get() {
            queue.enabled.store(false, Ordering::Relaxed);
        }
    }

    /// 建好队列并返回读端 fd；-1 表示本进程不能使用快速通道。
    #[staticmethod]
    fn init() -> PyResult<RawFd> {
        asgi_fast_init()
    }

    /// 事件循环上的 drain 回调：一次取走整批，顺手把 scope 和 watcher 建好。
    #[staticmethod]
    fn take_all(py: Python) -> PyResult<Vec<Py<PyAny>>> {
        let Some(queue) = QUEUE.get() else {
            return Ok(Vec::new());
        };
        let items = queue.take_all();
        let mut out = Vec::with_capacity(items.len());
        for item in items {
            // 单个请求出错不能连累同批里剩下的请求。
            let watcher = build_scope_http(py, item.req, item.server, item.client, item.scheme)
                .and_then(|scope| CallbackWatcherHTTP::new(py, item.proto, scope));
            match watcher {
                Ok(watcher) => out.push(watcher.into_any()),
                Err(err) => crate::utils::log_application_callable_exception(py, &err),
            }
        }
        Ok(out)
    }
}

pub(crate) fn init_pymodule(module: &Bound<PyModule>) -> PyResult<()> {
    module.add_class::<ASGIFastQueue>()?;
    Ok(())
}