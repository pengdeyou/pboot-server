use anyhow::Result;
use futures::TryStreamExt;
use http_body_util::BodyExt;
use hyper::{Method, Uri, Version, body::Bytes, header::{CONTENT_LENGTH, CONTENT_TYPE, HeaderMap, HeaderValue, SERVER}, http::uri::Authority};
use percent_encoding::percent_decode_str;
use pyo3::types::{PyBytes, PyDict, PyIterator, PyList, PyString};
use pyo3::{prelude::*, pybacked::{PyBackedBytes, PyBackedStr}};
use std::borrow::Cow;
use tokio::fs::File;
use tokio_util::io::ReaderStream;

use crate::{
    conversion::{headers_from_py, headers_from_py_bytes},
    http::{HTTPProto, HTTPResponseBody, empty_body, response_404, response_500},
    net::SockAddr,
};

const RSGI_PROTO_VERSION: &str = "1.6";

#[pyclass(frozen, from_py_object, module = "pboot_server._pboot")]
#[derive(Clone)]
pub(crate) struct RSGIHeaders {
    inner: HeaderMap,
}

impl RSGIHeaders {
    pub fn new(map: HeaderMap) -> Self {
        Self { inner: map }
    }
}

#[pymethods]
impl RSGIHeaders {
    fn keys(&self) -> Vec<&str> {
        let mut ret = Vec::with_capacity(self.inner.keys_len());
        for key in self.inner.keys() {
            ret.push(key.as_str());
        }
        ret
    }

    fn values(&self) -> Vec<&str> {
        let mut ret = Vec::with_capacity(self.inner.len());
        for val in self.inner.values() {
            if let Ok(v) = val.to_str() {
                ret.push(v);
            }
        }
        ret
    }

    fn items(&self) -> Vec<(&str, &str)> {
        let mut ret = Vec::with_capacity(self.inner.len());
        for (key, val) in &self.inner {
            if let Ok(v) = val.to_str() {
                ret.push((key.as_str(), v));
            }
        }
        ret
    }

    /// Same pairs as :meth:`items`, but as bytes: the framework keeps headers in
    /// bytes, so this skips one `str.encode` per key and value.
    fn items_bytes(&self) -> Vec<(&[u8], &[u8])> {
        let mut ret = Vec::with_capacity(self.inner.len());
        for (key, val) in &self.inner {
            ret.push((key.as_str().as_bytes(), val.as_bytes()));
        }
        ret
    }

    fn __contains__(&self, key: &str) -> bool {
        self.inner.contains_key(key)
    }

    fn __getitem__(&self, key: &str) -> Result<&str> {
        if let Some(value) = self.inner.get(key) {
            return Ok(value.to_str().unwrap_or(""));
        }
        Err(pyo3::exceptions::PyKeyError::new_err(key.to_owned()).into())
    }

    fn __iter__<'p>(&self, py: Python<'p>) -> PyResult<Bound<'p, PyIterator>> {
        PyIterator::from_object(PyList::new(py, self.keys())?.as_any())
    }

    fn __len__(&self) -> usize {
        self.inner.keys_len()
    }

    #[pyo3(signature = (key, default=None))]
    fn get(&self, py: Python, key: &str, default: Option<Py<PyAny>>) -> Option<Py<PyAny>> {
        if let Some(val) = self.inner.get(key)
            && let Ok(v) = val.to_str()
        {
            return Some(PyString::new(py, v).into());
        }
        default
    }

    #[pyo3(signature = (key))]
    fn get_all<'p>(&self, py: Python<'p>, key: &'p str) -> PyResult<Bound<'p, PyList>> {
        PyList::new(
            py,
            self.inner
                .get_all(key)
                .iter()
                .flat_map(|v| v.to_str())
                .map(|v| PyString::new(py, v))
                .collect::<Vec<Bound<PyString>>>(),
        )
    }
}

