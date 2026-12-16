"""musicnest - FastAPI 应用入口（P2-10 拆分后仅保留应用装配与页面路由）

共享运行时见 app/core.py，按域路由见 app/routers/*。
"""

import os
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from app.version import __version__
from app.core import (
    logger,
    _render_template,
    lifespan,
)

app = FastAPI(title="MusicNest", version=__version__)

# 静态文件（默认封面等）
_static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(_static_dir):
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")


# ===== 全局异常处理（确保未捕获异常也输出到 debug.log） =====

@app.exception_handler(Exception)
async def _global_exception_handler(request: Request, exc: Exception):
    """捕获所有未处理的异常，记录到 debug.log 并返回 500"""
    logger.error(f"[Unhandled] {request.method} {request.url.path} 异常: {exc}", exc_info=True)
    try:
        from app.events import emit
        emit("error", path=request.url.path, method=request.method, error=str(exc)[:200])
    except Exception:
        pass
    return JSONResponse(
        status_code=500,
        content={"code": 1, "msg": "服务器内部错误"},  # 不返回 exc 详情
    )


@app.middleware("http")
async def _log_http_errors(request: Request, call_next):
    """记录所有 5xx 响应到 debug.log，便于排查 web 端报错"""
    try:
        response = await call_next(request)
    except Exception as exc:
        logger.error(f"[HTTP] {request.method} {request.url.path} 中间件异常: {exc}", exc_info=True)
        raise
    if response.status_code >= 500:
        logger.error(f"[HTTP] {request.method} {request.url.path} → {response.status_code}")
    return response


app.router.lifespan_context = lifespan


@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    """后台管理页面"""
    return _render_template("index.html", request)


@app.get("/logo-preview", response_class=HTMLResponse)
async def logo_preview(request: Request) -> HTMLResponse:
    """Logo 预览页"""
    return _render_template("logo-preview.html", request)


@app.get("/favicon.ico")
async def favicon():
    """浏览器标签页图标，使用设计的 logo"""
    logo_path = os.path.join(_static_dir, "musicnest-logo.png")
    if os.path.isfile(logo_path):
        return FileResponse(logo_path, media_type="image/png")
    return Response(status_code=404)


@app.get("/healthz")
async def healthz() -> JSONResponse:
    """A8: 容器/反向代理探活入口（只读、不做外部请求）

    与 /api/status 的区别：/healthz 面向 Docker HEALTHCHECK / HA / 反代，
    返回进程存活、版本与关键子系统状态；不因小米未登录而失败（那属于配置问题）。
    """
    import app.core as core

    from app.mqtt import get_status as _mqtt_status
    mqtt_status = _mqtt_status()
    status = {
        "status": "ok",
        "version": __version__,
        "miot_configured": core.config.is_miot_configured(),
        "miot_connected": core.miot_client is not None,
        "monitor_running": bool(core.monitor is not None and core.monitor.is_running),
        "media_watcher_running": bool(core.media_watcher is not None and core.media_watcher.is_running),
        "mqtt_enabled": mqtt_status["enabled"],
        "mqtt_connected": mqtt_status["connected"],
        "uptime_sec": int(max(0, time.time() - core._APP_STARTED_AT)),
    }
    return JSONResponse(status, media_type="application/json")


@app.get("/manifest.webmanifest")
async def manifest_webmanifest() -> Response:
    """P2-9/B6: PWA manifest（真实 192/512/maskable 图标）"""
    manifest = {
        "name": "MusicNest",
        "short_name": "MusicNest",
        "description": "NAS 本地音乐 + 小爱音箱控制台",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#121212",
        "theme_color": "#121212",
        "icons": [
            {"src": "/static/musicnest-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/musicnest-512.png", "sizes": "512x512", "type": "image/png"},
            {
                "src": "/static/musicnest-maskable-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            },
        ],
    }
    return JSONResponse(manifest, media_type="application/manifest+json")


@app.get("/sw.js")
async def service_worker() -> Response:
    """B6: 最小 PWA 离线壳

    只缓存 app shell（HTML/JS/CSS/图标），/api/ 与歌词/封面等动态请求全部直连，
    避免把"曲库为空/旧队列"这类脏数据缓存下来。缓存策略为 network-first，
    断网时才回退缓存。
    """
    js = r"""
const CACHE_NAME = 'musicnest-shell-__MN_VERSION__';
const SHELL_ASSETS = [
  '/',
  '/static/js/app.js',
  '/static/js/bridge.js',
  '/static/js/core/api.js',
  '/static/js/core/events.js',
  '/static/js/core/ui.js',
  '/static/js/core/views.js',
  '/static/js/views/index.js',
  '/static/js/views/nav.js',
  '/static/js/views/dashboard.js',
  '/static/js/views/devices.js',
  '/static/js/views/download.js',
  '/static/js/views/lyrics.js',
  '/static/js/views/music.js',
  '/static/js/views/player.js',
  '/static/js/views/playlist.js',
  '/static/js/views/settings.js',
  '/static/js/views/voice.js',
  '/static/vendor/bootstrap.bundle.min.js',
  '/static/musicnest-logo.svg',
  '/static/vinyl.svg',
  '/static/musicnest-192.png'
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) =>
      Promise.all(SHELL_ASSETS.map((u) => cache.add(u).catch(() => null)))
    ).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  // 动态接口一律直连，避免缓存旧数据
  if (url.pathname.startsWith('/api/') || url.pathname === '/sw.js') return;

  event.respondWith(
    fetch(req)
      .then((resp) => {
        if (resp && resp.ok) {
          const copy = resp.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(req, copy)).catch(() => {});
        }
        return resp;
      })
      .catch(() => caches.match(req).then((hit) => hit || caches.match('/')))
  );
});
"""
    # R6-11: 缓存名带版本指纹，发版后 activate 会清掉旧 shell，避免长期离线命中过期资源
    js = js.replace("__MN_VERSION__", __version__)
    return Response(
        js,
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


# ===== 按域挂载路由（P2-10） =====
from app.routers import config as config_router  # noqa: E402
from app.routers import download as download_router  # noqa: E402
from app.routers import library as library_router  # noqa: E402
from app.routers import multiroom as multiroom_router  # noqa: E402
from app.routers import player as player_router  # noqa: E402
from app.routers import voice as voice_router  # noqa: E402

app.include_router(config_router.router)
app.include_router(download_router.router)
app.include_router(library_router.router)
app.include_router(multiroom_router.router)
app.include_router(player_router.router)
app.include_router(voice_router.router)
