"""
离线训练机器学习模型（真实数据集）
==================================

1. 路段短时车流量预测：Caltrans PeMS08（5 分钟粒度，170 检测器，62 天）
2. 路段历史事故数量预测：NYPD Motor Vehicle Collisions（2015–2025，Top 45 高发路段）

用法（在 Smart-traffic-admin 目录下）::

    .venv\\Scripts\\python.exe scripts\\train_ml.py             # 训练全部两个模型
    .venv\\Scripts\\python.exe scripts\\train_ml.py --only flow
    .venv\\Scripts\\python.exe scripts\\train_ml.py --only accident
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ml import accident_forecast, flow_forecast  # noqa: E402


def _progress(prefix: str):
    def _cb(msg: str, ratio: float) -> None:
        pct = int(ratio * 100)
        print(f'  [{prefix}] {pct:3d}%  {msg}', flush=True)

    return _cb


def _print_flow(metrics: dict) -> None:
    print('\n=== ① 路段短时车流量预测（测试集）===')
    print(f"  数据源: {metrics['data']['source']} — {metrics['data']['description']}")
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
    print('\n=== ② 路段历史事故数量预测（2024–2025 真实测试集）===')
    print(f"  数据源: {metrics['data']['source']} — {metrics['data']['description']}")
    print(f"  架构: {metrics['architecture']}  参数量: {metrics['parameters']}  耗时: {metrics['durationSeconds']}s")
    print(f"  总体 MAE  — GRU: {metrics['overall']['gru']['mae']:.2f} 起/月 | "
          f"近3月均值: {metrics['overall']['movingAverage']['mae']:.2f} | "
          f"去年同期: {metrics['overall']['seasonalNaive']['mae']:.2f}")
    imp = metrics['improvement']
    print(f"  MAE 改善  — 相比近3月均值 {imp['vsMovingAverage']:+.2f}% | 相比去年同期 {imp['vsSeasonalNaive']:+.2f}%")
    print(f"  {'步长':<8}{'GRU MAE':>10}{'近3月 MAE':>12}{'去年同期 MAE':>14}{'GRU RMSE':>11}")
    for row in metrics['horizons']:
        print(f"  +{row['months']:<5d}月"
              f"{row['gru']['mae']:>10.2f}"
              f"{row['movingAverage']['mae']:>12.2f}"
              f"{row['seasonalNaive']['mae']:>14.2f}"
              f"{row['gru']['rmse']:>11.2f}")


def main() -> int:
    parser = argparse.ArgumentParser(description='训练智能交通平台机器学习模型（真实数据集）')
    parser.add_argument('--only', choices=('all', 'flow', 'accident'), default='all')
    parser.add_argument('--seed', type=int, default=2026)
    args = parser.parse_args()

    if args.only in ('all', 'flow'):
        print('>>> 开始训练：路段短时车流量预测（PeMS08 真实高速数据）')
        flow_m = flow_forecast.train(seed=args.seed, progress=_progress('FLOW'))
        _print_flow(flow_m)

    if args.only in ('all', 'accident'):
        print('\n>>> 开始训练：路段历史事故数量预测（NYPD 2015–2025 真实路段事故数据）')
        acc_m = accident_forecast.train(seed=args.seed, progress=_progress('ACC '))
        _print_accident(acc_m)

    print('\n全部训练完成。产物位于 Smart-traffic-admin/models/ml/')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
