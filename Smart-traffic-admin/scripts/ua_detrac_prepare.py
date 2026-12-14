"""
UA-DETRAC 对照集准备
====================
把 UA-DETRAC 的 XML 标注解析成评测用的清单文件（manifest.json），
并按"天气 × 车流密度"挑选代表性序列，供 ``eval_detrac.py`` 做中国道路对照实验。

为什么需要选样而不是全用
------------------------
UA-DETRAC 共 100 段序列、14 万帧，全量评测在 CPU 上要跑十几个小时。
论文里真正需要的是一组**覆盖典型工况**的子集：白天通畅、白天拥挤、
夜间、雨天。每类挑 2 段、每段均匀抽 300 帧，共约 2400 帧，
单次评测 10 分钟内可完成，且结论依然成立 —— 因为样本是按工况分层抽的，
不是随机抽的。

数据获取
--------
    http://detrac-db.rit.albany.edu/download

需要下载 ``DETRAC-Train-Annotations-XML``（标注）与
``DETRAC-Train-Images``（图片）。视频不是必需的 —— 评测走图片更稳，
避免解码差异带来的额外变量。

用法（backend 目录下）::

    .venv\\Scripts\\python.exe scripts\\ua_detrac_prepare.py --root D:\\datasets\\UA-DETRAC

    # 每个天气条件挑 2 段，每段抽 300 帧
    ... --per-weather 2 --max-frames 300

    # 只看挑选结果，不写文件
    ... --dry-run
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# 图片分辨率。UA-DETRAC 全库统一 960×540；仍按序列实际图片校正一次，
# 避免个别序列分辨率不同导致归一化框错位。
DEFAULT_SIZE = (960, 540)

WEATHER_LABEL = {
    'sunny': '晴天',
    'cloudy': '多云',
    'rainy': '雨天',
    'night': '夜间',
    'snowy': '雪天',
}


@dataclass
class Target:
    tid: int
    box: tuple[float, float, float, float]      # x1, y1, x2, y2（像素）
    vehicle_type: str
    truncation: float


@dataclass
class Frame:
    num: int
    density: int
    targets: list[Target] = field(default_factory=list)


@dataclass
class Sequence:
    name: str
    weather: str
    camera_state: str
    frames: list[Frame] = field(default_factory=list)
    ignored: list[tuple[float, float, float, float]] = field(default_factory=list)

    @property
    def types(self) -> Counter:
        counter: Counter = Counter()
        for frame in self.frames:
            counter.update(target.vehicle_type for target in frame.targets)
        return counter

    @property
    def avg_density(self) -> float:
        if not self.frames:
            return 0.0
        return sum(frame.density for frame in self.frames) / len(self.frames)


def _num(value: str | None, default: float = 0.0) -> float:
    try:
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def parse_sequence(xml_path: Path) -> Sequence:
    """解析单个序列的 XML。

    结构（官方 UA-DETRAC）::

        <sequence name="MVI_20011">
          <sequence_attribute camera_state="unstable" sence_weather="sunny"/>
          <ignored_region><box left top width height/>…</ignored_region>
          <frame num="1" density="7">
            <target_list>
              <target id="1">
                <box left top width height/>
                <attribute vehicle_type="car" truncation_ratio="0.1" …/>
              </target>
            </target_list>
          </frame>
          …
        </sequence>

    注意 ``sence_weather`` 的拼写就是官方原样（不是笔误），
    不能改成 ``scene_weather``，否则真实数据取不到值。
    ``ignored_region`` 是**未标注区域**（远处路面、停车场），
    评测时必须排除其中的误检，否则精度会被系统性低估。
    """
    root = ET.parse(xml_path).getroot()
    name = root.get('name') or xml_path.stem

    weather = ''
    camera_state = ''
    for attr in root.findall('sequence_attribute'):
        weather = attr.get('sence_weather') or attr.get('scene_weather') or weather
        camera_state = attr.get('camera_state') or camera_state

    ignored: list[tuple[float, float, float, float]] = []
    for region in root.findall('ignored_region'):
        for box in region.findall('box'):
            left, top = _num(box.get('left')), _num(box.get('top'))
            width, height = _num(box.get('width')), _num(box.get('height'))
            ignored.append((left, top, left + width, top + height))

    frames: list[Frame] = []
    for node in root.findall('frame'):
        frame = Frame(
            num=int(_num(node.get('num'))),
            density=int(_num(node.get('density'))),
        )
        for target in node.findall('target_list/target'):
            box = target.find('box')
            if box is None:
                continue
            left, top = _num(box.get('left')), _num(box.get('top'))
            width, height = _num(box.get('width')), _num(box.get('height'))
            if width <= 1 or height <= 1:
                continue

            attribute = target.find('attribute')
            frame.targets.append(
                Target(
                    tid=int(_num(target.get('id'), -1)),
                    box=(left, top, left + width, top + height),
                    vehicle_type=(attribute.get('vehicle_type') if attribute is not None else 'others') or 'others',
                    truncation=_num(
                        attribute.get('truncation_ratio') if attribute is not None else '0'
                    ),
                )
            )
        frames.append(frame)

    return Sequence(
        name=name,
        weather=(weather or 'unknown').lower(),
        camera_state=camera_state,
        frames=frames,
        ignored=ignored,
    )


def _image_index(seq_dir: Path) -> dict[int, Path]:
    """建立「帧号 → 图片路径」索引。

    文件名形如 ``img00001.jpg``。**帧号偏移是这里唯一的坑**：
    部分导出脚本的 XML ``num`` 从 0 开始、图片从 1 开始，直接拼会整体错位一帧，
    表现为标注框与车辆对不上、mAP 断崖下跌。因此只取文件名中的数字做匹配，
    并在缺失时向相邻帧容错。
    """
    index: dict[int, Path] = {}
    if not seq_dir.is_dir():
        return index
    for item in seq_dir.iterdir():
        if item.suffix.lower() not in {'.jpg', '.jpeg', '.png'}:
            continue
        digits = ''.join(ch for ch in item.stem if ch.isdigit())
        if digits:
            index[int(digits)] = item
    return index


def _pick_image(index: dict[int, Path], num: int) -> Path | None:
    for candidate in (num, num + 1, num - 1, num + 2):
        if candidate in index:
            return index[candidate]
    return None


def _image_size(path: Path) -> tuple[int, int]:
    try:
        import cv2
    except ImportError:
        return DEFAULT_SIZE
    image = cv2.imread(str(path))
    if image is None:
        return DEFAULT_SIZE
    return image.shape[1], image.shape[0]


def select_sequences(sequences: list[Sequence], per_weather: int) -> list[Sequence]:
    """按「天气 × 密度分层」选样。

    每个天气条件下优先取密度差异最大的两段：一段偏通畅、一段偏拥挤。
    只在同一天气内做密度排序，避免把"雨天稀疏"和"晴天拥堵"混为一谈。
    """
    buckets: dict[str, list[Sequence]] = {}
    for seq in sequences:
        buckets.setdefault(seq.weather, []).append(seq)

    chosen: list[Sequence] = []
    for weather in sorted(buckets):
        group = sorted(buckets[weather], key=lambda item: item.avg_density)
        if not group:
            continue
        if per_weather >= len(group):
            chosen.extend(group)
            continue
        # 从密度序列两端向中间取，保证覆盖稀疏与拥挤
        picks: list[Sequence] = []
        low, high = 0, len(group) - 1
        while len(picks) < per_weather and low <= high:
            picks.append(group[low])
            low += 1
            if len(picks) < per_weather and low <= high:
                picks.append(group[high])
                high -= 1
        chosen.extend(picks)
    return chosen


def sample_frames(frames: list[Frame], limit: int) -> list[Frame]:
    """均匀抽样，保留首尾与中间分布，避免只取到序列开头。"""
    if limit <= 0 or len(frames) <= limit:
        return frames
    step = len(frames) / limit
    return [frames[int(i * step)] for i in range(limit)]


def build_manifest(
    selected: list[Sequence],
    images_root: Path,
    max_frames: int,
) -> dict:
    payload: dict = {'sequences': [], 'totals': {}}
    total_frames = 0

    for seq in selected:
        seq_dir = images_root / seq.name
        index = _image_index(seq_dir)
        if not index:
            print(f'  ! {seq.name}：未找到图片目录 {seq_dir}，已跳过')
            continue

        frames = sample_frames(seq.frames, max_frames)
        width, height = DEFAULT_SIZE
        for frame in frames:
            image = _pick_image(index, frame.num)
            if image is None:
                continue
            width, height = _image_size(image)
            break

        entries = []
        for frame in frames:
            image = _pick_image(index, frame.num)
            if image is None:
                continue

            # 截断率过高的目标只剩极少像素，标注本身不可信，评测时排除
            boxes = [
                {
                    'bbox': [
                        round(t.box[0] / width, 6),
                        round(t.box[1] / height, 6),
                        round(t.box[2] / width, 6),
                        round(t.box[3] / height, 6),
                    ],
                    'type': t.vehicle_type,
                    'truncation': t.truncation,
                }
                for t in frame.targets
                if t.truncation < 0.9
            ]
            entries.append({
                'num': frame.num,
                'image': str(image),
                'density': frame.density,
                'boxes': boxes,
            })

        payload['sequences'].append({
            'name': seq.name,
            'weather': seq.weather,
            'camera_state': seq.camera_state,
            'width': width,
            'height': height,
            'ignored': [
                [
                    round(box[0] / width, 6),
                    round(box[1] / height, 6),
                    round(box[2] / width, 6),
                    round(box[3] / height, 6),
                ]
                for box in seq.ignored
            ],
            'frames': entries,
        })
        total_frames += len(entries)

    payload['totals'] = {
        'sequences': len(payload['sequences']),
        'frames': total_frames,
    }
    return payload


def find_dirs(root: Path) -> tuple[Path | None, Path | None]:
    """在给定目录下定位标注与图片目录，容忍多层嵌套与不同命名。"""
    annotations = images = None
    for item in root.rglob('*'):
        if not item.is_dir():
            continue
        name = item.name.lower()
        if annotations is None and ('annotation' in name or 'xml' in name):
            annotations = item
        if images is None and 'image' in name:
            images = item
    return annotations, images


def main() -> int:
    parser = argparse.ArgumentParser(description='解析 UA-DETRAC 标注并生成对照集清单')
    parser.add_argument('--root', required=True, help='UA-DETRAC 数据根目录')
    parser.add_argument('--annotations', default='', help='标注目录，缺省自动探测')
    parser.add_argument('--images', default='', help='图片目录，缺省自动探测')
    parser.add_argument('--per-weather', type=int, default=2, help='每种天气挑选的序列数')
    parser.add_argument('--max-frames', type=int, default=300, help='每段序列抽样帧数上限')
    parser.add_argument('--out', default='datasets/ua-detrac-work', help='输出目录')
    parser.add_argument('--dry-run', action='store_true', help='只打印选样结果')
    args = parser.parse_args()

    root = Path(args.root).expanduser().resolve()
    if not root.is_dir():
        print(f'! 目录不存在：{root}')
        print('  下载地址：http://detrac-db.rit.albany.edu/download')
        return 1

    auto_ann, auto_img = find_dirs(root)
    ann_dir = Path(args.annotations).resolve() if args.annotations else auto_ann
    img_dir = Path(args.images).resolve() if args.images else auto_img

    if not ann_dir:
        print('! 未找到标注目录（应包含 MVI_*.xml）')
        return 1
    if not img_dir:
        print('! 未找到图片目录（应包含 MVI_*/img*.jpg）')
        return 1

    xml_files = sorted(ann_dir.rglob('MVI_*.xml'))
    if not xml_files:
        xml_files = sorted(ann_dir.rglob('*.xml'))
    if not xml_files:
        print(f'! {ann_dir} 下没有 XML 标注')
        return 1

    print(f'标注：{ann_dir}\n图片：{img_dir}\n序列数：{len(xml_files)}\n')

    sequences: list[Sequence] = []
    for xml_path in xml_files:
        try:
            sequences.append(parse_sequence(xml_path))
        except ET.ParseError as exc:
            print(f'  ! {xml_path.name} 解析失败：{exc}')

    sequences.sort(key=lambda item: item.name)
    selected = select_sequences(sequences, args.per_weather)
    selected_names = {seq.name for seq in selected}

    print(f"{'序列':<14}{'天气':<8}{'帧数':>7}{'平均密度':>10}{'car':>6}{'van':>5}{'bus':>5}{'other':>6}  选中")
    print('-' * 78)
    for seq in sequences:
        types = seq.types
        mark = '✓' if seq.name in selected_names else ''
        print(
            f'{seq.name:<14}{WEATHER_LABEL.get(seq.weather, seq.weather):<8}'
            f'{len(seq.frames):>7}{seq.avg_density:>10.1f}'
            f'{types.get("car", 0):>6}{types.get("van", 0):>5}'
            f'{types.get("bus", 0):>5}{types.get("others", 0):>6}  {mark}'
        )

    print(f'\n选中 {len(selected)} 段：' + '、'.join(seq.name for seq in selected))
    if args.dry_run:
        return 0

    manifest = build_manifest(selected, img_dir, args.max_frames)
    if not manifest['sequences']:
        print('! 没有可用序列（图片目录为空或不匹配）')
        return 1

    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = (BACKEND_DIR / out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / 'manifest.json'
    target.write_text(json.dumps(manifest, ensure_ascii=False), encoding='utf-8')

    totals = manifest['totals']
    print(f"\n已写入 {target}")
    print(f"序列 {totals['sequences']} 段，帧 {totals['frames']} 张")
    print('下一步：eval_detrac.py --manifest ' + str(target))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
