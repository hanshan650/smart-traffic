"""
路段历史事故数量预测（NYPD 2015–2025 真实事故数据驱动）
======================================================

任务定义
--------
基于往年各路段的月度真实事故统计（过去 12 个月的 ``[事故数, 受伤人数]`` 与月份周期特征），
预测未来 **6 个月**（``+1m`` 至 ``+6m``）各路段的事故数量，并给出风险等级与同比/环比趋势。

真实数据集：NYPD Motor Vehicle Collisions（2015–2025）
------------------------------------------------------
- 来源：纽约市开放数据平台（``data.cityofnewyork.us``, ``h9gi-nx95``）
- 跨度：2015-01 至 2025-12，共 11 年（132 个月）
- 规模：事故量 Top 45 条高发快速路/主干道，5,457 条真实月度聚合记录
- 时间顺序切分（严格避免未来泄露）：
  - 训练集：2015–2022（8 年）
  - 验证集：2023（1 年，早停选模）
  - 测试集：2024–2025（2 年，独立评估）

模型：GRU 编码器 + 季节/近期先验残差
------------------------------------
::

    过去 12 月序列 (12×2) ──► GRU(32) ──► h ─┐
    月份 sin/cos + 路段尺度 (3) ─────────────┼──► MLP(48) ──► Δ (6) ──┐
    先验基线（0.5·去年同期 + 0.5·近3月均值） ─┘                        ├──► ŷ = max(0, prior + Δ)
                                       └───────────────────────────────┘

对比基线（在 2024–2025 真实测试集上同口径评估）
------------------------------------------------
- **Seasonal Naive（去年同期）**：预测未来第 k 个月 = 去年同月事故数
- **Moving Average（近 3 月均值）**：预测未来 6 个月 = 过去 3 个月平均事故数
"""
from __future__ import annotations

import csv
import math
import os
import threading
import time
from collections import defaultdict
from datetime import datetime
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
    torch_available,
)

HISTORY_MONTHS = 12
HORIZON_MONTHS = 6
REPORT_HORIZONS = (1, 3, 6)  # 未来 1 / 3 / 6 个月

CHECKPOINT_PATH = MODEL_DIR / 'accident_forecaster.pt'
METRICS_PATH = MODEL_DIR / 'accident_forecaster_metrics.json'
BUNDLED_CSV = MODEL_DIR / 'nyc_road_monthly_crashes.csv'

# 风险等级（按未来 1 个月预测事故数占该路段历史均值的相对水平或绝对量划分）
RISK_LABELS = {'low': '低风险', 'medium': '中风险', 'high': '高风险', 'critical': '极高风险'}


def find_crash_csv() -> Path | None:
    env = os.environ.get('NYC_CRASHES_CSV', '').strip()
    candidates = [
        Path(env) if env else None,
        Path(__file__).resolve().parents[4] / 'dataset' / 'NYC_Crashes' / 'nyc_road_monthly_crashes.csv',
        BUNDLED_CSV,
    ]
    for path in candidates:
        if path is not None and path.is_file():
            return path
    return None


def _all_months(start_ym: str = '2015-01', end_ym: str = '2025-12') -> list[str]:
    sy, sm = map(int, start_ym.split('-'))
    ey, em = map(int, end_ym.split('-'))
    out: list[str] = []
    y, m = sy, sm
    while (y, m) <= (ey, em):
        out.append(f'{y:04d}-{m:02d}')
        m += 1
        if m > 12:
            m = 1
            y += 1
    return out


def _next_months(last_ym: str, count: int) -> list[str]:
    y, m = map(int, last_ym.split('-'))
    out: list[str] = []
    for _ in range(count):
        m += 1
        if m > 12:
            m = 1
            y += 1
        out.append(f'{y:04d}-{m:02d}')
    return out


