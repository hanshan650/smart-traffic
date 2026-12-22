"""
视频源适配层
============
统一抽象不同来源的道路监控视频接入，使 API 层与前端不感知具体供应商。

职责边界
--------
只负责「视频流的发现与获取」：

  · 视频源注册与切换
  · 摄像头列表检索
  · 直播流地址获取
  · 抽帧（供 YOLO 检测）

**不负责**：

  · 上海路网 / 地图 / 地理编码 —— 见 ``app/services/road_network.py``
    （这些能力与视频源完全解耦，切换视频源不受影响）
  · 检测业务编排 —— 见 ``app/services/detector.py``

当前视频源
----------
+--------------+--------------------------------------+----------------+
| key          | 说明                                 | 状态           |
+==============+======================================+================+
| ``henan``    | 河南高速云视频 weixin.hngscloud.com  | 可用（默认）   |
| ``offline``  | 本地高清视频文件                     | 可用（兜底）   |
| ``shanghai`` | 上海城市道路监控                     | 仅保留接入位   |
+--------------+--------------------------------------+----------------+

扩展方式
--------
继承 :class:`VideoSourceProvider` 实现 ``is_available`` / ``list_cameras`` /
``get_stream_url``，再注册进 ``_PROVIDER_REGISTRY`` 与 ``_SETTINGS`` 即可，
API 层与前端无需改动。
"""
from __future__ import annotations

import glob
import json
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin

import requests

from app.core.config import settings
from app.models.schemas import CameraInfo, VideoSourceInfo

# ==========================================================================
# 异常与结果模型
# ==========================================================================


class VideoSourceError(Exception):
    """视频源统一异常。

    携带 ``hint``（面向用户的排障提示）与 ``payload``（附带的结构化数据，
    如已取到的 m3u8 地址），使 API 层无需解析错误文本即可返回友好响应。
    """

    def __init__(
        self,
        message: str,
        hint: str = '',
        payload: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.payload = payload or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            'success': False,
            'error': self.message,
            'hint': self.hint,
            **self.payload,
        }


@dataclass
class CameraQueryResult:
    cameras: list[CameraInfo] = field(default_factory=list)
    total_available: int = 0
    total_all: int = 0
    total_online: int = 0


# ==========================================================================
# 抽帧工具（所有 Provider 共用）
# ==========================================================================

_FFMPEG_CACHE: str | None = None
_FFMPEG_LOCK = threading.Lock()


def find_ffmpeg() -> str | None:
    """定位 ffmpeg 可执行文件，结果进程内缓存（仅查确定目录，不递归扫描）。"""
    global _FFMPEG_CACHE
    with _FFMPEG_LOCK:
        if _FFMPEG_CACHE is not None:
            return _FFMPEG_CACHE or None

        candidates: list[str] = []

        if settings.ffmpeg_path:
            candidates.append(settings.ffmpeg_path)

        on_path = shutil.which('ffmpeg')
        if on_path:
            candidates.append(on_path)

        candidates.extend([
            os.path.expandvars(r'%ProgramFiles%\ffmpeg\bin\ffmpeg.exe'),
            os.path.expandvars(r'%USERPROFILE%\ffmpeg\bin\ffmpeg.exe'),
            r'C:\ffmpeg\bin\ffmpeg.exe',
            r'D:\ffmpeg\bin\ffmpeg.exe',
        ])

        from app.core.config import BASE_DIR
        for root in (BASE_DIR, BASE_DIR.parent):
            candidates.extend([
                str(root / 'ffmpeg.exe'),
                str(root / 'bin' / 'ffmpeg.exe'),
                str(root / 'ffmpeg' / 'bin' / 'ffmpeg.exe'),
            ])

        for candidate in candidates:
            if candidate and os.path.isfile(candidate):
                _FFMPEG_CACHE = candidate
                return candidate

        _FFMPEG_CACHE = ''
        return None


def _is_valid_image(path: str) -> bool:
    try:
        return os.path.isfile(path) and os.path.getsize(path) >= settings.frame_min_bytes
    except OSError:
        return False


def _grab_frame_ffmpeg(
    ffmpeg: str,
    stream_url: str,
    output_path: str,
    headers: dict[str, str] | None = None,
) -> bool:
    """用 ffmpeg 从直播流抓取一帧。

    ``-headers`` 与 ``-rw_timeout`` 均是**输入协议选项**，必须位于 ``-i`` 之前。
    """
    timeout_sec = settings.frame_capture_timeout
    is_http = stream_url.lower().startswith(('http://', 'https://'))
    cmd: list[str] = [ffmpeg, '-y']
    if is_http and headers:
        header_arg = ''.join(f'{key}: {value}\r\n' for key, value in headers.items())
        cmd += ['-headers', header_arg]
    if is_http:
        cmd += ['-rw_timeout', str(timeout_sec * 1_000_000)]   # 微秒
    cmd += [
        '-probesize', '2000000',
        '-analyzeduration', '2000000',
        '-i', stream_url,
        '-frames:v', '1',
        '-q:v', '2',
        '-f', 'image2',
        output_path,
    ]
    try:
        subprocess.run(cmd, capture_output=True, timeout=timeout_sec + 5, check=False)
    except (subprocess.TimeoutExpired, OSError):
        return False
    return _is_valid_image(output_path)


