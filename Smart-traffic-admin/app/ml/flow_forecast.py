"""
路段短时交通流预测（PeMS08 真实高速数据驱动）
============================================

任务定义
--------
以 5 分钟为一个时间步。给定路段过去 2 小时（24 步）的观测
``[饱和度 V/C, 速度比 v/v_free]``，预测未来 1 小时（12 步）的饱和度，
并按阈值映射为拥堵等级（畅通 / 轻度 / 中度 / 严重）。

模型：GRU 编码器 + 历史均值先验（残差学习）
------------------------------------------
::

    历史序列 (24×2) ──► GRU(48) ──► h ─┐
    日历/路段特征 (7) ──────────────────┼──► MLP ──► Δ (12) ──┐
    历史均值先验 HA (12) ───────────────┘                      ├──► ŷ = HA + Δ
                         └─────────────────────────────────────┘

真实数据集：Caltrans PeMS08
---------------------------
- 来源：加州交通局性能监测系统（San Bernardino District 8 高速线圈）
- 跨度：2016-07-01 至 2016-08-31，共 62 天 × 288 步/天 = **17,856 步**（5 分钟粒度）
- 规模：170 个真实高速检测器 × 3 通道 ``[车流量, 占有率, 平均车速]``
- 归一化（仅使用训练集统计，杜绝数据泄露）：
  - 饱和度 ``V/C = flow / P95(flow_train)``
  - 速度比 ``v/v_free = speed / P95(speed_train)``
- 时间顺序切分：前 42 天训练、随后 10 天验证（早停）、最后 10 天测试。
- 13 条上海路段分别映射到 13 个高活跃真实 PeMS08 检测器，在线推理时按当前
  星期/时刻从测试段真实序列回放历史窗口，并叠加路网实时拥堵校正。
- 若本机未放置 ``dataset/PEMS08/pems08.npz``，自动降级至物理合成生成器。
"""
from __future__ import annotations

import math
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import numpy as np

from app.ml.common import (
    MODEL_DIR,
    ModelNotReady,
    load_json,
    regression_metrics,
    save_json,
    set_seed,
    stable_seed,
    torch_available,
)

# ==========================================================================
# 常量
# ==========================================================================

STEP_MINUTES = 5
STEPS_PER_DAY = 24 * 60 // STEP_MINUTES          # 288
HISTORY_STEPS = 24                               # 2 小时
HORIZON_STEPS = 12                               # 1 小时
REPORT_HORIZONS = (3, 6, 12)                     # 15 / 30 / 60 分钟
STATIC_DIM = 7

# BPR 速度-饱和度关系（合成降级与预测车速换算用）
BPR_ALPHA = 0.8
BPR_BETA = 4.0

# 饱和度 → 拥堵等级（上界，不含）
LEVEL_BOUNDS: tuple[tuple[float, str], ...] = (
    (0.60, 'normal'),
    (0.80, 'light'),
    (1.00, 'moderate'),
)
LEVEL_LABELS = {'normal': '畅通', 'light': '轻度拥堵', 'moderate': '中度拥堵', 'heavy': '严重拥堵'}
LEVEL_FLOOR = {'light': 0.68, 'moderate': 0.88, 'heavy': 1.08}

CHECKPOINT_PATH = MODEL_DIR / 'flow_forecaster.pt'
METRICS_PATH = MODEL_DIR / 'flow_forecaster_metrics.json'
REPLAY_PATH = MODEL_DIR / 'pems08_replay.npz'

# PeMS08 真实起始时间：2016-07-01 00:00（周五）
PEMS08_START = datetime(2016, 7, 1, 0, 0)
SYNTHETIC_START = datetime(2026, 10, 5, 0, 0)


def find_pems08_path() -> Path | None:
    """定位本地 PeMS08 数据集文件。"""
    env = os.environ.get('PEMS08_PATH', '').strip()
    candidates = [
        Path(env) if env else None,
        Path(__file__).resolve().parents[4] / 'dataset' / 'PEMS08' / 'pems08.npz',
        Path(__file__).resolve().parents[3] / 'dataset' / 'PEMS08' / 'pems08.npz',
        Path(__file__).resolve().parents[2] / 'data' / 'PEMS08' / 'pems08.npz',
    ]
    for path in candidates:
        if path is not None and path.is_file():
            return path
    return None