def _load_crash_panel(csv_path: Path) -> dict[str, Any]:
    """将 CSV 整理为规则面板 ``(T_months, N_roads)``。"""
    months = _all_months('2015-01', '2025-12')
    month_idx = {ym: i for i, ym in enumerate(months)}

    raw: dict[str, dict[int, tuple[float, float]]] = defaultdict(dict)
    with csv_path.open('r', encoding='utf-8') as f:
        for row in csv.DictReader(f):
            ym = row['month'][:7]
            if ym not in month_idx:
                continue
            name = ' '.join(row['road_name'].strip().split())
            idx = month_idx[ym]
            c = float(row['crashes'])
            inj = float(row.get('injured') or 0)
            prev_c, prev_i = raw[name].get(idx, (0.0, 0.0))
            raw[name][idx] = (prev_c + c, prev_i + inj)

    # 筛选完整度 >= 80%（至少 105 个月有记录）且总事故数高的路段，按总量降序
    valid_roads: list[tuple[str, float]] = []
    for name, entries in raw.items():
        if len(entries) >= int(len(months) * 0.80):
            valid_roads.append((name, sum(v[0] for v in entries.values())))
    valid_roads.sort(key=lambda item: -item[1])
    road_names = [name for name, _ in valid_roads]

    t_len, n_roads = len(months), len(road_names)
    crashes = np.zeros((t_len, n_roads), dtype=np.float32)
    injured = np.zeros((t_len, n_roads), dtype=np.float32)
    for r_idx, name in enumerate(road_names):
        for m_idx, (c, inj) in raw[name].items():
            crashes[m_idx, r_idx] = c
            injured[m_idx, r_idx] = inj

    return {
        'months': months,
        'road_names': road_names,
        'crashes': crashes,
        'injured': injured,
    }


def _month_static(ym: str, scale_log: float) -> np.ndarray:
    m = int(ym.split('-')[1])
    ang = (m - 1) / 12.0 * 2.0 * math.pi
    return np.array([math.sin(ang), math.cos(ang), scale_log], dtype=np.float32)


