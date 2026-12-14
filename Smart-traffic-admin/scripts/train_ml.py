"""
离线训练机器学习模型
====================

用法（在 Smart-traffic-admin 目录下）::

    .venv\\Scripts\\python.exe scripts\\train_ml.py             # 训练全部两个模型
    .venv\\Scripts\\python.exe scripts\\train_ml.py --only flow
    .venv\\Scripts\\python.exe scripts\\train_ml.py --only accident

产物写入 ``models/ml/``：
- ``flow_forecaster.pt`` / ``flow_forecaster_metrics.json``
- ``accident_classifier.npz`` / ``accident_classifier_metrics.json``
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ml import accident_classifier, flow_forecast  # noqa: E402


def _progress(prefix: str):
    def _cb(msg: str, ratio: float) -> None:
        pct = int(ratio * 100)
        print(f'  [{prefix}] {pct:3d}%  {msg}', flush=True)

    return _cb


def _print_flow(metrics: dict) -> None:
    print('\n=== 路段短时交通流预测（测试集）===')
    print(f"  架构: {metrics['architecture']}  参数量: {metrics['parameters']}  耗时: {metrics['durationSeconds']}s")
    print(f"  总体 MAE  — GRU: {metrics['overall']['gru']['mae']:.4f} | "
          f"Persistence: {metrics['overall']['persistence']['mae']:.4f} | "
          f"HA: {metrics['overall']['historicalAverage']['mae']:.4f}")
    imp = metrics['improvement']
    print(f"  MAE 改善  — 相比持续性 {imp['vsPersistence']:+.2f}% | 相比历史均值 {imp['vsHistoricalAverage']:+.2f}%")
    print(f"  {'步长':<8}{'GRU MAE':>10}{'Persist MAE':>13}{'HA MAE':>10}{'等级准确率':>12}")
    for row in metrics['horizons']:
        print(f"  +{row['minutes']:<6d}m"
              f"{row['gru']['mae']:>10.4f}"
              f"{row['persistence']['mae']:>13.4f}"
              f"{row['historicalAverage']['mae']:>10.4f}"
              f"{row['gru']['levelAccuracy'] * 100:>11.1f}%")


def _print_accident(metrics: dict) -> None:
    print('\n=== 事故候选判别器（测试集）===')
    print(f"  架构: {metrics['architecture']}  参数量: {metrics['parameters']}  耗时: {metrics['durationSeconds']}s")
    print('  [帧级对比]')
    print(f"  {'方法':<12}{'Precision':>11}{'Recall':>10}{'F1':>10}{'AUC':>10}{'FPR':>10}")
    for key in ('rule', 'logistic', 'mlp'):
        m = metrics['frameLevel'][key]
        print(f"  {key:<12}{m['precision']:>11.4f}{m['recall']:>10.4f}{m['f1']:>10.4f}"
              f"{(m['auc'] or 0.0):>10.4f}{m['falsePositiveRate']:>10.4f}")
    print('  [场景级对比（完整 L2+L3 链路）]')
    print(f"  {'模式':<12}{'检出率':>10}{'误报率':>10}{'F1':>10}{'平均延迟(帧)':>14}")
    for key in ('rule', 'ml', 'hybrid'):
        m = metrics['eventLevel'][key]
        delay = f"{m['meanDelayFrames']:.2f}" if m['meanDelayFrames'] is not None else '—'
        print(f"  {key:<12}{m['detectionRate']:>10.4f}{m['falseAlarmRate']:>10.4f}{m['f1']:>10.4f}{delay:>14}")
    top = ', '.join(f"{item['label']}({item['auc_drop']:+.4f})" for item in metrics['featureImportance'][:5])
    print(f'  Top-5 重要特征: {top}')


def main() -> int:
    parser = argparse.ArgumentParser(description='训练智能交通平台机器学习模型')
    parser.add_argument('--only', choices=('all', 'flow', 'accident'), default='all')
    parser.add_argument('--seed', type=int, default=2026)
    args = parser.parse_args()

    if args.only in ('all', 'flow'):
        print('>>> 开始训练：路段短时交通流预测（GRU + HA 残差）')
        flow_m = flow_forecast.train(seed=args.seed, progress=_progress('FLOW'))
        _print_flow(flow_m)

    if args.only in ('all', 'accident'):
        print('\n>>> 开始训练：事故候选判别器（MLP）')
        acc_m = accident_classifier.train(seed=args.seed, progress=_progress('ACC '))
        _print_accident(acc_m)

    print('\n全部训练完成。产物位于 Smart-traffic-admin/models/ml/')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
