# 更新日志

本文件记录 `smart-traffic` 的功能变更、修复与配置调整。

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循语义化版本。每条记录都对应可复现的代码位置与验证方式，
不写"优化了性能"这类无法核对的话。

---

## [未发布] — 2026-10-30

主题：**可观测性、错误暴露面、数据保留、推理并发**。
只做加固，不改变任何业务语义与接口契约（新增字段见「兼容性」）。

### 新增

- **统一日志与请求上下文** `backend/app/core/observability.py`（新增，188 行）
  - `setup_logging(level, fmt)`：`LOG_FORMAT=text|json`，json 模式一行一条，便于采集到 ELK / Loki
  - `RequestContextMiddleware`：为每个请求生成 `request_id`（也接受上游传入的 `X-Request-ID`），回写同名响应头
  - 访问日志只记 **4xx / 5xx 与慢请求**；正常请求走 `DEBUG`，避免与 uvicorn 访问日志重复刷屏
  - 模块名刻意避开 `logging.py`，防止在 `app/core/` 目录下直接执行脚本时遮蔽标准库
- **上传目录清理** `backend/scripts/maintenance.py`（新增，144 行）
  - 默认**只预览**，`--apply` 才真删；`--days` 可覆盖保留天数
  - 只清算法产物（`frame_` / `frames_` / `upload_` / `snapshot_`），`citizen_` 上报照片刻意排除
- **配置项** `backend/app/core/config.py`：`LOG_LEVEL`、`LOG_FORMAT`、`LOG_SLOW_REQUEST_MS`、
  `DETECTION_RETENTION_DAYS`、`UPLOAD_RETENTION_DAYS`、`AUTH_SESSION_CACHE_SECONDS`
- **文档**：README 增「3.12 日志、错误定位与数据保留」；`.env.example` 补全部新变量

### 变更

- `backend/app/main.py`
  - 28 处 `print()` 改为 logger，启动横幅变成可检索的结构化日志行
  - 中间件顺序明确为 **RequestContext（最外）→ CORS → Auth**，认证拒绝与未捕获异常都能带上同一个 id
- `backend/app/services/auth_service.py`
  - 会话查询加进程内缓存（默认 30s）。登出按 token 精确失效，`revoke_all` 整体清空
- `backend/app/services/detector.py`
  - `_INFER_LOCK` 串行化推理；排队超过 200ms 记一条 WARNING
  - `_LOAD_LOCK` 双重检查，防止并发首次调用重复加载权重
- `backend/app/db/mongo.py`
  - `detections.timestamp` 增加 TTL 索引；同名索引已存在时用 `collMod` 改过期时间，不必手工删索引

### 修复

| 问题 | 影响 | 处理 |
|------|------|------|
| 全局异常处理器直接返回 `str(exc)` | 任何能触发 500 的人都能看到内部路径、连接串、查询片段 | 改为固定文案 + `errorId`；堆栈只进日志。`DEBUG=true` 仍返回详情，本地调试不受影响 |
| 日志无法按请求串联 | 并发时只能靠时间戳猜哪几行属于同一次请求 | 每个请求一个 `request_id`，响应头 / 日志 / 前端错误编号三处一致 |
| 巡检线程与接口线程池并发 `predict` | ultralytics 模型非线程安全，实测单帧从 200ms 涨到数秒，巡检轮次频繁超时 | 推理串行化，排队耗时单独记 WARNING |
| 上传目录与 `detections` 无回收 | `static/uploads` 两周内涨到 121 MB / 298 个文件，长期无人值守会撑满磁盘 | Mongo TTL + `maintenance.py` |
| 每个受保护请求查两次 Mongo | HLS 分片、快照图片这类高频请求都要付一次查询 | 会话查询加 30s 进程内缓存 |

### 配置项

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `LOG_LEVEL` | `INFO` | `DEBUG` 时打印每个请求的访问日志 |
| `LOG_FORMAT` | `text` | `text` / `json` |
| `LOG_SLOW_REQUEST_MS` | `1000` | 超过即按慢请求记 WARNING |
| `DETECTION_RETENTION_DAYS` | `30` | 检测记录保留天数，`0` 关闭 TTL |
| `UPLOAD_RETENTION_DAYS` | `7` | `maintenance.py` 的默认保留天数 |
| `AUTH_SESSION_CACHE_SECONDS` | `30` | 设 `0` 关闭会话缓存 |

### 容器化部署（同日追加）

新增文件：

| 文件 | 作用 |
|------|------|
| `docker-compose.yml` | 四服务编排：mongo / redis / backend / frontend，仅暴露前端端口（默认 8080） |
| `backend/Dockerfile` | Python 3.12-slim + CPU 版 torch + OpenCV 运行时依赖；非 root 运行；内置健康检查。ffmpeg 为可选构建参数 |
| `backend/.dockerignore` | 排除 `.venv` / `.env` / 抓帧产物，密钥不进镜像 |
| `frontend/Dockerfile` | 两阶段：`npm ci && npm run build`（含 `vue-tsc` 类型检查）→ nginx 静态托管 |
| `frontend/nginx.conf` | SPA 回退 + `/api` 反代 + WS 升级 + HLS 关闭缓冲 + `sw.js` 不缓存 |
| `frontend/.dockerignore` | 排除 `node_modules` / `dist` |
| `.env.docker.example` | 容器侧配置样例（与 `backend/.env` 是两套，互不影响） |

关键取舍：

- **torch 走 `download.pytorch.org/whl/cpu`**。默认从 PyPI 装会带 CUDA 依赖，
  Linux 下多出 2 GB 以上，而本项目没有 GPU 路径
