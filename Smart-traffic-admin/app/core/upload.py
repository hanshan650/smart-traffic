"""上传图片校验与落盘工具。

统一承载大小上限控制（避免 ``await file.read()`` 耗尽内存）、后缀白名单、
文件头魔数校验与异常清理，供检测接口与民众上报接口共用。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from fastapi import HTTPException, UploadFile

from app.core.config import settings

ALLOWED_IMAGE_SUFFIXES = frozenset({'.jpg', '.jpeg', '.png', '.webp', '.bmp'})
_CHUNK_SIZE = 64 * 1024


def _looks_like_image(header: bytes) -> bool:
    if header.startswith(b'\xff\xd8\xff'):          # JPEG
        return True
    if header.startswith(b'\x89PNG\r\n\x1a\n'):     # PNG
        return True
    if header.startswith(b'BM'):                    # BMP
        return True
    if len(header) >= 12 and header[:4] == b'RIFF' and header[8:12] == b'WEBP':
        return True
    return False


async def save_uploaded_image(upload: UploadFile, *, prefix: str) -> Path:
    """分块校验并保存上传图片，超出大小上限或格式不合法时抛 HTTPException。"""
    suffix = Path(upload.filename or '').suffix.lower()
    if suffix not in ALLOWED_IMAGE_SUFFIXES:
        raise HTTPException(
            status_code=400,
            detail={
                'success': False,
                'error': (
                    f'不支持的图片格式：{suffix or "未知"}；'
                    f'支持 {", ".join(sorted(ALLOWED_IMAGE_SUFFIXES))}'
                ),
            },
        )

    max_bytes = max(1, int(settings.max_upload_mb)) * 1024 * 1024
    settings.upload_path.mkdir(parents=True, exist_ok=True)
    stamp = datetime.utcnow().strftime('%Y%m%d%H%M%S%f')
    target = settings.upload_path / f'{prefix}_{stamp}{suffix}'

    written = 0
    header = bytearray()
    try:
        with target.open('wb') as handle:
            while True:
                chunk = await upload.read(_CHUNK_SIZE)
                if not chunk:
                    break
                if len(header) < 16:
                    header.extend(chunk[: 16 - len(header)])
                written += len(chunk)
                if written > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail={
                            'success': False,
                            'error': f'图片体积超过上限（最大 {settings.max_upload_mb} MB）',
                        },
                    )
                handle.write(chunk)
        if written == 0 or not _looks_like_image(bytes(header)):
            raise HTTPException(
                status_code=400,
                detail={'success': False, 'error': '上传文件不是有效的图片内容'},
            )
    except Exception:
        target.unlink(missing_ok=True)
        raise

    return target
