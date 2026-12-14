"""
机器学习公共工具
================
模型目录、随机种子、评估指标。

指标全部用 numpy 手写而不引入 scikit-learn：本项目只需要少数几个指标，
为此多装一个几十 MB 的依赖不划算，且手写版本便于在论文里给出公式。
"""
from __future__ import annotations

import json
import math
import random
import zlib
from pathlib import Path
from typing import Any

import numpy as np

# Smart-traffic-admin/models/ml/
MODEL_DIR = Path(__file__).resolve().parents[2] / 'models' / 'ml'


class ModelNotReady(RuntimeError):
    """模型未训练或依赖缺失。"""

    def __init__(self, message: str, hint: str = '') -> None:
        super().__init__(message)
        self.hint = hint or '请先训练模型：python scripts/train_ml.py（或在「智能预测」页面点击重新训练）'

    def to_dict(self) -> dict[str, Any]:
        return {'success': False, 'error': str(self), 'hint': self.hint}


def torch_available() -> bool:
    try:
        import torch  # noqa: F401
    except Exception:  # pragma: no cover - 取决于运行环境
        return False
    return True


def set_seed(seed: int) -> None:
    random.seed(seed)
    np.random.seed(seed)
    try:
        import torch

        torch.manual_seed(seed)
    except Exception:  # pragma: no cover
        pass


def stable_seed(*parts: object) -> int:
    """由任意字段生成稳定的 32 位种子（Python 内置 hash 每次进程启动都会变）。"""
    text = '|'.join(str(part) for part in parts)
    return zlib.crc32(text.encode('utf-8')) & 0xFFFFFFFF


def save_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')


def load_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


# ==========================================================================
# 回归指标
# ==========================================================================


def regression_metrics(y_true: np.ndarray, y_pred: np.ndarray) -> dict[str, float]:
    """MAE / RMSE / MAPE。

    MAPE 只在真值 > 0.05 的样本上计算：夜间饱和度接近 0，
    分母趋零会让 MAPE 爆炸，失去可读性（交通预测文献的通行做法）。
    """
    y_true = np.asarray(y_true, dtype=np.float64).ravel()
    y_pred = np.asarray(y_pred, dtype=np.float64).ravel()
    err = y_pred - y_true

    mask = y_true > 0.05
    mape = float(np.mean(np.abs(err[mask]) / y_true[mask]) * 100) if mask.any() else float('nan')

    return {
        'mae': round(float(np.mean(np.abs(err))), 5),
        'rmse': round(float(np.sqrt(np.mean(err ** 2))), 5),
        'mape': round(mape, 3),
    }


# ==========================================================================
# 二分类指标
# ==========================================================================


def roc_auc(y_true: np.ndarray, scores: np.ndarray) -> float:
    """AUC = P(正样本得分 > 负样本得分)，用秩和（Mann-Whitney U）计算。"""
    y_true = np.asarray(y_true).astype(bool).ravel()
    scores = np.asarray(scores, dtype=np.float64).ravel()
    n_pos = int(y_true.sum())
    n_neg = int((~y_true).sum())
    if n_pos == 0 or n_neg == 0:
        return float('nan')

    order = np.argsort(scores, kind='mergesort')
    ranks = np.empty(len(scores), dtype=np.float64)
    sorted_scores = scores[order]

    # 平均秩处理并列
    i = 0
    while i < len(scores):
        j = i
        while j + 1 < len(scores) and sorted_scores[j + 1] == sorted_scores[i]:
            j += 1
        ranks[order[i : j + 1]] = (i + j) / 2.0 + 1.0
        i = j + 1

    rank_sum = ranks[y_true].sum()
    return float((rank_sum - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg))


def binary_metrics(
    y_true: np.ndarray,
    scores: np.ndarray,
    threshold: float,
) -> dict[str, Any]:
    y_true = np.asarray(y_true).astype(bool).ravel()
    scores = np.asarray(scores, dtype=np.float64).ravel()
    pred = scores >= threshold

    tp = int(np.sum(pred & y_true))
    fp = int(np.sum(pred & ~y_true))
    fn = int(np.sum(~pred & y_true))
    tn = int(np.sum(~pred & ~y_true))

    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    fpr = fp / (fp + tn) if fp + tn else 0.0
    accuracy = (tp + tn) / max(len(y_true), 1)
    auc = roc_auc(y_true, scores)

    return {
        'threshold': round(float(threshold), 4),
        'precision': round(precision, 4),
        'recall': round(recall, 4),
        'f1': round(f1, 4),
        'accuracy': round(accuracy, 4),
        'falsePositiveRate': round(fpr, 5),
        'auc': round(auc, 4) if not math.isnan(auc) else None,
        'confusion': {'tp': tp, 'fp': fp, 'fn': fn, 'tn': tn},
        'support': {'positive': int(y_true.sum()), 'negative': int((~y_true).sum())},
    }


def roc_points(y_true: np.ndarray, scores: np.ndarray, count: int = 40) -> list[dict[str, float]]:
    """按得分分位数取阈值，生成 ROC 曲线采样点（供前端绘图）。"""
    y_true = np.asarray(y_true).astype(bool).ravel()
    scores = np.asarray(scores, dtype=np.float64).ravel()
    n_pos = max(int(y_true.sum()), 1)
    n_neg = max(int((~y_true).sum()), 1)

    thresholds = np.unique(np.quantile(scores, np.linspace(0, 1, count)))
    points = [{'fpr': 1.0, 'tpr': 1.0}]
    for threshold in thresholds:
        pred = scores >= threshold
        points.append({
            'fpr': round(float(np.sum(pred & ~y_true) / n_neg), 4),
            'tpr': round(float(np.sum(pred & y_true) / n_pos), 4),
        })
    points.append({'fpr': 0.0, 'tpr': 0.0})
    points.sort(key=lambda p: (p['fpr'], p['tpr']))
    return points


def best_f1_threshold(y_true: np.ndarray, scores: np.ndarray) -> float:
    """在验证集上搜索 F1 最优阈值。"""
    best_t, best_f1 = 0.5, -1.0
    for threshold in np.linspace(0.05, 0.95, 91):
        f1 = binary_metrics(y_true, scores, float(threshold))['f1']
        if f1 > best_f1:
            best_t, best_f1 = float(threshold), f1
    return best_t
