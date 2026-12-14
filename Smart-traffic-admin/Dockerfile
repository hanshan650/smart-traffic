# 后端镜像
# ========
# 目标不是"最小"，而是"能跑完整链路"：OpenCV 要 libGL、推理要 torch。
#
# 几个刻意的选择
# --------------
# 1. **torch 走 CPU 源单独安装**。ultralytics 默认会从 PyPI 拉带 CUDA 依赖的
#    torch，Linux 下那一套装完 2.5 GB 以上，而本项目根本没有 GPU 路径。
#    先装好 CPU 版，后续 pip 看到约束已满足就不会重装。
# 2. **ffmpeg 默认不装**，用构建参数按需打开。它在 Debian 上会拖进 190 多个
#    多媒体依赖（jack / openal / 各种编解码器），镜像多 200 MB、首次构建多十几
#    分钟。而不装时抽帧会自动降级到 OpenCV —— opencv-python 的 wheel 自带
#    FFmpeg 解码库，HLS 与常见编码都能读（见 video_source.py 的三级降级）。
#    确实要用 ffmpeg CLI（例如换更稳的抽帧策略）时：
#        docker compose build --build-arg INSTALL_FFMPEG=1 backend
# 3. **只跑 1 个 worker**。WebSocket 连接表、违停巡检线程、会话缓存都在进程内，
#    多 worker 会出现双份巡检与告警重复（见 README 3.12）。
FROM python:3.12-slim

# 国内网络构建慢时，可把 PIP_INDEX 换成镜像源；
# TORCH_INDEX 也可换成 https://mirrors.aliyun.com/pytorch-wheels/cpu/
ARG INSTALL_FFMPEG=0
ARG PIP_INDEX=https://pypi.org/simple
ARG TORCH_INDEX=https://download.pytorch.org/whl/cpu

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# OpenCV 运行时依赖（libGL / glib）。ffmpeg 为可选件
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 \
    && if [ "$INSTALL_FFMPEG" = "1" ]; then \
           apt-get install -y --no-install-recommends ffmpeg; \
       fi \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./

# CPU 版 torch/torchvision 先装，避免 pip 解析到 CUDA 版本
RUN pip install --index-url "${TORCH_INDEX}" torch torchvision

# 其余依赖。TORCH_INDEX 作为附加源，防止 ultralytics 触发 torch 重装时又拉到 CUDA 版
RUN pip install --index-url "${PIP_INDEX}" --extra-index-url "${TORCH_INDEX}" \
        -r requirements.txt

# 代码与权重（yolov8*.pt 若存在则一并复制；缺失时检测功能会明确降级为 503）
COPY . .

# 非 root 运行。uploads 目录同时是数据卷挂载点，先建好并移交属主，
# 否则 named volume 初始化后属主是 root，写入会 Permission denied
RUN useradd --create-home --uid 1000 app \
    && mkdir -p /app/static/uploads \
    && chown -R app:app /app

USER app

EXPOSE 8000

# 健康检查用标准库，镜像里不再额外装 curl
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=4).status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
