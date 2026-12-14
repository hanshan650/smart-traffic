"""
MongoDB 访问层
==============
仅负责**连接管理**与**索引维护**；具体集合的读写语义由各 service 承担。

集合一览
--------
+--------------+--------------------------------------------------+
| detections   | 检测记录（图片 / 视频帧 / 直播帧的 YOLO 结果）    |
| events       | 交通事件与告警（供大屏与告警中心消费）             |
| officers     | 警员档案与勤务状态（供智能派警使用）              |
| incidents    | 警情单（外部上报 + 内部派警 + 处置时间线）        |
+--------------+--------------------------------------------------+

MongoClient 自身线程安全且自带连接池，因此进程内复用单例即可。
"""
from __future__ import annotations

from typing import Any

from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError

from app.core.config import settings

_client: MongoClient | None = None


def get_client() -> MongoClient:
    """返回进程内共享的 MongoClient。"""
    global _client
    if _client is None:
        _client = MongoClient(
            settings.mongo_uri,
            serverSelectionTimeoutMS=settings.mongo_timeout_ms,
        )
    return _client


def get_db() -> Database:
    return get_client()[settings.mongo_db_name]


def ping() -> bool:
    """连通性探测，供健康检查使用。"""
    try:
        get_client().admin.command('ping')
        return True
    except PyMongoError:
        return False


def _ensure_detection_ts_index(db: Database, collection: Any, retention_days: int) -> None:
    """建立 ``idx_ts``，并按保留天数挂上 TTL。

    TTL 选项**不能**用 create_index 修改：同名索引已存在且选项不同会抛
    ``IndexOptionsConflict``。因此这里分三步降级：直接建 → collMod 改过期时间
    → 删掉重建（唯一能"去掉 TTL"的方式）。

    失败也不抛：索引缺失只影响查询速度，不该阻断启动。
    """
    ttl_seconds = retention_days * 86400 if retention_days > 0 else None

    def _create() -> None:
        if ttl_seconds is None:
            collection.create_index([('timestamp', DESCENDING)], name='idx_ts')
        else:
            collection.create_index(
                [('timestamp', DESCENDING)],
                name='idx_ts',
                expireAfterSeconds=ttl_seconds,
            )

    try:
        _create()
        return
    except PyMongoError:
        pass

    # 常见情形：库里已有 TTL，改保留天数。collMod 原地改，不重建索引
    if ttl_seconds is not None:
        try:
            db.command(
                'collMod',
                collection.name,
                index={'name': 'idx_ts', 'expireAfterSeconds': ttl_seconds},
            )
            return
        except PyMongoError:
            pass

    # 关闭 TTL，或 collMod 不可用：删掉重建
    try:
        collection.drop_index('idx_ts')
    except PyMongoError:
        pass
    try:
        _create()
    except PyMongoError:
        pass


def ensure_indexes() -> list[str]:
    """创建索引（幂等），返回索引标识列表。可在启动时反复调用。"""
    db = get_db()
    created: list[str] = []

    detections = db['detections']

    # 检测记录保留期 + 时间索引，**由同一个 idx_ts 承担**。
    #
    # 不能先建一个无 TTL 的 idx_ts、再建一个同名的带 TTL 版本：
    # 第二次启动时前者会因选项冲突抛 IndexOptionsConflict，而这个异常被
    # 启动流程的 try 吞掉后，**后面所有集合的索引都不会再创建**（静默降级，
    # 只在启动日志里留一行 "索引创建失败"）。
    #
    # 用 TTL 索引让 MongoDB 自己过期，不写定时任务 —— 定时任务会忘、会挂，
    # 而 TTL 是数据库自身的保证。
    _ensure_detection_ts_index(db, detections, int(settings.detection_retention_days))

    detections.create_index([('camera_id', ASCENDING)], name='idx_camera')
    detections.create_index([('road_id', ASCENDING)], name='idx_road')
    detections.create_index(
        [('camera_id', ASCENDING), ('timestamp', DESCENDING)], name='idx_camera_ts'
    )
    created.append('detections(ts(+ttl), camera, road, camera+ts)')

    events = db['events']
    events.create_index([('created_at', DESCENDING)], name='idx_created')
    events.create_index([('status', ASCENDING)], name='idx_status')
    events.create_index([('level', ASCENDING)], name='idx_level')
    events.create_index(
        [('road_id', ASCENDING), ('created_at', DESCENDING)], name='idx_road_created'
    )
    created.append('events(created_at, status, level, road+created_at)')

    # 违停告警。列表页固定按 created_at 倒序分页，并常按摄像头/状态过滤；
    # 没有这些索引时，翻页和 count_documents 都会扫描整个集合。
    alerts = db['stall_alerts']
    alerts.create_index([('created_at', DESCENDING)], name='idx_alert_created')
    alerts.create_index(
        [('camera_id', ASCENDING), ('created_at', DESCENDING)],
        name='idx_alert_camera_created',
    )
    alerts.create_index(
        [('status', ASCENDING), ('created_at', DESCENDING)],
        name='idx_alert_status_created',
    )
    created.append('stall_alerts(created_at, camera+created_at, status+created_at)')

    # 警员档案。**不建地理索引** —— 派警需要按距离排序，
    # 但警员规模在百量级，应用层算直线距离（见 dispatch_service）
    # 比维护 GeoJSON 字段与 2dsphere 索引更简单。
    officers = db['officers']
    officers.create_index([('officer_id', ASCENDING)], name='idx_officer_id', unique=True)
    officers.create_index([('status', ASCENDING)], name='idx_officer_status')
    officers.create_index([('unit', ASCENDING)], name='idx_officer_unit')
    created.append('officers(officer_id unique, status, unit)')

    # 警情单
    incidents = db['incidents']
    incidents.create_index([('created_at', DESCENDING)], name='idx_incident_created')
    incidents.create_index([('status', ASCENDING)], name='idx_incident_status')
    incidents.create_index([('event_id', ASCENDING)], name='idx_incident_event')
    incidents.create_index(
        [('assigned_officer_id', ASCENDING)], name='idx_incident_officer'
    )
    created.append('incidents(created_at, status, event, officer)')

    # 车主信息查询审计。保留期限由合规要求决定，此处不设 TTL ——
    # 审计记录被自动清理属于合规风险，应由运维按制度归档
    audits = db['owner_query_audits']
    audits.create_index([('at', DESCENDING)], name='idx_audit_at')
    audits.create_index([('plate', ASCENDING)], name='idx_audit_plate')
    audits.create_index([('operator', ASCENDING)], name='idx_audit_operator')
    created.append('owner_query_audits(at, plate, operator)')

    # 民众上报。report_no 是民众查询进度的凭据，必须唯一
    citizen = db['citizen_reports']
    citizen.create_index([('report_no', ASCENDING)], name='idx_report_no', unique=True)
    citizen.create_index([('status', ASCENDING)], name='idx_report_status')
    citizen.create_index([('created_at', DESCENDING)], name='idx_report_created')
    # 频率限制按 client_key + 时间统计，需要联合索引
    citizen.create_index(
        [('client_key', ASCENDING), ('created_at', DESCENDING)],
        name='idx_report_client',
    )
    created.append('citizen_reports(report_no unique, status, created_at, client+created_at)')

    return created


def close() -> None:
    """释放连接，供应用关闭钩子调用。"""
    global _client
    if _client is not None:
        _client.close()
        _client = None
