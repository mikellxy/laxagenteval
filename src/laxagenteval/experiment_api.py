from importlib.resources import files

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from pydantic import ValidationError

from .experiments import CASE_METADATA, CaseInput, ExperimentConflict, ExperimentCreate, utc_now
from .langfuse import LangfuseUnavailable
from .marathon import MarathonMetadata
from .runner import RunnerFailure

router = APIRouter()


@router.get("/experiments", response_class=HTMLResponse, include_in_schema=False)
@router.get("/experiments/{experiment_id}", response_class=HTMLResponse, include_in_schema=False)
def page() -> str:
    return files("laxagenteval").joinpath("experiments.html").read_text(encoding="utf-8")


@router.get("/api/datasets")
def list_datasets(request: Request) -> list[dict]:
    try:
        return [{"id": row["id"], "name": row["name"]} for row in request.app.state.langfuse.list_datasets()]
    except LangfuseUnavailable as error:
        raise HTTPException(502, str(error)) from None


@router.get("/api/dataset-items")
def list_items(dataset_name: str, request: Request) -> list[dict]:
    try:
        rows = request.app.state.langfuse.list_items(dataset_name)
    except LangfuseUnavailable as error:
        raise HTTPException(502, str(error)) from None
    items = []
    for row in rows:
        if row.get("status") != "ACTIVE":
            continue
        try:
            metadata = CASE_METADATA.validate_python(row.get("metadata"))
            CaseInput.model_validate(row.get("input"))
        except ValidationError:
            continue
        item = {"id": row["id"], "instance_id": metadata.instance_id, "difficulty": metadata.difficulty}
        if isinstance(metadata, MarathonMetadata):
            item["runnable"] = metadata.locally_runnable
        items.append(item)
    return items


@router.post("/api/experiments", status_code=status.HTTP_201_CREATED)
def create_experiment(payload: ExperimentCreate, request: Request) -> dict:
    version = utc_now()
    try:
        rows = request.app.state.langfuse.list_items(payload.dataset_name, version=version)
    except LangfuseUnavailable as error:
        raise HTTPException(502, str(error)) from None
    items = {row["id"]: row for row in rows if row.get("status") == "ACTIVE"}
    selected = []
    for item_id in payload.dataset_item_ids:
        if item_id not in items:
            raise HTTPException(422, "所选 Case 已变更或不属于该 Dataset，请刷新后重选。")
        try:
            metadata = CASE_METADATA.validate_python(items[item_id].get("metadata"))
            CaseInput.model_validate(items[item_id].get("input"))
        except ValidationError:
            raise HTTPException(422, "所选 Case 缺少有效的评测配置。") from None
        if isinstance(metadata, MarathonMetadata) and not metadata.locally_runnable:
            raise HTTPException(422, "本地 Marathon runner 目前仅支持 biofabric-rust-rewrite。")
        selected.append((item_id, metadata.instance_id))
    store = request.app.state.experiments
    experiment_id = store.create(payload, version, selected)
    return store.detail(experiment_id)


@router.get("/api/experiments")
def list_experiments(request: Request) -> list[dict]:
    return request.app.state.experiments.list()


@router.get("/api/experiments/{experiment_id}")
def get_experiment(experiment_id: str, request: Request) -> dict:
    try:
        return request.app.state.experiments.detail(experiment_id)
    except KeyError:
        raise HTTPException(404, "找不到该批次。") from None


@router.post("/api/experiments/{experiment_id}/start", status_code=status.HTTP_202_ACCEPTED)
def start_experiment(experiment_id: str, request: Request) -> dict:
    return _submit_experiment(experiment_id, request)


@router.post("/api/experiments/{experiment_id}/resume-grading", status_code=status.HTTP_202_ACCEPTED)
def resume_grading(experiment_id: str, request: Request) -> dict:
    return _submit_experiment(experiment_id, request, resume=True)


def _submit_experiment(experiment_id: str, request: Request, *, resume: bool = False) -> dict:
    state = request.app.state
    store = state.experiments
    worker = state.experiment_worker
    active = state.active_experiments
    lock = state.experiment_submission_lock
    with lock:
        previous = active.get(experiment_id)
        if previous is not None and not previous.done():
            raise HTTPException(409, "该批次已有任务排队或正在执行。")
        recovery = None
        try:
            if resume:
                run, item = store.grading_candidate(experiment_id)
                recovery = worker.prepare_grading(run, item)
                store.begin_grading(run, item)
            else:
                run = store.claim(experiment_id)
        except KeyError:
            raise HTTPException(404, "找不到该批次。") from None
        except ExperimentConflict as error:
            raise HTTPException(409, str(error)) from None
        except RunnerFailure as error:
            code = 502 if error.code == "core_recovery_unavailable" else 409
            raise HTTPException(code, {"code": error.code, "message": str(error)}) from None
        try:
            future = state.experiment_jobs.submit(worker.run, run, recovery)
        except RuntimeError:
            store.finish(run, experiment_url=None, error="评测 worker 当前不可用。")
            raise HTTPException(503, "评测 worker 当前不可用。") from None
        active[experiment_id] = future

    def clear_active(done):
        with lock:
            if active.get(experiment_id) is done:
                del active[experiment_id]

    future.add_done_callback(clear_active)
    return {"id": experiment_id, "status": "running", "round_no": run.round_no}
