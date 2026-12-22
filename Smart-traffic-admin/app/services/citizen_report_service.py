"""
民众上报服务（众包信息）
========================

这个模块处理的是**来自普通民众的信息**。它的性质与系统内其他数据源不同：

  · **来源不可控**。AI 识别的误报有明确的统计特性，可以通过调参收敛；
    而人的上报可能是真实的、看错的、重复的、甚至恶意的。
  · **必须有人复核**。民众上报**不直接生成告警**，而是进入待审队列，
    由警务端确认后才转为正式事件。这是唯一能同时兼顾"鼓励参与"与
    "不污染告警体系"的做法。
  · **要有反馈**。上报后如果石沉大海，用户就不会再报第二次。因此每个
    上报都会生成可查询的编号，状态变更对上报人可见。

状态机
------
::

    pending ──approve──> approved ──> (已转为正式事件，含事件 id)
       │
       ├────reject────> rejected   (误报 / 无效，附驳回理由)
       │
       └────duplicate─> duplicate  (与既有上报重复)

防滥用
------
开放的上报入口必然会被滥用。这里做两层限制，且都**不引入新依赖**：

1. **频率限制**：同一 ``client_key``（客户端标识，默认取 IP）在滑动窗口内
   最多上报 ``citizen_report_rate_limit`` 条。窗口内超出的直接拒绝。
2. **内容长度限制**：描述与联系方式都有长度上限，避免超大文本灌库。

频率限制用 MongoDB 计数实现而非 Redis —— 上报是低频操作，
用不上 Redis 的性能，而少一个依赖就少一处会挂的地方。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from pymongo.errors import PyMongoError

from app.core.config import settings
from app.db import mongo
from app.models.schemas import EventLevel, EventType
from app.services import event_service

#: 上报集合
REPORT_COLLECTION = 'citizen_reports'

#: 上报编号前缀（民众上报）
REPORT_PREFIX = 'MZ'

#: 面向民众的上报类型。
#:
#: 刻意**不直接复用内部的 ``EventType``** —— 内部枚举是按算法可检测性划分的
#: （collision / abnormal_stop / wrong_way ...），而民众看到的是生活语言。
#: 两者混用会导致要么民众看不懂选项，要么内部数据里混入无法参与算法的事件。
CITIZEN_REPORT_TYPES: dict[str, str] = {
    'accident': '交通事故',
    'congestion': '交通拥堵',
    'debris': '路面障碍物',
    'road_damage': '路面损坏',
    'construction': '施工占道',
    'weather': '恶劣天气 / 积水',
    'illegal_parking': '违法停车',
    'other': '其他情况',
}

#: 民众上报类型 → 内部事件类型。用于复核通过后转为正式事件。
#: 未列出的类型统一落到 ``debris``（最泛化的"路面异常"）——
#: 宁可归类粗一点，也不要为了分类好看而编造不存在的语义。
_TYPE_MAPPING: dict[str, EventType] = {
    'accident': EventType.COLLISION,
    'congestion': EventType.CONGESTION,
    'debris': EventType.DEBRIS,
    'road_damage': EventType.DEBRIS,
    'construction': EventType.DEBRIS,
    'weather': EventType.DEBRIS,
    'illegal_parking': EventType.ABNORMAL_STOP,
    'other': EventType.DEBRIS,
}

#: 上报类型 → 默认紧急级别（复核人可覆盖）
_LEVEL_MAPPING: dict[str, EventLevel] = {
    'accident': EventLevel.CRITICAL,
    'congestion': EventLevel.WARNING,
    'debris': EventLevel.CRITICAL,
    'road_damage': EventLevel.WARNING,
    'construction': EventLevel.INFO,
    'weather': EventLevel.WARNING,
    'illegal_parking': EventLevel.INFO,
    'other': EventLevel.INFO,
}

#: 状态 → 面向民众的说明文案
STATUS_LABEL: dict[str, str] = {
    'pending': '已收到，等待核实',
    'approved': '已核实，已转入正式处置流程',
    'rejected': '经核实未采纳',
    'duplicate': '与已有上报重复',
    'archived': '该上报已归档，不再进入处置流程',
}

#: 归档状态。软删除，见 `archive_report`
ARCHIVED_STATUS = 'archived'


class CitizenReportError(ValueError):
    """上报被拒绝（参数或频率不合规）。"""


# ==========================================================================
# 限流
# ==========================================================================


def _window_start() -> datetime:
    return datetime.utcnow() - timedelta(hours=settings.citizen_report_window_hours)


def check_rate_limit(client_key: str) -> tuple[bool, str]:
    """检查是否超出上报频率上限。

    计数**不过滤状态**，这是刻意的：已驳回、已归档的上报同样占额度。
    否则“报满上限 → 让值班员归档 → 继续报”就是一条现成的绕行路径。

    :return: ``(是否允许, 拒绝原因)``
    """
    limit = settings.citizen_report_rate_limit
    if limit <= 0:
        return (True, '')

    try:
        recent = mongo.get_db()[REPORT_COLLECTION].count_documents({
            'client_key': client_key,
            'created_at': {'$gte': _window_start()},
        })
    except PyMongoError:
        # 计数失败时放行：宁可放过一次上报，也不要因为数据库抖动
        # 让真实的事故线索报不上来
        return (True, '')

    if recent >= limit:
        return (
            False,
            f'{settings.citizen_report_window_hours} 小时内上报已达上限（{limit} 条），请稍后再试',
        )
    return (True, '')


def client_key_from(ip: str, user_agent: str = '') -> str:
    """由 IP 与 UA 生成客户端标识。

    用哈希而非明文保存：频率限制只需要"区分不同客户端"，
    不需要知道具体是谁 —— 少存一点个人信息总是好的。
    """
    digest = hashlib.sha256(f'{ip}|{user_agent}'.encode('utf-8')).hexdigest()
    return digest[:32]


# ==========================================================================
# 编号
# ==========================================================================


def _next_report_no() -> str:
    """生成 ``MZ{日期}{序号}`` 形式的上报编号（原子递增，防并发撞号）。"""
    today = datetime.utcnow().strftime('%Y%m%d')
    seq = mongo.next_sequence(f'report_{today}', fallback=1)
    return f'{REPORT_PREFIX}{today}{seq:04d}'


# ==========================================================================
# 脱敏
# ==========================================================================


def _round_coordinate(value: float | None) -> float | None:
    """坐标降精度到约 100 米。

    民众端展示路况需要位置，但没有理由给出米级精度 —— 精确坐标配合
    上报时间可以推断出具体点位，属于不必要的信息暴露。3 位小数
    （约 111 m）对"附近哪儿堵了"完全够用。
    """
    if value is None:
        return None
    try:
        return round(float(value), 3)
    except (TypeError, ValueError):
        return None


def _contact_masked(contact: str) -> str:
    """联系方式脱敏。对外一律只显示打码后的形式。"""
    value = (contact or '').strip()
    if not value:
        return ''
    if '@' in value:
        name, _, domain = value.partition('@')
        head = name[:2] if len(name) > 2 else name[:1]
        return f'{head}***@{domain}'
    if len(value) >= 7:
        return f'{value[:3]}****{value[-4:]}'
    return '*' * len(value)


# ==========================================================================
# 数据结构
# ==========================================================================


@dataclass
class CitizenReport:
    """一条民众上报。

    ``public_dict`` 与 ``internal_dict`` 的区分是刻意的：前者给民众端和
    任何公开渠道，后者给警务端。联系方式**只出现在内部视图**里。
    """

    report_no: str
    report_type: str
    description: str
    location_text: str
    latitude: float | None
    longitude: float | None
    road_name: str
    contact: str
    image_url: str
    status: str = 'pending'
    level: str = ''
    #: 复核意见（对民众可见 —— 让他们知道为什么没采纳）
    review_note: str = ''
    reviewed_by: str = ''
    reviewed_at: datetime | None = None
    #: 复核通过后生成的正式事件 id
    event_id: str = ''
    #: 归档（软删除）留痕。为什么不做物理删除，见 `archive_report`
    archived_by: str = ''
    archived_at: datetime | None = None
    archive_reason: str = ''
    created_at: datetime = field(default_factory=datetime.utcnow)
    id: str = ''

    def public_dict(self) -> dict[str, Any]:
        """面向民众的视图：脱敏、降精度、不含联系方式。

        归档字段**不出现在这里**。民众拿编号查进度，看到的是状态标签
        （“已归档，不再进入处置流程”）—— 那是他需要知道的；而归档理由
        是内部管理说明（可能写的是“广告”“重复提交”），不属于要返回的内容。
        """
        return {
            'reportNo': self.report_no,
            'reportType': self.report_type,
            'reportTypeLabel': CITIZEN_REPORT_TYPES.get(self.report_type, self.report_type),
            'description': self.description,
            'locationText': self.location_text,
            'roadName': self.road_name,
            'latitude': _round_coordinate(self.latitude),
            'longitude': _round_coordinate(self.longitude),
            'imageUrl': self.image_url,
            'status': self.status,
            'statusLabel': STATUS_LABEL.get(self.status, self.status),
            'reviewNote': self.review_note,
            'createdAt': self.created_at.isoformat() if self.created_at else None,
            'reviewedAt': self.reviewed_at.isoformat() if self.reviewed_at else None,
        }

    def internal_dict(self) -> dict[str, Any]:
        """面向警务的视图：完整信息，含未脱敏联系方式。"""
        data = self.public_dict()
        data.update({
            'id': self.id,
            'contact': self.contact,
            'contactMasked': _contact_masked(self.contact),
            'level': self.level,
            'reviewedBy': self.reviewed_by,
            'eventId': self.event_id,
            'archivedBy': self.archived_by,
            'archivedAt': self.archived_at.isoformat() if self.archived_at else None,
            'archiveReason': self.archive_reason,
        })
        return data


def _to_report(document: dict[str, Any]) -> CitizenReport:
    return CitizenReport(
        id=str(document.get('_id', '')),
        report_no=document.get('report_no', ''),
        report_type=document.get('report_type', 'other'),
        description=document.get('description', ''),
        location_text=document.get('location_text', ''),
        latitude=document.get('latitude'),
        longitude=document.get('longitude'),
        road_name=document.get('road_name', ''),
        contact=document.get('contact', ''),
        image_url=document.get('image_url', ''),
        status=document.get('status', 'pending'),
        level=document.get('level', ''),
        review_note=document.get('review_note', ''),
        reviewed_by=document.get('reviewed_by', ''),
        reviewed_at=document.get('reviewed_at'),
        event_id=document.get('event_id', ''),
        archived_by=document.get('archived_by', ''),
        archived_at=document.get('archived_at'),
        archive_reason=document.get('archive_reason', ''),
        created_at=document.get('created_at') or datetime.utcnow(),
    )


# ==========================================================================
# 创建
# ==========================================================================


def create_report(
    *,
    report_type: str,
    description: str = '',
    location_text: str = '',
    latitude: float | None = None,
    longitude: float | None = None,
    road_name: str = '',
    contact: str = '',
    image_url: str = '',
    client_key: str = '',
) -> CitizenReport:
    """创建一条民众上报。

    :raises CitizenReportError: 类型非法 / 描述或位置为空 / 超出长度限制 /
        触发频率限制
    """
    if report_type not in CITIZEN_REPORT_TYPES:
        raise CitizenReportError(
            f'不支持的上报类型：{report_type}；'
            f'可选：{"、".join(CITIZEN_REPORT_TYPES)}'
        )

    description = (description or '').strip()
    location_text = (location_text or '').strip()

    # 要求"描述与位置至少有其一"：两者全空的报单无法核实，
    # 只会给复核人员制造无效工作量
    if not description and not location_text:
        raise CitizenReportError('请至少填写情况描述或具体位置，否则无法核实')

    if len(description) > settings.citizen_report_max_description:
        raise CitizenReportError(
            f'描述过长（上限 {settings.citizen_report_max_description} 字）'
        )
    if len(contact) > settings.citizen_report_max_contact:
        raise CitizenReportError(
            f'联系方式过长（上限 {settings.citizen_report_max_contact} 字）'
        )

    allowed, reason = check_rate_limit(client_key)
    if not allowed:
        raise CitizenReportError(reason)

    document: dict[str, Any] = {
        'report_no': _next_report_no(),
        'report_type': report_type,
        'description': description,
        'location_text': location_text,
        'latitude': latitude,
        'longitude': longitude,
        'road_name': road_name.strip(),
        'contact': contact.strip(),
        'image_url': image_url,
        'status': 'pending',
        'level': _LEVEL_MAPPING.get(report_type, EventLevel.INFO).value,
        'review_note': '',
        'reviewed_by': '',
        'reviewed_at': None,
        'event_id': '',
        'client_key': client_key,
        'created_at': datetime.utcnow(),
    }

    try:
        result = mongo.get_db()[REPORT_COLLECTION].insert_one(document)
    except PyMongoError as exc:
        raise CitizenReportError(f'上报写入失败：{exc}') from exc

    document['_id'] = result.inserted_id
    return _to_report(document)


# ==========================================================================
# 查询
# ==========================================================================


def get_report(report_no: str) -> CitizenReport | None:
    """按上报编号查询（民众端用）。

    **不允许按数据库 id 查询** —— 民众只应通过自己拿到的编号访问，
    这样接口不会变成一个可以遍历的列表。
    """
    try:
        document = mongo.get_db()[REPORT_COLLECTION].find_one({'report_no': report_no.strip()})
    except PyMongoError:
        return None
    return _to_report(document) if document else None


def list_reports(
    *,
    status: str = '',
    limit: int = 50,
    skip: int = 0,
    include_archived: bool = False,
) -> list[CitizenReport]:
    """列出上报（警务端复核队列用）。

    ``status`` 为空时**默认排除已归档**。归档的含义就是“从日常视野里拿掉”，
    仍然混在列表里等于没归档。要看它们就显式筛 ``status='archived'``。
    """
    query: dict[str, Any] = {}
    if status:
        query['status'] = status
    elif not include_archived:
        query['status'] = {'$ne': ARCHIVED_STATUS}
    try:
        cursor = (
            mongo.get_db()[REPORT_COLLECTION]
            .find(query)
            .sort('created_at', -1)
            .skip(skip)
            .limit(limit)
        )
        return [_to_report(item) for item in cursor]
    except PyMongoError:
        return []


def count_reports(status: str = '', include_archived: bool = False) -> int:
    """计数。口径必须与 `list_reports` 一致，否则前端会看到
    “列表只有 3 条、总数却写 40”这类对不上的数字。"""
    query: dict[str, Any] = {}
    if status:
        query['status'] = status
    elif not include_archived:
        query['status'] = {'$ne': ARCHIVED_STATUS}
    try:
        return mongo.get_db()[REPORT_COLLECTION].count_documents(query)
    except PyMongoError:
        return 0


def report_stats() -> dict[str, Any]:
    """上报概览。按类型与状态分组，便于看出哪类问题报得最多。"""
    try:
        collection = mongo.get_db()[REPORT_COLLECTION]
        by_status: dict[str, int] = {}
        for item in collection.aggregate([{'$group': {'_id': '$status', 'count': {'$sum': 1}}}]):
            by_status[str(item['_id'])] = item['count']

        by_type: dict[str, int] = {}
        for item in collection.aggregate([{'$group': {'_id': '$report_type', 'count': {'$sum': 1}}}]):
            by_type[str(item['_id'])] = item['count']

        return {
            'total': collection.count_documents({}),
            'byStatus': by_status,
            'byType': by_type,
            'pending': by_status.get('pending', 0),
        }
    except PyMongoError:
        return {'total': 0, 'byStatus': {}, 'byType': {}, 'pending': 0}


# ==========================================================================
# 复核
# ==========================================================================

#: 复核动作 → 目标状态
_REVIEW_ACTIONS = {
    'approve': 'approved',
    'reject': 'rejected',
    'duplicate': 'duplicate',
}


def review_report(
    report_no: str,
    *,
    action: str,
    reviewer: str,
    note: str = '',
    level: str = '',
) -> CitizenReport | None:
    """复核一条上报。

    ``approve`` 会把上报**转为正式事件** —— 这是民众参与真正产生作用的
    那一步。转事件时不沿用自动限流（``throttle_seconds=0``）：该上报已经
    过人工确认，不应被面向自动告警的限流窗口吞掉。

    :raises CitizenReportError: 动作非法 / 未填复核人 / 状态不允许复核
    """
    if action not in _REVIEW_ACTIONS:
        raise CitizenReportError(
            f'不支持的复核动作：{action}；可选：{"、".join(_REVIEW_ACTIONS)}'
        )
    if not (reviewer or '').strip():
        raise CitizenReportError('复核人不能为空：上报复核必须留痕')

    validated_level = ''
    if level:
        try:
            validated_level = EventLevel(level).value
        except ValueError as exc:
            raise CitizenReportError(f'不支持的事件等级：{level}') from exc

    target_status = _REVIEW_ACTIONS[action]
    clean_no = report_no.strip()
    claim_changes: dict[str, Any] = {
        'status': target_status,
        'review_note': note.strip(),
        'reviewed_by': reviewer.strip(),
        'reviewed_at': datetime.utcnow(),
        'event_id': '',
    }
    if validated_level:
        claim_changes['level'] = validated_level

    # 原子抢占 pending 状态，防止并发复核生成重复正式事件
    try:
        from pymongo import ReturnDocument

        claimed = mongo.get_db()[REPORT_COLLECTION].find_one_and_update(
            {'report_no': clean_no, 'status': 'pending'},
            {'$set': claim_changes},
            return_document=ReturnDocument.AFTER,
        )
    except PyMongoError as exc:
        raise CitizenReportError(f'复核写入失败：{exc}') from exc

    if claimed is None:
        existing = get_report(clean_no)
        if existing is None:
            return None
        raise CitizenReportError(
            f'该上报已处理（当前状态：{STATUS_LABEL.get(existing.status, existing.status)}），'
            '不可重复复核'
        )

    report = _to_report(claimed)
    if action == 'approve':
        resolved_level = validated_level or report.level or EventLevel.WARNING.value
        try:
            level_enum = EventLevel(resolved_level)
        except ValueError:
            level_enum = EventLevel.WARNING

        title = f'民众上报：{CITIZEN_REPORT_TYPES.get(report.report_type, report.report_type)}'
        description = report.description or report.location_text

        try:
            event = event_service.create_event(
                event_type=_TYPE_MAPPING.get(report.report_type, EventType.DEBRIS),
                level=level_enum,
                confidence=settings.citizen_report_confidence,
                title=title,
                description=description,
                camera_id='',
                camera_name=report.location_text,
                road_name=report.road_name,
                source_key='citizen',
                snapshot_url=report.image_url,
                throttle_seconds=0,
                latitude=report.latitude,
                longitude=report.longitude,
            )
            event_id = event.id if event else ''
        except RuntimeError:
            event_id = ''

        if event_id:
            try:
                mongo.get_db()[REPORT_COLLECTION].update_one(
                    {'report_no': clean_no}, {'$set': {'event_id': event_id}}
                )
            except PyMongoError:
                pass

    return get_report(clean_no)


def archive_report(
    report_no: str,
    *,
    operator: str,
    reason: str = '',
) -> CitizenReport | None:
    """归档一条上报（软删除）。

    **刻意不做物理删除**，四个理由都来自真实的关联：

    1. 复核通过的上报会生成正式事件，``event_id`` 存在上报记录里。删掉记录，
       事件就失去了来源 —— 以后问“这条事件哪来的”无处可查。而且事件的
       ``snapshot_url`` 直接指向上报那张照片。
    2. 照片是 ``static/uploads/`` 下的真实文件，数据库里只有 URL。删记录不删
       文件是磁盘泄漏，删文件不删记录是前端裂图，而同一张图可能已被事件引用 ——
       三件事必须一起做，风险与收益不成比例。
    3. 频率限制（`check_rate_limit`）按 ``client_key + created_at`` 统计窗口内
       条数。删记录等于抵消额度，“删了就能再报”是一条现成的绕行路径。
       归档**照常计入**，所以这里不碰限流逻辑。
    4. 上报含坐标、联系方式、照片。被静默删掉后没有任何痕迹说明“这里曾经
       有过一条上报”。归档把 ``archived_by / archived_at / archive_reason``
       一起留下，是可追溯的。

    归档是**终态**，不提供撤销：一次管理决定应当可追溯，做双向流转只会让状态
    机复杂化。确实需要恢复的，由管理员直接改库。

    已复核的上报归档后，``reviewed_by`` / ``event_id`` 都原样保留。

    :raises CitizenReportError: 未填操作人 / 已归档 / 写入失败
    """
    if not (operator or '').strip():
        raise CitizenReportError('操作人不能为空：归档必须留痕')

    report = get_report(report_no)
    if report is None:
        return None

    if report.status == ARCHIVED_STATUS:
        raise CitizenReportError('该上报已归档，不可重复操作')

    changes: dict[str, Any] = {
        'status': ARCHIVED_STATUS,
        'archived_by': operator.strip(),
        'archived_at': datetime.utcnow(),
        'archive_reason': reason.strip(),
    }

    try:
        mongo.get_db()[REPORT_COLLECTION].update_one(
            {'report_no': report_no.strip()}, {'$set': changes}
        )
    except PyMongoError as exc:
        raise CitizenReportError(f'归档写入失败：{exc}') from exc

    return get_report(report_no)


def describe() -> dict[str, Any]:
    """自描述：类型选项、状态流转与限制，供前端与说明页渲染。"""
    return {
        'reportTypes': [
            {'key': key, 'label': label, 'defaultLevel': _LEVEL_MAPPING[key].value}
            for key, label in CITIZEN_REPORT_TYPES.items()
        ],
        'statuses': STATUS_LABEL,
        'transitions': {
            'pending': list(_REVIEW_ACTIONS),
        },
        'limits': {
            'maxDescription': settings.citizen_report_max_description,
            'maxContact': settings.citizen_report_max_contact,
            'rateLimit': settings.citizen_report_rate_limit,
            'windowHours': settings.citizen_report_window_hours,
        },
    }
