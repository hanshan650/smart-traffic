"""
路段短时交通流预测
==================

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

**为什么用残差结构**：交通流的主成分是「每天同一时刻大致相同」的周期模式，
历史均值（HA）已经能解释大部分方差；GRU 只需学习「今天相对平常偏离了多少」
（事故、天气、波动的持续性）。这比让网络从零学习日周期收敛快得多，
在 CPU 上十几个 epoch 即可超过两条经典基线。

基线
----
- **Persistence**（持续性）：未来 = 当前值。短时预测的强基线
- **HA**（历史均值）：未来 = 训练集中同路段、同日类型、同时刻的均值

训练数据：合成路段流量
----------------------
路段级的真实流量标注数据不可得，因此用一个**有物理依据**的生成器合成：

1. **日周期需求曲线**：工作日早晚双峰 + 午间平台；周末单峰后移。
   峰值时刻、幅度按路段编号确定性随机，车道越少越容易饱和
2. **日间波动**：每日整体乘以对数正态因子（σ = 0.06）
3. **短时扰动**：AR(1) 过程（φ = 0.85），刻画交通流的持续性
4. **突发事件**：泊松到达（约 0.6 次/天/路段），持续 15–60 分钟，
   期间通行能力下降 25–60%，饱和度陡升
5. **速度**：由 BPR 函数 ``v/v_free = 1 / (1 + α·x^β)``（α = 0.8, β = 4）
   从饱和度推得，并叠加观测噪声

在线推理时，用同一生成器构造「当日数字孪生」序列作为输入历史，
若路网上该路段已有实时检测得到的拥堵等级，则用其校正末端观测。
接口返回 ``dataSource`` 字段如实标注数据来源。
"""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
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

# BPR 速度-饱和度关系（城市快速路标定值）
BPR_ALPHA = 0.8
BPR_BETA = 4.0

# 饱和度 → 拥堵等级（上界，不含）
LEVEL_BOUNDS: tuple[tuple[float, str], ...] = (
    (0.60, 'normal'),
    (0.80, 'light'),
    (1.00, 'moderate'),
)
LEVEL_LABELS = {'normal': '畅通', 'light': '轻度拥堵', 'moderate': '中度拥堵', 'heavy': '严重拥堵'}
# 路网实时等级 → 用于校正的饱和度下限
LEVEL_FLOOR = {'light': 0.68, 'moderate': 0.88, 'heavy': 1.08}

CHECKPOINT_PATH = MODEL_DIR / 'flow_forecaster.pt'
METRICS_PATH = MODEL_DIR / 'flow_forecaster_metrics.json'

# 训练集起始日固定为周一，保证日类型分布可复现
TRAIN_START = datetime(2026, 10, 5)


def level_of(vc: float) -> str:
    for bound, name in LEVEL_BOUNDS:
        if vc < bound:
            return name
    return 'heavy'


def speed_ratio_of(vc: np.ndarray | float) -> np.ndarray | float:
    x = np.clip(vc, 0.0, None)
    return 1.0 / (1.0 + BPR_ALPHA * np.power(x, BPR_BETA))


# ==========================================================================
# 合成流量生成器
# ==========================================================================


@dataclass(frozen=True)
class SegmentProfile:
    road_id: str
    name: str
    lanes: int
    speed_limit: int
    am_peak: float        # 分钟
    pm_peak: float
    am_amp: float
    pm_amp: float
    base: float
    midday_amp: float
    weekend_scale: float
    lane_factor: float
    incident_rate: float  # 次/天


def profile_for(road_id: str, name: str = '', lanes: int = 4, speed_limit: int = 60) -> SegmentProfile:
    """按路段编号确定性地生成需求曲线参数。"""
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
        # 车道少 → 通行能力低 → 同等需求下更易饱和
        lane_factor=1.0 + (6 - lanes) * 0.05,
        incident_rate=rng.uniform(0.35, 0.85),
    )


def _gauss(t: np.ndarray, mu: float, sigma: float) -> np.ndarray:
    return np.exp(-0.5 * ((t - mu) / sigma) ** 2)


def _daylight(t: np.ndarray) -> np.ndarray:
    """06:30 起、22:30 止的平滑日间窗口。"""
    rise = 1.0 / (1.0 + np.exp(-(t - 390) / 35))
    fall = 1.0 / (1.0 + np.exp((t - 1350) / 45))
    return rise * fall


def demand_curve(profile: SegmentProfile, minutes: np.ndarray, weekend: np.ndarray) -> np.ndarray:
    """确定性的需求饱和度（不含随机扰动）。"""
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
    curve = np.where(weekend, weekend_curve, weekday_curve)
    return np.maximum(curve, 0.05) * profile.lane_factor