macro_rules! rsgi_scope_cls {
    ($name:ident, $proto:expr) => {
        #[pyclass(frozen, module = "pboot_server._pboot")]
        pub(crate) struct $name {
            http_version: Version,
            scheme: HTTPProto,
            method: Method,
            uri: Uri,
            server: SockAddr,
            client: SockAddr,
            #[pyo3(get)]
            headers: RSGIHeaders,
        }

        impl $name {
            pub fn new(
                http_version: Version,
                scheme: HTTPProto,
                uri: Uri,
                method: Method,
                server: SockAddr,
                client: SockAddr,
                headers: HeaderMap,
            ) -> Self {
                Self {
                    http_version,
                    scheme,
                    method,
                    uri,
                    server,
                    client,
                    headers: RSGIHeaders::new(headers),
                }
            }
        }

        #[pymethods]
        impl $name {
            #[getter(proto)]
            fn get_proto(&self) -> &str {
                $proto
            }

            #[getter(rsgi_version)]
            fn get_rsgi_version(&self) -> &str {
                RSGI_PROTO_VERSION
            }

            #[getter(http_version)]
            fn get_http_version(&self) -> &str {
                match self.http_version {
                    Version::HTTP_10 => "1",
                    Version::HTTP_11 => "1.1",
                    Version::HTTP_2 => "2",
                    Version::HTTP_3 => "3",
                    _ => "1",
                }
            }

            #[getter(server)]
            fn get_server(&self) -> String {
                self.server.to_string()
            }

            #[getter(client)]
            fn get_client(&self) -> String {
                self.client.to_string()
            }

            #[getter(scheme)]
            fn get_scheme(&self) -> &str {
                self.scheme.as_str()
            }

            #[getter(method)]
            fn get_method(&self) -> &str {
                self.method.as_str()
            }

            #[getter(authority)]
            fn get_authority(&self) -> Option<String> {
                self.uri.authority().map(Authority::to_string)
            }

            #[getter(path)]
            fn get_path(&self) -> Cow<'_, str> {
                percent_decode_str(self.uri.path()).decode_utf8_lossy()
            }

            /// ``path`` as UTF-8 bytes, already percent-decoded: the framework
            /// stores ``raw_path`` as bytes and would otherwise re-encode it.
            #[getter(path_bytes)]
            fn get_path_bytes(&self) -> Vec<u8> {
                percent_decode_str(self.uri.path())
                    .decode_utf8_lossy()
                    .as_bytes()
                    .to_vec()
            }

            #[getter(query_string)]
            fn get_query_string(&self) -> &str {
                self.uri.query().unwrap_or("")
            }

            /// ``query_string`` as ASCII bytes, for the same reason as ``path_bytes``.
            #[getter(query_bytes)]
            fn get_query_bytes(&self) -> Vec<u8> {
                self.uri.query().unwrap_or("").as_bytes().to_vec()
            }

            /// 一次 FFI 把 14 键的 ASGI scope dict 建完。
            ///
            /// 走 Python 侧 ``build_scope`` 要逐键 set + 取两次 ``server`` /
            /// ``client`` 字符串再拆回元组，一次请求七八次边界往返；这里一趟做完。
            #[pyo3(signature = (root_path, asgi, extensions))]
            fn asgi_scope<'p>(
                &self,
                py: Python<'p>,
                root_path: &str,
                asgi: Bound<'p, PyAny>,
                extensions: Bound<'p, PyAny>,
            ) -> PyResult<Bound<'p, PyDict>> {
                let path = percent_decode_str(self.uri.path()).decode_utf8_lossy();
                let out = PyDict::new(py);
                out.set_item("type", $proto)?;
                out.set_item("asgi", asgi)?;
                out.set_item("http_version", self.get_http_version())?;
                out.set_item("server", (self.server.ip(), self.server.port()))?;
                out.set_item("client", (self.client.ip(), self.client.port()))?;
                out.set_item("scheme", self.scheme.as_str())?;
                out.set_item("method", self.method.as_str())?;
                out.set_item("root_path", root_path)?;
                out.set_item("path", path.as_ref())?;
                out.set_item("raw_path", PyBytes::new(py, path.as_bytes()))?;
                out.set_item(
                    "query_string",
                    PyBytes::new(py, self.uri.query().unwrap_or("").as_bytes()),
                )?;
                out.set_item("headers", self.headers.items_bytes())?;
                out.set_item("state", PyDict::new(py))?;
                out.set_item("extensions", extensions)?;
                Ok(out)
            }
        }
    };
}

