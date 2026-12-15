"""musicnest - FastAPI 应用入口（P2-10 拆分后仅保留应用装配与页面路由）

共享运行时见 app/core.py，按域路由见 app/routers/*。
"""

import os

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


@app.get("/manifest.webmanifest")
async def manifest_webmanifest() -> Response:
    """P2-9: PWA manifest（可添加到主屏）"""
    manifest = {
        "name": "MusicNest",
        "short_name": "MusicNest",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#121212",
        "theme_color": "#121212",
        "icons": [
            {"src": "/static/musicnest-logo.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/musicnest-logo.png", "sizes": "512x512", "type": "image/png"},
        ],
    }
    return JSONResponse(manifest, media_type="application/manifest+json")


# ===== 按域挂载路由（P2-10） =====
from app.routers import config as config_router  # noqa: E402
from app.routers import download as download_router  # noqa: E402
from app.routers import library as library_router  # noqa: E402
from app.routers import player as player_router  # noqa: E402
from app.routers import voice as voice_router  # noqa: E402

app.include_router(config_router.router)
app.include_router(download_router.router)
app.include_router(library_router.router)
app.include_router(player_router.router)
app.include_router(voice_router.router)
