"""
机器学习预测与模型管理接口（真实数据集驱动）
============================================
+----------------------------------+----------------------------------------------+
| ``GET  /ml/status``              | 两个模型的状态、数据源、架构摘要与训练进度    |
| ``GET  /ml/flow/forecast``       | 路段未来 15/30/60 分钟车流量预测（PeMS08）    |
| ``GET  /ml/flow/metrics``        | 车流量预测离线评估（PeMS08 测试集 + 基线）    |
| ``GET  /ml/accident/forecast``   | 路段未来 6 个月事故数量预测（NYPD 2015-2025） |
| ``GET  /ml/accident/metrics``    | 事故数量预测离线评估（2024–2025 测试集）      |
| ``POST /ml/train``               | 后台启动重训练（all / flow / accident）       |
| ``GET  /ml/train/status``        | 查询当前训练任务进度                          |
+----------------------------------+----------------------------------------------+
"""
from __future__ import annotations

import threading
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from app.core.observability import get_logger
from app.ml import accident_forecast, flow_forecast
from app.ml.common import ModelNotReady, load_json, torch_available

logger = get_logger(__name__)
router = APIRouter(prefix='/ml', tags=['机器学习'])

_JOB_LOCK = threading.Lock()
_JOB: dict[str, Any] = {
    'running': False,
    'target': None,
    'stage': '',
    'progress': 0.0,
    'startedAt': None,
    'finishedAt': None,
    'error': '',
}


def _job_snapshot() -> dict[str, Any]:
    with _JOB_LOCK:
        return dict(_JOB)


def _update_job(**fields: Any) -> None:
    with _JOB_LOCK:
        _JOB.update(fields)


def _run_training(target: str) -> None:
    try:
        if target == 'all':
            flow_forecast.train(
                progress=lambda msg, r: _update_job(stage=f'[车流量预测] {msg}', progress=round(r * 0.65, 3))
            )
            accident_forecast.train(
                progress=lambda msg, r: _update_job(stage=f'[事故数量预测] {msg}', progress=round(0.65 + r * 0.35, 3))
            )
        elif target == 'flow':
            flow_forecast.train(
                progress=lambda msg, r: _update_job(stage=f'[车流量预测] {msg}', progress=round(r, 3))
            )
        elif target == 'accident':
            accident_forecast.train(
                progress=lambda msg, r: _update_job(stage=f'[事故数量预测] {msg}', progress=round(r, 3))
            )
        _update_job(
            running=False,
            stage='训练完成',
            progress=1.0,
            finishedAt=datetime.utcnow().isoformat(timespec='seconds'),
            error='',
        )
    except Exception as exc:  # pragma: no cover
        logger.exception('ML 模型训练任务失败（target=%s）', target)
        _update_job(
            running=False,
            stage='训练失败',
            finishedAt=datetime.utcnow().isoformat(timespec='seconds'),
            error=str(exc),
        )


@router.get('/status', summary='ML 模型总览')
def ml_status() -> dict[str, Any]:
    return {
        'success': True,
        'torchAvailable': torch_available(),
        'models': {
            'flow': flow_forecast.get_service().describe(),
            'accident': accident_forecast.get_service().describe(),
        },
        'thresholds': flow_forecast.thresholds(),
        'training': _job_snapshot(),
    }


@router.get('/flow/forecast', summary='路段短时车流量预测')
def flow_forecast_endpoint(
    road_ids: str | None = Query(
        None,
        alias='roadIds',
        description='逗号分隔的路段编号（如 R001,R002）；留空返回全部路段',
    ),
) -> dict[str, Any]:
    ids = [item.strip() for item in road_ids.split(',') if item.strip()] if road_ids else None
    try:
        items = flow_forecast.get_service().forecast(road_ids=ids)
    except ModelNotReady as exc:
        raise HTTPException(status_code=503, detail=exc.to_dict()) from exc

    return {
        'success': True,
        'generatedAt': datetime.utcnow().isoformat(timespec='seconds'),
        'thresholds': flow_forecast.thresholds(),
        'count': len(items),
        'items': items,
    }


@router.get('/flow/metrics', summary='车流量预测评估指标')
def flow_metrics() -> dict[str, Any]:
    data = load_json(flow_forecast.METRICS_PATH)
    if data is None:
        raise HTTPException(
            status_code=503,
            detail=ModelNotReady('车流量预测模型尚未训练').to_dict(),
        )
    return {'success': True, **data}


@router.get('/accident/forecast', summary='路段未来事故数量预测')
def accident_forecast_endpoint(
    road_ids: str | None = Query(
        None,
        alias='roadIds',
        description='逗号分隔的路段编号（如 R001,R002）；留空返回全部路段',
    ),
) -> dict[str, Any]:
    ids = [item.strip() for item in road_ids.split(',') if item.strip()] if road_ids else None
    try:
        items = accident_forecast.get_service().forecast(road_ids=ids)
    except ModelNotReady as exc:
        raise HTTPException(status_code=503, detail=exc.to_dict()) from exc

    return {
        'success': True,
        'generatedAt': datetime.utcnow().isoformat(timespec='seconds'),
        'count': len(items),
        'items': items,
    }


@router.get('/accident/metrics', summary='路段事故数量预测评估指标')
def accident_metrics() -> dict[str, Any]:
    data = load_json(accident_forecast.METRICS_PATH)
    if data is None:
        raise HTTPException(
            status_code=503,
            detail=ModelNotReady('路段事故预测模型尚未训练').to_dict(),
        )
    return {'success': True, **data}


@router.post('/train', summary='启动模型重训练')
def trigger_train(
    target: str = Query('all', description='训练目标：all / flow / accident'),
) -> dict[str, Any]:
    if target not in ('all', 'flow', 'accident'):
        raise HTTPException(
            status_code=400,
            detail={'success': False, 'error': f'无效目标：{target}', 'hint': '可选：all、flow、accident'},
        )
    if not torch_available():
        raise HTTPException(
            status_code=503,
            detail=ModelNotReady('未安装 PyTorch，无法训练模型', hint='pip install torch').to_dict(),
        )

    with _JOB_LOCK:
        if _JOB['running']:
            return {'success': True, 'started': False, 'message': '已有训练任务正在运行', 'training': dict(_JOB)}
        _JOB.update({
            'running': True,
            'target': target,
            'stage': '准备启动训练…',
            'progress': 0.0,
            'startedAt': datetime.utcnow().isoformat(timespec='seconds'),
            'finishedAt': None,
            'error': '',
        })
        snapshot = dict(_JOB)

    thread = threading.Thread(target=_run_training, args=(target,), daemon=True, name='ml-trainer')
    thread.start()
    return {'success': True, 'started': True, 'message': '训练任务已在后台启动', 'training': snapshot}


@router.get('/train/status', summary='查询训练任务进度')
def train_status() -> dict[str, Any]:
    return {'success': True, 'training': _job_snapshot()}
