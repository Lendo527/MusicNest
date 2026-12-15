# 多阶段构建：分离依赖安装与运行环境，减小最终镜像体积

# ── Stage 1: 下载静态编译 ffmpeg ──
FROM alpine:3.19 AS ffmpeg-builder
# 使用 johnvansickle 静态编译版（~70MB），远小于 apt 的 ffmpeg（461MB 含依赖库）
# L-3: 固定版本 + 按 TARGETARCH 选择架构包，支持 ARM NAS（arm64/armhf）
ARG FFMPEG_VERSION=7.0.2
ARG TARGETARCH=amd64
# 校验用 sha256（可选）：维护者可从官方 md5/发布页换算后传入，构建时会强制校验
ARG FFMPEG_SHA256=""
# 下载偶发被截断（表现为 tar: short read），curl 失败自动重试；-f 让 HTTP 错误立即失败而不是写入错误页
RUN apk add --no-cache curl xz \
    && case "${TARGETARCH}" in \
         amd64) FF_ARCH=amd64 ;; \
         arm64) FF_ARCH=arm64 ;; \
         arm)   FF_ARCH=armhf ;; \
         *) echo "不支持的架构: ${TARGETARCH}" >&2; exit 1 ;; \
       esac \
    && ASSET="ffmpeg-${FFMPEG_VERSION}-${FF_ARCH}-static.tar.xz" \
    && if ! curl -fsSL --retry 3 --retry-all-errors --retry-delay 2 --connect-timeout 15 \
         "https://johnvansickle.com/ffmpeg/releases/${ASSET}" -o /tmp/ffmpeg.tar.xz; then \
         echo "ERROR: 下载失败（已重试 3 次）: ${ASSET}" >&2 ; exit 1 ; \
       fi \
    && if [ -n "${FFMPEG_SHA256}" ]; then \
         echo "${FFMPEG_SHA256}  /tmp/ffmpeg.tar.xz" | sha256sum -c - ; \
       else \
         echo "WARN: 未提供 FFMPEG_SHA256，跳过校验（可用 --build-arg 传入）" ; \
       fi \
    && tar -xJf /tmp/ffmpeg.tar.xz -C /tmp \
    && mv /tmp/ffmpeg-*-static/ffmpeg /tmp/ffmpeg \
    && mv /tmp/ffmpeg-*-static/ffprobe /tmp/ffprobe \
    && chmod +x /tmp/ffmpeg /tmp/ffprobe \
    && rm -rf /tmp/ffmpeg.tar.xz /tmp/ffmpeg-*-static

# ── Stage 2: 安装 Python 依赖（带缓存挂载，加速重复构建）──
FROM python:3.11-slim AS deps-builder
WORKDIR /build
COPY pyproject.toml .
# 单独安装依赖层，利用 docker 层缓存（pyproject.toml 不变时跳过重装）
RUN pip install --no-cache-dir --user \
    fastapi uvicorn[standard] httpx aiofiles pyyaml jinja2

# ── Stage 3: 最终运行镜像 ──
FROM python:3.11-slim

WORKDIR /app

# 从 stage 1 复制静态 ffmpeg（~70MB，替代 apt 的 461MB）
COPY --from=ffmpeg-builder /tmp/ffmpeg /usr/local/bin/ffmpeg
COPY --from=ffmpeg-builder /tmp/ffprobe /usr/local/bin/ffprobe

# 从 stage 2 复制 pip 依赖（已安装在 /root/.local）
COPY --from=deps-builder /root/.local /root/.local

# 确保 local bin 在 PATH
ENV PATH=/root/.local/bin:$PATH

# 复制应用代码（变化最频繁，放最后一层）
COPY app/ ./app/

# R3-01: 校验前端离线依赖已随镜像打包，避免漏拷导致页面无样式/弹窗不可用
RUN mkdir -p /data /music \
    && test -f /app/app/static/vendor/bootstrap.min.css \
    && test -f /app/app/static/vendor/bootstrap.bundle.min.js \
    && test -f /app/app/static/vendor/bootstrap-icons.css \
    && test -f /app/app/static/vendor/fonts/bootstrap-icons.woff2

EXPOSE 58092

# A8: 容器健康检查（slim 镜像无 curl，用标准库 urllib；不依赖小米登录）
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:58092/healthz', timeout=3).status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "58092"]
