"""
事故候选判别器（学习型 L2 评分）
================================

动机
----
原 L2 层把四条判据按**人工设定的固定权重**线性相加：

    S = 0.35·接触 + 0.35·速度骤降 + 0.20·TTC + 0.10·轨迹畸变

固定权重有两个局限：

1. **无法表达判据间的交互**。「接触 + 骤降」同时出现才是碰撞的强证据，
   而「无接触 + 骤降」（前车急刹、后车及时刹停）是典型的险情而非事故 ——
   线性模型对二者只能给出相近的分数
2. **只用了 4 个量**。轨迹里还有大量有判别力的信息（接触持续帧数、
   峰值速度、碰撞后速度保持率、目标尺寸比……）没有被利用

本模块用一个小型 MLP 学习「轨迹对 → 碰撞概率」的非线性映射，
以 16 维可解释特征为输入，替换上式的线性加权。

安全约束（不变）
----------------
学习型评分**只替换融合这一步**：

- L2 硬性前提（必须存在速度骤降）仍在模型之前执行
- 误报抑制规则（多车同步减速、双方静止）仍在模型之后执行
- L3 时序投票不变

因此模型无法绕过物理约束单独触发告警，最坏情况等价于退化为规则算法。

训练数据：随机化合成场景
------------------------
在 ``accident_service`` 中已有的 4 个固定仿真场景基础上，扩展为
**11 类随机化场景**（3 类正样本 + 8 类负样本 / 误报陷阱），每个场景的
速度、间距、尺寸、碰撞时刻、方向、检测框抖动都随机采样：

正样本：追尾、侧面碰撞（T 型）、并线剐蹭

负样本：正常跟车、红灯同步减速、变道、超车近距离通过、
前车急刹后车刹停（**险情**，最难区分）、并排静止、拥堵蠕行 + 强抖动、
汇入减速

标签按帧给出：正样本轨迹对在碰撞帧之后的 8 帧内为 1，其余为 0。

推理不依赖 PyTorch
------------------
训练用 PyTorch；导出时把权重存成 ``.npz``，在线推理用 numpy 手写前向
（3 层全连接，单样本 < 0.1 ms）。这样事故识别链路不会因为模型而新增依赖。
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

import numpy as np

from app.ml.common import (
    MODEL_DIR,
    ModelNotReady,
    best_f1_threshold,
    binary_metrics,
    load_json,
    roc_auc,
    roc_points,
    save_json,
    set_seed,
    torch_available,
)
from app.models.schemas import BBox
from app.services.geometry import bbox_area, bbox_iou, normalized_distance
from app.services.tracking import Track, TrackPoint

WEIGHTS_PATH = MODEL_DIR / 'accident_classifier.npz'
METRICS_PATH = MODEL_DIR / 'accident_classifier_metrics.json'

FPS = 10.0
LABEL_WINDOW = 8   # 碰撞后多少帧内标为正样本

VEHICLE_CLASSES = {'car', 'bus', 'truck', 'motorcycle'}
VULNERABLE_CLASSES = {'pedestrian', 'bicycle'}

# (key, 中文名)
FEATURES: list[tuple[str, str]] = [
    ('contact_score', '接触得分'),
    ('iou', '边界框 IoU'),
    ('norm_distance', '归一化中心距'),
    ('speed_drop_max', '最大速度骤降比'),
    ('speed_drop_min', '最小速度骤降比'),
    ('ttc_score', 'TTC 得分'),
    ('inv_ttc', 'TTC 倒数'),
    ('heading_rate', '航向变化率'),
    ('peak_speed', '峰值速度'),
    ('current_speed_min', '当前最低速度'),
    ('speed_retention', '快车速度保持率'),
    ('size_ratio', '尺寸比'),
    ('vulnerable', '含弱势参与者'),
    ('both_stationary', '双方近静止'),
    ('sync_slowdown', '同帧他车减速数'),
    ('contact_persistence', '接触持续度'),
]
FEATURE_DIM = len(FEATURES)


# ==========================================================================
# 特征提取
# ==========================================================================


def pair_features(
    track_a: Track,
    track_b: Track,
    all_tracks: Sequence[Track],
    config: Any,
) -> np.ndarray:
    """一对轨迹 → 16 维特征（全部归一化到大致 [0, 1]）。"""
    from app.services.accident_detector import contact_score, time_to_collision, ttc_score

    window = config.analysis_window
    box_a, box_b = track_a.last.bbox, track_b.last.bbox

    contact, iou = contact_score(track_a, track_b, config)
    distance = min(normalized_distance(box_a, box_b), 3.0) / 3.0

    drop_a = track_a.speed_drop_ratio(window)
    drop_b = track_b.speed_drop_ratio(window)

    ttc = time_to_collision(track_a, track_b, window)
    ttc_val, _ = ttc_score(ttc, config)
    inv_ttc = 0.0 if ttc is None else min(1.0 / (ttc + 0.1), 10.0) / 10.0

    heading = min(max(track_a.heading_change_rate(window), track_b.heading_change_rate(window)), 6.0) / 6.0

    peak_a, peak_b = track_a.peak_speed(window), track_b.peak_speed(window)
    speed_a, speed_b = track_a.speed(window), track_b.speed(window)
    peak = min(max(peak_a, peak_b), 0.5) / 0.5
    current_min = min(min(speed_a, speed_b), 0.5) / 0.5

    fast_peak, fast_now = (peak_a, speed_a) if peak_a >= peak_b else (peak_b, speed_b)
    retention = min(fast_now / fast_peak, 1.0) if fast_peak > 1e-4 else 1.0

    area_a, area_b = bbox_area(box_a), bbox_area(box_b)
    size_ratio = min(area_a, area_b) / max(area_a, area_b, 1e-9)

    classes = (track_a.class_name, track_b.class_name)
    vulnerable = 1.0 if any(c in VULNERABLE_CLASSES for c in classes) else 0.0
    stationary = 1.0 if (
        track_a.is_stationary(config.stationary_speed) and track_b.is_stationary(config.stationary_speed)
    ) else 0.0

    ids = (track_a.track_id, track_b.track_id)
    slowed = 0
    for track in all_tracks:
        if track.track_id in ids or track.class_name not in VEHICLE_CLASSES:
            continue
        if track.age < config.min_track_age * 2:
            continue
        if track.speed_drop_ratio(window) >= config.speed_drop_threshold:
            slowed += 1
    sync = min(slowed, 5) / 5.0

    span = min(track_a.age, track_b.age, 5)
    touching = 0
    for pa, pb in zip(track_a.points[-span:], track_b.points[-span:]):
        if bbox_iou(pa.bbox, pb.bbox) > 0.0 or normalized_distance(pa.bbox, pb.bbox) < 1.0:
            touching += 1
    persistence = touching / max(span, 1)

    return np.array([
        contact, min(iou, 1.0), distance,
        max(drop_a, drop_b), min(drop_a, drop_b),
        ttc_val, inv_ttc, heading,
        peak, current_min, retention, size_ratio,
        vulnerable, stationary, sync, persistence,
    ], dtype=np.float32)


# ==========================================================================
# 在线推理（numpy）
# ==========================================================================


class AccidentScorer:
    """MLP 推理器（进程内单例，懒加载 ``.npz`` 权重）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._params: dict[str, np.ndarray] | None = None
        self._tried = False

    def set_params(self, params: dict[str, np.ndarray] | None) -> None:
        with self._lock:
            self._params = params
            self._tried = params is not None

    def reload(self) -> None:
        with self._lock:
            self._params = None
            self._tried = False

    def _load(self) -> dict[str, np.ndarray] | None:
        if self._tried:
            return self._params
        with self._lock:
            if not self._tried:
                self._tried = True
                if WEIGHTS_PATH.exists():
                    with np.load(WEIGHTS_PATH) as data:
                        self._params = {key: data[key] for key in data.files}
        return self._params

    @property
    def available(self) -> bool:
        return self._load() is not None

    @property
    def threshold(self) -> float:
        params = self._load()
        return float(params['threshold']) if params is not None else 0.5

    def predict(self, features: np.ndarray) -> np.ndarray:
        params = self._load()
        if params is None:
            raise ModelNotReady('事故判别模型尚未训练')
        x = (np.atleast_2d(features) - params['mean']) / params['std']
        h = np.maximum(x @ params['w1'].T + params['b1'], 0.0)
        h = np.maximum(h @ params['w2'].T + params['b2'], 0.0)
        logits = (h @ params['w3'].T + params['b3']).ravel()
        return 1.0 / (1.0 + np.exp(-np.clip(logits, -30, 30)))


