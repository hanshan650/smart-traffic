# 前端镜像
# ========
# 两阶段：Node 只负责构建，运行期只有 nginx + 静态文件，不把 node_modules
# 和构建工具带进最终镜像（那会多出 300 MB 且扩大攻击面）。
#
# 构建命令用 `npm run build`（含 vue-tsc 类型检查）—— 类型错误应当在构建阶段
# 就失败，而不是等运行时才发现接口字段对不上。
FROM node:22-alpine AS build

WORKDIR /app

# 先拷依赖清单，命中缓存时不重复 npm ci
COPY package.json package-lock.json ./
RUN npm ci

COPY . .
RUN npm run build


FROM nginx:1.27-alpine AS runtime

# 站点配置：SPA 回退 + /api 与 /static 反代 + WS 升级 + HLS 不缓冲
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html

EXPOSE 80

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD wget -q --spider http://127.0.0.1/ || exit 1
