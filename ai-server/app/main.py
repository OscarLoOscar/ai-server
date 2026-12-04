from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.db import init_db
from app.errors import APIError
from app.rag.samples import ensure_samples
from app.routes import router

log = logging.getLogger("ai-server")
FRONTEND = Path(__file__).resolve().parent.parent / "frontend"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    logging.basicConfig(level=logging.INFO)
    init_db()
    try:
        ensure_samples()
    except Exception:
        log.exception("sample data skipped")
    yield


def create_app() -> FastAPI:
    app = FastAPI(title="AI Server", docs_url="/api/docs", redoc_url=None, lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://127.0.0.1:8100",
            "http://localhost:8100",
            "http://127.0.0.1:8080",
            "http://localhost:8080",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(APIError)
    def _api_error(_request, exc: APIError):
        return JSONResponse({"error": exc.code, "message": exc.message}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    def _bad_request(_request, _exc: RequestValidationError):
        return JSONResponse({"error": "bad_request", "message": "請求格式唔啱"}, status_code=400)

    app.include_router(router, prefix="/api")
    app.mount("/assets", StaticFiles(directory=FRONTEND), name="assets")

    @app.get("/")
    def index():
        return FileResponse(FRONTEND / "index.html")

    return app


app = create_app()
