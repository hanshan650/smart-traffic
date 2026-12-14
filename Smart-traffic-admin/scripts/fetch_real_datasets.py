"""
下载真实公开数据集
==================
1. PeMS08（加州高速 5 分钟车流量/车速，62 天 × 170 检测器）
   → ``dataset/PEMS08/pems08.npz``
2. NYPD Motor Vehicle Collisions（纽约交警 2015–2025 按路段按月真实事故统计）
   → ``dataset/NYC_Crashes/nyc_road_monthly_crashes.csv``
   并同步保存一份紧凑副本到 ``Smart-traffic-admin/models/ml/`` 供离线复现。

用法::

    .venv\\Scripts\\python.exe scripts\\fetch_real_datasets.py
"""
from __future__ import annotations

import csv
import json
import shutil
import urllib.parse
import urllib.request
from pathlib import Path

WORKSPACE_ROOT = Path(__file__).resolve().parents[3]
DATASET_DIR = WORKSPACE_ROOT / 'dataset'
MODEL_ML_DIR = Path(__file__).resolve().parents[1] / 'models' / 'ml'

PEMS08_URL = 'https://raw.githubusercontent.com/Davidham3/ASTGCN/master/data/PEMS08/pems08.npz'
NYC_API = 'https://data.cityofnewyork.us/resource/h9gi-nx95.json'


def fetch_pems08() -> Path:
    dest = DATASET_DIR / 'PEMS08' / 'pems08.npz'
    if dest.is_file() and dest.stat().st_size > 1_000_000:
        print(f'[PeMS08] 已存在: {dest} ({dest.stat().st_size:,} bytes)')
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f'[PeMS08] 正在下载: {PEMS08_URL}')
    urllib.request.urlretrieve(PEMS08_URL, dest)
    print(f'[PeMS08] 完成: {dest} ({dest.stat().st_size:,} bytes)')
    return dest


def fetch_nyc_crashes(top_n: int = 45) -> Path:
    dest = DATASET_DIR / 'NYC_Crashes' / 'nyc_road_monthly_crashes.csv'
    dest.parent.mkdir(parents=True, exist_ok=True)

    print('[NYC Crashes] 查询 2015–2025 事故量 Top 路段…')
    q1 = urllib.parse.urlencode({
        '$select': 'on_street_name, count(*) as total',
        '$where': (
            "crash_date >= '2015-01-01T00:00:00' AND crash_date < '2026-01-01T00:00:00' "
            'AND on_street_name IS NOT NULL'
        ),
        '$group': 'on_street_name',
        '$order': 'total DESC',
        '$limit': top_n,
    })
    top_rows = json.loads(urllib.request.urlopen(f'{NYC_API}?{q1}', timeout=30).read())
    roads = [r['on_street_name'].strip() for r in top_rows if r.get('on_street_name', '').strip()]
    # 去重（忽略多余空格）
    seen: set[str] = set()
    unique_roads: list[str] = []
    for name in roads:
        norm = ' '.join(name.upper().split())
        if norm not in seen:
            seen.add(norm)
            unique_roads.append(name)
    print(f'[NYC Crashes] 获取到 {len(unique_roads)} 条高发路段，正在拉取 11 年逐月记录…')

    in_clause = ','.join("'" + r.replace("'", "''") + "'" for r in unique_roads)
    q2 = urllib.parse.urlencode({
        '$select': (
            'date_trunc_ym(crash_date) as ym, on_street_name, '
            'count(*) as crashes, '
            'sum(number_of_persons_injured) as injured, '
            'sum(number_of_persons_killed) as killed'
        ),
        '$where': (
            "crash_date >= '2015-01-01T00:00:00' AND crash_date < '2026-01-01T00:00:00' "
            f'AND on_street_name in ({in_clause})'
        ),
        '$group': 'ym, on_street_name',
        '$order': 'on_street_name ASC, ym ASC',
        '$limit': 50000,
    })
    rows = json.loads(urllib.request.urlopen(f'{NYC_API}?{q2}', timeout=60).read())

    with dest.open('w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        writer.writerow(['month', 'road_name', 'crashes', 'injured', 'killed'])
        for r in rows:
            writer.writerow([
                r['ym'][:7],
                ' '.join(r['on_street_name'].strip().split()),
                int(r['crashes']),
                int(float(r.get('injured') or 0)),
                int(float(r.get('killed') or 0)),
            ])

    MODEL_ML_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copy2(dest, MODEL_ML_DIR / dest.name)
    print(f'[NYC Crashes] 完成: {len(rows)} 条月度记录 → {dest} ({dest.stat().st_size:,} bytes)')
    return dest


if __name__ == '__main__':
    fetch_pems08()
    fetch_nyc_crashes()