rsgi_scope_cls!(RSGIHTTPScope, "http");
rsgi_scope_cls!(RSGIWebsocketScope, "ws");

pub(crate) enum PyResponse {
    Body(PyResponseBody),
    File(PyResponseFile),
    FileRange(PyResponseFileRange),
}

pub(crate) struct PyResponseBody {
    status: hyper::StatusCode,
    headers: HeaderMap,
    body: HTTPResponseBody,
}

pub(crate) struct PyResponseFile {
    status: hyper::StatusCode,
    headers: HeaderMap,
    file_path: String,
}

pub(crate) struct PyResponseFileRange {
    status: hyper::StatusCode,
    headers: HeaderMap,
    file_path: String,
    start: u64,
    end: u64,
}

impl PyResponseBody {
    pub fn empty_b(status: u16, headers: Vec<(PyBackedBytes, PyBackedBytes)>) -> Self {
        Self {
            status: status.try_into().unwrap(),
            headers: headers_from_py_bytes(headers),
            body: empty_body(),
        }
    }

    pub fn from_bytes_b(
        status: u16,
        headers: Vec<(PyBackedBytes, PyBackedBytes)>,
        body: Box<[u8]>,
    ) -> Self {
        Self {
            status: status.try_into().unwrap(),
            headers: headers_from_py_bytes(headers),
            body: http_body_util::Full::new(Bytes::from(body))
                .map_err(std::convert::Into::into)
                .boxed(),
        }
    }

    /// 精简 JSON 响应的专用构造：头只有 content-length + content-type，长度由
    /// body 自己算出来，省掉一次 Python ``list[(bytes, bytes)]`` 的转换和解析。
    pub fn json_b(status: u16, content_type: &[u8], body: Box<[u8]>) -> Self {
        let mut headers = HeaderMap::with_capacity(3);
        if let Ok(value) = HeaderValue::from_bytes(content_type) {
            headers.insert(CONTENT_TYPE, value);
        }
        headers.insert(CONTENT_LENGTH, HeaderValue::from(body.len() as u64));
        headers.entry(SERVER).or_insert(crate::http::HV_SERVER);
        Self {
            status: status.try_into().unwrap(),
            headers,
            body: http_body_util::Full::new(Bytes::from(body))
                .map_err(std::convert::Into::into)
                .boxed(),
        }
    }

    /// 精简 JSON 的终态：content-type 固定、content-length 由 body 长度算。
    ///
    /// 比 [`Self::json_b`] 再省一步——Python 侧连「两个 header 元组」都不用
    /// 建，`fast_json` 只把 body 丢过来。
    pub fn json_plain(status: u16, body: Box<[u8]>) -> Self {
        let mut headers = HeaderMap::with_capacity(3);
        headers.insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
        headers.insert(CONTENT_LENGTH, HeaderValue::from(body.len() as u64));
        headers.entry(SERVER).or_insert(crate::http::HV_SERVER);
        Self {
            status: status.try_into().unwrap(),
            headers,
            body: http_body_util::Full::new(Bytes::from(body))
                .map_err(std::convert::Into::into)
                .boxed(),
        }
    }

    pub fn new(status: u16, headers: Vec<(PyBackedStr, PyBackedStr)>, body: HTTPResponseBody) -> Self {
        Self {
            status: status.try_into().unwrap(),
            headers: headers_from_py(headers),
            body,
        }
    }

    pub fn empty(status: u16, headers: Vec<(PyBackedStr, PyBackedStr)>) -> Self {
        Self {
            status: status.try_into().unwrap(),
            headers: headers_from_py(headers),
            body: empty_body(),
        }
    }

    pub fn from_bytes(status: u16, headers: Vec<(PyBackedStr, PyBackedStr)>, body: Box<[u8]>) -> Self {
        Self {
            status: status.try_into().unwrap(),
            headers: headers_from_py(headers),
            body: http_body_util::Full::new(Bytes::from(body))
                .map_err(std::convert::Into::into)
                .boxed(),
        }
    }