def simulate(
    profile: SegmentProfile,
    start: datetime,
    steps: int,
    seed: int,
) -> dict[str, np.ndarray]:
    """生成一段带扰动与突发事件的路段观测序列。"""
    rng = np.random.default_rng(seed)

    times = [start + timedelta(minutes=STEP_MINUTES * i) for i in range(steps)]
    minutes = np.array([t.hour * 60 + t.minute for t in times], dtype=np.float64)
    weekend = np.array([t.weekday() >= 5 for t in times])
    day_index = np.array([(t.date() - start.date()).days for t in times])

    base = demand_curve(profile, minutes, weekend)

    # 日间整体波动
    day_mult = np.exp(rng.normal(0, 0.06, size=int(day_index.max()) + 1))
    demand = base * day_mult[day_index]

    # AR(1) 短时扰动
    noise = np.zeros(steps)
    for i in range(1, steps):
        noise[i] = 0.85 * noise[i - 1] + rng.normal(0, 0.035)
    demand = demand * (1.0 + noise)

    # 突发事件：通行能力下降（三角形爬升与消散）
    capacity = np.ones(steps)
    incident = np.zeros(steps, dtype=bool)
    p_start = profile.incident_rate / STEPS_PER_DAY
    i = 0
    while i < steps:
        if rng.random() < p_start:
            duration = int(rng.integers(3, 13))
            severity = rng.uniform(0.25, 0.60)
            for k in range(duration):
                if i + k >= steps:
                    break
                shape = math.sin(math.pi * (k + 0.5) / duration)
                capacity[i + k] = min(capacity[i + k], 1.0 - severity * shape)
                incident[i + k] = True
            i += duration
        else:
            i += 1

    vc = np.clip(demand / capacity, 0.0, 1.8)
    speed_ratio = np.clip(speed_ratio_of(vc) + rng.normal(0, 0.02, size=steps), 0.05, 1.0)

    return {
        'vc': vc.astype(np.float32),
        'speed_ratio': speed_ratio.astype(np.float32),
        'incident': incident,
        'minutes': minutes,
        'weekend': weekend,
        'times': np.array(times, dtype=object),
    }


# ==========================================================================
# 特征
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
    """未来 12 步的历史均值先验。``ha`` 形状为 ``(路段, 日类型, 时刻)``。"""
    out = np.empty(HORIZON_STEPS, dtype=np.float32)
    for k in range(HORIZON_STEPS):
        t = t_last + timedelta(minutes=STEP_MINUTES * (k + 1))
        slot = (t.hour * 60 + t.minute) // STEP_MINUTES
        out[k] = ha[seg_index, 1 if t.weekday() >= 5 else 0, slot]
    return out


def _build_samples(
    series: dict[str, np.ndarray],
    seg_index: int,
    profile: SegmentProfile,
    ha: np.ndarray,
    indices: range | list[int],
) -> tuple[np.ndarray, ...]:
    vc, sr, times = series['vc'], series['speed_ratio'], series['times']
    seqs, statics, priors, targets = [], [], [], []
    for t in indices:
        seqs.append(np.stack([vc[t - HISTORY_STEPS + 1 : t + 1], sr[t - HISTORY_STEPS + 1 : t + 1]], axis=-1))
        statics.append(static_features(times[t], profile.lanes, profile.speed_limit))
        priors.append(ha_prior(ha, seg_index, times[t]))
        targets.append(vc[t + 1 : t + 1 + HORIZON_STEPS])
    return (
        np.asarray(seqs, dtype=np.float32),
        np.asarray(statics, dtype=np.float32),
        np.asarray(priors, dtype=np.float32),
        np.asarray(targets, dtype=np.float32),
    )