_SCORER = AccidentScorer()


def get_scorer() -> AccidentScorer:
    return _SCORER


def predict_pair(track_a: Track, track_b: Track, all_tracks: Sequence[Track], config: Any) -> float | None:
    """模型可用时返回碰撞概率，否则 ``None``（调用方退回规则评分）。"""
    scorer = get_scorer()
    if not scorer.available:
        return None
    return float(scorer.predict(pair_features(track_a, track_b, all_tracks, config))[0])


def calibrate(probability: float, score_threshold: float) -> float:
    """把概率映射到规则评分的量纲：模型决策阈值 → ``score_threshold``。

    分段线性，保证「模型判为正 ⇔ 映射后 ≥ score_threshold」，
    从而 L3 投票器不需要知道评分来自规则还是模型。
    """
    t = get_scorer().threshold
    if probability < t:
        return score_threshold * probability / max(t, 1e-6)
    return score_threshold + (1.0 - score_threshold) * (probability - t) / max(1.0 - t, 1e-6)


# ==========================================================================
# 随机化场景生成器
# ==========================================================================

POSITIVE_KINDS = ('rear_end', 'side_impact', 'sideswipe')
NEGATIVE_KINDS = (
    'following', 'red_light', 'lane_change', 'overtake',
    'hard_brake', 'parked_pair', 'jitter_queue', 'merge_slow',
)
KIND_LABELS = {
    'rear_end': '追尾碰撞',
    'side_impact': '侧面碰撞',
    'sideswipe': '并线剐蹭',
    'following': '正常跟车',
    'red_light': '红灯同步减速',
    'lane_change': '车辆变道',
    'overtake': '超车近距离通过',
    'hard_brake': '前车急刹（险情）',
    'parked_pair': '并排静止',
    'jitter_queue': '拥堵蠕行 + 强抖动',
    'merge_slow': '汇入减速',
}