def _grab_frame_cv2(stream_url: str, output_path: str) -> bool:
    """回退方案：OpenCV 内置 ffmpeg 后端通常也能读取 HLS。"""
    try:
        import cv2
    except ImportError:
        return False

    capture = None
    try:
        capture = cv2.VideoCapture(stream_url)
        if not capture.isOpened():
            return False
        ok, frame = capture.read()
        if not ok or frame is None:
            return False
        return bool(cv2.imwrite(output_path, frame))
    except Exception:
        return False
    finally:
        if capture is not None:
            try:
                capture.release()
            except Exception:
                pass


# ==========================================================================
# 抓帧路径三：HLS 分片解码（不依赖 ffmpeg）
# --------------------------------------------------------------------------
# 动机：ffmpeg 不是任何环境都具备的（安装包约 100 MB，且需要单独部署）。
# 而 HLS 的**媒体分片本身就是完整的 ts 文件**，可以直接下载后离线解码，
# 由此得到两个好处：
#   · 无需安装 ffmpeg，降低部署门槛
#   · 下载时可携带 Referer 等自定义头，绕过上游防盗链
#     （OpenCV 的 VideoCapture 无法自定义请求头）
# 代价是只能对已下载的分片解码，可用时长受分片长度限制（通常 2~10 秒）。
# ==========================================================================


_HLS_PLAYLIST_SUFFIX = '.m3u8'

# 主播放列表变体的码率/分辨率属性
_HLS_RESOLUTION = re.compile(r'RESOLUTION=(\d+)x(\d+)')
_HLS_BANDWIDTH = re.compile(r'BANDWIDTH=(\d+)')


def _fetch_text(url: str, headers: dict[str, str], timeout: int = 10) -> str | None:
    """拉取文本资源（播放列表），失败返回 ``None``。"""
    try:
        response = requests.get(url, headers=headers, timeout=timeout)
        response.raise_for_status()
        return response.text
    except requests.RequestException:
        return None


def _playlist_uris(text: str, base_url: str) -> list[str]:
    """提取播放列表中的资源 URI（已转为绝对地址）。

    HLS 播放列表中，非注释行即为 URI：可能是 ts 分片，
    也可能是指向子播放列表的 m3u8（主播放列表场景）。
    """
    uris: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith('#'):
            continue
        uris.append(urljoin(base_url, line))
    return uris


def _iter_variants(text: str, base_url: str) -> list[tuple[str, int, int]]:
    """解析主播放列表中的变体流，返回 ``[(uri, 像素数, 带宽)]``。

    HLS 主播放列表用 ``#EXT-X-STREAM-INF`` 描述每个变体，
    其后的第一行非注释内容即为该变体的地址。
    """
    variants: list[tuple[str, int, int]] = []
    pixels = 0
    bandwidth = 0

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith('#EXT-X-STREAM-INF'):
            pixels = 0
            bandwidth = 0
            match = _HLS_RESOLUTION.search(line)
            if match:
                pixels = int(match.group(1)) * int(match.group(2))
            match = _HLS_BANDWIDTH.search(line)
            if match:
                bandwidth = int(match.group(1))
            continue

        if line.startswith('#'):
            continue

        if pixels or bandwidth:
            variants.append((urljoin(base_url, line), pixels, bandwidth))
            pixels = 0
            bandwidth = 0

    return variants


def _resolve_media_playlist(
    stream_url: str,
    headers: dict[str, str],
) -> tuple[str, list[str]] | None:
    """向下钻取到真正的**媒体播放列表**，返回 ``(地址, 分片列表)``。

    直播流常见两级结构：主播放列表（仅有 ``#EXT-X-STREAM-INF``，
    指向不同码率的子播放列表）→ 媒体播放列表（列出 ts 分片）。

    在有多个变体时**优先选择分辨率最高的流**。这一点对检测任务
    至关重要：道路监控中远处车辆往往只占十几个像素，
    低码率流会让检测率断崖式下降（实测 352x288 下全部漏检）。
    """
    text = _fetch_text(stream_url, headers)
    if not text:
        return None

    if '#EXT-X-STREAM-INF' in text:
        variants = _iter_variants(text, stream_url)
        # 先比像素数，相同则比带宽
        ordered = list(dict.fromkeys(
            [item[0] for item in sorted(variants, key=lambda item: (item[1], item[2]), reverse=True)]
            + [uri for uri in _playlist_uris(text, stream_url) if uri.endswith(_HLS_PLAYLIST_SUFFIX)]
        ))

        for candidate in ordered:
            child_text = _fetch_text(candidate, headers)
            if not child_text:
                continue
            child_uris = _playlist_uris(child_text, candidate)
            if child_uris:
                return candidate, child_uris

        return None

    uris = _playlist_uris(text, stream_url)
    return (stream_url, uris) if uris else None


def _download(url: str, headers: dict[str, str], target: str, timeout: int = 15) -> bool:
    """流式下载资源到本地文件。"""
    try:
        with requests.get(url, headers=headers, timeout=timeout, stream=True) as response:
            response.raise_for_status()
            with open(target, 'wb') as handle:
                for chunk in response.iter_content(chunk_size=65536):
                    handle.write(chunk)
    except (requests.RequestException, OSError):
        return False
    return os.path.isfile(target) and os.path.getsize(target) > 0


