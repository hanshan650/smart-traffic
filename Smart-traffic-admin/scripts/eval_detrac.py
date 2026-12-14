"""
UA-DETRAC 中国道路对照评测
==========================
用项目自身的检测器在 UA-DETRAC（北京 / 天津路口监控）上跑一遍，
输出单类（车辆）的 Precision / Recall / F1 / AP@0.5，按天气与序列分组。

为什么是"单类评测"
------------------
UA-DETRAC 的类别体系是 car / van / bus / others，而检测器用的是 COCO 的
car / bus / truck / motorcycle。两套类别定义**不存在严格映射**：
van 在不同国家指 MPV 还是厢式货车并不一致，others 里混着三轮车与工程车。

强行按类别映射会得到"看起来很低"的 mAP，但那衡量的是**类别定义差异**，
不是模型能力。因此这里统一合并为 vehicle 单类，只回答一个问题：
"这个模型在中国城市道路的俯视监控画面里，能不能把车框出来。"
这在论文里是一个干净、可辩护的实验。

用法（backend 目录下）::

    .venv\\Scripts\\python.exe scripts\\eval_detrac.py --manifest datasets\\ua-detrac-work\\manifest.json

    # 调低置信度阈值，看召回上限
    ... --conf 0.2 --iou 0.5
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from bisect import bisect_left
from dataclasses import dataclass
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# 参与评测的检测类别。bicycle 不计入：UA-DETRAC 未标注两轮车，
# 把它算成误检会低估精度；pedestrian 同理。
VEHICLE_CLASSES = {'car', 'bus', 'truck', 'motorcycle'}

WEATHER_LABEL = {
    'sunny': '晴天',
    'cloudy': '多云',
    'rainy': '雨天',
    'night': '夜间',
    'snowy': '雪天',
    'unknown': '未知',
}


@dataclass
class Prediction:
    bbox: tuple[float, float, float, float]
    confidence: float


def iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    """两个 xyxy 归一化框的交并比。"""
    x1 = max(a[0], b[0])
    y1 = max(a[1], b[1])
    x2 = min(a[2], b[2])
    y2 = min(a[3], b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    if inter <= 0:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def center_inside(
    box: tuple[float, float, float, float],
    region: tuple[float, float, float, float],
) -> bool:
    cx = (box[0] + box[2]) / 2
    cy = (box[1] + box[3]) / 2
    return region[0] <= cx <= region[2] and region[1] <= cy <= region[3]


def in_ignored(
    box: tuple[float, float, float, float],
    ignored: list[tuple[float, float, float, float]],
) -> bool:
    """检测框中心落在未标注区域内，视为不可判定而非误检。

    UA-DETRAC 官方评测规则同样排除 ignored_region —— 那些区域（远处路面、
    停车场、树荫）本就没有标注，任何检测都不该被判为假阳。
    """
    return any(center_inside(box, region) for region in ignored)


def match_frame(
    gt: list[tuple[float, float, float, float]],
    preds: list[Prediction],
    iou_thr: float = 0.5,
    ignored: list[tuple[float, float, float, float]] | None = None,
) -> tuple[list[tuple[float, bool]], int, int]:
    """单帧贪心匹配。

    返回 ``(每条预测的 (置信度, 是否命中), GT 总数, 漏检数)``。
    置信度降序匹配是标准做法：高置信度的框先占坑，低置信度的重复框
    自然成为假阳，符合"一个目标只应有一次高分检测"的直觉。
    """
    ignored = ignored or []
    remaining = list(gt)
    records: list[tuple[float, bool]] = []
    matched_gt = 0

    for pred in sorted(preds, key=lambda item: item.confidence, reverse=True):
        best_index, best_iou = -1, 0.0
        for index, box in enumerate(remaining):
            score = iou(pred.bbox, box)
            if score > best_iou:
                best_index, best_iou = index, score

        if best_iou >= iou_thr and best_index >= 0:
            remaining.pop(best_index)
            matched_gt += 1
            records.append((pred.confidence, True))
        elif in_ignored(pred.bbox, ignored):
            continue          # 未标注区域内的检测既不算命中也不算误检
        else:
            records.append((pred.confidence, False))

    return records, len(gt), len(gt) - matched_gt


def average_precision(records: list[tuple[float, bool]], total_gt: int) -> float:
    """单类 AP，采用 VOC2010 之后的全点插值。

    ``records`` 是全部预测的 ``(置信度, 是否命中)``；``total_gt`` 必须单独传入 ——
    召回率的分母是**标注总数**，不是命中数，混用会让 AP 恒等于 1。
    """
    if not records or total_gt <= 0:
        return 0.0

    ordered = sorted(records, key=lambda item: item[0], reverse=True)
    tp = fp = 0
    points: list[tuple[float, float]] = []
    for _, is_tp in ordered:
        if is_tp:
            tp += 1
        else:
            fp += 1
        points.append((tp / max(tp + fp, 1), tp))

    return _coco_ap(points, total_gt)


def _coco_ap(points: list[tuple[float, float]], total_gt: int) -> float:
    """COCO 的 101 点插值 AP。

    采点方式必须与主流一致，否则算出来的数字无法与公开结果对比：
    先对精度做"取右侧最大值"的单调化修正，再在 recall = 0, 0.01, …, 1.00
    共 101 个点上取插值精度求平均。

    与 VOC 的旧式全点插值在数值上非常接近，但不完全相同；
    论文中应写明采用 COCO 101 点插值，避免审阅时口径不一致。
    """
    if not points or total_gt <= 0:
        return 0.0

    precisions = [precision for precision, _ in points]
    # 单调化：某召回层级上的精度不应低于其右侧任何一点的精度
    for index in range(len(precisions) - 2, -1, -1):
        precisions[index] = max(precisions[index], precisions[index + 1])

    recalls = [tp_count / total_gt for _, tp_count in points]

    ap = 0.0
    for step in range(101):
        target = step / 100
        position = bisect_left(recalls, target)
        precision = precisions[position] if position < len(precisions) else 0.0
        ap += precision / 101
    return ap


def evaluate(
    manifest_path: Path,
    conf_threshold: float,
    iou_threshold: float,
    limit: int,
) -> list[dict]:
    from app.services import detector

    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    sequences = manifest.get('sequences') or []

    rows: list[dict] = []
    global_records: list[tuple[float, bool]] = []
    global_gt = 0
    processed = 0

    for sequence in sequences:
        ignored = [tuple(box) for box in sequence.get('ignored') or []]
        records: list[tuple[float, bool]] = []
        gt_total = 0
        seq_frames = 0
        frames = sequence.get('frames') or []

        for frame in frames:
            if limit and processed >= limit:
                break
            image = Path(frame['image'])
            if not image.is_file():
                continue

            gt = [
                tuple(item['bbox'])
                for item in frame.get('boxes') or []
                if item.get('type') in {'car', 'van', 'bus', 'others'}
            ]

            try:
                outcome = detector.detect_image(str(image))
            except Exception as exc:            # noqa: BLE001 — 单帧失败不应中断整轮评测
                print(f'  ! {image.name} 推理失败：{exc}')
                continue

            preds = [
                Prediction(
                    bbox=(obj.bbox.x, obj.bbox.y, obj.bbox.x + obj.bbox.w, obj.bbox.y + obj.bbox.h),
                    confidence=obj.confidence,
                )
                for obj in outcome.objects
                if obj.class_name in VEHICLE_CLASSES and obj.confidence >= conf_threshold
            ]

            frame_records, frame_gt, _ = match_frame(gt, preds, iou_threshold, ignored)
            records.extend(frame_records)
            gt_total += frame_gt
            processed += 1
            seq_frames += 1

        if gt_total == 0:
            continue

        tp = sum(1 for _, is_tp in records if is_tp)
        fp = len(records) - tp
        fn = gt_total - tp
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / gt_total if gt_total else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0

        rows.append({
            'sequence': sequence.get('name', ''),
            'weather': sequence.get('weather', 'unknown'),
            'frames': seq_frames,
            'gt': gt_total,
            'pred': len(records),
            'tp': tp,
            'fp': fp,
            'fn': fn,
            'precision': round(precision, 4),
            'recall': round(recall, 4),
            'f1': round(f1, 4),
            'ap50': round(average_precision(records, gt_total), 4),
        })

        global_records.extend(records)
        global_gt += gt_total

    if global_gt:
        tp = sum(1 for _, is_tp in global_records if is_tp)
        fp = len(global_records) - tp
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / global_gt
        rows.append({
            'sequence': '合计',
            'weather': 'all',
            'frames': sum(row['frames'] for row in rows),
            'gt': global_gt,
            'pred': len(global_records),
            'tp': tp,
            'fp': fp,
            'fn': global_gt - tp,
            'precision': round(precision, 4),
            'recall': round(recall, 4),
            'f1': round(2 * precision * recall / (precision + recall), 4) if precision + recall else 0.0,
            'ap50': round(average_precision(global_records, global_gt), 4),
        })

    return rows


def print_table(rows: list[dict]) -> None:
    if not rows:
        print('没有可评测的帧')
        return

    header = f"{'序列':<14}{'天气':<8}{'帧数':>6}{'GT':>7}{'检出':>7}{'TP':>7}{'FP':>6}{'FN':>7}{'P':>8}{'R':>8}{'F1':>8}{'AP50':>8}"
    print(header)
    print('-' * len(header))
    for row in rows:
        if row['sequence'] == '合计':
            print('-' * len(header))
        print(
            f"{row['sequence']:<14}{WEATHER_LABEL.get(row['weather'], row['weather'])[:6]:<8}"
            f"{row['frames']:>6}{row['gt']:>7}{row['pred']:>7}{row['tp']:>7}"
            f"{row['fp']:>6}{row['fn']:>7}{row['precision']:>8.3f}{row['recall']:>8.3f}"
            f"{row['f1']:>8.3f}{row['ap50']:>8.3f}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description='在 UA-DETRAC 上评测车辆检测')
    parser.add_argument('--manifest', required=True, help='ua_detrac_prepare.py 产出的 manifest.json')
    parser.add_argument('--conf', type=float, default=0.3, help='置信度阈值，默认 0.3')
    parser.add_argument('--iou', type=float, default=0.5, help='匹配 IoU 阈值，默认 0.5')
    parser.add_argument('--limit', type=int, default=0, help='最多评测的帧数，0 表示不限')
    parser.add_argument('--csv', default='', help='结果 CSV 输出路径')
    args = parser.parse_args()

    manifest_path = Path(args.manifest)
    if not manifest_path.is_absolute():
        manifest_path = (BACKEND_DIR / manifest_path).resolve()
    if not manifest_path.is_file():
        print(f'! 找不到清单文件：{manifest_path}')
        print('  先运行 scripts/ua_detrac_prepare.py 生成')
        return 1

    try:
        rows = evaluate(manifest_path, args.conf, args.iou, args.limit)
    except ImportError as exc:
        print(f'! 检测器依赖缺失：{exc}')
        return 2

    print_table(rows)

    if args.csv and rows:
        target = Path(args.csv)
        if not target.is_absolute():
            target = (BACKEND_DIR / target).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('w', newline='', encoding='utf-8-sig') as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
        print(f'\n已写入 {target}')

    return 0


if __name__ == '__main__':
    raise SystemExit(main())