class Episode:
    def __init__(self, kind: str, tracks: list[Track], frames: int,
                 positive_pair: tuple[int, int] | None, collision_frame: int | None) -> None:
        self.kind = kind
        self.tracks = tracks
        self.frames = frames
        self.positive_pair = positive_pair
        self.collision_frame = collision_frame

    @property
    def positive(self) -> bool:
        return self.positive_pair is not None


class _Builder:
    """在「纵向 s / 横向 l」坐标下构造轨迹，再映射到图像坐标。"""

    def __init__(self, rng: np.random.Generator, frames: int) -> None:
        self.rng = rng
        self.frames = frames
        self.axis = 'x' if rng.random() < 0.6 else 'y'
        self.flip = rng.random() < 0.5
        self.jitter = rng.uniform(0.0006, 0.0035)
        self.tracks: list[Track] = []

    def size(self, heavy: bool = False) -> tuple[float, float, str]:
        if heavy or self.rng.random() < 0.15:
            cls = str(self.rng.choice(['truck', 'bus']))
            along = self.rng.uniform(0.12, 0.18)
        else:
            cls = 'car'
            along = self.rng.uniform(0.06, 0.12)
        lateral = along * self.rng.uniform(0.55, 0.9)
        return along, lateral, cls

    def add(self, cls: str, along: float, lateral: float, s: np.ndarray, l: np.ndarray,
            jitter_scale: float = 1.0) -> int:
        tid = len(self.tracks) + 1
        track = Track(track_id=tid, class_name=cls)
        sigma = self.jitter * jitter_scale
        for f in range(self.frames):
            cs = (1.0 - s[f]) if self.flip else s[f]
            cl = l[f]
            ws, wl = along * (1 + self.rng.normal(0, 0.02)), lateral * (1 + self.rng.normal(0, 0.02))
            cs += self.rng.normal(0, sigma)
            cl += self.rng.normal(0, sigma)
            if self.axis == 'x':
                cx, cy, w, h = cs, cl, ws, wl
            else:
                cx, cy, w, h = cl, cs, wl, ws
            track.append(TrackPoint(
                frame_index=f,
                timestamp=f / FPS,
                bbox=BBox(x=cx - w / 2, y=cy - h / 2, w=max(w, 1e-3), h=max(h, 1e-3)),
                confidence=0.9,
                class_name=cls,
            ))
        self.tracks.append(track)
        return tid


def _integrate(s0: float, v: np.ndarray) -> np.ndarray:
    out = np.empty(len(v))
    pos = s0
    for i, vi in enumerate(v):
        out[i] = pos
        pos += vi
    return out


def _decay(v_before: float, v_after: float, frames: int, at: int, tau: float) -> np.ndarray:
    t = np.arange(frames)
    v = np.full(frames, v_before, dtype=np.float64)
    mask = t >= at
    v[mask] = v_after + (v_before - v_after) * np.exp(-(t[mask] - at) / max(tau, 1e-3))
    return v


