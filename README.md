<p align="center">
<em>pboot 栈的 Rust HTTP 服务器</em>
</p>

# pboot-server

`pboot` 是 pboot 的**运行时**：一个用 Rust 写的 HTTP 服务器（[Hyper](https://github.com/hyperium/hyper) +
[Tokio](https://github.com/tokio-rs/tokio)），用一套进程模型同时服务
**ASGI / ASGI-NL / RSGI / WSGI** 四类 Python 应用。`pip install pboot-web` 拿到框架，
`pip install pboot` 拿到服务器。

| 事实 | 值 |
| --- | --- |
| 发行包名 / 命令 | `pboot` / `pboot` |
| 版本 | 7.0.2 |
| Python | >= 3.10（CPython / PyPy；含 free-threading 构建） |
| 运行时依赖 | `click>=8.1` |
| 可选 extras | `dotenv`、`pname`、`reload`、`rloop`、`uvloop`、`winloop` |
| 许可 | BSD-3-Clause |

## 为什么用它

- **一套 HTTP 实现**：HTTP/1.1 与 HTTP/2 由同一个 Rust 核提供，不用再拼
  gunicorn + uvicorn + httptools。
- **跨平台一个包**：Linux / macOS / Windows 的 wheel 同名同版本，不区分 `[all]` 与 `[standard]`。
- **四类接口**：ASGI（带 lifespan）、ASGI-NL（无 lifespan）、RSGI、WSGI 共用一个命令。
- **RSGI 零适配层**：`pboot-web` 直接实现 `__rsgi__`，请求不包装成 ASGI 消息，
  响应是一次 `proto.response_*` 调用。
- **性能与并发**：见 [`benchmarks/`](./benchmarks)，含与 uvicorn、hypercorn、gunicorn 的对照。

不适合的场景：要纯 Python 实现、依赖 `trio` / `gevent` 生态、需要 ASGI 全部扩展、
或在调试上更看重 traceback 友好度而非吞吐。

## 安装

```console
$ pip install pboot
$ pip install "pboot[uvloop,pname,reload]"    # 常用组合
```

| extra | 作用 |
| --- | --- |
| `dotenv` | `--env-files` 加载 `.env` |
| `pname` | `--process-name` 改进程名（依赖 `setproctitle`） |
| `reload` | `--reload` 监听文件变化重启 |
| `uvloop` / `winloop` / `rloop` | 对应事件循环实现，`--loop auto` 会自动挑 |
| `asgi`（在 `pboot-web` 侧） | 纯 ASGI 场景用 uvicorn |

## 快速开始

### ASGI

```python
async def app(scope, receive, send):
    assert scope["type"] == "http"
    await send({
        "type": "http.response.start",
        "status": 200,
        "headers": [(b"content-type", b"text/plain")],
    })
    await send({"type": "http.response.body", "body": b"Hello, world!"})
```

```console
$ pboot --interface asgi main:app
```

`--interface asgi` 会先跑 ASGI lifespan；应用没实现 lifespan 时会打印
`ASGI Lifespan errored, continuing without Lifespan support`，然后照常提供服务。
不想要 lifespan 就直接用 `--interface asginl`。

### RSGI

```python
async def app(scope, proto):
    assert scope.proto == "http"
    proto.response_str(
        status=200,
        headers=[("content-type", "text/plain")],
        body="Hello, world!",
    )
```

```console
$ pboot --interface rsgi main:app
```

RSGI 是 pboot 自己的协议：`scope` 是带属性的对象（`scope.proto`、`scope.path`、
`scope.headers` 等），响应通过 `proto.response_str / response_bytes / response_json` 直接写出，
中间没有消息帧。

### WSGI

```python
def app(environ, start_response):
    start_response("200 OK", [("content-type", "text/plain")])
    return [b"Hello, world!"]
```

```console
$ pboot --interface wsgi main:app
```

### 跑 pboot-web 应用

```console
$ pip install pboot pboot-web
$ pboot app:app --port 8000              # 默认 --interface rsgi
$ pboot-web run --interface asgi --workers 4
```

`pboot-web` 的应用对象同时实现 ASGI 与 `__rsgi__`，两种接口都能跑；`pboot-web run`
默认选 RSGI，没有安装本包时回退 uvicorn。

## 常用选项

完整列表见 `pboot --help`（每个选项都标注了对应的环境变量与默认值）。最常用的：

| 选项 | 环境变量 | 默认 | 说明 |
| --- | --- | --- | --- |
| `--host` / `--port` | `PBOOT_HOST` / `PBOOT_PORT` | `127.0.0.1` / `8000` | 监听地址；也可用 `--uds` 走 Unix socket |
| `--interface` | `PBOOT_INTERFACE` | `rsgi` | `asgi` / `asginl` / `rsgi` / `wsgi` |
| `--http` | `PBOOT_HTTP` | `auto` | `1` / `2` / `auto`（ALPN 协商） |
| `--ws` / `--no-ws` | `PBOOT_WEBSOCKETS` | 开 | WSGI 与 HTTP/2-only 下自动关闭 |
| `--workers` | `PBOOT_WORKERS` | `1` | 整数或 `auto`（取核数一半） |
| `--runtime-threads` | `PBOOT_RUNTIME_THREADS` | `1` | 每 worker 的运行时线程 |
| `--blocking-threads` | `PBOOT_BLOCKING_THREADS` | 未设 | 仅 WSGI 允许 >1 |
| `--loop` | `PBOOT_LOOP` | `auto` | `asyncio` / `uvloop` / `winloop` / `rloop` |
| `--task-impl` | `PBOOT_TASK_IMPL` | `asyncio` | `asyncio` 或 `rust` |
| `--backlog` | `PBOOT_BACKLOG` | `1024` | 连接队列长度 |
| `--backpressure` | `PBOOT_BACKPRESSURE` | `backlog/workers` | 每 worker 并发请求上限 |
| `--url-path-prefix` | `PBOOT_URL_PATH_PREFIX` | 无 | 反向代理下的路径前缀 |
| `--ssl-certificate` / `--ssl-keyfile` | `PBOOT_SSL_CERTIFICATE` / `PBOOT_SSL_KEYFILE` | 无 | HTTPS；`--ssl-keyfile` 只接受 PKCS#8 |
| `--ssl-client-verify` / `--ssl-ca` / `--ssl-crl` | 同名 | 关 | mTLS 与吊销列表 |
| `--access-log` / `--access-log-fmt` | `PBOOT_ACCESS_LOG*` | 关 | 访问日志与格式 |
| `--log-level` / `--log-config` | `PBOOT_LOG_*` | `info` | 日志级别；`--log-config` 接 JSON dictConfig |
| `--factory` / `--working-dir` / `--env-files` | `PBOOT_FACTORY` / `PBOOT_WORKING_DIR` / `PBOOT_ENV_FILES` | 关 / cwd / 无 | 工厂函数、工作目录、`.env` 文件 |
| `--pid-file` | `PBOOT_PID_FILE` | 无 | 写 PID 文件 |
| `--metrics` / `--metrics-address` / `--metrics-port` | `PBOOT_METRICS_*` | 关 | Prometheus 导出，默认 15s 采集一次 |
| `--workers-lifetime` / `--workers-max-rss` | `PBOOT_WORKERS_*` | 无 | worker 最长存活时间 / 内存上限，超限滚动重启 |
| `--respawn-failed-workers` / `--respawn-interval` | 同名 | 关 | 崩溃自动拉起 |
| `--static-path-route` / `--static-path-mount` | `PBOOT_STATIC_PATH_*` | `/static` | Rust 侧直发静态文件，绕过 Python |
| `--static-path-expires` | 同上 | `86400` | 静态文件缓存头 |

时长类选项接受 `30`、`30s`、`1m30s` 这样的写法。

## RSGI 的快路径与开关

RSGI 请求不是通过 `spawn_blocking` + `call_soon_threadsafe` 逐条交给事件循环，而是走
一条每进程独占的 `socketpair` 通知通道：reactor 线程不碰 GIL，事件循环在
`add_reader` 回调里整批取走。整批只唤醒一次；配合 `uvloop` 更快。

`--runtime-mode mt` 出现第二个事件循环、或 `add_reader` 不可用时，这条通道自动关闭并回退原路径。

| 环境变量 | 作用 |
| --- | --- |
| `PBOOT_RSGI_QUEUE=0` | 关掉 socketpair 队列，回到逐请求唤醒 |
| `PBOOT_RSGI_EAGER=0` | 关掉 `eager_start=True`（Python 3.12+ 才生效） |
| `PBOOT_RSGI_INLINE=1` | 在 reader 回调里把协程跑到结束，省掉 Task 分配；**默认关**，因为同步段不在 Task 里跑，`asyncio.current_task()` 会是 `None`，结构化并发库会坏 |

RSGI 还给了框架两个绕过边界的入口：`HTTPProtocol.asgi_scope(...)` 一次构造完整的
14 键 ASGI scope；`HTTPProtocol.response_json(status, body)` / `response_json_b(...)`
让 `content-length` 与 `content-type` 在 Rust 侧生成，框架连两个 header 元组都不用拼。
`pboot-web` 默认使用它们。

## Python API

```python
from pboot.server import Pboot
from pboot.server.constants import Interfaces, HTTPModes, Loops

server = Pboot(
    target="app:app",
    address="0.0.0.0",
    port=8000,
    interface=Interfaces.RSGI,
    workers=4,
    http=HTTPModes.auto,
)

server.on_startup(lambda: print("up"))
server.on_shutdown(lambda: print("bye"))
server.serve()
```

- `pboot.server.Pboot` 是 `Server` 的别名；free-threading 构建下自动切到单线程实现（`MTServer`）。
- 构造参数与 CLI 选项一一对应（`address`、`port`、`uds`、`workers`、`backlog`、`backpressure`、
  `http1_settings`、`http2_settings`、`ssl_*`、`static_path_*`、`url_path_prefix`、`factory` 等）。
- 钩子：`on_startup` / `on_reload` / `on_shutdown`，均可叠加多个。
- `constants` 里的枚举：`Interfaces`、`HTTPModes`、`RuntimeModes`、`Loops`、`TaskImpl`、`SSLProtocols`。
- 嵌入到自己的脚本里时用 `serve(spawn_target=...)` 覆盖 worker 启动方式。

## 静态文件与 TLS

```console
$ pboot app:app --static-path-route /assets --static-path-mount ./public \
                --static-path-dir-to-file index.html --static-path-expires 1h
```

静态文件由 Rust 侧直接读盘、补 `ETag` / `Last-Modified` / `Cache-Control`，不经过 Python。
多个 `--static-path-route` 与 `--static-path-mount` 按出现顺序配对。

TLS：`--ssl-certificate cert.pem --ssl-keyfile key.pem --ssl-protocol-min tls1.3`；
需要客户端证书时加 `--ssl-client-verify --ssl-ca ca.pem`，吊销列表用 `--ssl-crl`（可多次）。
私钥必须是 PKCS#8（`openssl pkcs8 -topk8`）。

## 部署建议

- **worker 数**：`--workers auto` 取核数一半——每个 worker 是"Python 进程 + reactor 线程"，
  核数全给 worker 反而互相抢；4 核机器上 2 个 worker 通常比 4 个更快。
- **背压**：`--backpressure` 限制每 worker 同时在处理的请求数，超过就排队；
  默认 `backlog/workers`，接口慢时把它调小比堆 worker 更有效。
- **HTTP/2**：`--http 2` 时 WebSocket 会被忽略；只想内部服务用 HTTP/1 时显式 `--http 1`
  省掉 ALPN 协商。
- **Windows**：多 worker 不受支持（会强制回退到 1），UDS 也不可用。
- **反向代理**：设 `--url-path-prefix`，让应用生成的 URL 带上代理前缀。

## 构建与开发

需要 Rust stable（MSRV 见 `Cargo.toml`）、`maturin`、`uv`。

```console
$ git clone https://gitee.com/pboot-org/pboot-server.git
$ cd pboot-server
$ make build-dev      # uv sync + maturin develop --uv
$ make test           # uv run pytest -v tests
$ make lint           # ruff + cargo clippy/fmt
$ make all            # format + build-dev + lint + test
```

压测用 `benchmarks/runbench.sh`，结果与对照口径见 [`benchmarks/`](./benchmarks)
（`vs.md`、`asyncio.md`、`pyver.md`）。
Python 侧代码在 [`python/pboot/server/`](./python/pboot/server)，
Rust 侧在 [`src/`](./src)（`asgi/`、`rsgi/`、`wsgi/`、`http1/`、`http2/`、`runtime/`）。
RSGI 协议规范见 [`docs/spec/RSGI.md`](./docs/spec/RSGI.md)。

## 版本

服务器与 `pboot-web` 各自独立发版，兼容性由 `pboot-web` 的依赖约束声明
（`pboot-web[rsgi]` 要求 `pboot>=7.0.2`）。升级大版本前看 `CHANGES` 与
[`benchmarks/vs.md`](./benchmarks/vs.md) 里的对照口径。

## 许可证

BSD-3-Clause。见 [LICENSE](./LICENSE)。本项目基于上游 BSD-3-Clause 代码演进，
原始版权声明保留在源文件头。