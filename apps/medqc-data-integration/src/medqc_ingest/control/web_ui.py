"""同源静态管理页；不读取运行凭据，也不建立数据面连接。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import FileResponse, RedirectResponse, Response

if TYPE_CHECKING:
    from fastapi import FastAPI

_ASSETS = {
    "app.css": "text/css",
    "app.js": "text/javascript",
    "model.mjs": "text/javascript",
    "schedules.mjs": "text/javascript",
}
_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; "
        "object-src 'none'"
    ),
}


def install_management_page(app: FastAPI) -> None:
    from fastapi import HTTPException

    root = Path(__file__).with_name("web")

    @app.get("/", include_in_schema=False)
    def management_redirect() -> RedirectResponse:
        return RedirectResponse("/manage/", status_code=307, headers=_HEADERS)

    @app.get("/manage/", include_in_schema=False)
    def management_page() -> FileResponse:
        return FileResponse(root / "index.html", media_type="text/html", headers=_HEADERS)

    @app.get("/manage/assets/{name}", include_in_schema=False)
    def management_asset(name: str) -> FileResponse:
        if name not in _ASSETS:
            raise HTTPException(status_code=404)
        return FileResponse(root / name, media_type=_ASSETS[name], headers=_HEADERS)

    @app.middleware("http")
    async def no_cached_credentials(
        request: Request[Any], call_next: Callable[[Request[Any]], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        if request.url.path.startswith("/v1/") or request.url.path.startswith("/health/"):
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
        return response
