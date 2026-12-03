import argparse
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from importlib.resources import files
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from httpx import Client, Timeout
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .config import DEFAULT_CONFIG, Settings, load_settings
from .experiment_api import router as experiment_router
from .experiments import ExperimentStore
from .langfuse import LangfuseDatasets, LangfuseUnavailable
from .marathon import MARATHON_DATASET, MARATHON_ID_PATTERN, MarathonCatalog, MarathonUnavailable
from .marathon_runner import MarathonRunner
from .runner import VerifiedRunner
from .swebench import DATASET_NAME, CaseType, VerifiedCatalog, VerifiedUnavailable
from .worker import ExperimentWorker


class VerifiedCaseCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal[CaseType.SWE_BENCH]
    instance_id: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=1,
            max_length=128,
            pattern=r"^[A-Za-z0-9_.-]+__[A-Za-z0-9_.-]+-[0-9]+$",
        ),
    ]


class MarathonCaseCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["swe-marathon"]
    instance_id: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=128, pattern=MARATHON_ID_PATTERN)
    ]


CaseCreate = Annotated[VerifiedCaseCreate | MarathonCaseCreate, Field(discriminator="type")]


class CaseSaved(BaseModel):
    dataset_name: str
    item_id: str
    instance_id: str


def create_app(settings: Settings | None = None, *, data_dir: Path = Path(".local")) -> FastAPI:
    settings = settings or load_settings(DEFAULT_CONFIG)
    config = settings.langfuse

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        with (
            Client(follow_redirects=True, timeout=Timeout(30.0, connect=5.0)) as source,
            Client(
                base_url=str(config.base_url),
                auth=(config.public_key.get_secret_value(), config.secret_key.get_secret_value()),
                timeout=Timeout(15.0, connect=5.0),
            ) as langfuse,
        ):
            app.state.catalog = VerifiedCatalog(source)
            app.state.marathon_catalog = MarathonCatalog(source)
            app.state.langfuse = LangfuseDatasets(langfuse)
            store = ExperimentStore(settings.database.conninfo())
            store.initialize()
            app.state.experiments = store
            worker = ExperimentWorker(store, config, VerifiedRunner(data_dir), MarathonRunner(data_dir))
            app.state.experiment_worker = worker
            try:
                with ThreadPoolExecutor(max_workers=1, thread_name_prefix="experiment") as jobs:
                    app.state.experiment_jobs = jobs
                    app.state.experiment_submission_lock = Lock()
                    app.state.active_experiments = {}
                    yield
            finally:
                worker.close()

    app = FastAPI(title="laxagenteval", lifespan=lifespan)
    app.include_router(experiment_router)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, error: RequestValidationError) -> JSONResponse:
        fields = [
            {"field": ".".join(map(str, issue["loc"][1:])), "message": issue["msg"]}
            for issue in error.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={
                "detail": {"code": "invalid_request", "message": "请检查请求字段。", "fields": fields},
            },
        )

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def index() -> str:
        return files("laxagenteval").joinpath("index.html").read_text(encoding="utf-8")

    @app.post("/api/cases", response_model=CaseSaved)
    def save_case(payload: CaseCreate, request: Request) -> CaseSaved:
        marathon = isinstance(payload, MarathonCaseCreate)
        catalog = request.app.state.marathon_catalog if marathon else request.app.state.catalog
        dataset_name = MARATHON_DATASET if marathon else DATASET_NAME
        benchmark_name = "SWE-Marathon" if marathon else "SWE-bench Verified"
        try:
            case = catalog.find(payload.instance_id)
        except VerifiedUnavailable as error:
            raise HTTPException(502, {"code": "verified_unavailable", "message": str(error)}) from None
        except MarathonUnavailable as error:
            raise HTTPException(502, {"code": "marathon_unavailable", "message": str(error)}) from None
        if case is None:
            raise HTTPException(
                404,
                {"code": "case_not_found", "message": f"{benchmark_name} 中没有找到该 Case。"},
            )

        try:
            item_id = request.app.state.langfuse.save(case)
        except LangfuseUnavailable as error:
            raise HTTPException(502, {"code": "langfuse_unavailable", "message": str(error)}) from None
        return CaseSaved(dataset_name=dataset_name, item_id=item_id, instance_id=payload.instance_id)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="录入和批量评测 SWE-bench Verified 与 SWE-Marathon Case")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--port", type=int, default=8010)
    parser.add_argument("--data-dir", type=Path, default=Path(".local"))
    args = parser.parse_args()
    try:
        settings = load_settings(args.config)
    except ValueError as error:
        parser.error(str(error))
    uvicorn.run(create_app(settings, data_dir=args.data_dir), host="127.0.0.1", port=args.port)