def level_of(vc: float) -> str:
    for bound, name in LEVEL_BOUNDS:
        if vc < bound:
            return name
    return 'heavy'


def speed_ratio_of(vc: np.ndarray | float) -> np.ndarray | float:
    x = np.clip(vc, 0.0, None)
    return 1.0 / (1.0 + BPR_ALPHA * np.power(x, BPR_BETA))


# ==========================================================================
# PeMS08 真实数据加载
# ==========================================================================


def _load_pems08(
    path: Path,
    num_segments: int,
    extra_sensors: int = 35,
) -> dict[str, Any]:
    """加载 PeMS08 并按时间切分与归一化（42 天训练 / 10 天验证 / 10 天测试）。"""
    with np.load(path) as npz:
        raw = np.asarray(npz['data'], dtype=np.float64)  # (17856, 170, 3)

    total_steps, total_sensors, _ = raw.shape
    days = total_steps // STEPS_PER_DAY
    train_days = int(days * 0.68)       # 42 天
    val_days = int(days * 0.16)         # 10 天
    test_days = days - train_days - val_days  # 10 天
    train_end = train_days * STEPS_PER_DAY

    # 选出流量活跃、无大段缺失的传感器
    flow_train = raw[:train_end, :, 0]
    speed_train = raw[:train_end, :, 2]
    p95_flow = np.percentile(flow_train, 95, axis=0)
    nonzero_ratio = np.mean(flow_train > 5.0, axis=0)
    std_flow = np.std(flow_train, axis=0)

    valid = np.where((p95_flow > 120.0) & (nonzero_ratio > 0.90) & (std_flow > 30.0))[0]
    # 按方差降序选出最具代表性的传感器，均匀抽取 num_segments + extra_sensors 个
    ranked = valid[np.argsort(-std_flow[valid])]
    want = min(len(ranked), num_segments + extra_sensors)
    picked = ranked[:want]

    # 仅用训练集 P95 归一化，防止测试集信息泄露
    cap = np.maximum(np.percentile(flow_train[:, picked], 95, axis=0), 1.0)
    v_free = np.maximum(np.percentile(speed_train[:, picked], 95, axis=0), 10.0)

    vc = np.clip(raw[:, picked, 0] / cap[None, :], 0.0, 1.8).astype(np.float32)
    sr = np.clip(raw[:, picked, 2] / v_free[None, :], 0.05, 1.0).astype(np.float32)

    times = np.array(
        [PEMS08_START + timedelta(minutes=STEP_MINUTES * i) for i in range(total_steps)],
        dtype=object,
    )
    minutes = np.array([t.hour * 60 + t.minute for t in times], dtype=np.float64)
    weekend = np.array([t.weekday() >= 5 for t in times])

    return {
        'vc': vc,                    # (T, S)
        'speed_ratio': sr,           # (T, S)
        'times': times,
        'minutes': minutes,
        'weekend': weekend,
        'sensor_ids': [int(s) for s in picked],
        'total_sensors': int(total_sensors),
        'days': days,
        'train_days': train_days,
        'val_days': val_days,
        'test_days': test_days,
    }


# ==========================================================================
# 合成降级生成器（无 PeMS08 文件时兜底）
# ==========================================================================


@dataclass(frozen=True)
class SegmentProfile:
    road_id: str
    name: str
    lanes: int
    speed_limit: int
    am_peak: float
    pm_peak: float
    am_amp: float
    pm_amp: float
    base: float
    midday_amp: float
    weekend_scale: float
    lane_factor: float
    incident_rate: float


def profile_for(road_id: str, name: str = '', lanes: int = 4, speed_limit: int = 60) -> SegmentProfile:
    rng = np.random.default_rng(stable_seed('profile', road_id))
    return SegmentProfile(
        road_id=road_id,
        name=name or road_id,
        lanes=lanes,
        speed_limit=speed_limit,
        am_peak=8 * 60 + rng.normal(0, 18),
        pm_peak=17.75 * 60 + rng.normal(0, 22),
        am_amp=rng.uniform(0.50, 0.80),
        pm_amp=rng.uniform(0.45, 0.75),
        base=rng.uniform(0.28, 0.40),
        midday_amp=rng.uniform(0.12, 0.26),
        weekend_scale=rng.uniform(0.75, 1.05),
        lane_factor=1.0 + (6 - lanes) * 0.05,
        incident_rate=rng.uniform(0.35, 0.85),
    )