def _decode_segment(
    segment_path: str,
    output_dir: str,
    limit: int,
    offset: int = 0,
) -> list[str]:
    """用 OpenCV 离线解码本地 ts 分片，导出至多 ``limit`` 帧。

    分片是完整文件而非流，因此解码稳定，不存在直播流的缓冲与丢帧问题。
    """
    try:
        import cv2
    except ImportError:
        return []

    capture = cv2.VideoCapture(segment_path)
    if not capture.isOpened():
        return []

    paths: list[str] = []
    try:
        index = 0
        while index < limit:
            ok, frame = capture.read()
            if not ok or frame is None:
                break
            path = os.path.join(output_dir, f'h_{offset + index:04d}.jpg')
            if cv2.imwrite(path, frame):
                paths.append(path)
            index += 1
    finally:
        capture.release()

    return paths


def grab_frames_from_hls(
    stream_url: str,
    headers: dict[str, str] | None,
    count: int,
    output_dir: str,
) -> list[str]:
    """从 HLS 直播流抽取 ``count`` 帧，**无需 ffmpeg**。

    实现要点：先定位媒体播放列表，再从**最新分片向前**依次下载解码，
    直到攒够所需的帧数。向前回溯是因为直播列表中的末尾分片可能尚未
    写满（部分播放器会返回不完整分片）。

    返回本地帧路径（按时间升序）；无法取流时返回空列表。
    """
    if count <= 0:
        return []

    os.makedirs(output_dir, exist_ok=True)

    resolved = _resolve_media_playlist(stream_url, headers or {})
    if resolved is None:
        return []
    _, segments = resolved
    if not segments:
        return []

    segment_batches: list[list[str]] = []
    collected = 0
    offset = 0
    segment_path = os.path.join(output_dir, '_segment.ts')

    # 从倒数第二个分片向前取够 count 帧，再按时间升序拼接各分片帧序列，
    # 同时用递增 offset 避免多段解码互相覆盖 h_0000.jpg。
    for segment in reversed(segments[:-1] or segments):
        if collected >= count:
            break
        if not _download(segment, headers or {}, segment_path):
            continue
        batch = _decode_segment(segment_path, output_dir, count - collected, offset=offset)
        try:
            os.remove(segment_path)
        except OSError:
            pass
        if batch:
            segment_batches.append(batch)
            collected += len(batch)
            offset += len(batch)

    paths: list[str] = []
    for batch in reversed(segment_batches):
        paths.extend(batch)
    return paths


# ==========================================================================
# 连续抽帧（时序分析用）
# --------------------------------------------------------------------------
# 与 grab_frame 的区别：这里要的是**连续多帧**。
# 时序聚合（跨帧计数）与事故识别（目标位移、速度骤降）都依赖帧间连续性，
# 单帧抓取无法提供。
# ==========================================================================

DEFAULT_FRAME_COUNT = 30


def extract_frames(
    stream_url: str,
    headers: dict[str, str] | None = None,
    count: int = DEFAULT_FRAME_COUNT,
    output_dir: str | None = None,
) -> list[str]:
    """从直播流抽取连续帧，返回本地图片路径（按时间升序）。

    与 :func:`grab_frame` 一样是三级降级（ffmpeg → OpenCV → HLS 分片），
    但每级都改为抽取 ``count`` 帧而非一帧。
    """
    work_dir = output_dir or str(
        settings.upload_path / f'frames_{datetime.utcnow().strftime("%Y%m%d%H%M%S%f")}'
    )
    os.makedirs(work_dir, exist_ok=True)

    ffmpeg = find_ffmpeg()
    if ffmpeg:
        paths = _extract_with_ffmpeg(ffmpeg, stream_url, headers or {}, count, work_dir)
        if paths:
            return paths

    paths = _extract_with_cv2(stream_url, count, work_dir)
    if paths:
        return paths

    # 兜底：HLS 分片离线解码（无需 ffmpeg，且能携带 Referer）
    return grab_frames_from_hls(stream_url, headers, count, work_dir)


def _extract_with_ffmpeg(
    ffmpeg: str,
    stream_url: str,
    headers: dict[str, str],
    count: int,
    work_dir: str,
) -> list[str]:
    """用 ffmpeg 连续抽帧，可携带自定义请求头。

    ``-rw_timeout`` 等输入协议选项**必须位于 ``-i`` 之前**，
    否则会被当作输出选项而静默失效。
    """
    pattern = os.path.join(work_dir, 'f_%04d.jpg')
    timeout_sec = settings.frame_capture_timeout

    cmd: list[str] = [ffmpeg, '-y']
    is_http = stream_url.lower().startswith(('http://', 'https://'))

    # 上游 m3u8 / ts 分片校验 Referer，必须由 ffmpeg 代为携带；本地文件不加 HTTP 协议参数
    if is_http and headers:
        header_arg = ''.join(f'{key}: {value}\r\n' for key, value in headers.items())
        cmd += ['-headers', header_arg]
    if is_http:
        cmd += ['-rw_timeout', str(timeout_sec * 1_000_000)]   # 输入协议超时（微秒）

    cmd += [
        '-probesize', '2000000',
        '-analyzeduration', '2000000',
        '-i', stream_url,
        '-frames:v', str(count),
        '-q:v', '3',
        pattern,
    ]

    try:
        subprocess.run(cmd, capture_output=True, timeout=timeout_sec + count * 0.5, check=False)
    except (subprocess.TimeoutExpired, OSError):
        pass

    return sorted(glob.glob(os.path.join(work_dir, 'f_*.jpg')))