- **ffmpeg 改为可选构建参数**（默认 `INSTALL_FFMPEG=0`）。它在 Debian 上会拖进
  190+ 个多媒体依赖（jack / openal 全套），镜像多约 200 MB、构建多十几分钟；
  不装时抽帧降级到 OpenCV（其 wheel 自带 FFmpeg 解码），符合既有的三级降级设计
- **不写 `# syntax=docker/dockerfile:1`**。该指令要求从 docker.io 拉语法镜像，
  在镜像站不稳定时直接导致构建失败（实测 `EOF`），而我们没用到任何 frontend 特性
- **nginx 复刻 Vite 的三条代理**（`/api/v1/ws`、`/api`、`/static`），
  并额外生成 `X-Request-ID` —— 前端错误编号与 nginx 访问日志能对上
- **`--workers 1` 写死在 CMD 里**：WS 连接表与巡检线程在进程内，
  多 worker 会出现双份巡检与重复告警
- **容器默认 `DEBUG=false`**：500 只回编号不回堆栈，与本次加固方向一致
- 后端 `depends_on` 使用 `condition: service_healthy`，前端等后端健康后再启动，
  避免 nginx 启动时解析不到 `backend` 主机名

### 容器化过程中发现并修复的缺陷

| 问题 | 影响 | 处理 |
|------|------|------|
| `surveillance_service.start()` 把 `default_camera`（property）当方法调用 | 摄像头列表留空时**默认启动的巡检永远起不来**，日志只有一句"无法确定巡检摄像头"；这是默认配置，等于该功能默认不可用 | 去掉多余的 `()`，并注明原因 |
| TTL 索引与已有 `idx_ts` 选项冲突 | 第二次启动抛 `IndexOptionsConflict`，被启动流程的 try 吞掉后**后续所有集合的索引都不再创建**（静默失效） | 时间索引与 TTL 合并为同一个 `idx_ts`，按「直接建 → collMod → 删后重建」三级降级 |
| 全新部署无账号可登录，而导入警员的接口要求管理员身份 | 首装死锁，`seed_credentials.py` 只提示"先去页面导入" | 脚本在警员表为空时自动导入示例警员（`--no-seed` 可跳过） |

### 验证

```bash
docker compose config --quiet          # 编排语法通过
docker compose build                  # 后端 2.67 GB / 前端 75.5 MB
docker compose up -d                  # 四个服务均 healthy
```

经 nginx（:8080）实测：

- `GET /api/v1/health` → 200，`mongo/redis/yolo` 均为 true
- `/`、`/dashboard`、`/citizen` → 200 text/html；`/sw.js` 返回 `Cache-Control: no-store`
- 登录（410001）→ 200，随后 `GET /api/v1/events` → 200
- `POST /api/v1/auth/login` 的响应头与后端日志都带同一个 `X-Request-ID`
- WebSocket：匿名连接收到 1008（未登录），带会话连接收到 `health` 频道消息
- `/static/...` 由后端接管（不存在的文件返回 404，而不是被 SPA 回退成 HTML）
- 重启后索引仍为就绪状态（列出 6 个集合索引全部存在），巡检自动重启
- `verify_surveillance.py` 26 项、`verify_algorithm.py` 4 场景、`verify_dispatch.py` 4 场景全部通过

### 兼容性

- **响应头新增 `X-Request-ID`**，前端无需处理；排查问题时可直接取用
- **500 响应新增 `errorId` 字段**，`error` 在 `DEBUG=false` 下变为固定文案。
  前端 `client.ts` 走的是 `body.error` / `detail`，两种形态都能解析，无需改动
- **首次启用 TTL 会清理 30 天前的历史检测记录**。若要保留全部历史，部署前先设
  `DETECTION_RETENTION_DAYS=0`
- **多 worker 部署**时各进程缓存独立，只影响"改角色后生效延迟 ≤30s"，不影响正确性
- 业务接口的路径、入参、响应体结构均未改动

### 验证

```powershell
cd backend
.venv\Scripts\python.exe -m compileall -q app                 # 编译通过
.venv\Scripts\python.exe scripts\verify_algorithm.py           # 事故算法 4 场景 ✓
.venv\Scripts\python.exe scripts\verify_dispatch.py            # 派警 4 场景 ✓
.venv\Scripts\python.exe scripts\maintenance.py                # 预览清理范围
```

真机冒烟（`SURVEILLANCE_ENABLED=false`）：`/health` 200、响应头带 `x-request-id`；
admin 登录 200 → `/events` 200 → 登出 → 立刻 401；500 场景下响应 `errorId`
与响应头、两行日志中的 id 完全一致。

### 回退

```powershell
git checkout backup/pre-optimize-20261030-0919   # 改造前的分支
# 或解包源码快照
# ../../backups/smart-traffic-src-20261030-0919.tar.gz
```

### 已知未做（下一批）

- `/static` 仍为公开目录，内部检测快照与民众上报照片混放（`permissions.py` 已注明）。
  需拆 `uploads/internal` + `uploads/public`，内部走鉴权或短时签名 URL
- `scripts/verify_*.py` 仍是脚本而非 pytest 用例，尚未纳入 CI
- 无 CI workflow；`requirements.txt` 用 `>=` 约束，未锁版本（镜像构建已固定基础镜像，
  但 Python 依赖仍会随上游漂移）
- 仅支持单 worker（WS 连接表与巡检线程在进程内）

---

## [1.0.0] — 改造前基线

- 73 个接口、12 组路由：视频源适配、检测、事故识别三级级联、事件复核、
  上海路网、警员与智能派警、警情调度、违停巡检、民众上报复核、民众端公开接口、演示数据
- 本次未改动上述任何业务逻辑与数据模型