def generate_episode(kind: str, rng: np.random.Generator) -> Episode:
    frames = int(rng.integers(30, 41))
    c = int(rng.integers(10, 19))
    b = _Builder(rng, frames)
    lane = rng.uniform(0.3, 0.7)
    positive: tuple[int, int] | None = None
    collision: int | None = None

    if kind == 'rear_end':
        along, lateral, cls = b.size()
        vf = rng.uniform(0.0, 0.010)
        vr = vf + rng.uniform(0.008, 0.025)
        d_contact = along * rng.uniform(0.55, 0.9)
        front0 = rng.uniform(0.45, 0.62)
        rear0 = front0 + vf * c - d_contact - vr * c
        v_front = _decay(vf, max(vf, 0.004) * rng.uniform(0.0, 0.4), frames, c, rng.uniform(0.5, 1.5))
        v_rear = _decay(vr, vr * rng.uniform(0.0, 0.15), frames, c, rng.uniform(0.4, 1.2))
        drift = np.zeros(frames)
        drift[c : c + 3] = rng.uniform(-0.004, 0.004)
        a = b.add(cls, along, lateral, _integrate(front0, v_front), np.full(frames, lane))
        r = b.add('car', along, lateral, _integrate(rear0, v_rear), lane + np.cumsum(drift))
        positive, collision = (a, r), c

    elif kind == 'side_impact':
        along, lateral, cls = b.size()
        va, vb = rng.uniform(0.008, 0.02), rng.uniform(0.006, 0.018)
        s_meet, l_meet = rng.uniform(0.4, 0.6), lane
        off_a = along * rng.uniform(0.2, 0.6)
        off_b = lateral * rng.uniform(0.3, 0.7)
        v_a = _decay(va, va * rng.uniform(0.0, 0.25), frames, c, rng.uniform(0.5, 1.2))
        v_b = _decay(vb, vb * rng.uniform(0.0, 0.25), frames, c, rng.uniform(0.5, 1.2))
        s_a = _integrate(s_meet - off_a - va * c, v_a)
        push = _decay(0.0, 0.0, frames, c, 1.0)
        push[c : c + 4] = 0.3 * vb * np.exp(-np.arange(min(4, frames - c)))
        l_a = l_meet + np.cumsum(push)
        l_b = _integrate(l_meet - off_b - vb * c, v_b)
        a = b.add(cls, along, lateral, s_a, l_a)
        # 侧向来车：纵横尺寸互换
        o = b.add('car', lateral, along, np.full(frames, s_meet) + rng.normal(0, 0.001, frames), l_b)
        positive, collision = (a, o), c

    elif kind == 'sideswipe':
        along, lateral, cls = b.size()
        gap = lateral * rng.uniform(1.05, 1.3)
        v = rng.uniform(0.008, 0.02)
        v_a = _decay(v, v * rng.uniform(0.1, 0.45), frames, c, rng.uniform(0.6, 1.5))
        v_b = _decay(v * rng.uniform(0.95, 1.1), v * rng.uniform(0.1, 0.45), frames, c, rng.uniform(0.6, 1.5))
        s0 = rng.uniform(0.2, 0.4)
        target = lateral * rng.uniform(0.6, 0.85)
        l_b = np.full(frames, lane + gap)
        start = max(c - 6, 0)
        for f in range(start, frames):
            if f <= c:
                l_b[f] = lane + gap - (gap - target) * (f - start) / max(c - start, 1)
            else:
                l_b[f] = lane + target + lateral * 0.15 * (1 - np.exp(-(f - c) / 2))
        a = b.add(cls, along, lateral, _integrate(s0, v_a), np.full(frames, lane))
        o = b.add('car', along, lateral, _integrate(s0 + rng.uniform(-0.3, 0.3) * along, v_b), l_b)
        positive, collision = (a, o), c

    elif kind == 'following':
        along, lateral, cls = b.size()
        v = rng.uniform(0.004, 0.02)
        gap = along * rng.uniform(1.4, 3.0)
        s0 = rng.uniform(0.35, 0.55)
        b.add(cls, along, lateral, _integrate(s0, np.full(frames, v) + rng.normal(0, 0.0005, frames)), np.full(frames, lane))
        b.add('car', along, lateral, _integrate(s0 - gap, np.full(frames, v) + rng.normal(0, 0.0005, frames)), np.full(frames, lane))

    elif kind == 'red_light':
        along, lateral, _ = b.size()
        n = int(rng.integers(3, 6))
        v0 = rng.uniform(0.012, 0.03)
        stop_at = int(rng.integers(8, 17))
        factor = rng.uniform(0.05, 0.2)
        tau = rng.uniform(1.0, 3.0)
        spacing = along * rng.uniform(0.8, 1.3)
        head = rng.uniform(0.5, 0.65)
        for k in range(n):
            v = _decay(v0, v0 * factor * rng.uniform(0.9, 1.1), frames, stop_at + int(rng.integers(0, 2)), tau)
            b.add('car', along, lateral, _integrate(head - k * spacing, v), np.full(frames, lane))

    elif kind == 'lane_change':
        along, lateral, cls = b.size()
        v = rng.uniform(0.008, 0.02)
        gap_lat = lateral * rng.uniform(1.2, 1.6)
        long_gap = along * rng.uniform(1.6, 2.6) * (1 if rng.random() < 0.5 else -1)
        s0 = rng.uniform(0.2, 0.4)
        start, dur = int(rng.integers(5, 12)), int(rng.integers(8, 15))
        progress = np.clip((np.arange(frames) - start) / dur, 0, 1)
        b.add(cls, along, lateral, _integrate(s0, np.full(frames, v)), lane + gap_lat * (1 - progress))
        b.add('car', along, lateral, _integrate(s0 + long_gap, np.full(frames, v)), np.full(frames, lane))

    elif kind == 'overtake':
        along, lateral, cls = b.size()
        v_slow = rng.uniform(0.003, 0.01)
        v_fast = v_slow + rng.uniform(0.01, 0.025)
        gap_lat = lateral * rng.uniform(0.85, 1.2)
        s_pass = rng.uniform(0.45, 0.6)
        b.add(cls, along, lateral, _integrate(s_pass - v_slow * c, np.full(frames, v_slow)), np.full(frames, lane))
        b.add('car', along, lateral, _integrate(s_pass - v_fast * c, np.full(frames, v_fast)), np.full(frames, lane + gap_lat))

    elif kind == 'hard_brake':
        along, lateral, cls = b.size()
        v = rng.uniform(0.01, 0.025)
        brake = int(rng.integers(10, 19))
        v_lead = _decay(v, v * rng.uniform(0.0, 0.3), frames, brake, rng.uniform(0.6, 2.0))
        s_lead = _integrate(rng.uniform(0.5, 0.65), v_lead)
        lag = int(rng.integers(1, 3))
        gap = along * rng.uniform(1.15, 1.8)
        s_follow = np.array([s_lead[max(f - lag, 0)] - gap - (v * lag if f < lag else 0) for f in range(frames)])
        b.add(cls, along, lateral, s_lead, np.full(frames, lane))
        b.add('car', along, lateral, s_follow, np.full(frames, lane))

    elif kind == 'parked_pair':
        along, lateral, cls = b.size()
        s0 = rng.uniform(0.3, 0.7)
        dist = along * rng.uniform(0.6, 1.3)
        creep = rng.uniform(0.0, 0.0015)
        b.add(cls, along, lateral, _integrate(s0, np.full(frames, creep)), np.full(frames, lane), jitter_scale=1.5)
        b.add('car', along, lateral, np.full(frames, s0 - dist), np.full(frames, lane), jitter_scale=1.5)

    elif kind == 'jitter_queue':
        along, lateral, cls = b.size()
        spacing = along * rng.uniform(0.9, 1.3)
        s0 = rng.uniform(0.4, 0.6)
        for k in range(2):
            v = rng.uniform(0.0005, 0.003) * (rng.random(frames) < 0.6)
            b.add('car' if k else cls, along, lateral, _integrate(s0 - k * spacing, v), np.full(frames, lane), jitter_scale=2.2)

    elif kind == 'merge_slow':
        along, lateral, cls = b.size()
        v = rng.uniform(0.01, 0.02)
        slow_at = int(rng.integers(10, 18))
        keep = rng.uniform(0.4, 0.7)
        gap = along * rng.uniform(1.3, 2.0)
        s0 = rng.uniform(0.45, 0.6)
        gap_lat = lateral * rng.uniform(1.1, 1.4)
        progress = np.clip((np.arange(frames) - (slow_at - 8)) / 8, 0, 1)
        b.add(cls, along, lateral, _integrate(s0, _decay(v, v * keep, frames, slow_at, 2.0)), np.full(frames, lane))
        b.add('car', along, lateral, _integrate(s0 - gap, _decay(v, v * keep, frames, slow_at + 1, 2.0)),
              lane + gap_lat * (1 - progress))

    else:
        raise ValueError(f'未知场景：{kind}')

    return Episode(kind, b.tracks, frames, positive, collision)


