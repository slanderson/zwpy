"""FastAPI application entry point serving /api/v1/ JSON, local hanzi JSONs, and static PWA."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from zwpy.api.routes import router as api_v1_router
from zwpy.canon import is_hanzi
from zwpy.config import get_hanzi_json_dir

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app() -> FastAPI:
    app = FastAPI(
        title="zwpy",
        version="0.1.0",
        description="Personal concept-first Chinese learning web app",
    )

    @app.middleware("http")
    async def revalidate_app_assets(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if (
            path == "/"
            or path == "/static/styles.css"
            or path == "/static/manifest.json"
            or path.startswith("/static/js/")
        ):
            response.headers["Cache-Control"] = "no-cache"
        return response

    app.include_router(api_v1_router)

    # Local stroke data for hanzi-writer (zero third-party CDN)
    @app.get("/static/hanzi/{char}.json")
    def get_hanzi_json(char: str) -> FileResponse:
        if len(char) != 1 or not is_hanzi(char):
            raise HTTPException(status_code=400, detail="Invalid character")
        path = get_hanzi_json_dir() / f"{char}.json"
        if not path.exists():
            raise HTTPException(status_code=404, detail=f"No stroke data for {char}")
        return FileResponse(
            path,
            media_type="application/json",
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        index_file = STATIC_DIR / "index.html"
        if not index_file.exists():
            raise HTTPException(status_code=404, detail="Frontend not built yet")
        return FileResponse(index_file, media_type="text/html")

    return app


app = create_app()