def _gauss(t: np.ndarray, mu: float, sigma: float) -> np.ndarray:
    return np.exp(-0.5 * ((t - mu) / sigma) ** 2)


def _daylight(t: np.ndarray) -> np.ndarray:
    rise = 1.0 / (1.0 + np.exp(-(t - 390) / 35))
    fall = 1.0 / (1.0 + np.exp((t - 1350) / 45))
    return rise * fall


def simulate(profile: SegmentProfile, start: datetime, steps: int, seed: int) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(seed)
    times = [start + timedelta(minutes=STEP_MINUTES * i) for i in range(steps)]
    minutes = np.array([t.hour * 60 + t.minute for t in times], dtype=np.float64)
    weekend = np.array([t.weekday() >= 5 for t in times])
    day_index = np.array([(t.date() - start.date()).days for t in times])

    day = _daylight(minutes)
    weekday_curve = (
        profile.base * day
        + profile.am_amp * _gauss(minutes, profile.am_peak, 50)
        + profile.pm_amp * _gauss(minutes, profile.pm_peak, 65)
        + profile.midday_amp * _gauss(minutes, 780, 120)
    )
    weekend_curve = (
        profile.base * 1.05 * _daylight(minutes - 60)
        + 0.50 * profile.weekend_scale * _gauss(minutes, 690, 150)
        + 0.42 * profile.weekend_scale * _gauss(minutes, 1020, 140)
    )
    base = np.maximum(np.where(weekend, weekend_curve, weekday_curve), 0.05) * profile.lane_factor
    day_mult = np.exp(rng.normal(0, 0.06, size=int(day_index.max()) + 1))
    demand = base * day_mult[day_index]

    noise = np.zeros(steps)
    for i in range(1, steps):
        noise[i] = 0.85 * noise[i - 1] + rng.normal(0, 0.035)
    demand = demand * (1.0 + noise)

    capacity = np.ones(steps)
    p_start = profile.incident_rate / STEPS_PER_DAY
    i = 0
    while i < steps:
        if rng.random() < p_start:
            duration = int(rng.integers(3, 13))
            severity = rng.uniform(0.25, 0.60)
            for k in range(duration):
                if i + k >= steps:
                    break
                capacity[i + k] = min(capacity[i + k], 1.0 - severity * math.sin(math.pi * (k + 0.5) / duration))
            i += duration
        else:
            i += 1

    vc = np.clip(demand / capacity, 0.0, 1.8)
    sr = np.clip(speed_ratio_of(vc) + rng.normal(0, 0.02, size=steps), 0.05, 1.0)
    return {
        'vc': vc.astype(np.float32),
        'speed_ratio': sr.astype(np.float32),
        'minutes': minutes,
        'weekend': weekend,
        'times': np.array(times, dtype=object),
    }


# ==========================================================================
# 特征与模型
# ==========================================================================


def static_features(t: datetime, lanes: int, speed_limit: int) -> np.ndarray:
    tod = (t.hour * 60 + t.minute) / (24 * 60) * 2 * math.pi
    dow = t.weekday() / 7 * 2 * math.pi
    return np.array([
        math.sin(tod), math.cos(tod),
        math.sin(dow), math.cos(dow),
        1.0 if t.weekday() >= 5 else 0.0,
        lanes / 8.0,
        speed_limit / 120.0,
    ], dtype=np.float32)


def ha_prior(ha: np.ndarray, seg_index: int, t_last: datetime) -> np.ndarray:
    out = np.empty(HORIZON_STEPS, dtype=np.float32)
    for k in range(HORIZON_STEPS):
        t = t_last + timedelta(minutes=STEP_MINUTES * (k + 1))
        slot = (t.hour * 60 + t.minute) // STEP_MINUTES
        out[k] = ha[seg_index, 1 if t.weekday() >= 5 else 0, slot]
    return out