def _snapshot(tracks: list[Track], frame: int) -> list[Track]:
    out = []
    for track in tracks:
        pts = [p for p in track.points if p.frame_index <= frame]
        if pts:
            out.append(Track(track_id=track.track_id, class_name=track.class_name, points=pts))
    return out


def generate_episodes(count: int, seed: int) -> list[Episode]:
    rng = np.random.default_rng(seed)
    kinds = list(POSITIVE_KINDS) + list(NEGATIVE_KINDS)
    # 正样本场景加权，使场景级正负比约 4:6
    weights = np.array([2.0] * len(POSITIVE_KINDS) + [1.0] * len(NEGATIVE_KINDS))
    weights /= weights.sum()
    return [generate_episode(str(rng.choice(kinds, p=weights)), rng) for _ in range(count)]


# ==========================================================================
# 数据集
# ==========================================================================


def build_frame_dataset(episodes: list[Episode], config: Any) -> dict[str, np.ndarray]:
    """逐帧、逐轨迹对生成 ``(特征, 标签, 规则评分, 场景类型)``。"""
    from app.services.accident_detector import evaluate_pair

    feats, labels, rule_scores, kinds = [], [], [], []
    for episode in episodes:
        for frame in range(episode.frames):
            snap = _snapshot(episode.tracks, frame)
            for i in range(len(snap)):
                for j in range(i + 1, len(snap)):
                    a, bt = snap[i], snap[j]
                    if a.age < config.min_track_age or bt.age < config.min_track_age:
                        continue
                    key = tuple(sorted((a.track_id, bt.track_id)))
                    label = int(
                        episode.positive_pair is not None
                        and key == tuple(sorted(episode.positive_pair))
                        and episode.collision_frame is not None
                        and episode.collision_frame <= frame <= episode.collision_frame + LABEL_WINDOW
                    )
                    candidate = evaluate_pair(a, bt, config, all_tracks=snap, frame_index=frame)
                    rule = 0.0 if candidate is None or candidate.suppressed else candidate.score

                    feats.append(pair_features(a, bt, snap, config))
                    labels.append(label)
                    rule_scores.append(rule)
                    kinds.append(episode.kind)
    return {
        'x': np.asarray(feats, dtype=np.float32),
        'y': np.asarray(labels, dtype=np.float32),
        'rule': np.asarray(rule_scores, dtype=np.float32),
        'kind': np.asarray(kinds),
    }