def _extract_with_cv2(stream_url: str, count: int, work_dir: str) -> list[str]:
    """OpenCV 回退方案（无法携带请求头，仅对无需鉴权的流有效）。"""
    try:
        import cv2
    except ImportError:
        return []

    capture = cv2.VideoCapture(stream_url)
    if not capture.isOpened():
        return []

    paths: list[str] = []
    try:
        for index in range(count):
            ok, frame = capture.read()
            if not ok or frame is None:
                break
            path = os.path.join(work_dir, f'c_{index:04d}.jpg')
            if cv2.imwrite(path, frame):
                paths.append(path)
    finally:
        capture.release()

    return paths


def probe_frame_rate(
    stream_url: str,
    headers: dict[str, str] | None,
) -> float | None:
    """探测 HLS 流的真实帧率。

    时基直接决定速度与 TTC 的量纲：把 25 fps 的流按 10 fps 换算，
    速度会被**低估 2.5 倍**、TTC 被**高估 2.5 倍**。比值型判据
    （速度骤降比等，分子分母同比例缩放）不受影响，但所有绝对
    阈值都依赖真实时基，因此分析前必须先探测。

    实现上取媒体分片读取 ``CAP_PROP_FPS``：分片是完整文件，
    容器头带精确帧率，比在直播流上估算可靠得多。
    """
    try:
        import cv2
    except ImportError:
        return None

    # 本地视频文件直接用 OpenCV 读容器帧率，无需走 HLS 播放列表请求
    if os.path.isfile(stream_url):
        capture = cv2.VideoCapture(stream_url)
        try:
            if capture.isOpened():
                fps = float(capture.get(cv2.CAP_PROP_FPS))
                if 1.0 <= fps <= 120.0:
                    return fps
        finally:
            capture.release()
        return None

    resolved = _resolve_media_playlist(stream_url, headers or {})
    if resolved is None:
        return None
    _, segments = resolved
    if not segments:
        return None

    fd, probe_path = tempfile.mkstemp(suffix='.ts')
    os.close(fd)

    try:
        for segment in reversed(segments):
            if not _download(segment, headers or {}, probe_path):
                continue

            capture = cv2.VideoCapture(probe_path)
            try:
                if not capture.isOpened():
                    continue
                fps = float(capture.get(cv2.CAP_PROP_FPS))
            finally:
                capture.release()

            # 容错：部分容器头会返回 0 或异常值
            if 1.0 <= fps <= 120.0:
                return fps

        return None
    finally:
        try:
            os.remove(probe_path)
        except OSError:
            pass


def grab_frame(
    stream_url: str,
    output_path: str | None = None,
    headers: dict[str, str] | None = None,
) -> str:
    """从直播流抓取一帧并保存为 JPEG，返回本地文件路径。

    按代价从低到高依次尝试三条路径：

    1. **ffmpeg** —— 最快，且可通过 ``-headers`` 携带 Referer
    2. **OpenCV 直连** —— 适用于无需鉴权的流
    3. **HLS 分片解码** —— 无 ffmpeg 环境下的兜底（见 :func:`grab_frames_from_hls`）

    三条路径均失败时抛出 :class:`VideoSourceError`。
    """
    if not output_path:
        stamp = datetime.utcnow().strftime('%Y%m%d%H%M%S%f')
        output_path = str(settings.upload_path / f'frame_{stamp}.jpg')

    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    ffmpeg = find_ffmpeg()
    if ffmpeg and _grab_frame_ffmpeg(ffmpeg, stream_url, output_path, headers=headers):
        return output_path

    if _grab_frame_cv2(stream_url, output_path):
        return output_path

    # 兜底：使用隔离临时目录，防止并发抓帧互相覆盖或提前清理
    with tempfile.TemporaryDirectory(dir=os.path.dirname(output_path), prefix='_hls_') as work_dir:
        frames = grab_frames_from_hls(stream_url, headers, 1, work_dir)
        if frames:
            shutil.move(frames[0], output_path)
            return output_path

    raise VideoSourceError(
        '直播流抽帧失败',
        hint=(
            '请确认直播流地址未过期；若仍有问题，可安装 ffmpeg 并设置 '
            'FFMPEG_PATH 环境变量以提高抽帧成功率'
        ),
        payload={'streamUrl': stream_url, 'ffmpeg': ffmpeg or '未找到'},
    )


# ==========================================================================
# Provider 抽象
# ==========================================================================