def _prior_for(c_hist: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """给定过去 12 个月事故数 ``c_hist``，返回 ``(近3月均值先验, 去年同期, 近3月均值)``。"""
    seasonal = c_hist[:HORIZON_MONTHS].astype(np.float32)
    ma3 = np.full(HORIZON_MONTHS, float(np.mean(c_hist[-3:])), dtype=np.float32)
    return ma3, seasonal, ma3


def _build_samples(
    crashes: np.ndarray,
    injured: np.ndarray,
    months: list[str],
    scales: np.ndarray,
    indices: range,
) -> dict[str, np.ndarray]:
    n_roads = crashes.shape[1]
    seqs, statics, priors, seasonals, ma3s, targets, scales_out = [], [], [], [], [], [], []
    for r in range(n_roads):
        for t in indices:
            c_win = crashes[t - HISTORY_MONTHS + 1 : t + 1, r]
            i_win = injured[t - HISTORY_MONTHS + 1 : t + 1, r]
            y_true = crashes[t + 1 : t + 1 + HORIZON_MONTHS, r]
            prior, seasonal, ma3 = _prior_for(c_win)
            # 窗口局部尺度（近 3 月均值）：天然适配跨年份的水平漂移（如 2020 年后总体下降），
            # 让 GRU 专注学习相对近期水平的季节性与趋势残差
            sc = max(float(np.mean(c_win[-3:])), 5.0)
            sc_log = math.log1p(sc) / 6.0

            seqs.append(np.stack([c_win / sc, i_win / sc], axis=-1))
            statics.append(_month_static(months[t], sc_log))
            priors.append(prior / sc)
            seasonals.append(seasonal)
            ma3s.append(ma3)
            targets.append(y_true)
            scales_out.append(sc)

    return {
        'seq': np.asarray(seqs, dtype=np.float32),
        'static': np.asarray(statics, dtype=np.float32),
        'prior_norm': np.asarray(priors, dtype=np.float32),
        'seasonal': np.asarray(seasonals, dtype=np.float32),
        'ma3': np.asarray(ma3s, dtype=np.float32),
        'target': np.asarray(targets, dtype=np.float32),
        'scale': np.asarray(scales_out, dtype=np.float32),
    }


def _build_model(hidden: int = 32):
    import torch
    from torch import nn

    class AccidentForecaster(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.gru = nn.GRU(input_size=2, hidden_size=hidden, batch_first=True)
            self.head = nn.Sequential(
                nn.Linear(hidden + 3 + HORIZON_MONTHS, 48),
                nn.ReLU(),
                nn.Dropout(0.1),
                nn.Linear(48, HORIZON_MONTHS),
            )

        def forward(self, seq: torch.Tensor, static: torch.Tensor, prior: torch.Tensor) -> torch.Tensor:
            _, h = self.gru(seq)
            z = torch.cat([h[-1], static, prior], dim=1)
            # 有界残差（±25% 相对先验），避免 2020 疫情突变年导致的过度外推
            return torch.relu(prior * (1.0 + 0.25 * torch.tanh(self.head(z))))

    return AccidentForecaster()


def _risk_level(next1m: float, road_avg: float) -> str:
    if next1m >= 120 or (road_avg > 0 and next1m >= road_avg * 1.25):
        return 'critical'
    if next1m >= 70 or (road_avg > 0 and next1m >= road_avg * 1.05):
        return 'high'
    if next1m >= 35:
        return 'medium'
    return 'low'


# ==========================================================================
# 训练
# ==========================================================================


def train(
    epochs: int = 45,
    hidden: int = 32,
    seed: int = 2026,
    progress: Callable[[str, float], None] | None = None,
) -> dict[str, Any]:
    if not torch_available():
        raise ModelNotReady('未安装 PyTorch', hint='pip install torch')

    csv_path = find_crash_csv()
    if csv_path is None:
        raise ModelNotReady(
            '未找到 NYPD 真实事故数据集（nyc_road_monthly_crashes.csv）',
            hint='请先运行 python scripts/fetch_real_datasets.py 下载数据集',
        )

    import torch

    report = progress or (lambda msg, r: None)
    set_seed(seed)
    started = time.time()

    report(f'加载真实数据集 ({csv_path.name})', 0.05)
    panel = _load_crash_panel(csv_path)
    months = panel['months']
    road_names = panel['road_names']
    crashes, injured = panel['crashes'], panel['injured']
    t_len, n_roads = crashes.shape

    # 时间切分：2015-2022 训练（索引 0..95），2023 验证（96..107），2024-2025 测试（108..131）
    train_end = months.index('2023-01')
    val_end = months.index('2024-01')

    # 仅用训练集均值作为各路段尺度，杜绝泄露
    scales = np.maximum(np.mean(crashes[:train_end], axis=0), 5.0).astype(np.float32)

    train_idx = range(HISTORY_MONTHS - 1, train_end - HORIZON_MONTHS)
    val_idx = range(train_end - 1, val_end - HORIZON_MONTHS)
    test_idx = range(val_end - 1, t_len - HORIZON_MONTHS)

    report('构建 2015–2025 时序样本', 0.12)
    tr = _build_samples(crashes, injured, months, scales, train_idx)
    va = _build_samples(crashes, injured, months, scales, val_idx)
    te = _build_samples(crashes, injured, months, scales, test_idx)

    model = _build_model(hidden)
    optimizer = torch.optim.AdamW(model.parameters(), lr=3e-3, weight_decay=1e-4)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=epochs)
    loss_fn = torch.nn.SmoothL1Loss(beta=0.1)

    seq_tr = torch.from_numpy(tr['seq'])
    st_tr = torch.from_numpy(tr['static'])
    pr_tr = torch.from_numpy(tr['prior_norm'])
    y_tr_norm = torch.from_numpy(tr['target'] / tr['scale'][:, None])

    seq_va = torch.from_numpy(va['seq'])
    st_va = torch.from_numpy(va['static'])
    pr_va = torch.from_numpy(va['prior_norm'])

    n = len(seq_tr)
    batch = 128
    best_val, best_state = float('inf'), None
    curve: list[dict[str, float]] = []

    for epoch in range(epochs):
        model.train()
        perm = torch.randperm(n)
        running = 0.0
        for start in range(0, n, batch):
            idx = perm[start : start + batch]
            pred = model(seq_tr[idx], st_tr[idx], pr_tr[idx])
            loss = loss_fn(pred, y_tr_norm[idx])
            optimizer.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
            running += float(loss.detach()) * len(idx)
        scheduler.step()

        model.eval()
        with torch.no_grad():
            va_pred = model(seq_va, st_va, pr_va).numpy() * va['scale'][:, None]
        va_mae = float(np.mean(np.abs(va_pred - va['target'])))
        curve.append({'epoch': epoch + 1, 'trainLoss': round(running / n, 5), 'valMae': round(va_mae, 3)})
        if va_mae < best_val:
            best_val = va_mae
            best_state = {k: v.detach().clone() for k, v in model.state_dict().items()}
        report(f'训练 epoch {epoch + 1}/{epochs}，验证 MAE={va_mae:.2f} 起/月', 0.15 + 0.75 * (epoch + 1) / epochs)

    assert best_state is not None
    model.load_state_dict(best_state)
    model.eval()

    report('2024–2025 真实测试集评估', 0.93)
    with torch.no_grad():
        gru_pred = model(
            torch.from_numpy(te['seq']),
            torch.from_numpy(te['static']),
            torch.from_numpy(te['prior_norm']),
        ).numpy() * te['scale'][:, None]

    methods = {
        'gru': gru_pred,
        'movingAverage': te['ma3'],
        'seasonalNaive': te['seasonal'],
    }
    method_labels = {
        'gru': 'GRU + 季节先验残差（本文）',
        'movingAverage': '近 3 月均值基线',
        'seasonalNaive': '去年同期基线',
    }

    horizons = []
    for step in REPORT_HORIZONS:
        row: dict[str, Any] = {'months': step}
        for key, pred in methods.items():
            # step=1/3/6 评估第 step 个月的月度事故数预测误差
            row[key] = regression_metrics(te['target'][:, step - 1], pred[:, step - 1])
        horizons.append(row)

    overall = {key: regression_metrics(te['target'], pred) for key, pred in methods.items()}
    gain = {
        'vsMovingAverage': round((1 - overall['gru']['mae'] / overall['movingAverage']['mae']) * 100, 2),
        'vsSeasonalNaive': round((1 - overall['gru']['mae'] / overall['seasonalNaive']['mae']) * 100, 2),
    }

    from app.services import road_network

    shanghai_roads = road_network.list_segments()
    mapped = {seg.id: road_names[i % len(road_names)] for i, seg in enumerate(shanghai_roads)}

    params = sum(p.numel() for p in model.parameters())
    trained_at = datetime.now().isoformat(timespec='seconds')
    metrics = {
        'model': 'accident_forecaster',
        'title': '路段历史事故数量预测',
        'trainedAt': trained_at,
        'durationSeconds': round(time.time() - started, 1),
        'architecture': f'GRU({hidden}) + MLP(48) 残差于季节/近期先验',
        'parameters': int(params),
        'task': {
            'historyMonths': HISTORY_MONTHS,
            'horizonMonths': HORIZON_MONTHS,
            'target': '路段月度事故数量（起/月）',
        },
        'data': {
            'source': 'nypd_collisions',
            'description': (
                f'纽约交警（NYPD Motor Vehicle Collisions）2015–2025 真实路段月度事故统计'
                f'（Top {n_roads} 条高发路段，{t_len} 个月）'
            ),
            'roads': n_roads,
            'months': t_len,
            'split': {'train': '2015–2022', 'val': '2023', 'test': '2024–2025'},
            'samples': {'train': int(n), 'val': int(len(va['target'])), 'test': int(len(te['target']))},
            'roadMapping': mapped,
        },
        'methods': method_labels,
        'overall': overall,
        'horizons': horizons,
        'improvement': gain,
        'trainingCurve': curve,
    }

    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    # 保存最近 24 个月的真实面板（供前端展示近 2 年真实历史 + 未来 6 个月预测）
    keep = 24
    torch.save(
        {
            'state_dict': best_state,
            'hidden': hidden,
            'scales': scales[: len(shanghai_roads)],
            'road_ids': [s.id for s in shanghai_roads],
            'source_roads': [road_names[i % len(road_names)] for i in range(len(shanghai_roads))],
            'recent_months': months[-keep:],
            'recent_crashes': crashes[-keep:, : len(shanghai_roads)],
            'recent_injured': injured[-keep:, : len(shanghai_roads)],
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


class AccidentForecastService:
    """路段未来 6 个月事故数量预测服务（进程内单例）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._model = None
        self._ckpt: dict[str, Any] | None = None

    def reload(self) -> None:
        with self._lock:
            self._model = None
            self._ckpt = None

    def _ensure_loaded(self) -> None:
        if self._model is not None:
            return
        with self._lock:
            if self._model is not None:
                return
            if not torch_available():
                raise ModelNotReady('未安装 PyTorch', hint='pip install torch')
            if not CHECKPOINT_PATH.exists():
                raise ModelNotReady('路段事故预测模型尚未训练')

            import torch

            ckpt = torch.load(CHECKPOINT_PATH, map_location='cpu', weights_only=False)
            model = _build_model(int(ckpt.get('hidden', 32)))
            model.load_state_dict(ckpt['state_dict'])
            model.eval()
            self._ckpt = ckpt
            self._model = model

    def forecast(self, road_ids: list[str] | None = None) -> list[dict[str, Any]]:
        self._ensure_loaded()
        import torch

        from app.services import road_network

        assert self._ckpt is not None
        ckpt = self._ckpt
        rid_index = {rid: i for i, rid in enumerate(ckpt['road_ids'])}
        segments = [s for s in road_network.list_segments() if road_ids is None or s.id in road_ids]
        if not segments:
            return []

        months: list[str] = list(ckpt['recent_months'])
        future_months = _next_months(months[-1], HORIZON_MONTHS)
        crashes_mat: np.ndarray = np.asarray(ckpt['recent_crashes'], dtype=np.float32)
        injured_mat: np.ndarray = np.asarray(ckpt['recent_injured'], dtype=np.float32)
        scales: np.ndarray = np.asarray(ckpt['scales'], dtype=np.float32)
        source_roads: list[str] = list(ckpt['source_roads'])

        seqs, statics, priors, meta = [], [], [], []
        for seg in segments:
            idx = rid_index.get(seg.id, 0)
            c_all = crashes_mat[:, idx]
            i_all = injured_mat[:, idx]
            c_win = c_all[-HISTORY_MONTHS:]
            i_win = i_all[-HISTORY_MONTHS:]
            sc = max(float(np.mean(c_win[-3:])), 5.0)
            prior, seasonal, ma3 = _prior_for(c_win)

            seqs.append(np.stack([c_win / sc, i_win / sc], axis=-1))
            statics.append(_month_static(months[-1], math.log1p(sc) / 6.0))
            priors.append(prior / sc)
            meta.append((seg, idx, c_all, i_all, sc, seasonal, ma3))

        with torch.no_grad():
            pred_norm = self._model(
                torch.from_numpy(np.asarray(seqs, dtype=np.float32)),
                torch.from_numpy(np.asarray(statics, dtype=np.float32)),
                torch.from_numpy(np.asarray(priors, dtype=np.float32)),
            ).numpy()

        results = []
        for (seg, idx, c_all, i_all, sc, seasonal, ma3), y_norm in zip(meta, pred_norm):
            y = np.maximum(0.0, y_norm * sc)
            last_year_avg = float(np.mean(c_all[-12:]))
            next1m = float(y[0])
            next3m_sum = float(np.sum(y[:3]))
            next6m_sum = float(np.sum(y[:6]))
            prev3m_sum = float(np.sum(c_all[-3:]))
            delta_ratio = (next3m_sum - prev3m_sum) / max(prev3m_sum, 1.0)
            trend = 'rising' if delta_ratio > 0.08 else 'falling' if delta_ratio < -0.08 else 'stable'
            risk = _risk_level(next1m, last_year_avg)

            results.append({
                'roadId': seg.id,
                'roadName': seg.name,
                'sourceRoadName': source_roads[idx],
                'dataSource': 'nypd_collisions',
                'lastMonth': months[-1],
                'lastMonthCrashes': int(round(float(c_all[-1]))),
                'lastYearMonthlyAvg': round(last_year_avg, 1),
                'next1m': round(next1m, 1),
                'next3mTotal': round(next3m_sum, 1),
                'next6mTotal': round(next6m_sum, 1),
                'trend': trend,
                'riskLevel': risk,
                'riskLabel': RISK_LABELS[risk],
                'history': [
                    {'month': m, 'crashes': int(round(float(c))), 'injured': int(round(float(inj)))}
                    for m, c, inj in zip(months, c_all, i_all)
                ],
                'forecast': [
                    {
                        'month': m,
                        'predicted': round(float(p), 1),
                        'seasonalNaive': round(float(sn), 1),
                        'movingAverage': round(float(ma), 1),
                    }
                    for m, p, sn, ma in zip(future_months, y, seasonal, ma3)
                ],
            })
        return results

    def describe(self) -> dict[str, Any]:
        metrics = load_json(METRICS_PATH) or {}
        return {
            'key': 'accident',
            'title': '路段历史事故数量预测',
            'ready': CHECKPOINT_PATH.exists() and torch_available(),
            'trainedAt': metrics.get('trainedAt'),
            'architecture': metrics.get('architecture', 'GRU + 季节先验残差'),
            'parameters': metrics.get('parameters'),
            'dataSource': (metrics.get('data') or {}).get('source', 'nypd_collisions'),
            'summary': {
                'overall': metrics.get('overall'),
                'improvement': metrics.get('improvement'),
            },
        }


_SERVICE = AccidentForecastService()


def get_service() -> AccidentForecastService:
    return _SERVICE