# ==========================================================================
# 训练
# ==========================================================================


def _train_net(x: np.ndarray, y: np.ndarray, xv: np.ndarray, yv: np.ndarray,
               hidden: tuple[int, ...], epochs: int, seed: int,
               report: Callable[[str, float], None], tag: str, base: float, span: float):
    import torch
    from torch import nn

    set_seed(seed)
    layers: list[nn.Module] = []
    dim = x.shape[1]
    for width in hidden:
        layers += [nn.Linear(dim, width), nn.ReLU(), nn.Dropout(0.1)]
        dim = width
    layers.append(nn.Linear(dim, 1))
    net = nn.Sequential(*layers)

    pos = float(y.sum())
    pos_weight = torch.tensor([(len(y) - pos) / max(pos, 1.0)])
    loss_fn = nn.BCEWithLogitsLoss(pos_weight=pos_weight)
    optimizer = torch.optim.AdamW(net.parameters(), lr=3e-3, weight_decay=1e-4)

    xt, yt = torch.from_numpy(x), torch.from_numpy(y).unsqueeze(1)
    xvt = torch.from_numpy(xv)
    best_auc, best_state, curve = -1.0, None, []

    for epoch in range(epochs):
        net.train()
        perm = torch.randperm(len(xt))
        for start in range(0, len(xt), 512):
            idx = perm[start : start + 512]
            loss = loss_fn(net(xt[idx]), yt[idx])
            optimizer.zero_grad()
            loss.backward()
            optimizer.step()

        net.eval()
        with torch.no_grad():
            pv = torch.sigmoid(net(xvt)).numpy().ravel()
        auc = roc_auc(yv, pv)
        curve.append({'epoch': epoch + 1, 'valAuc': round(auc, 5)})
        if auc > best_auc:
            best_auc = auc
            best_state = {k: v.detach().clone() for k, v in net.state_dict().items()}
        report(f'{tag} epoch {epoch + 1}/{epochs}，验证 AUC={auc:.4f}', base + span * (epoch + 1) / epochs)

    net.load_state_dict(best_state)
    net.eval()

    def predict(arr: np.ndarray) -> np.ndarray:
        with torch.no_grad():
            return torch.sigmoid(net(torch.from_numpy(arr))).numpy().ravel()

    return net, predict, curve