# ==========================================================================
# 模型
# ==========================================================================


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
    days: int = 35,
    epochs: int = 14,
    hidden: int = 48,
    seed: int = 2026,
    progress: Callable[[str, float], None] | None = None,
) -> dict[str, Any]:
    """训练并保存模型，返回评估指标。

    时间切分（不打乱）：前 ``days-10`` 天训练，随后 5 天验证（早停），
    最后 5 天测试 —— 避免「用未来预测过去」的信息泄露。
    """
    if not torch_available():
        raise ModelNotReady('未安装 PyTorch', hint='pip install torch（安装 ultralytics 时会自动带上）')

    import torch

    report = progress or (lambda message, ratio: None)
    set_seed(seed)
    started = time.time()

    profiles = _segments()
    total_steps = days * STEPS_PER_DAY + HORIZON_STEPS
    train_days, val_days = days - 10, 5

    report('生成合成流量数据', 0.02)
    all_series = [
        simulate(p, TRAIN_START, total_steps, stable_seed('train', p.road_id, seed))
        for p in profiles
    ]

    # 历史均值表：仅用训练段，防止泄露
    ha = np.zeros((len(profiles), 2, STEPS_PER_DAY), dtype=np.float32)
    train_end = train_days * STEPS_PER_DAY
    for s_idx, series in enumerate(all_series):
        vc = series['vc'][:train_end]
        weekend = series['weekend'][:train_end]
        slots = (series['minutes'][:train_end] // STEP_MINUTES).astype(int)
        for day_type in (0, 1):
            mask = weekend == bool(day_type)
            sums = np.bincount(slots[mask], weights=vc[mask], minlength=STEPS_PER_DAY)
            counts = np.bincount(slots[mask], minlength=STEPS_PER_DAY)
            ha[s_idx, day_type] = sums / np.maximum(counts, 1)

    def split_indices(day_from: int, day_to: int, stride: int) -> range:
        lo = max(day_from * STEPS_PER_DAY, HISTORY_STEPS - 1)
        hi = min(day_to * STEPS_PER_DAY, total_steps - HORIZON_STEPS - 1)
        return range(lo, hi, stride)

    report('构建训练样本', 0.08)
    parts: dict[str, list[tuple[np.ndarray, ...]]] = {'train': [], 'val': [], 'test': []}
    for s_idx, (profile, series) in enumerate(zip(profiles, all_series)):
        parts['train'].append(_build_samples(series, s_idx, profile, ha, split_indices(0, train_days, 2)))
        parts['val'].append(_build_samples(series, s_idx, profile, ha, split_indices(train_days, train_days + val_days, 3)))
        parts['test'].append(_build_samples(series, s_idx, profile, ha, split_indices(train_days + val_days, days, 3)))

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
    batch = 256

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
        report(f'训练 epoch {epoch + 1}/{epochs}，验证 MAE={val_mae:.4f}', 0.1 + 0.8 * (epoch + 1) / epochs)

    assert best_state is not None
    model.load_state_dict(best_state)
    model.eval()

    report('测试集评估', 0.93)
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
            'source': 'synthetic',
            'description': '日周期需求 + AR(1) 扰动 + 泊松突发事件 + BPR 速度模型',
            'segments': len(profiles),
            'days': days,
            'split': {'train': train_days, 'val': val_days, 'test': days - train_days - val_days},
            'samples': {'train': int(n), 'val': int(len(val_set[0])), 'test': int(len(target))},
        },
        'methods': method_labels,
        'overall': overall,
        'horizons': horizons,
        'improvement': gain,
        'trainingCurve': history,
    }

    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    torch.save(
        {
            'state_dict': best_state,
            'hidden': hidden,
            'ha': ha,
            'road_ids': [p.road_id for p in profiles],
            'trained_at': trained_at,
        },
        CHECKPOINT_PATH,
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
        self._trained_at = ''

    def reload(self) -> None:
        with self._lock:
            self._model = None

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
            self._trained_at = str(ckpt.get('trained_at', ''))
            self._model = model

    # ------------------------------------------------------------ 输入构造
    @staticmethod
    def _now_floor(now: datetime | None) -> datetime:
        now = now or datetime.now()
        return now.replace(second=0, microsecond=0, minute=now.minute - now.minute % STEP_MINUTES)

    def _history(self, segment: Any, now: datetime) -> tuple[np.ndarray, np.ndarray, list[datetime], bool]:
        """当日数字孪生序列（从昨日零点起模拟，保证同一天内多次调用一致）。"""
        profile = profile_for(segment.id, segment.name, segment.lanes, segment.speed_limit)
        start = datetime.combine(now.date() - timedelta(days=1), datetime.min.time())
        steps = int((now - start).total_seconds() // (STEP_MINUTES * 60)) + 1
        sim = simulate(profile, start, steps, stable_seed('live', segment.id, start.date().isoformat()))

        vc = sim['vc'][-HISTORY_STEPS:].copy()
        sr = sim['speed_ratio'][-HISTORY_STEPS:].copy()
        times = list(sim['times'][-HISTORY_STEPS:])

        # 实时校正：路网上已有检测得到的拥堵等级时，抬升末端观测
        calibrated = False
        level = getattr(segment.congestion_level, 'value', str(segment.congestion_level))
        floor = LEVEL_FLOOR.get(level)
        if floor is not None:
            for k, weight in zip((-3, -2, -1), (0.4, 0.7, 1.0)):
                if vc[k] < floor:
                    vc[k] = vc[k] + (floor - vc[k]) * weight
                    sr[k] = float(speed_ratio_of(vc[k]))
                    calibrated = True
        return vc, sr, times, calibrated

    # ------------------------------------------------------------ 预测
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
            vc, sr, times, calibrated = self._history(seg, now)
            seg_index = self._road_index.get(seg.id)
            ha = self._ha if seg_index is not None else fallback_ha
            prior = ha_prior(ha, seg_index or 0, times[-1])
            seqs.append(np.stack([vc, sr], axis=-1))
            statics.append(static_features(times[-1], seg.lanes, seg.speed_limit))
            priors.append(prior)
            meta.append((seg, vc, sr, times, calibrated, prior))

        with torch.no_grad():
            pred = self._model(
                torch.from_numpy(np.asarray(seqs, dtype=np.float32)),
                torch.from_numpy(np.asarray(statics, dtype=np.float32)),
                torch.from_numpy(np.asarray(priors, dtype=np.float32)),
            ).numpy()
        pred = np.clip(pred, 0.0, 1.8)

        results = []
        for (seg, vc, sr, times, calibrated, prior), y in zip(meta, pred):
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
                'current': {
                    'vc': round(float(vc[-1]), 4),
                    'level': level_of(float(vc[-1])),
                    'speedKmh': round(float(sr[-1]) * limit, 1),
                },
                'horizons': horizons,
                'trend': trend,
                'history': history,
                'forecast': forecast,
                'dataSource': 'digital_twin',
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