    pub fn from_string(status: u16, headers: Vec<(PyBackedStr, PyBackedStr)>, body: String) -> Self {
        Self {
            status: status.try_into().unwrap(),
            headers: headers_from_py(headers),
            body: http_body_util::Full::new(Bytes::from(body))
                .map_err(std::convert::Into::into)
                .boxed(),
        }
    }

    #[inline]
    pub fn to_response(self) -> hyper::Response<HTTPResponseBody> {
        let mut res = hyper::Response::new(self.body);
        *res.status_mut() = self.status;
        *res.headers_mut() = self.headers;
        res
    }
}

impl PyResponseFile {
    pub fn new(status: u16, headers: Vec<(PyBackedStr, PyBackedStr)>, file_path: String) -> Self {
        Self {
            status: status.try_into().unwrap(),
            headers: headers_from_py(headers),
            file_path,
        }
    }

    #[inline]
    pub async fn to_response(self) -> hyper::Response<HTTPResponseBody> {
        match File::open(&self.file_path).await {
            Ok(file) => {
                let stream = ReaderStream::with_capacity(file, 131_072);
                let stream_body = http_body_util::StreamBody::new(stream.map_ok(hyper::body::Frame::data));
                let mut res = hyper::Response::new(BodyExt::map_err(stream_body, std::convert::Into::into).boxed());
                *res.status_mut() = self.status;
                *res.headers_mut() = self.headers;
                res
            }
            Err(_) => {
                log::info!("Cannot open file {}", self.file_path);
                response_404()
            }
        }
    }
}

impl PyResponseFileRange {
    pub fn new(status: u16, headers: Vec<(PyBackedStr, PyBackedStr)>, file_path: String, start: u64, end: u64) -> Self {
        Self {
            status: status.try_into().unwrap(),
            headers: headers_from_py(headers),
            file_path,
            start,
            end,
        }
    }

    #[inline]
    pub async fn to_response(self) -> hyper::Response<HTTPResponseBody> {
        use std::io::SeekFrom;
        use tokio::io::{AsyncReadExt, AsyncSeekExt};

        match File::open(&self.file_path).await {
            Ok(mut file) => {
                if file.seek(SeekFrom::Start(self.start)).await.is_err() {
                    log::error!("Cannot seek to position {} in file {}", self.start, self.file_path);
                    return response_500();
                }
                let take = file.take(self.end - self.start);
                let stream = ReaderStream::with_capacity(take, 131_072);
                let stream_body = http_body_util::StreamBody::new(stream.map_ok(hyper::body::Frame::data));
                let mut res = hyper::Response::new(BodyExt::map_err(stream_body, std::convert::Into::into).boxed());
                *res.status_mut() = self.status;
                *res.headers_mut() = self.headers;
                res
            }
            Err(_) => {
                log::info!("Cannot open file {}", self.file_path);
                response_404()
            }
        }
    }
}

enum WebsocketMessageType {
    Close = 0,
    Bytes = 1,
    Text = 2,
}

#[pyclass(frozen, module = "pboot_server._pboot")]
pub(super) struct WebsocketInboundCloseMessage {
    #[pyo3(get)]
    kind: usize,
}

impl WebsocketInboundCloseMessage {
    pub fn new() -> Self {
        Self {
            kind: WebsocketMessageType::Close as usize,
        }
    }
}

#[pyclass(frozen, module = "pboot_server._pboot")]
pub(super) struct WebsocketInboundBytesMessage {
    #[pyo3(get)]
    kind: usize,
    #[pyo3(get)]
    data: Py<PyBytes>,
}

impl WebsocketInboundBytesMessage {
    pub fn new(data: Py<PyBytes>) -> Self {
        Self {
            kind: WebsocketMessageType::Bytes as usize,
            data,
        }
    }
}

#[pyclass(frozen, module = "pboot_server._pboot")]
pub(super) struct WebsocketInboundTextMessage {
    #[pyo3(get)]
    kind: usize,
    #[pyo3(get)]
    data: Py<PyString>,
}

impl WebsocketInboundTextMessage {
    pub fn new(data: Py<PyString>) -> Self {
        Self {
            kind: WebsocketMessageType::Text as usize,
            data,
        }
    }
}