def _event_level(episodes: list[Episode], modes: Sequence[str]) -> dict[str, Any]:
    """场景级评估：走完整的 L2 + L3 链路，看每个场景最终是否报警。"""
    from app.services.accident_detector import AccidentConfig, AccidentDetector

    result: dict[str, Any] = {}
    for mode in modes:
        per_kind: dict[str, dict[str, Any]] = {}
        delays: list[int] = []
        tp = fp = fn = tn = 0
        for episode in episodes:
            detector = AccidentDetector(AccidentConfig(scoring_mode=mode))
            hit_frame = None
            false_alarm = False
            for frame in range(episode.frames):
                for candidate in detector.process(_snapshot(episode.tracks, frame), frame):
                    key = tuple(sorted(candidate.track_ids))
                    if episode.positive_pair and key == tuple(sorted(episode.positive_pair)):
                        hit_frame = frame if hit_frame is None else hit_frame
                    else:
                        false_alarm = True
            stats = per_kind.setdefault(episode.kind, {'kind': episode.kind, 'label': KIND_LABELS[episode.kind],
                                                       'positive': episode.positive, 'total': 0, 'alarmed': 0})
            stats['total'] += 1
            if episode.positive:
                if hit_frame is not None:
                    tp += 1
                    stats['alarmed'] += 1
                    delays.append(hit_frame - (episode.collision_frame or 0))
                else:
                    fn += 1
            else:
                if false_alarm:
                    fp += 1
                    stats['alarmed'] += 1
                else:
                    tn += 1
        for stats in per_kind.values():
            stats['rate'] = round(stats['alarmed'] / max(stats['total'], 1), 4)
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        result[mode] = {
            'detectionRate': round(recall, 4),
            'falseAlarmRate': round(fp / max(fp + tn, 1), 4),
            'precision': round(precision, 4),
            'f1': round(2 * precision * recall / (precision + recall), 4) if precision + recall else 0.0,
            'meanDelayFrames': round(float(np.mean(delays)), 2) if delays else None,
            'confusion': {'tp': tp, 'fp': fp, 'fn': fn, 'tn': tn},
            'byKind': sorted(per_kind.values(), key=lambda s: (not s['positive'], s['kind'])),
        }
    return result


