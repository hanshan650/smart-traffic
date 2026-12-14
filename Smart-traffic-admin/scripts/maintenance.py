"""
上传目录清理
============
删除**过期的抓帧/截图产物**，回收磁盘。

为什么需要
----------
违停巡检每 15 秒一轮、每轮数十帧，检测接口每次上传也会落一张图。
实测 ``backend/static/uploads`` 在两周内涨到 120 MB / 近 300 个文件，
而没有任何代码会删它们 —— 无人值守跑久了会先撑满磁盘，再让整个服务
（包括 Mongo 写入）一起挂掉。

清理边界（**刻意保守**）
------------------------
* 只删**算法产物**：``frame_`` / ``frames_`` / ``upload_`` / ``snapshot_``
* **不删** ``citizen_`` —— 民众上报照片被 ``citizen_reports`` 记录引用，
  删掉会让历史上报详情里的证据图裂开；这类数据要按合规要求单独留存
* 只动 ``UPLOAD_DIR`` 目录内的普通文件，不做递归目录删除

用法（在 backend 目录下）::

    # 预览（默认，不删任何东西）
    .venv\\Scripts\\python.exe scripts\\maintenance.py

    # 真的删，保留最近 7 天
    .venv\\Scripts\\python.exe scripts\\maintenance.py --apply

    # 自定义保留天数
    .venv\\Scripts\\python.exe scripts\\maintenance.py --days 3 --apply
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings  # noqa: E402

# 可清理的文件名前缀。**新增前缀前先确认没有业务记录引用该文件**
CLEANABLE_PREFIXES: tuple[str, ...] = ('frame_', 'frames_', 'upload_', 'snapshot_')

# 明确保护的前缀：民众上报照片
PROTECTED_PREFIXES: tuple[str, ...] = ('citizen_',)


def _human(size: int) -> str:
    value = float(size)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if value < 1024 or unit == 'GB':
            return f'{value:.1f} {unit}'
        value /= 1024
    return f'{value:.1f} GB'


def collect(upload_dir: Path, cutoff_ts: float) -> tuple[list[Path], int]:
    """返回 (待删文件列表, 总字节数)。只读，不改动磁盘。"""
    doomed: list[Path] = []
    total = 0
    if not upload_dir.is_dir():
        return doomed, total

    root = upload_dir.resolve()
    for path in upload_dir.iterdir():
        if not path.is_file():
            continue
        # 双保险：解析后的路径必须仍在 upload_dir 内
        try:
            path.resolve().relative_to(root)
        except ValueError:
            continue
        name = path.name
        if name.startswith(PROTECTED_PREFIXES):
            continue
        if not name.startswith(CLEANABLE_PREFIXES):
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        if stat.st_mtime <= cutoff_ts:
            doomed.append(path)
            total += stat.st_size
    return doomed, total


def main() -> int:
    parser = argparse.ArgumentParser(description='清理过期抓帧/截图产物')
    parser.add_argument(
        '--days', type=float, default=float(settings.upload_retention_days),
        help=f'保留天数（默认 {settings.upload_retention_days}）',
    )
    parser.add_argument(
        '--apply', action='store_true',
        help='真正删除。不加此参数只预览（默认行为）',
    )
    parser.add_argument('--limit', type=int, default=5, help='预览时展示的样例条数')
    args = parser.parse_args()

    if args.days < 0:
        parser.error('--days 不能为负')

    upload_dir = settings.upload_path
    cutoff = time.time() - args.days * 86400
    doomed, total = collect(upload_dir, cutoff)

    mode = '执行删除' if args.apply else '预览（不会删除）'
    print(f'目录：{upload_dir}')
    print(f'模式：{mode}    保留：最近 {args.days:g} 天')
    print(f'可清理：{len(doomed)} 个文件，共 {_human(total)}')

    for path in doomed[: max(0, args.limit)]:
        age_days = (time.time() - path.stat().st_mtime) / 86400
        print(f'  · {path.name}  {_human(path.stat().st_size)}  已 {age_days:.1f} 天')

    if not doomed:
        print('没有需要清理的文件。')
        return 0

    if not args.apply:
        print('\n以上为预览。确认无误后加 --apply 执行删除。')
        return 0

    removed = 0
    failed = 0
    for path in doomed:
        try:
            path.unlink()
            removed += 1
        except OSError as exc:
            failed += 1
            print(f'  ! 删除失败 {path.name}：{exc}')

    print(f'\n已删除 {removed} 个文件，释放 {_human(total)}；失败 {failed} 个。')
    return 0 if failed == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
