"""
离线视频导入
============
把本地视频（数据集片段、自采素材、录制的直播流）规范化后放进离线视频源目录，
使其可以直接被系统当作"摄像头"使用。

为什么需要这一步
----------------
浏览器 ``<video>`` 对容器与编码有硬性要求，而数据集里的素材五花八门：

  · UA-DETRAC      —— mp4 / H.264，可直接用
  · MOT17          —— avi / MJPEG，浏览器**无法**播放
  · 手机直出        —— mov / HEVC，Safari 能播、Chrome 不一定
  · 录屏/下载工具   —— mkv 封装，浏览器完全不认

统一转成 ``H.264 + yuv420p + faststart 的 mp4`` 后，原生播放与
Range 拖动才都可靠。

用法（在 backend 目录下）::

    # 导入单个文件
    .venv\\Scripts\\python.exe scripts\\ingest_videos.py D:\\data\\clip01.mp4 --road 南京东路

    # 导入整个目录，并限制每段只取前 60 秒
    .venv\\Scripts\\python.exe scripts\\ingest_videos.py D:\\data\\ua-detrac --max-seconds 60

    # 只登记已有文件，不做转码（素材本身已是 H.264 mp4 时）
    .venv\\Scripts\\python.exe scripts\\ingest_videos.py D:\\data\\clip.mp4 --copy

转码依赖 ffmpeg；未安装时脚本会给出明确的安装提示，而不是静默产生
无法播放的文件。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings  # noqa: E402
from app.services.video_source import find_ffmpeg  # noqa: E402

MANIFEST = 'index.json'
SOURCE_EXTS = {'.mp4', '.mkv', '.mov', '.avi', '.flv', '.ts', '.m4v', '.webm', '.wmv'}


def slug(stem: str) -> str:
    """文件名规范化：保留中文与字母数字，其余折叠为连字符。"""
    cleaned = re.sub(r'[^\w\-]+', '-', stem, flags=re.UNICODE).strip('-')
    return (cleaned or 'clip').lower()


def probe(ffmpeg: str, path: Path) -> dict[str, str]:
    """用 ffprobe 读取分辨率、时长、编码，供导入后核对是否真的高清。"""
    ffprobe = str(Path(ffmpeg).with_name('ffprobe.exe' if os.name == 'nt' else 'ffprobe'))
    if not Path(ffprobe).is_file():
        ffprobe = shutil.which('ffprobe') or ''
    if not ffprobe:
        return {}

    command = [
        ffprobe, '-v', 'error', '-select_streams', 'v:0',
        '-show_entries', 'stream=width,height,codec_name,r_frame_rate:format=duration',
        '-of', 'json', str(path),
    ]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=60)
        if done.returncode != 0:
            return {}
        payload = json.loads(done.stdout or '{}')
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}

    streams = payload.get('streams') or [{}]
    stream = streams[0]
    return {
        'width': str(stream.get('width', '?')),
        'height': str(stream.get('height', '?')),
        'codec': str(stream.get('codec_name', '?')),
        'fps': str(stream.get('r_frame_rate', '?')),
        'duration': str((payload.get('format') or {}).get('duration', '?')),
    }


def transcode_cv2_msmf(src: Path, dst: Path, max_seconds: float) -> bool:
    """无 ffmpeg 时的 Windows Media Foundation H.264 转码兜底。"""
    if os.name != 'nt':
        return False
    try:
        import cv2
    except ImportError:
        return False

    cap = cv2.VideoCapture(str(src))
    if not cap.isOpened():
        cap.release()
        print('  ! OpenCV 无法打开源视频')
        return False

    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 25.0)
    if fps <= 0 or fps > 120:
        fps = 25.0
    max_frames = int(max_seconds * fps) if max_seconds > 0 else 0

    writer = cv2.VideoWriter(
        str(dst),
        cv2.CAP_MSMF,
        cv2.VideoWriter_fourcc(*'H264'),
        fps,
        (width, height),
    )
    if not writer.isOpened():
        cap.release()
        writer.release()
        print('  ! Windows Media Foundation H.264 编码器初始化失败')
        return False

    written = 0
    try:
        while True:
            if max_frames and written >= max_frames:
                break
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            writer.write(frame)
            written += 1
    finally:
        cap.release()
        writer.release()

    return written > 0 and dst.is_file() and dst.stat().st_size > 0


def transcode(ffmpeg: str, src: Path, dst: Path, max_seconds: float, crf: int) -> bool:
    """转码为浏览器友好的 H.264 mp4。

    参数取舍：
      · ``yuv420p``    —— 唯一在各浏览器都稳的像素格式，yuv444 会黑屏
      · ``+faststart`` —— moov 前置，否则必须下完整个文件才能开播
      · ``-an``        —— 监控画面无需音轨，去掉可省 5% 体积
      · 不缩放分辨率    —— 高清素材的价值就在于像素，缩放交给 YOLO 的 imgsz 参数
    """
    command = [ffmpeg, '-y', '-loglevel', 'error']
    if max_seconds > 0:
        command += ['-t', str(max_seconds)]
    command += [
        '-i', str(src),
        '-c:v', 'libx264', '-preset', 'medium', '-crf', str(crf),
        '-pix_fmt', 'yuv420p', '-movflags', '+faststart', '-an',
        str(dst),
    ]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=1800)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f'  ! 转码失败：{exc}')
        return False

    if done.returncode != 0:
        print(f'  ! 转码失败：{(done.stderr or "").strip()[:300]}')
        return False
    return dst.is_file() and dst.stat().st_size > 0


def load_manifest(target: Path) -> list[dict]:
    if not target.is_file():
        return []
    try:
        raw = json.loads(target.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    items = raw.get('cameras', []) if isinstance(raw, dict) else raw
    return [item for item in (items or []) if isinstance(item, dict)]


def save_manifest(target: Path, items: list[dict]) -> None:
    target.write_text(
        json.dumps(items, ensure_ascii=False, indent=2) + '\n',
        encoding='utf-8',
    )


def upsert(items: list[dict], entry: dict) -> list[dict]:
    """按文件名更新元数据，保持既有顺序，避免每次导入都重排。"""
    for index, item in enumerate(items):
        if item.get('file') == entry['file']:
            items[index] = {**item, **entry}
            return items
    items.append(entry)
    return items


def collect(inputs: list[str]) -> list[Path]:
    files: list[Path] = []
    for raw in inputs:
        path = Path(raw).expanduser().resolve()
        if path.is_dir():
            files.extend(
                sorted(
                    (item for item in path.iterdir() if item.suffix.lower() in SOURCE_EXTS),
                    key=lambda item: item.name.lower(),
                )
            )
        elif path.is_file():
            files.append(path)
        else:
            print(f'! 路径不存在，已跳过：{path}')
    return files


def main() -> int:
    parser = argparse.ArgumentParser(description='把本地视频导入离线视频源目录')
    parser.add_argument('inputs', nargs='+', help='视频文件或目录（可多个）')
    parser.add_argument('--out', default='', help='输出目录，默认取 OFFLINE_VIDEO_DIR')
    parser.add_argument('--name', default='', help='摄像头显示名（仅单文件时有效）')
    parser.add_argument('--road', default='', help='所属道路名')
    parser.add_argument('--lat', type=float, default=None, help='纬度')
    parser.add_argument('--lng', type=float, default=None, help='经度')
    parser.add_argument('--max-seconds', type=float, default=0, help='每段截取的时长上限，0 表示完整保留')
    parser.add_argument('--crf', type=int, default=20, help='H.264 质量，数值越小越清晰（默认 20）')
    parser.add_argument('--copy', action='store_true', help='不转码，仅复制并登记（源已是 H.264 mp4 时用）')
    args = parser.parse_args()

    out_dir = Path(args.out).expanduser().resolve() if args.out else settings.offline_video_path
    out_dir.mkdir(parents=True, exist_ok=True)

    files = collect(args.inputs)
    if not files:
        print('没有可导入的视频文件')
        return 1

    ffmpeg = find_ffmpeg()
    if not args.copy and not ffmpeg and os.name != 'nt':
        print('! 未找到 ffmpeg，无法转码。')
        print('  安装方式（任选其一）：')
        print('    1) winget install Gyan.FFmpeg')
        print('    2) 解压到 C:\\ffmpeg\\bin\\ffmpeg.exe')
        print('    3) 设置环境变量 FFMPEG_PATH 指向 ffmpeg.exe')
        print('  已有 H.264 的 mp4 素材时，可加 --copy 直接登记。')
        return 2

    manifest_path = out_dir / MANIFEST
    items = load_manifest(manifest_path)
    ok = 0

    for src in files:
        camera_id = slug(src.stem)
        dst = out_dir / f'{camera_id}.mp4'

        print(f'\n[{src.name}] → {dst.name}')
        if args.copy:
            if src.suffix.lower() != '.mp4':
                print('  ! --copy 只支持 mp4，已跳过；去掉 --copy 走转码')
                continue
            if src.resolve() != dst.resolve():
                shutil.copy2(src, dst)
        elif ffmpeg:
            if not transcode(ffmpeg, src, dst, args.max_seconds, args.crf):
                continue
        else:
            print('  · 未安装 ffmpeg，使用 Windows Media Foundation 转码 H.264...')
            if not transcode_cv2_msmf(src, dst, args.max_seconds):
                continue

        info = probe(ffmpeg, dst) if ffmpeg else {}
        if info:
            print(
                f'  ✓ {info.get("width")}x{info.get("height")}  '
                f'{info.get("codec")}  {info.get("fps")}fps  '
                f'{float(info.get("duration", 0) or 0):.1f}s  '
                f'{dst.stat().st_size / 1048576:.1f} MB'
            )
            if int(info.get('height', 0) or 0) < 720:
                print('  提醒：不足 720p，作为"高清"使用意义有限')
        else:
            print(f'  ✓ {dst.stat().st_size / 1048576:.1f} MB（未安装 ffprobe，跳过分辨率校验）')

        entry = {'file': dst.name, 'name': args.name or src.stem}
        if args.road:
            entry['road'] = args.road
        if args.lat is not None:
            entry['latitude'] = args.lat
        if args.lng is not None:
            entry['longitude'] = args.lng
        items = upsert(items, entry)
        ok += 1

    save_manifest(manifest_path, items)

    print(f'\n完成：{ok}/{len(files)} 个文件已导入 {out_dir}')
    print('切换使用：把环境变量 VIDEO_SOURCE 设为 offline 后重启后端')
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