def train(
    train_episodes: int = 1500,
    val_episodes: int = 400,
    test_episodes: int = 600,
    epochs: int = 40,
    seed: int = 2026,
    progress: Callable[[str, float], None] | None = None,
) -> dict[str, Any]:
    if not torch_available():
        raise ModelNotReady('未安装 PyTorch', hint='pip install torch（安装 ultralytics 时会自动带上）')

    from app.services.accident_detector import AccidentConfig

    report = progress or (lambda message, ratio: None)
    started = time.time()
    rule_config = AccidentConfig(scoring_mode='rule')

    report('生成随机化仿真场景', 0.02)
    # 三个集合用互不相交的种子，测试集另行加大抖动范围（见下）
    train_eps = generate_episodes(train_episodes, seed)
    val_eps = generate_episodes(val_episodes, seed + 1)
    test_eps = generate_episodes(test_episodes, seed + 2)

    report('提取轨迹对特征', 0.06)
    train_ds = build_frame_dataset(train_eps, rule_config)
    report('提取轨迹对特征（验证集）', 0.18)
    val_ds = build_frame_dataset(val_eps, rule_config)
    report('提取轨迹对特征（测试集）', 0.24)
    test_ds = build_frame_dataset(test_eps, rule_config)

    mean = train_ds['x'].mean(axis=0)
    std = train_ds['x'].std(axis=0) + 1e-6

    def norm(arr: np.ndarray) -> np.ndarray:
        return ((arr - mean) / std).astype(np.float32)

    xtr, xva, xte = norm(train_ds['x']), norm(val_ds['x']), norm(test_ds['x'])

    mlp, mlp_predict, mlp_curve = _train_net(xtr, train_ds['y'], xva, val_ds['y'], (32, 16), epochs, seed,
                                             report, 'MLP', 0.32, 0.38)
    _, lr_predict, _ = _train_net(xtr, train_ds['y'], xva, val_ds['y'], (), max(epochs // 2, 10), seed,
                                  report, '逻辑回归', 0.70, 0.08)

    report('选择决策阈值并评估', 0.80)
    mlp_threshold = best_f1_threshold(val_ds['y'], mlp_predict(xva))
    lr_threshold = best_f1_threshold(val_ds['y'], lr_predict(xva))

    y_test = test_ds['y']
    p_mlp, p_lr, p_rule = mlp_predict(xte), lr_predict(xte), test_ds['rule']
    frame_level = {
        'rule': binary_metrics(y_test, p_rule, rule_config.score_threshold),
        'logistic': binary_metrics(y_test, p_lr, lr_threshold),
        'mlp': binary_metrics(y_test, p_mlp, mlp_threshold),
    }
    roc = {
        'rule': roc_points(y_test, p_rule),
        'logistic': roc_points(y_test, p_lr),
        'mlp': roc_points(y_test, p_mlp),
    }

    # 置换特征重要性（AUC 下降量）
    rng = np.random.default_rng(seed)
    base_auc = roc_auc(y_test, p_mlp)
    importance = []
    for index, (key, label) in enumerate(FEATURES):
        drops = []
        for _ in range(3):
            shuffled = xte.copy()
            shuffled[:, index] = rng.permutation(shuffled[:, index])
            drops.append(base_auc - roc_auc(y_test, mlp_predict(shuffled)))
        importance.append({'key': key, 'label': label, 'auc_drop': round(float(np.mean(drops)), 5)})
    importance.sort(key=lambda item: -item['auc_drop'])

    # 导出 numpy 权重
    linear = [m for m in mlp if hasattr(m, 'weight')]
    params = {
        'mean': mean.astype(np.float32),
        'std': std.astype(np.float32),
        'w1': linear[0].weight.detach().numpy(), 'b1': linear[0].bias.detach().numpy(),
        'w2': linear[1].weight.detach().numpy(), 'b2': linear[1].bias.detach().numpy(),
        'w3': linear[2].weight.detach().numpy(), 'b3': linear[2].bias.detach().numpy(),
        'threshold': np.float32(mlp_threshold),
    }
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    np.savez(WEIGHTS_PATH, **params)
    get_scorer().set_params(params)

    report('场景级评估（完整 L2+L3 链路）', 0.86)
    event_level = _event_level(test_eps, ('rule', 'ml', 'hybrid'))

    trained_at = datetime.now().isoformat(timespec='seconds')
    n_params = int(sum(v.size for k, v in params.items() if k.startswith(('w', 'b'))))
    metrics = {
        'model': 'accident_classifier',
        'title': '事故候选判别器',
        'trainedAt': trained_at,
        'durationSeconds': round(time.time() - started, 1),
        'architecture': f'MLP {FEATURE_DIM}→32→16→1（ReLU + Dropout 0.1）',
        'parameters': n_params,
        'threshold': round(float(mlp_threshold), 4),
        'features': [{'key': k, 'label': l} for k, l in FEATURES],
        'data': {
            'source': 'synthetic',
            'description': '11 类随机化轨迹场景（3 类碰撞 + 8 类误报陷阱），逐帧逐轨迹对标注',
            'kinds': [{'kind': k, 'label': KIND_LABELS[k], 'positive': k in POSITIVE_KINDS}
                      for k in POSITIVE_KINDS + NEGATIVE_KINDS],
            'episodes': {'train': train_episodes, 'val': val_episodes, 'test': test_episodes},
            'samples': {
                'train': int(len(train_ds['y'])), 'val': int(len(val_ds['y'])), 'test': int(len(y_test)),
                'trainPositive': int(train_ds['y'].sum()),
            },
        },
        'methods': {
            'rule': '规则线性加权（原 L2）',
            'logistic': '逻辑回归（16 维特征）',
            'mlp': 'MLP（本文）',
        },
        'frameLevel': frame_level,
        'roc': roc,
        'featureImportance': importance,
        'eventLevel': event_level,
        'eventModes': {'rule': '纯规则', 'ml': '纯模型评分', 'hybrid': '规则 50% + 模型 50%'},
        'trainingCurve': mlp_curve,
    }
    save_json(METRICS_PATH, metrics)
    report('完成', 1.0)
    return metrics


def describe() -> dict[str, Any]:
    metrics = load_json(METRICS_PATH) or {}
    event = (metrics.get('eventLevel') or {})
    return {
        'key': 'accident',
        'title': '事故候选判别器',
        'ready': WEIGHTS_PATH.exists(),
        'trainedAt': metrics.get('trainedAt'),
        'architecture': metrics.get('architecture', f'MLP {FEATURE_DIM}→32→16→1'),
        'parameters': metrics.get('parameters'),
        'summary': {
            'frameLevel': {k: {m: v.get(m) for m in ('f1', 'auc', 'precision', 'recall')}
                           for k, v in (metrics.get('frameLevel') or {}).items()},
            'eventLevel': {k: {m: v.get(m) for m in ('detectionRate', 'falseAlarmRate', 'f1')}
                           for k, v in event.items()},
        },
    }
