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

import threading
from typing import Any

from pymongo import ASCENDING, DESCENDING, MongoClient, ReturnDocument
from pymongo.database import Database
from pymongo.errors import PyMongoError

from app.core.config import settings
from app.core.observability import get_logger

logger = get_logger(__name__)

_client: MongoClient | None = None
_client_lock = threading.Lock()


def get_client() -> MongoClient:
    """返回进程内共享的 MongoClient。"""
    global _client
    if _client is not None:
        return _client
    with _client_lock:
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


def next_sequence(name: str, fallback: int = 1) -> int:
    """原子自增序列（用于并发安全的业务编号生成）。"""
    try:
        doc = get_db()['counters'].find_one_and_update(
            {'_id': name},
            {'$inc': {'seq': 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return int(doc.get('seq', fallback)) if doc else fallback
    except PyMongoError:
        return fallback


def ensure_indexes() -> list[str]:
    """创建索引（幂等），返回索引标识列表。单集合失败不阻断后续集合。"""
    db = get_db()
    created: list[str] = []

    def _safe_ensure(label: str, fn) -> None:
        try:
            fn()
            created.append(label)
        except PyMongoError as exc:
            logger.warning('创建索引 %s 失败（已跳过）：%s', label, exc)

    detections = db['detections']
    _ensure_detection_ts_index(db, detections, int(settings.detection_retention_days))

    def _det_idx() -> None:
        detections.create_index([('camera_id', ASCENDING)], name='idx_camera')
        detections.create_index([('road_id', ASCENDING)], name='idx_road')
        detections.create_index(
            [('camera_id', ASCENDING), ('timestamp', DESCENDING)], name='idx_camera_ts'
        )

    _safe_ensure('detections(ts(+ttl), camera, road, camera+ts)', _det_idx)

    def _event_idx() -> None:
        events = db['events']
        events.create_index([('created_at', DESCENDING)], name='idx_created')
        events.create_index([('status', ASCENDING)], name='idx_status')
        events.create_index([('level', ASCENDING)], name='idx_level')
        events.create_index(
            [('status', ASCENDING), ('created_at', DESCENDING)], name='idx_status_created'
        )
        events.create_index(
            [('road_id', ASCENDING), ('created_at', DESCENDING)], name='idx_road_created'
        )

    _safe_ensure('events(created_at, status, level, status+created_at, road+created_at)', _event_idx)

    def _alert_idx() -> None:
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

    _safe_ensure('stall_alerts(created_at, camera+created_at, status+created_at)', _alert_idx)

    def _officer_idx() -> None:
        officers = db['officers']
        officers.create_index([('officer_id', ASCENDING)], name='idx_officer_id', unique=True)
        officers.create_index([('status', ASCENDING)], name='idx_officer_status')
        officers.create_index([('unit', ASCENDING)], name='idx_officer_unit')

    _safe_ensure('officers(officer_id unique, status, unit)', _officer_idx)

    def _incident_idx() -> None:
        incidents = db['incidents']
        incidents.create_index([('created_at', DESCENDING)], name='idx_incident_created')
        incidents.create_index([('status', ASCENDING)], name='idx_incident_status')
        incidents.create_index(
            [('status', ASCENDING), ('created_at', DESCENDING)],
            name='idx_incident_status_created',
        )
        incidents.create_index([('event_id', ASCENDING)], name='idx_incident_event')
        incidents.create_index(
            [('assigned_officer_id', ASCENDING)], name='idx_incident_officer'
        )

    _safe_ensure('incidents(created_at, status, status+created_at, event, officer)', _incident_idx)

    def _audit_idx() -> None:
        audits = db['owner_query_audits']
        audits.create_index([('at', DESCENDING)], name='idx_audit_at')
        audits.create_index([('plate', ASCENDING)], name='idx_audit_plate')
        audits.create_index([('operator', ASCENDING)], name='idx_audit_operator')

    _safe_ensure('owner_query_audits(at, plate, operator)', _audit_idx)

    def _citizen_idx() -> None:
        citizen = db['citizen_reports']
        citizen.create_index([('report_no', ASCENDING)], name='idx_report_no', unique=True)
        citizen.create_index([('status', ASCENDING)], name='idx_report_status')
        citizen.create_index([('created_at', DESCENDING)], name='idx_report_created')
        citizen.create_index(
            [('client_key', ASCENDING), ('created_at', DESCENDING)],
            name='idx_report_client',
        )

    _safe_ensure('citizen_reports(report_no unique, status, created_at, client+created_at)', _citizen_idx)

    return created


def close() -> None:
    """释放连接，供应用关闭钩子调用。"""
    global _client
    with _client_lock:
        if _client is not None:
            _client.close()
            _client = None
