"""
警员管理接口
============
+------------------------------+------------------------------------------+
| ``GET    /officers``         | 列表（支持状态 / 单位 / 关键词筛选）        |
| ``GET    /officers/stats``   | 勤务概览                                  |
| ``GET    /officers/{id}``    | 详情（``id`` 为**警号**）                  |
| ``POST   /officers``         | 新增                                      |
| ``POST   /officers/seed``    | 导入示例警员（便于演示）                    |
| ``PUT    /officers/{id}``    | 部分更新                                  |
| ``PUT    /officers/{id}/location`` | 实时位置上报                        |
| ``DELETE /officers/{id}``    | 删除                                      |
+------------------------------+------------------------------------------+

注意：``/stats`` 与 ``/seed`` 必须注册在 ``/{officer_id}`` **之前**，
否则会被后者当作警号匹配掉（FastAPI 按声明顺序匹配路由）。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query

from app.models.schemas import (
    Officer,
    OfficerCreate,
    OfficerListResponse,
    OfficerLocationUpdate,
    OfficerStats,
    OfficerUpdate,
)
from app.realtime import ws_manager
from app.services import officer_service
from app.services.officer_service import (
    OfficerConflictError,
    OfficerError,
    OfficerUnavailableError,
)

router = APIRouter(prefix='/officers', tags=['警员'])


def _bad_request(exc: OfficerError) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={'success': False, 'error': str(exc)},
    )


def _service_unavailable(exc: OfficerError) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={
            'success': False,
            'error': str(exc),
            'hint': '请确认 MongoDB 已启动（警员档案需要持久化）',
        },
    )


def _broadcast_officer(officer: Officer) -> None:
    """推送警员位置与状态快照。

    位置与勤务状态都在同一个频道更新：仪表盘的在岗人数和地图上的
    警员颜色都依赖状态变化，分成两个频道会让页面漏刷新。
    """
    ws_manager.broadcast_threadsafe(
        'officer:update',
        {
            'officerId': officer.officer_id,
            'name': officer.name,
            'unit': officer.unit,
            'status': officer.status.value,
            'latitude': officer.latitude,
            'longitude': officer.longitude,
            'accuracy': officer.location_accuracy,
            'source': officer.location_source,
            'lastSeen': officer.last_seen.isoformat() if officer.last_seen else None,
        },
    )


@router.get('', response_model=OfficerListResponse, summary='警员列表')
def list_officers(
    status: str | None = Query(None, description='on_duty / busy / off_duty / leave'),
    unit: str = Query('', description='按单位筛选'),
    keyword: str = Query('', description='按警号或姓名模糊匹配'),
    limit: int = Query(200, ge=1, le=500),
    skip: int = Query(0, ge=0),
) -> OfficerListResponse:
    try:
        return officer_service.list_officers(
            status=status, unit=unit, keyword=keyword, limit=limit, skip=skip
        )
    except OfficerError as exc:
        raise _service_unavailable(exc) from exc


@router.get('/stats', response_model=OfficerStats, summary='勤务概览')
def officer_stats() -> OfficerStats:
    """在岗 / 出警中 / 下班 / 请假的人数与单位分布。"""
    try:
        return officer_service.stats()
    except OfficerError as exc:
        raise _service_unavailable(exc) from exc


@router.post('/seed', summary='导入示例警员')
def seed_officers(
    reset: bool = Query(False, description='是否先清空现有警员数据'),
) -> dict[str, Any]:
    """导入 12 名示例警员（河南各大队，状态与专长各异），便于演示派警。

    幂等：已存在的警号会跳过。``reset=true`` 时先清空。
    """
    try:
        created = officer_service.seed_officers(reset=reset)
    except OfficerError as exc:
        raise _service_unavailable(exc) from exc

    return {
        'success': True,
        'created': created,
        'message': f'已导入 {created} 名示例警员' if created else '示例警员已存在，未重复导入',
    }


@router.put(
    '/{officer_id}/location',
    response_model=Officer,
    summary='更新警员实时位置',
)
def update_officer_location(
    officer_id: str, payload: OfficerLocationUpdate
) -> Officer:
    """写入当前坐标并广播 ``officer:update``。

    位置与档案分开更新：设备可以高频上报，而姓名、单位等档案不应随之抖动。
    """
    try:
        officer = officer_service.update_location(officer_id, payload)
    except OfficerUnavailableError as exc:
        raise _service_unavailable(exc) from exc
    except OfficerError as exc:
        raise _bad_request(exc) from exc

    if officer is None:
        raise HTTPException(
            status_code=404,
            detail={'success': False, 'error': f'警员不存在：{officer_id}'},
        )

    _broadcast_officer(officer)
    return officer


@router.post('', response_model=Officer, summary='新增警员', status_code=201)
def create_officer(payload: OfficerCreate) -> Officer:
    try:
        return officer_service.create_officer(payload)
    except OfficerConflictError as exc:
        raise HTTPException(status_code=409, detail={'success': False, 'error': str(exc)}) from exc
    except OfficerUnavailableError as exc:
        raise _service_unavailable(exc) from exc
    except OfficerError as exc:
        raise _bad_request(exc) from exc


@router.get('/{officer_id}', response_model=Officer, summary='警员详情')
def get_officer(officer_id: str) -> Officer:
    """``officer_id`` 为**警号**（业务主键），非数据库 ``_id``。"""
    try:
        officer = officer_service.get_officer(officer_id)
    except OfficerError as exc:
        raise _service_unavailable(exc) from exc

    if officer is None:
        raise HTTPException(
            status_code=404,
            detail={'success': False, 'error': f'警员不存在：{officer_id}'},
        )
    return officer


@router.put('/{officer_id}', response_model=Officer, summary='更新警员')
def update_officer(officer_id: str, payload: OfficerUpdate) -> Officer:
    try:
        officer = officer_service.update_officer(officer_id, payload)
    except OfficerUnavailableError as exc:
        raise _service_unavailable(exc) from exc
    except OfficerError as exc:
        raise _bad_request(exc) from exc

    if officer is None:
        raise HTTPException(
            status_code=404,
            detail={'success': False, 'error': f'警员不存在：{officer_id}'},
        )

    # 普通编辑同样推送：状态、单位、坐标变化都会影响实时统计与地图图层。
    _broadcast_officer(officer)
    return officer


@router.delete('/{officer_id}', summary='删除警员')
def delete_officer(officer_id: str) -> dict[str, Any]:
    """物理删除。历史处置记录保留在 ``incidents`` 中（已冗余姓名与警号），
    因此删除警员不会影响既往警情的可读性。"""
    try:
        deleted = officer_service.delete_officer(officer_id)
    except OfficerError as exc:
        raise _service_unavailable(exc) from exc

    if not deleted:
        raise HTTPException(
            status_code=404,
            detail={'success': False, 'error': f'警员不存在：{officer_id}'},
        )
    return {'success': True, 'message': f'已删除警员 {officer_id}'}
