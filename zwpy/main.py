"""FastAPI application entry point serving /api/v1/ JSON, local hanzi JSONs, and static PWA."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from zwpy.api.routes import router as api_v1_router
from zwpy.auth import get_app_env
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

    @app.get("/static/manifest.json", include_in_schema=False)
    def get_manifest() -> JSONResponse:
        import json

        manifest_path = STATIC_DIR / "manifest.json"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        if get_app_env() == "dev":
            data["name"] = "zwpy (dev) — Chinese Learning"
            data["short_name"] = "zwpy dev"
            data["theme_color"] = "#b83b2a"
            data["icons"] = [
                {
                    "src": (
                        "data:image/svg+xml,"
                        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'>"
                        "<rect width='100' height='100' rx='22' fill='%23b83b2a'/>"
                        "<text x='50' y='68' text-anchor='middle' font-size='56' "
                        "fill='%23f7f5f0' font-family='sans-serif'>字</text></svg>"
                    ),
                    "sizes": "any",
                    "type": "image/svg+xml",
                }
            ]
        return JSONResponse(data, media_type="application/manifest+json")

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