def _build_samples(
    vc: np.ndarray,
    sr: np.ndarray,
    times: np.ndarray,
    seg_index: int,
    lanes: int,
    speed_limit: int,
    ha: np.ndarray,
    indices: range,
) -> tuple[np.ndarray, ...]:
    seqs, statics, priors, targets = [], [], [], []
    for t in indices:
        seqs.append(np.stack([vc[t - HISTORY_STEPS + 1 : t + 1], sr[t - HISTORY_STEPS + 1 : t + 1]], axis=-1))
        statics.append(static_features(times[t], lanes, speed_limit))
        priors.append(ha_prior(ha, seg_index, times[t]))
        targets.append(vc[t + 1 : t + 1 + HORIZON_STEPS])
    return (
        np.asarray(seqs, dtype=np.float32),
        np.asarray(statics, dtype=np.float32),
        np.asarray(priors, dtype=np.float32),
        np.asarray(targets, dtype=np.float32),
    )


def _build_model(hidden: int = 48):
    import torch
    from torch import nn

    class FlowForecaster(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.gru = nn.GRU(input_size=2, hidden_size=hidden, batch_first=True)
            self.head = nn.Sequential(
                nn.Linear(hidden + STATIC_DIM + HORIZON_STEPS, 64),
                nn.ReLU(),
                nn.Linear(64, HORIZON_STEPS),
            )

        def forward(self, seq: torch.Tensor, static: torch.Tensor, prior: torch.Tensor) -> torch.Tensor:
            _, h = self.gru(seq)
            z = torch.cat([h[-1], static, prior], dim=1)
            return prior + self.head(z)

    return FlowForecaster()


def _segments() -> list[SegmentProfile]:
    from app.services import road_network

    return [
        profile_for(seg.id, seg.name, seg.lanes, seg.speed_limit)
        for seg in road_network.list_segments()
    ]


# ==========================================================================
# 训练
# ==========================================================================


def train(
    epochs: int = 16,
    hidden: int = 48,
    seed: int = 2026,
    progress: Callable[[str, float], None] | None = None,
) -> dict[str, Any]:
    """优先使用真实 PeMS08 数据集训练；若本地缺失则降级为合成数据。"""
    if not torch_available():
        raise ModelNotReady('未安装 PyTorch', hint='pip install torch（安装 ultralytics 时会自动带上）')

    import torch

    report = progress or (lambda message, ratio: None)
    set_seed(seed)
    started = time.time()

    profiles = _segments()
    pems_path = find_pems08_path()

    if pems_path is not None:
        report(f'加载真实数据集 PeMS08 ({pems_path.name})', 0.02)
        ds = _load_pems08(pems_path, num_segments=len(profiles), extra_sensors=35)
        vc_mat, sr_mat = ds['vc'], ds['speed_ratio']
        times, minutes, weekend = ds['times'], ds['minutes'], ds['weekend']
        total_steps, n_sensors = vc_mat.shape
        days, train_days, val_days, test_days = ds['days'], ds['train_days'], ds['val_days'], ds['test_days']
        sensor_ids = ds['sensor_ids']
        data_source = 'pems08'
        data_desc = (
            f'Caltrans PeMS08 真实高速线圈数据（5 分钟粒度，{n_sensors}/{ds["total_sensors"]} 活跃检测器，'
            f'2016-07-01 至 2016-08-31 共 {days} 天）'
        )
        lanes_list = [profiles[i % len(profiles)].lanes for i in range(n_sensors)]
        limit_list = [profiles[i % len(profiles)].speed_limit for i in range(n_sensors)]
    else:
        report('未找到 PeMS08，降级为物理合成数据', 0.02)
        days, train_days, val_days, test_days = 35, 25, 5, 5
        total_steps = days * STEPS_PER_DAY + HORIZON_STEPS
        all_sim = [simulate(p, SYNTHETIC_START, total_steps, stable_seed('train', p.road_id, seed)) for p in profiles]
        vc_mat = np.stack([s['vc'] for s in all_sim], axis=1)
        sr_mat = np.stack([s['speed_ratio'] for s in all_sim], axis=1)
        times, minutes, weekend = all_sim[0]['times'], all_sim[0]['minutes'], all_sim[0]['weekend']
        n_sensors = len(profiles)
        sensor_ids = list(range(n_sensors))
        data_source = 'synthetic'
        data_desc = '日周期需求 + AR(1) 扰动 + 泊松突发事件 + BPR 速度模型（降级合成数据）'
        lanes_list = [p.lanes for p in profiles]
        limit_list = [p.speed_limit for p in profiles]

    # 历史均值表：严格只在训练段计算
    ha = np.zeros((n_sensors, 2, STEPS_PER_DAY), dtype=np.float32)
    train_end = train_days * STEPS_PER_DAY
    slots_train = (minutes[:train_end] // STEP_MINUTES).astype(int)
    wk_train = weekend[:train_end]
    for s_idx in range(n_sensors):
        vc_tr = vc_mat[:train_end, s_idx]
        for day_type in (0, 1):
            mask = wk_train == bool(day_type)
            sums = np.bincount(slots_train[mask], weights=vc_tr[mask], minlength=STEPS_PER_DAY)
            counts = np.bincount(slots_train[mask], minlength=STEPS_PER_DAY)
            ha[s_idx, day_type] = sums / np.maximum(counts, 1)

    def split_indices(day_from: int, day_to: int, stride: int) -> range:
        lo = max(day_from * STEPS_PER_DAY, HISTORY_STEPS - 1)
        hi = min(day_to * STEPS_PER_DAY, total_steps - HORIZON_STEPS - 1)
        return range(lo, hi, stride)

    report('构建时间顺序训练/验证/测试样本', 0.08)
    tr_stride = 4 if n_sensors > 20 else 2
    ev_stride = 4 if n_sensors > 20 else 3
    parts: dict[str, list[tuple[np.ndarray, ...]]] = {'train': [], 'val': [], 'test': []}
    for s_idx in range(n_sensors):
        parts['train'].append(_build_samples(
            vc_mat[:, s_idx], sr_mat[:, s_idx], times, s_idx,
            lanes_list[s_idx], limit_list[s_idx], ha, split_indices(0, train_days, tr_stride),
        ))
        parts['val'].append(_build_samples(
            vc_mat[:, s_idx], sr_mat[:, s_idx], times, s_idx,
            lanes_list[s_idx], limit_list[s_idx], ha, split_indices(train_days, train_days + val_days, ev_stride),
        ))
        parts['test'].append(_build_samples(
            vc_mat[:, s_idx], sr_mat[:, s_idx], times, s_idx,
            lanes_list[s_idx], limit_list[s_idx], ha, split_indices(train_days + val_days, days, ev_stride),
        ))

    def stack(name: str) -> tuple[np.ndarray, ...]:
        return tuple(np.concatenate([p[i] for p in parts[name]]) for i in range(4))

    train_set, val_set, test_set = stack('train'), stack('val'), stack('test')

    model = _build_model(hidden)
    optimizer = torch.optim.Adam(model.parameters(), lr=2e-3)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=epochs)
    loss_fn = torch.nn.SmoothL1Loss(beta=0.05)

    tensors = [torch.from_numpy(a) for a in train_set]
    val_tensors = [torch.from_numpy(a) for a in val_set]
    n = len(tensors[0])
    batch = 512

    best_state, best_val = None, float('inf')
    history: list[dict[str, float]] = []

    for epoch in range(epochs):
        model.train()
        perm = torch.randperm(n)
        running = 0.0
        for start in range(0, n, batch):
            idx = perm[start : start + batch]
            pred = model(tensors[0][idx], tensors[1][idx], tensors[2][idx])
            loss = loss_fn(pred, tensors[3][idx])
            optimizer.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
            running += float(loss.detach()) * len(idx)
        scheduler.step()

        model.eval()
        with torch.no_grad():
            val_pred = model(*val_tensors[:3]).numpy()
        val_mae = float(np.mean(np.abs(val_pred - val_set[3])))
        history.append({'epoch': epoch + 1, 'trainLoss': round(running / n, 6), 'valMae': round(val_mae, 5)})
        if val_mae < best_val:
            best_val = val_mae
            best_state = {k: v.detach().clone() for k, v in model.state_dict().items()}
        report(f'训练 epoch {epoch + 1}/{epochs}，验证 MAE={val_mae:.4f}', 0.12 + 0.78 * (epoch + 1) / epochs)

    assert best_state is not None
    model.load_state_dict(best_state)
    model.eval()

    report('测试集评估（对比基线）', 0.93)
    seq, static, prior, target = test_set
    with torch.no_grad():
        gru_pred = model(torch.from_numpy(seq), torch.from_numpy(static), torch.from_numpy(prior)).numpy()
    persistence = np.repeat(seq[:, -1:, 0], HORIZON_STEPS, axis=1)
    ha_pred = prior

    methods = {'gru': gru_pred, 'persistence': persistence, 'historicalAverage': ha_pred}
    method_labels = {'gru': 'GRU + HA 残差（本文）', 'persistence': '持续性基线', 'historicalAverage': '历史均值基线'}

    horizons = []
    for step in REPORT_HORIZONS:
        row: dict[str, Any] = {'minutes': step * STEP_MINUTES}
        for key, pred in methods.items():
            m = regression_metrics(target[:, step - 1], pred[:, step - 1])
            m['levelAccuracy'] = round(float(np.mean(
                [level_of(a) == level_of(b) for a, b in zip(target[:, step - 1], pred[:, step - 1])]
            )), 4)
            row[key] = m
        horizons.append(row)

    overall = {key: regression_metrics(target, pred) for key, pred in methods.items()}
    gain = {
        'vsPersistence': round((1 - overall['gru']['mae'] / overall['persistence']['mae']) * 100, 2),
        'vsHistoricalAverage': round((1 - overall['gru']['mae'] / overall['historicalAverage']['mae']) * 100, 2),
    }

    params = sum(p.numel() for p in model.parameters())
    trained_at = datetime.now().isoformat(timespec='seconds')
    road_ids = [p.road_id for p in profiles]
    mapped_sensors = {rid: sensor_ids[i] for i, rid in enumerate(road_ids)}

    metrics = {
        'model': 'flow_forecaster',
        'title': '路段短时交通流预测',
        'trainedAt': trained_at,
        'durationSeconds': round(time.time() - started, 1),
        'architecture': f'GRU({hidden}) + MLP(64) 残差于历史均值先验',
        'parameters': int(params),
        'task': {
            'stepMinutes': STEP_MINUTES,
            'historySteps': HISTORY_STEPS,
            'horizonSteps': HORIZON_STEPS,
            'target': '路段饱和度 V/C',
        },
        'data': {
            'source': data_source,
            'description': data_desc,
            'segments': n_sensors,
            'days': days,
            'split': {'train': train_days, 'val': val_days, 'test': test_days},
            'samples': {'train': int(n), 'val': int(len(val_set[0])), 'test': int(len(target))},
            'sensorMapping': mapped_sensors,
        },
        'methods': method_labels,
        'overall': overall,
        'horizons': horizons,
        'improvement': gain,
        'trainingCurve': history,
    }

    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    # 仅保留前 len(profiles) 个传感器的 HA 表（对应 13 条路段）
    torch.save(
        {
            'state_dict': best_state,
            'hidden': hidden,
            'ha': ha[: len(profiles)],
            'road_ids': road_ids,
            'sensor_ids': sensor_ids[: len(profiles)],
            'data_source': data_source,
            'trained_at': trained_at,
        },
        CHECKPOINT_PATH,
    )

    # 保存 13 条路段对应的真实测试段回放窗口（约 150 KB），供在线实时推理使用
    if data_source == 'pems08':
        test_start = (train_days + val_days) * STEPS_PER_DAY
        test_slice = slice(test_start, total_steps)
        np.savez_compressed(
            REPLAY_PATH,
            vc=vc_mat[test_slice, : len(profiles)].astype(np.float16),
            speed_ratio=sr_mat[test_slice, : len(profiles)].astype(np.float16),
            weekend=weekend[test_slice].astype(np.uint8),
            slots=(minutes[test_slice] // STEP_MINUTES).astype(np.int16),
            road_ids=np.array(road_ids),
            sensor_ids=np.array(sensor_ids[: len(profiles)], dtype=np.int32),
        )

    save_json(METRICS_PATH, metrics)
    get_service().reload()
    report('完成', 1.0)
    return metrics


# ==========================================================================
# 在线推理
# ==========================================================================


class FlowForecastService:
    """懒加载的预测服务（进程内单例）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._model = None
        self._ha: np.ndarray | None = None
        self._road_index: dict[str, int] = {}
        self._sensor_ids: list[int] = []
        self._data_source = 'pems08'
        self._replay: dict[str, np.ndarray] | None = None

    def reload(self) -> None:
        with self._lock:
            self._model = None
            self._replay = None

    def _ensure_loaded(self) -> None:
        if self._model is not None:
            return
        with self._lock:
            if self._model is not None:
                return
            if not torch_available():
                raise ModelNotReady('未安装 PyTorch，流量预测不可用', hint='pip install torch')
            if not CHECKPOINT_PATH.exists():
                raise ModelNotReady('流量预测模型尚未训练')

            import torch

            ckpt = torch.load(CHECKPOINT_PATH, map_location='cpu', weights_only=False)
            model = _build_model(int(ckpt.get('hidden', 48)))
            model.load_state_dict(ckpt['state_dict'])
            model.eval()
            self._ha = np.asarray(ckpt['ha'], dtype=np.float32)
            self._road_index = {rid: i for i, rid in enumerate(ckpt['road_ids'])}
            self._sensor_ids = [int(s) for s in ckpt.get('sensor_ids', [])]
            self._data_source = str(ckpt.get('data_source', 'synthetic'))
            if REPLAY_PATH.exists():
                with np.load(REPLAY_PATH) as rp:
                    self._replay = {k: rp[k] for k in rp.files}
            self._model = model

    @staticmethod
    def _now_floor(now: datetime | None) -> datetime:
        now = now or datetime.now()
        return now.replace(second=0, microsecond=0, minute=now.minute - now.minute % STEP_MINUTES)

    def _history(
        self,
        segment: Any,
        seg_idx: int,
        now: datetime,
    ) -> tuple[np.ndarray, np.ndarray, list[datetime], bool, str]:
        """优先从 PeMS08 真实测试段按当前星期/时刻截取 2 小时历史窗口。"""
        times = [now - timedelta(minutes=STEP_MINUTES * (HISTORY_STEPS - 1 - i)) for i in range(HISTORY_STEPS)]

        if self._replay is not None and seg_idx < self._replay['vc'].shape[1]:
            slots = self._replay['slots']
            wk = self._replay['weekend']
            target_slot = (now.hour * 60 + now.minute) // STEP_MINUTES
            target_wk = 1 if now.weekday() >= 5 else 0
            candidates = np.where((slots == target_slot) & (wk == target_wk))[0]
            candidates = candidates[candidates >= HISTORY_STEPS - 1]
            if not len(candidates):
                candidates = np.where(slots == target_slot)[0]
                candidates = candidates[candidates >= HISTORY_STEPS - 1]
            end_idx = int(candidates[-1]) if len(candidates) else len(slots) - 1
            sl = slice(end_idx - HISTORY_STEPS + 1, end_idx + 1)
            vc = self._replay['vc'][sl, seg_idx].astype(np.float32).copy()
            sr = self._replay['speed_ratio'][sl, seg_idx].astype(np.float32).copy()
            source_tag = 'pems08'
        else:
            profile = profile_for(segment.id, segment.name, segment.lanes, segment.speed_limit)
            start = datetime.combine(now.date() - timedelta(days=1), datetime.min.time())
            steps = int((now - start).total_seconds() // (STEP_MINUTES * 60)) + 1
            sim = simulate(profile, start, steps, stable_seed('live', segment.id, start.date().isoformat()))
            vc = sim['vc'][-HISTORY_STEPS:].copy()
            sr = sim['speed_ratio'][-HISTORY_STEPS:].copy()
            source_tag = 'digital_twin'

        calibrated = False
        level = getattr(segment.congestion_level, 'value', str(segment.congestion_level))
        floor = LEVEL_FLOOR.get(level)
        if floor is not None:
            for k, weight in zip((-3, -2, -1), (0.4, 0.7, 1.0)):
                if vc[k] < floor:
                    vc[k] = vc[k] + (floor - vc[k]) * weight
                    sr[k] = float(speed_ratio_of(vc[k]))
                    calibrated = True
        return vc, sr, times, calibrated, source_tag

    def forecast(self, road_ids: list[str] | None = None, now: datetime | None = None) -> list[dict[str, Any]]:
        self._ensure_loaded()
        import torch

        from app.services import road_network

        now = self._now_floor(now)
        segments = [s for s in road_network.list_segments() if road_ids is None or s.id in road_ids]
        if not segments:
            return []

        assert self._ha is not None
        fallback_ha = self._ha.mean(axis=0, keepdims=True)

        seqs, statics, priors, meta = [], [], [], []
        for seg in segments:
            seg_index = self._road_index.get(seg.id, 0)
            vc, sr, times, calibrated, source_tag = self._history(seg, seg_index, now)
            ha = self._ha if seg.id in self._road_index else fallback_ha
            prior = ha_prior(ha, seg_index if seg.id in self._road_index else 0, times[-1])
            seqs.append(np.stack([vc, sr], axis=-1))
            statics.append(static_features(times[-1], seg.lanes, seg.speed_limit))
            priors.append(prior)
            meta.append((seg, seg_index, vc, sr, times, calibrated, prior, source_tag))

        with torch.no_grad():
            pred = self._model(
                torch.from_numpy(np.asarray(seqs, dtype=np.float32)),
                torch.from_numpy(np.asarray(statics, dtype=np.float32)),
                torch.from_numpy(np.asarray(priors, dtype=np.float32)),
            ).numpy()
        pred = np.clip(pred, 0.0, 1.8)

        results = []
        for (seg, seg_index, vc, sr, times, calibrated, prior, source_tag), y in zip(meta, pred):
            limit = seg.speed_limit
            last_t = times[-1]
            future_t = [last_t + timedelta(minutes=STEP_MINUTES * (k + 1)) for k in range(HORIZON_STEPS)]

            history = [
                {
                    'time': t.isoformat(timespec='minutes'),
                    'vc': round(float(v), 4),
                    'speedKmh': round(float(s) * limit, 1),
                    'level': level_of(float(v)),
                }
                for t, v, s in zip(times, vc, sr)
            ]
            forecast = [
                {
                    'time': t.isoformat(timespec='minutes'),
                    'vc': round(float(v), 4),
                    'speedKmh': round(float(speed_ratio_of(v)) * limit, 1),
                    'level': level_of(float(v)),
                    'persistence': round(float(vc[-1]), 4),
                    'historicalAverage': round(float(p), 4),
                }
                for t, v, p in zip(future_t, y, prior)
            ]
            horizons = [
                {
                    'minutes': step * STEP_MINUTES,
                    'vc': round(float(y[step - 1]), 4),
                    'level': level_of(float(y[step - 1])),
                    'speedKmh': round(float(speed_ratio_of(y[step - 1])) * limit, 1),
                }
                for step in REPORT_HORIZONS
            ]
            delta = float(y[5] - vc[-1])
            trend = 'rising' if delta > 0.05 else 'falling' if delta < -0.05 else 'stable'

            results.append({
                'roadId': seg.id,
                'roadName': seg.name,
                'lanes': seg.lanes,
                'speedLimit': limit,
                'sensorId': self._sensor_ids[seg_index] if seg_index < len(self._sensor_ids) else None,
                'current': {
                    'vc': round(float(vc[-1]), 4),
                    'level': level_of(float(vc[-1])),
                    'speedKmh': round(float(sr[-1]) * limit, 1),
                },
                'horizons': horizons,
                'trend': trend,
                'history': history,
                'forecast': forecast,
                'dataSource': source_tag,
                'liveCalibrated': calibrated,
            })
        return results

    def describe(self) -> dict[str, Any]:
        metrics = load_json(METRICS_PATH)
        ready = CHECKPOINT_PATH.exists() and torch_available()
        return {
            'key': 'flow',
            'title': '路段短时交通流预测',
            'ready': ready,
            'trainedAt': (metrics or {}).get('trainedAt'),
            'architecture': (metrics or {}).get('architecture', 'GRU + HA 残差'),
            'parameters': (metrics or {}).get('parameters'),
            'dataSource': ((metrics or {}).get('data') or {}).get('source', 'pems08'),
            'summary': {
                'overall': (metrics or {}).get('overall'),
                'improvement': (metrics or {}).get('improvement'),
            },
        }


_SERVICE = FlowForecastService()


def get_service() -> FlowForecastService:
    return _SERVICE


def thresholds() -> list[dict[str, Any]]:
    lower = 0.0
    out = []
    for bound, name in LEVEL_BOUNDS:
        out.append({'level': name, 'label': LEVEL_LABELS[name], 'min': lower, 'max': bound})
        lower = bound
    out.append({'level': 'heavy', 'label': LEVEL_LABELS['heavy'], 'min': lower, 'max': None})
    return out