class VideoSourceProvider(ABC):
    """视频源提供者抽象基类。"""

    key: str = ''
    display_name: str = ''
    region_label: str = ''
    # 是否为本地文件型视频源。API 层据此决定返回哪种可播放地址：
    # 远端源返回 m3u8 代理地址，本地源返回 mp4 直链（浏览器原生播放）。
    is_local_file: bool = False

    def __init__(self, options: dict[str, Any] | None = None) -> None:
        self.options: dict[str, Any] = options or {}

    # ---------------------------------------------------------------- 能力
    @abstractmethod
    def is_available(self) -> tuple[bool, str]:
        """返回 ``(是否可用, 不可用原因)``。"""

    @abstractmethod
    def list_cameras(
        self,
        count: int = 8,
        exclude: Sequence[str] | None = None,
    ) -> CameraQueryResult:
        """检索摄像头列表。"""

    @abstractmethod
    def get_stream_url(self, camera_num: str) -> str:
        """获取指定摄像头的直播流地址。"""

    # ---------------------------------------------------------------- 通用
    @property
    def request_headers(self) -> dict[str, str]:
        """访问上游资源（m3u8 播放列表、ts 分片等）所需的 HTTP 头。

        上游普遍校验 ``Referer``，浏览器直接拉流会因缺少该头而被拒，
        因此需要由后端代为访问。子类按需覆盖。
        """
        return {}

    def capture_frame(self, camera_num: str) -> tuple[str, str]:
        """抓取一帧，返回 ``(本地图片路径, 直播流地址)``。"""
        stream_url = self.get_stream_url(camera_num)
        return grab_frame(stream_url, headers=self.request_headers), stream_url

    @property
    def default_camera(self) -> str:
        return str(self.options.get('default_camera', ''))

    def describe(self) -> VideoSourceInfo:
        available, reason = self.is_available()
        return VideoSourceInfo(
            key=self.key,
            display_name=self.display_name,
            region=self.region_label,
            available=available,
            reason=reason,
            default_camera=self.default_camera,
        )


# ==========================================================================
# Provider：河南高速
# ==========================================================================


