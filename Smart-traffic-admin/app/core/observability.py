"""
统一日志与请求上下文
====================

三件事：

1. :func:`setup_logging` —— 进程级日志配置（文本或 JSON）
2. :data:`request_id_var` —— 请求级上下文，让日志能串起一次请求的全部输出
3. :class:`RequestContextMiddleware` —— 注入 request id、回写响应头、记录访问日志

为什么要有 request id
---------------------
出问题时控制台里是一堆并行的请求输出，没有标识就只能靠时间戳猜。
带上 id 后，前端弹窗给出的错误编号、后端日志、慢请求告警是同一个值。

访问日志的粒度
--------------
默认**只记异常与慢请求**（4xx/5xx、超过 ``log_slow_request_ms``）。
全部请求走 DEBUG —— uvicorn 自己已经打了访问日志，再打一遍只会淹没关键行。
需要排查时把 ``LOG_LEVEL=DEBUG`` 打开即可看到完整链路。
"""
from __future__ import annotations

import contextvars
import json
import logging
import sys
import time
import uuid
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

# 当前请求的标识。同步端点在线程池中执行时 anyio 会复制上下文，因此
# 业务代码（含第三方库的回调）里取到的仍是同一个值
request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    'request_id', default='-'
)

_CONFIGURED_FLAG = '_smart_traffic_logging_configured'

# 第三方库的噪音。uvicorn 的访问日志与我们自己的重复，压到 WARNING
_NOISY_LOGGERS = {
    'uvicorn.access': logging.WARNING,
    'pymongo': logging.WARNING,
    'neo4j': logging.WARNING,
    'urllib3': logging.WARNING,
    'httpx': logging.INFO,
    'PIL': logging.WARNING,
}


class RequestIdFilter(logging.Filter):
    """把上下文字段注入日志记录，格式化串里才能写 ``%(request_id)s``。"""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


class TextFormatter(logging.Formatter):
    """人读的格式。控制台看日志时不必展开 JSON。"""

    def __init__(self) -> None:
        super().__init__(
            fmt='%(asctime)s %(levelname)-5s [%(request_id)s] %(name)s: %(message)s',
            datefmt='%H:%M:%S',
        )


class JsonFormatter(logging.Formatter):
    """一行一个 JSON，便于采集到 ELK / Loki 后按字段检索。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            'ts': self.formatTime(record, '%Y-%m-%dT%H:%M:%S'),
            'level': record.levelname,
            'logger': record.name,
            'requestId': getattr(record, 'request_id', '-'),
            'message': record.getMessage(),
        }
        if record.exc_info:
            payload['exception'] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(level: str = 'INFO', fmt: str = 'text') -> None:
    """配置根 logger。重复调用无副作用（uvicorn --reload 会重新导入模块）。"""
    root = logging.getLogger()
    if getattr(root, _CONFIGURED_FLAG, False):
        return

    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(RequestIdFilter())
    handler.setFormatter(JsonFormatter() if fmt.lower() == 'json' else TextFormatter())

    root.handlers = [handler]
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    for name, noisy_level in _NOISY_LOGGERS.items():
        logging.getLogger(name).setLevel(noisy_level)

    setattr(root, _CONFIGURED_FLAG, True)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


def new_request_id() -> str:
    return uuid.uuid4().hex


class RequestContextMiddleware(BaseHTTPMiddleware):
    """注入 request id、回写响应头、按需记录访问日志。

    放在最外层（``add_middleware`` 最后调用）—— 这样认证中间件拒绝请求时
    产生的日志、以及未捕获异常的日志都能带上同一个 id。
    """

    def __init__(self, app, slow_ms: int = 1000) -> None:
        super().__init__(app)
        self.slow_ms = max(1, int(slow_ms))
        self.logger = logging.getLogger('app.access')

    async def dispatch(self, request: Request, call_next):
        incoming = (request.headers.get('x-request-id') or '').strip()
        # 只接受可信长度的外部 id：过长的值会污染日志
        request_id = incoming[:64] if incoming else new_request_id()

        token = request_id_var.set(request_id)
        request.state.request_id = request_id
        started = time.perf_counter()

        # 注意：上下文变量的 reset 必须放在**日志之后**。放在 finally 里提前
        # 复位，会让访问日志的 request_id 一栏变成 "-"，日志就无法按请求串起来了
        try:
            try:
                response = await call_next(request)
            except Exception:
                # 只记一行，不打印堆栈：全局异常处理器会带完整堆栈再记一次，
                # 两处都打会让一次 500 在日志里出现两份 traceback
                self.logger.error(
                    '%s %s 抛出异常（%.0fms），堆栈见 app.boot',
                    request.method,
                    request.url.path,
                    (time.perf_counter() - started) * 1000,
                )
                raise

            elapsed_ms = (time.perf_counter() - started) * 1000
            status = response.status_code
            response.headers['X-Request-ID'] = request_id

            if status >= 500:
                self.logger.error(
                    '%s %s -> %s（%.0fms）', request.method, request.url.path, status, elapsed_ms
                )
            elif status >= 400:
                self.logger.warning(
                    '%s %s -> %s（%.0fms）', request.method, request.url.path, status, elapsed_ms
                )
            elif elapsed_ms >= self.slow_ms:
                self.logger.warning(
                    '慢请求 %s %s -> %s（%.0fms）',
                    request.method,
                    request.url.path,
                    status,
                    elapsed_ms,
                )
            else:
                self.logger.debug(
                    '%s %s -> %s（%.0fms）', request.method, request.url.path, status, elapsed_ms
                )

            return response
        finally:
            request_id_var.reset(token)


def error_reference(request: Request | None) -> str:
    """取本次请求的编号，用于返回给前端的错误提示。"""
    if request is not None:
        value = getattr(request.state, 'request_id', None)
        if value:
            return str(value)
    return request_id_var.get() if request_id_var.get() != '-' else new_request_id()
