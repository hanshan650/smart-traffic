"""
FastAPI 应用入口
================
启动（在 ``backend/`` 目录下）::

    .venv\\Scripts\\activate
    uvicorn app.main:app --reload --port 8000

接口文档：http://127.0.0.1:8000/docs

启动时会自动完成：
  · 初始化日志（格式/级别由 ``LOG_LEVEL`` / ``LOG_FORMAT`` 控制）
  · 创建上传目录
  · 绑定事件循环（供线程池中的检测任务向 WebSocket 广播）
  · 探测 MongoDB / Redis / YOLO / 视频源，并打印降级提示
  · 自动开启违停巡检（``SURVEILLANCE_ENABLED``，默认开启）
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.v1 import api_router
from app.core.config import settings
from app.core.observability import (
    RequestContextMiddleware,
    error_reference,
    get_logger,
    request_id_var,
    setup_logging,
)
from app.core.security import AuthMiddleware
from app.db import mongo, redis_client
from app.realtime.ws_manager import bind_loop
from app.services import (
    auth_service,
    detector,
    officer_service,
    surveillance_service,
    video_source,
)

# 日志要在任何模块输出之前配置好；放在导入之后、模块级逻辑之前即可
setup_logging(settings.log_level, settings.log_format)
logger = get_logger('app.boot')

# 静态目录需在挂载前存在，故在模块导入阶段创建
_STATIC_DIR = settings.upload_path.parent
_STATIC_DIR.mkdir(parents=True, exist_ok=True)
settings.upload_path.mkdir(parents=True, exist_ok=True)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """应用生命周期：启动探测 + 关闭清理。"""
    bind_loop(asyncio.get_running_loop())

    logger.info('%s 启动中（日志级别 %s%s）', settings.app_title,
                settings.log_level.upper(), '，JSON' if settings.log_format == 'json' else '')

    # ---------------- 数据库 ----------------
    if mongo.ping():
        try:
            mongo.ensure_indexes()
            logger.info('MongoDB 已连接，索引就绪')
        except Exception as exc:
            logger.warning('MongoDB 索引创建失败：%s', exc)
    else:
        logger.warning('MongoDB 未连接 —— 检测记录与事件无法持久化')

    if redis_client.ping():
        logger.info('Redis 已连接')
    else:
        logger.warning('Redis 未连接 —— 实时缓存与告警限流降级运行')

    # ---------------- 推理模型 ----------------
    yolo_ok, yolo_reason = detector.is_available()
    if yolo_ok:
        logger.info('YOLO 模型就绪：%s', settings.yolo_model_path)
    else:
        logger.warning('检测功能不可用：%s', yolo_reason)

    # ---------------- 视频源 ----------------
    source = video_source.current_source()
    if source.available:
        logger.info('视频源：%s（%s）', source.display_name, source.key)
    else:
        logger.warning('视频源不可用：%s（%s）—— %s',
                       source.display_name, source.key, source.reason)
    for other in video_source.list_sources():
        if other.key != source.key:
            logger.info('备选源 %s（%s）：%s', other.key, other.display_name,
                        '可用' if other.available else '仅接入位')

    # ---------------- 持续检测（违停巡检） ----------------
    # **自动启动**：违停判定靠跨时间观测得出「停了多久」，必须持续巡检。
    # 若每次都要人工点「开始巡检」，无人值守时这一页就是死的。
    if not settings.surveillance_enabled:
        logger.info('违停巡检已按配置关闭（SURVEILLANCE_ENABLED=false）')
    elif not yolo_ok:
        # 巡检每轮都要推理，模型不可用时起一个注定报错的线程没有意义
        logger.warning('违停巡检未自动启动：推理模型不可用')
    elif not source.available:
        logger.warning('违停巡检未自动启动：视频源不可用（%s）', source.reason)
    else:
        started = surveillance_service.surveillance.start()
        if started.get('started'):
            cameras = '、'.join(started.get('cameras') or [])
            logger.info(
                '违停巡检已自动启动：%s（间隔 %s 秒，无需手动开启）',
                cameras, started.get('interval'),
            )
        else:
            logger.warning('违停巡检未启动：%s', started.get('message'))

    logger.info('上传目录：%s', settings.upload_path)
    logger.info('上海路网接口已就绪（与视频源解耦）')

    # ---------------- 认证 ----------------
    # 启动时把"能登录的账号有几个"直接打出来。
    # 不这么做的话，seeded 之前所有警务端接口都返回 401，
    # 而看日志的人很难想到是"还没有账号"
    auth_service.ensure_indexes()
    try:
        usable = officer_service.count_with_credentials()
        total = len(officer_service.list_officers(limit=500).items)
    except Exception:
        usable, total = -1, -1

    if usable > 0:
        logger.info('认证已启用：%s/%s 个警员可登录（会话有效期 %s 小时）',
                    usable, total, settings.auth_session_hours)
    elif usable == 0:
        logger.warning('认证已启用，但没有任何警员设置了口令 —— 将无法登录')
        logger.warning('请执行：python scripts/seed_credentials.py')
    else:
        logger.warning('无法确认可登录账号数（数据库异常？）')
    if settings.auth_cookie_secure is False:
        logger.info('Cookie 未要求 HTTPS。本地调试正常，生产环境应设 AUTH_COOKIE_SECURE=true')
    if settings.debug:
        logger.info('DEBUG=true：异常详情会随响应返回，生产环境应设为 false')

    yield

    # ---------------- 关闭 ----------------
    # 巡检线程要显式收尾：它持有跟踪器与取流句柄，直接退进程会留下半截快照
    if surveillance_service.surveillance.is_running():
        surveillance_service.surveillance.stop()
        logger.info('违停巡检已停止')
    mongo.close()
    redis_client.close()
    logger.info('已释放数据库连接')


app = FastAPI(
    title=settings.app_title,
    version='1.0.0',
    description=(
        '基于 YOLOv8 的城市道路监控与交通事件预警平台。\n\n'
        '· 实时视频源：河南高速云视频（上海暂无公开视频接口，接口已保留）\n'
        '· 路网与地图：上海市（内环 / 中环 / 延安高架 / 南北高架 / 沪闵高架）'
    ),
    lifespan=lifespan,
)

# 注意中间件的添加顺序：`add_middleware` 是压栈，**后加的在外层、先执行**。
# 所以认证要加在 CORS 后面（即代码里写在 CORS 之前），让预检请求
# 先被 CORS 处理掉。写反了会表现为"所有跨域请求都报 CORS 失败"。
app.add_middleware(AuthMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=['*'],
    allow_headers=['*'],
)

# 请求上下文放最外层：认证拒绝、未捕获异常也要带上同一个 request id
app.add_middleware(RequestContextMiddleware, slow_ms=settings.log_slow_request_ms)

app.include_router(api_router, prefix=settings.api_prefix)

# 静态文件：检测快照等
app.mount('/static', StaticFiles(directory=str(_STATIC_DIR)), name='static')


# ==========================================================================
# 根路径与错误处理
# ==========================================================================

@app.get('/', include_in_schema=False)
def root() -> dict[str, Any]:
    return {
        'success': True,
        'app': settings.app_name,
        'title': settings.app_title,
        'version': '1.0.0',
        'docs': '/docs',
        'apiPrefix': settings.api_prefix,
        'videoSource': settings.video_source,
    }


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """兜底异常处理，保证前端始终收到结构化 JSON。

    响应里**不再直接回传异常文本**（那会把内部路径、连接串、SQL/查询片段
    暴露给任何能触发 500 的人）。改为返回一个错误编号：用户报障时报这个号，
    运维按号在日志里检索 —— 定位效率反而比一句 ``KeyError: 'x'`` 更高。

    ``DEBUG=true`` 时保留原始信息，本地调试不受影响。
    """
    error_id = error_reference(request)
    # 兜底处理器由 Starlette 的 ServerErrorMiddleware 调用，它在用户中间件
    # **外层**执行，此时上下文变量已被复位。这里重新绑定一次，
    # 否则日志里的 request_id 一栏是 "-"，与返回给前端的编号对不上
    token = request_id_var.set(error_id)
    try:
        logger.exception('未捕获异常 [%s] %s %s', error_id, request.method, request.url.path)
    finally:
        request_id_var.reset(token)

    return JSONResponse(
        status_code=500,
        content={
            'success': False,
            'error': f'{exc.__class__.__name__}: {exc}' if settings.debug else '服务内部错误',
            'hint': '请稍后重试；若持续出现，请将错误编号提供给管理员',
            'errorId': error_id,
        },
    )