class HenanVideoProvider(VideoSourceProvider):
    """河南高速云视频（weixin.hngscloud.com）。

    上游接口
    --------
    ``GET /camera/search``   按视野范围检索摄像头列表
    ``GET /camera/playUrl``  获取带时效 token 的 m3u8 地址（约数小时有效）

    两者均需携带 ``Referer``，否则服务端拒绝。

    注意：``playUrl`` 的参数名上游拼写为 ``cameraNUm``（大写 N、小写 u），
    属上游历史遗留，不可"纠正"。
    """

    key = 'henan'
    display_name = '河南高速云视频'
    region_label = '河南'

    # -------------------------------------------------------------- 请求头
    @property
    def request_headers(self) -> dict[str, str]:
        return {
            'Referer': str(self.options.get('referer', settings.hngs_referer)),
            'User-Agent': str(self.options.get('user_agent', settings.hngs_user_agent)),
        }

    # -------------------------------------------------------------- 内部
    def _request(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        base = str(self.options.get('api_base', settings.hngs_api_base)).rstrip('/')
        try:
            response = requests.get(
                base + path,
                params=params,
                headers=self.request_headers,
                timeout=int(self.options.get('timeout', settings.hngs_request_timeout)),
            )
            response.raise_for_status()
            return response.json()
        except requests.RequestException as exc:
            # 必须保留底层异常信息：``RequestException`` 同时覆盖
            # DNS 失败 / 连接超时 / TLS 错误 / 上游 4xx 与 5xx，
            # 若只报"请求失败"，事后无法区分究竟卡在哪一层。
            status = exc.response.status_code if exc.response is not None else None
            detail = f'{type(exc).__name__}: {exc}'
            if status is not None:
                detail = f'HTTP {status} · {detail}'

            raise VideoSourceError(
                f'河南高速云平台请求失败（{detail}）',
                hint=(
                    f'请检查网络连通性，或确认 {base} 是否可访问；'
                    f'可运行 scripts\\diagnose_upstream.py 做分层诊断'
                ),
                payload={'endpoint': path, 'status': status},
            ) from exc
        except ValueError as exc:
            raise VideoSourceError(
                '河南高速云平台返回非 JSON 数据',
                hint='接口可能已变更或触发了风控，请稍后重试',
                payload={'endpoint': path},
            ) from exc

    # -------------------------------------------------------------- 能力
    def is_available(self) -> tuple[bool, str]:
        # 配置就绪即视为可调度；真实连通性由各接口调用时体现，
        # 避免应用启动阶段因外网阻塞而拖慢初始化。
        return True, ''

    # ---------------------------------------------------------- 摄像头列表
    def list_cameras(
        self,
        count: int = 8,
        exclude: Sequence[str] | None = None,
    ) -> CameraQueryResult:
        payload = self._request('/camera/search', {
            'zoomLevel': self.options.get('viewport_zoom', settings.hngs_viewport_zoom),
            'sbMapLevel': self.options.get('viewport_zoom', settings.hngs_viewport_zoom),
            'northEast': self.options.get('viewport_ne', settings.hngs_viewport_ne),
            'southWest': self.options.get('viewport_sw', settings.hngs_viewport_sw),
        })

        raw_cameras = payload.get('data')
        if not isinstance(raw_cameras, list):
            raise VideoSourceError(
                f"摄像头列表格式不符合预期（msg={payload.get('msg', '无')}）",
                hint='上游接口可能已变更',
            )

        excluded = set(exclude or [])
        available = [
            item for item in raw_cameras
            if str(item.get('cameraNum', '')) not in excluded
        ]

        picked = random.sample(available, min(count, len(available))) if available else []

        cameras: list[CameraInfo] = []
        for item in picked:
            try:
                cameras.append(CameraInfo(
                    camera_num=str(item.get('cameraNum', '')),
                    camera_name=item.get('cameraName', '') or '',
                    road=item.get('road', '') or '',
                    pile_num=item.get('pileNum', '') or '',
                    region_name=item.get('regionName', '') or '',
                    latitude=float(item.get('latitude') or 0),
                    longitude=float(item.get('longitude') or 0),
                    online=int(item.get('online') or 0),
                ))
            except (TypeError, ValueError):
                # 个别脏数据不应导致整批失败
                continue

        total_online = sum(1 for item in raw_cameras if int(item.get('online') or 0) == 1)

        return CameraQueryResult(
            cameras=cameras,
            total_available=len(available),
            total_all=len(raw_cameras),
            total_online=total_online,
        )

    # ---------------------------------------------------------- 直播流地址
    def get_stream_url(self, camera_num: str) -> str:
        camera_num = camera_num or self.default_camera
        if not camera_num:
            raise VideoSourceError('未指定摄像头编号，且视频源未配置默认摄像头')

        payload = self._request('/camera/playUrl', {
            'cameraNUm': camera_num,   # 上游参数名即为如此拼写
            'videoType': self.options.get('video_type', settings.hngs_video_type),
            'videoRate': self.options.get('video_rate', settings.hngs_video_rate),
        })

        stream_url = (payload.get('data') or {}).get('playUrl')
        if payload.get('code') != 200 or not stream_url:
            raise VideoSourceError(
                f"获取直播流地址失败：{payload.get('msg', '上游未返回 playUrl')}",
                hint='摄像头可能已离线，或该编号不存在',
                payload={'cameraNum': camera_num},
            )
        return str(stream_url)


# ==========================================================================
# Provider：上海（保留接入位）
# ==========================================================================


class ShanghaiVideoProvider(VideoSourceProvider):
    """上海城市道路监控 —— 接口占位。

    上海交警与市交通委均未开放公开的监控视频接口，因此本 Provider 保留
    完整的调用契约，但所有取流操作都会抛出明确的 :class:`VideoSourceError`。

    未来获得合法接入渠道时，只需实现 ``list_cameras`` 与 ``get_stream_url``，
    API 层与前端无需任何改动。

    注意：上海**路网 / 地图 / 地理编码**能力不属于本模块，
    见 ``app/services/road_network.py`` 与 ``app/api/v1/roads.py``。
    """

    key = 'shanghai'
    display_name = '上海城市道路监控'
    region_label = '上海'

    _REASON = (
        '上海交警 / 市交通委未开放公开监控视频接口，当前仅保留接入位。'
        '实时视频已切换至河南高速云视频源。'
    )

    def is_available(self) -> tuple[bool, str]:
        return False, self._REASON

    def list_cameras(
        self,
        count: int = 8,
        exclude: Sequence[str] | None = None,
    ) -> CameraQueryResult:
        raise VideoSourceError(
            '上海视频源尚未接入',
            hint='可将 VIDEO_SOURCE 设为 henan 使用河南高速云视频；上海路网与地图接口不受影响',
        )

    def get_stream_url(self, camera_num: str) -> str:
        raise VideoSourceError(
            '上海视频源尚未接入',
            hint='上海暂无公开监控视频接口，详见 docs/视频源说明.md',
            payload={'cameraNum': camera_num},
        )


# ==========================================================================
# Provider：离线视频文件
# ==========================================================================


def _safe_camera_id(stem: str) -> str:
    """把文件名主干规范成摄像头编号（保留中文，替换掉 URL 敏感字符）。"""
    cleaned = re.sub(r'[^\w\-]+', '-', stem, flags=re.UNICODE).strip('-')
    return cleaned or 'cam'


def _grab_offline_frame(video_path: str, output_path: str, random_seek: bool = True) -> str:
    """从本地视频文件取一帧，返回保存路径。

    与直播流抽帧的区别：文件可以**随机定位**。每次检测都取首帧的话，
    演示画面会永远停在同一个样子，看起来像页面卡死；随机定位能让
    连续检测呈现出车流变化，更接近真实监控的行为。
    """
    try:
        import cv2
    except ImportError as exc:
        raise VideoSourceError(
            '离线视频抽帧失败',
            hint='需要 OpenCV：pip install opencv-python',
        ) from exc

    capture = cv2.VideoCapture(video_path)
    if not capture.isOpened():
        capture.release()
        raise VideoSourceError(
            '无法打开离线视频文件',
            hint='文件可能损坏，或编码不受 OpenCV 支持（建议转成 H.264 的 mp4）',
            payload={'path': video_path},
        )

    try:
        total = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if random_seek and total > 2:
            capture.set(cv2.CAP_PROP_POS_FRAMES, random.randint(1, total - 1))

        ok, frame = capture.read()
        if (not ok or frame is None) and total > 0:
            # 关键帧稀疏时随机定位可能落在不可解码的帧上，回退首帧
            capture.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ok, frame = capture.read()

        if not ok or frame is None:
            raise VideoSourceError(
                '离线视频解码失败',
                hint='尝试用 scripts/ingest_videos.py 重新转码为标准 H.264 mp4',
                payload={'path': video_path},
            )

        os.makedirs(os.path.dirname(output_path) or '.', exist_ok=True)
        if not cv2.imwrite(output_path, frame):
            raise VideoSourceError(
                '离线帧写入失败',
                hint='检查上传目录是否可写',
                payload={'path': output_path},
            )
        return output_path
    finally:
        capture.release()


class OfflineVideoProvider(VideoSourceProvider):
    """本地离线视频源。

    目录内每个视频文件视为一路摄像头，文件名主干预即为 ``camera_num``。
    元数据（显示名、所属道路、经纬度）可写在同目录 ``index.json`` 中::

        [
          {"file": "ua-detrac-0001.mp4", "name": "南京东路路口",
           "road": "南京东路", "latitude": 31.235, "longitude": 121.478}
        ]

    这层设计的价值在于**把"有没有真实流"和"能不能做检测"解耦**：
    上游直播平台断流（如 502）时，只需切换 ``VIDEO_SOURCE=offline``，
    检测、预警、大屏全部照常工作，且拿到的是真正的 1080P 画面。
    """

    key = 'offline'
    display_name = '本地高清视频（离线）'
    region_label = '本地'
    is_local_file = True

    def __init__(self, options: dict[str, Any] | None = None) -> None:
        super().__init__(options)
        self._index_cache: dict[str, dict[str, Any]] | None = None
        self._index_mtime: float | None = None

    # ---------------------------------------------------------------- 内部
    @property
    def video_dir(self) -> Path:
        raw = self.options.get('video_dir') or settings.offline_video_path
        return raw if isinstance(raw, Path) else Path(raw)

    @property
    def extensions(self) -> set[str]:
        raw = self.options.get('extensions')
        if raw:
            return {item if item.startswith('.') else f'.{item}' for item in raw}
        return set(settings.offline_video_ext_list)

    def _files(self) -> list[Path]:
        """按文件名排序列出全部可用视频，保证编号稳定。"""
        directory = self.video_dir
        if not directory.is_dir():
            return []
        exts = self.extensions
        return sorted(
            (item for item in directory.iterdir() if item.is_file() and item.suffix.lower() in exts),
            key=lambda item: item.name.lower(),
        )

    def _index(self) -> dict[str, dict[str, Any]]:
        """读取 index.json，按摄像头编号索引；缺失或损坏时返回空表。"""
        manifest = self.video_dir / 'index.json'
        try:
            mtime = manifest.stat().st_mtime if manifest.is_file() else None
        except OSError:
            mtime = None

        if self._index_cache is not None and mtime == self._index_mtime:
            return self._index_cache

        mapping: dict[str, dict[str, Any]] = {}
        if mtime is not None:
            try:
                raw = json.loads(manifest.read_text(encoding='utf-8'))
                items = raw.get('cameras', []) if isinstance(raw, dict) else raw
                for item in items or []:
                    if not isinstance(item, dict):
                        continue
                    file_name = str(item.get('file') or '').strip()
                    if not file_name:
                        continue
                    mapping[_safe_camera_id(Path(file_name).stem)] = item
            except (OSError, ValueError, TypeError):
                mapping = {}

        self._index_cache = mapping
        self._index_mtime = mtime
        return mapping

    def _resolve_file(self, camera_num: str) -> Path:
        files = self._files()
        if not files:
            raise VideoSourceError(
                '离线视频目录为空',
                hint=f'把高清视频放入 {self.video_dir}，或运行 scripts/ingest_videos.py 导入',
            )

        target = _safe_camera_id(camera_num or self.default_camera)
        for item in files:
            if _safe_camera_id(item.stem) == target:
                return item

        raise VideoSourceError(
            f'未找到离线视频：{camera_num}',
            hint='可用编号：' + '、'.join(_safe_camera_id(item.stem) for item in files[:8]),
            payload={'cameraNum': camera_num},
        )

    # ---------------------------------------------------------------- 能力
    def is_available(self) -> tuple[bool, str]:
        directory = self.video_dir
        if not directory.is_dir():
            return False, f'离线视频目录不存在：{directory}'
        if not self._files():
            return False, f'离线视频目录中没有可用视频：{directory}'
        return True, ''

    def list_cameras(
        self,
        count: int = 8,
        exclude: Sequence[str] | None = None,
    ) -> CameraQueryResult:
        files = self._files()
        if not files:
            raise VideoSourceError(
                '离线视频目录为空',
                hint=f'把高清视频放入 {self.video_dir}，或运行 scripts/ingest_videos.py 导入',
            )

        excluded = {_safe_camera_id(item) for item in (exclude or [])}
        index = self._index()

        online: list[CameraInfo] = []
        for item in files:
            camera_id = _safe_camera_id(item.stem)
            if camera_id in excluded:
                continue
            meta = index.get(camera_id, {})
            online.append(
                CameraInfo(
                    camera_num=camera_id,
                    camera_name=str(meta.get('name') or item.stem),
                    road=str(meta.get('road') or ''),
                    pile_num=str(meta.get('pileNum') or meta.get('pile_num') or ''),
                    region_name=str(meta.get('regionName') or meta.get('region_name') or self.region_label),
                    latitude=float(meta.get('latitude') or 0.0),
                    longitude=float(meta.get('longitude') or 0.0),
                    online=1,
                )
            )

        return CameraQueryResult(
            cameras=online[: max(1, count)],
            total_available=len(online),
            total_all=len(files),
            total_online=len(online),
        )

    def get_stream_url(self, camera_num: str) -> str:
        """返回本地文件绝对路径。

        抽帧链路（ffmpeg / OpenCV）直接读这个路径；浏览器侧由
        ``/api/v1/video/file/`` 路由按 Range 请求分片返回，两者共用同一份文件。
        """
        return str(self._resolve_file(camera_num))

    def capture_frame(self, camera_num: str) -> tuple[str, str]:
        path = self._resolve_file(camera_num)
        stamp = datetime.utcnow().strftime('%Y%m%d%H%M%S%f')
        output_path = str(settings.upload_path / f'offline_{stamp}.jpg')
        seek = bool(self.options.get('random_seek', settings.offline_random_seek))
        frame = _grab_offline_frame(str(path), output_path, seek)

        # 返回给调用方的是可播放地址而非本地路径：检测记录会把它写进
        # sourceUrl 并下发到前端，直接把磁盘路径暴露出去既无意义也不安全。
        playable = (
            f'{settings.api_prefix}/video/file/{quote(_safe_camera_id(camera_num), safe="")}'
            f'?source={self.key}'
        )
        return frame, playable

    @property
    def default_camera(self) -> str:
        explicit = str(self.options.get('default_camera') or '').strip()
        if explicit:
            return _safe_camera_id(explicit)
        files = self._files()
        return _safe_camera_id(files[0].stem) if files else ''


# ==========================================================================
# 注册表与工厂
# ==========================================================================

_PROVIDER_REGISTRY: dict[str, type] = {
    HenanVideoProvider.key: HenanVideoProvider,
    OfflineVideoProvider.key: OfflineVideoProvider,
    ShanghaiVideoProvider.key: ShanghaiVideoProvider,
}

_PROVIDER_OPTIONS: dict[str, dict[str, Any]] = {
    HenanVideoProvider.key: {
        'api_base': settings.hngs_api_base,
        'referer': settings.hngs_referer,
        'user_agent': settings.hngs_user_agent,
        'timeout': settings.hngs_request_timeout,
        'default_camera': settings.hngs_default_camera,
        'video_type': settings.hngs_video_type,
        'video_rate': settings.hngs_video_rate,
        'viewport_ne': settings.hngs_viewport_ne,
        'viewport_sw': settings.hngs_viewport_sw,
        'viewport_zoom': settings.hngs_viewport_zoom,
    },
    ShanghaiVideoProvider.key: {
        'default_camera': '',
    },
    OfflineVideoProvider.key: {
        'video_dir': settings.offline_video_path,
        'extensions': settings.offline_video_ext_list,
        'random_seek': settings.offline_random_seek,
    },
}

_INSTANCES: dict[str, VideoSourceProvider] = {}
_PROVIDER_LOCK = threading.Lock()


def _build_options(key: str) -> dict[str, Any]:
    if key == HenanVideoProvider.key:
        return {
            'api_base': settings.hngs_api_base,
            'referer': settings.hngs_referer,
            'user_agent': settings.hngs_user_agent,
            'timeout': settings.hngs_request_timeout,
            'default_camera': settings.hngs_default_camera,
            'video_type': settings.hngs_video_type,
            'video_rate': settings.hngs_video_rate,
            'viewport_ne': settings.hngs_viewport_ne,
            'viewport_sw': settings.hngs_viewport_sw,
            'viewport_zoom': settings.hngs_viewport_zoom,
        }
    if key == OfflineVideoProvider.key:
        return {
            'video_dir': settings.offline_video_path,
            'extensions': settings.offline_video_ext_list,
            'random_seek': settings.offline_random_seek,
        }
    return _PROVIDER_OPTIONS.get(key, {})


def reset_providers() -> None:
    """运行期热改配置后重置 Provider 实例缓存。"""
    with _PROVIDER_LOCK:
        _INSTANCES.clear()


def get_provider(key: str | None = None) -> VideoSourceProvider:
    """按 key 获取 Provider；``key`` 为空时使用 ``settings.video_source``。"""
    resolved = (key or settings.video_source or HenanVideoProvider.key).strip().lower()

    if resolved not in _PROVIDER_REGISTRY:
        raise VideoSourceError(
            f'未知的视频源：{resolved}',
            hint='可用视频源：' + '、'.join(sorted(_PROVIDER_REGISTRY)),
        )

    with _PROVIDER_LOCK:
        if resolved not in _INSTANCES:
            _INSTANCES[resolved] = _PROVIDER_REGISTRY[resolved](_build_options(resolved))
        return _INSTANCES[resolved]


def list_sources() -> list[VideoSourceInfo]:
    """列出全部已注册视频源及其可用状态。"""
    return [get_provider(key).describe() for key in _PROVIDER_REGISTRY]


def current_source() -> VideoSourceInfo:
    """当前生效的视频源描述。"""
    return get_provider().describe()
