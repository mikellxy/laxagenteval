from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from .database import EXPERIMENT_SCHEMA, upgrade_database
from .marathon import BIOFABRIC_CASE, MARATHON_DATASET, MarathonMetadata
from .swebench import HARNESS_VERSION, PLATFORM, Difficulty


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class ExperimentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    description: str | None = None
    dataset_name: str = Field(min_length=1, max_length=200)
    dataset_item_ids: list[str] = Field(min_length=1, max_length=500)
    base_url: AnyHttpUrl

    @field_validator("name", "description")
    @classmethod
    def clean_text(cls, value: str | None) -> str | None:
        return (value or "").strip() or None

    @field_validator("dataset_item_ids")
    @classmethod
    def unique_items(cls, ids: list[str]) -> list[str]:
        if any(not item_id.strip() for item_id in ids) or len(set(ids)) != len(ids):
            raise ValueError("Case ID 必须非空且不可重复。")
        return ids

    @field_validator("base_url")
    @classmethod
    def clean_url(cls, url: AnyHttpUrl) -> AnyHttpUrl:
        if url.username is not None or url.password is not None or url.query or url.fragment:
            raise ValueError("API 地址不能包含凭据、查询参数或片段。")
        return url


class CaseMetadata(BaseModel):
    type: Literal["swe-bench"]
    instance_id: str = Field(pattern=r"^[A-Za-z0-9_.-]+__[A-Za-z0-9_.-]+-[0-9]+$", max_length=128)
    image: str = Field(min_length=1)
    platform: Literal[PLATFORM]
    dataset_revision: str = Field(pattern=r"^[a-f0-9]{40}$")
    harness_version: Literal[HARNESS_VERSION]
    difficulty: Difficulty | None = None


CASE_METADATA = TypeAdapter(Annotated[CaseMetadata | MarathonMetadata, Field(discriminator="type")])


class CaseInput(BaseModel):
    prompt: str = Field(min_length=1)

    @field_validator("prompt")
    @classmethod
    def nonblank(cls, prompt: str) -> str:
        if not prompt.strip():
            raise ValueError("任务 prompt 不能为空。")
        return prompt


class ExperimentConflict(Exception):
    pass


@dataclass(frozen=True)
class ExperimentRound:
    experiment_id: str
    round_no: int
    langfuse_experiment_id: str
    dataset_name: str
    dataset_version: str
    base_url: str
    item_ids: tuple[str, ...]
    name: str | None = None


class ExperimentStore:
    def __init__(self, conninfo: str, *, schema: str = EXPERIMENT_SCHEMA) -> None:
        self._conninfo = conninfo
        self._schema = schema

    def _connect(self) -> psycopg.Connection[DictRow]:
        return psycopg.connect(
            self._conninfo, connect_timeout=10, row_factory=dict_row,
            options=f"-csearch_path={self._schema}",
        )

    def initialize(self) -> None:
        upgrade_database(self._conninfo, self._schema)

    def create(
        self, request: ExperimentCreate, version: str, case_ids: list[tuple[str, str]]
    ) -> str:
        experiment_id = uuid4().hex
        now = utc_now()
        with self._connect() as db:
            db.execute(
                """INSERT INTO experiments
                   (id, name, description, dataset_name, dataset_version, base_url,
                    created_at, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (experiment_id, request.name, request.description, request.dataset_name, version,
                 str(request.base_url), now, now),
            )
            with db.cursor() as cursor:
                cursor.executemany(
                    """INSERT INTO experiment_items (experiment_id, dataset_item_id, instance_id, position)
                       VALUES (%s, %s, %s, %s)""",
                    [(experiment_id, item_id, instance, index)
                     for index, (item_id, instance) in enumerate(case_ids)],
                )
        return experiment_id

    def list(self) -> list[dict]:
        with self._connect() as db:
            return db.execute("""
                SELECT e.*, COUNT(i.dataset_item_id) AS case_count,
                       COUNT(*) FILTER (WHERE i.status = 'completed') AS scored_count,
                       COUNT(*) FILTER (WHERE i.status = 'failed') AS failed_count
                FROM experiments e JOIN experiment_items i ON i.experiment_id = e.id
                GROUP BY e.id ORDER BY e.created_at DESC, e.id DESC
            """).fetchall()

    def detail(self, experiment_id: str) -> dict:
        with self._connect() as db:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            row = self._get(db, experiment_id)
            items = db.execute(
                "SELECT * FROM experiment_items WHERE experiment_id = %s ORDER BY position",
                (experiment_id,),
            ).fetchall()
        return row | {"items": items}

    @staticmethod
    def _get(db: psycopg.Connection[DictRow], experiment_id: str, *, lock: bool = False) -> DictRow:
        query = "SELECT * FROM experiments WHERE id = %s"
        if lock:
            query += " FOR UPDATE"
        row = db.execute(query, (experiment_id,)).fetchone()
        if row is None:
            raise KeyError(experiment_id)
        return row

    def claim(self, experiment_id: str) -> ExperimentRound:
        with self._connect() as db:
            row = self._get(db, experiment_id, lock=True)
            if row["status"] not in {"pending", "failed", "part_completed"}:
                raise ExperimentConflict("该批次正在运行或已经全部取得评分。")
            target_status = "pending" if row["status"] == "pending" else "failed"
            items = db.execute(
                """SELECT dataset_item_id FROM experiment_items
                   WHERE experiment_id = %s AND status = %s ORDER BY position""",
                (experiment_id, target_status),
            ).fetchall()
            if not items:
                raise ExperimentConflict("该批次没有需要执行的 Case。")
            runs = row["langfuse_runs"]
            round_no = len(runs) + 1
            langfuse_experiment_id = uuid4().hex
            now = utc_now()
            runs.append({
                "round_no": round_no,
                "experiment_id": langfuse_experiment_id,
                "case_count": len(items),
                "started_at": now,
            })
            db.execute(
                """UPDATE experiment_items SET status = 'pending', stage = 'queued', round_no = %s,
                   scores = '{}', report = NULL, error = NULL, error_code = NULL, session_id = NULL,
                   task_id = NULL, trace_id = NULL, trace_url = NULL, artifact_id = NULL,
                   started_at = NULL, finished_at = NULL
                   WHERE experiment_id = %s AND status = %s""",
                (round_no, experiment_id, target_status),
            )
            db.execute(
                "UPDATE experiments SET status = 'running', langfuse_runs = %s, updated_at = %s WHERE id = %s",
                (Jsonb(runs), now, experiment_id),
            )
        return ExperimentRound(
            experiment_id, round_no, langfuse_experiment_id, row["dataset_name"],
            row["dataset_version"], row["base_url"], tuple(item["dataset_item_id"] for item in items),
            name=row["name"],
        )

    def grading_candidate(self, experiment_id: str) -> tuple[ExperimentRound, dict]:
        batch = self.detail(experiment_id)
        items = batch["items"]
        if batch["dataset_name"] != MARATHON_DATASET or len(items) != 1 or items[0]["instance_id"] != BIOFABRIC_CASE:
            raise ExperimentConflict("续跑评分当前支持仅包含 biofabric-rust-rewrite 的 Marathon 批次。")
        item = items[0]
        if item["scores"] or item["status"] == "completed":
            raise ExperimentConflict("这个 Case 已经取得评分。")
        if batch["status"] not in {"running", "failed"} or not all(
            item[field] for field in ("session_id", "task_id", "artifact_id")
        ):
            raise ExperimentConflict("找不到可续跑评分的原任务记录。")
        runs = batch["langfuse_runs"]
        if not runs or runs[-1]["round_no"] != item["round_no"]:
            raise ExperimentConflict("找不到 Case 对应的原评测轮次。")
        entry = runs[-1]
        return ExperimentRound(
            experiment_id, entry["round_no"], entry["experiment_id"], batch["dataset_name"],
            batch["dataset_version"], batch["base_url"], (item["dataset_item_id"],), name=batch["name"],
        ), item

    def begin_grading(self, run: ExperimentRound, item: dict) -> None:
        with self._connect() as db:
            batch = self._get(db, run.experiment_id, lock=True)
            runs = batch["langfuse_runs"]
            if not runs or runs[-1]["round_no"] != run.round_no or batch["status"] not in {"running", "failed"}:
                raise ExperimentConflict("批次状态已变更，请重新检查。")
            changed = db.execute(
                """UPDATE experiment_items SET status = 'running', error = NULL, error_code = NULL, finished_at = NULL
                   WHERE experiment_id = %s AND dataset_item_id = %s AND round_no = %s AND status = %s
                   AND task_id = %s AND session_id = %s AND artifact_id = %s AND scores = '{}'""",
                (run.experiment_id, item["dataset_item_id"], run.round_no, item["status"],
                 item["task_id"], item["session_id"], item["artifact_id"]),
            )
            if changed.rowcount != 1:
                raise ExperimentConflict("Case 状态已变更，请重新检查。")
            db.execute(
                "UPDATE experiments SET status = 'running', updated_at = %s WHERE id = %s",
                (utc_now(), run.experiment_id),
            )

    def update_item(self, run: ExperimentRound, item_id: str, **fields) -> None:
        allowed = {
            "status", "stage", "scores", "report", "error", "error_code", "session_id", "task_id",
            "trace_id", "trace_url", "artifact_id", "started_at", "finished_at",
        }
        if not fields or not fields.keys() <= allowed:
            raise ValueError("Invalid item update")
        for field in ("scores", "report"):
            if field in fields and fields[field] is not None:
                fields[field] = Jsonb(fields[field])
        assignments = sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(field)) for field in fields)
        with self._connect() as db:
            db.execute(
                sql.SQL("""UPDATE experiment_items SET {}
                    WHERE experiment_id = %s AND dataset_item_id = %s AND round_no = %s""").format(assignments),
                (*fields.values(), run.experiment_id, item_id, run.round_no),
            )

    def finish(
        self, run: ExperimentRound, *, experiment_url: str | None, error: str | None,
        grading_result: dict | None = None,
    ) -> None:
        now = utc_now()
        with self._connect() as db:
            row = self._get(db, run.experiment_id, lock=True)
            runs = row["langfuse_runs"]
            if row["status"] != "running" or runs[-1]["round_no"] != run.round_no:
                return
            if grading_result is not None:
                db.execute(
                    """UPDATE experiment_items SET status = 'completed', stage = 'done',
                       scores = %s, trace_id = %s, trace_url = %s, finished_at = %s
                       WHERE experiment_id = %s AND dataset_item_id = %s AND round_no = %s
                       AND status = 'running' AND stage = 'publishing_grade'""",
                    (Jsonb(grading_result["scores"]), grading_result["trace_id"], grading_result["trace_url"],
                     now, run.experiment_id, run.item_ids[0], run.round_no),
                )
            db.execute(
                """UPDATE experiment_items SET status = 'failed', error_code = 'worker_error',
                   error = %s, finished_at = %s WHERE experiment_id = %s AND round_no = %s
                   AND status IN ('pending', 'running')""",
                (error or "本轮没有取得 Case 执行结果。", now, run.experiment_id, run.round_no),
            )
            counts = db.execute(
                """SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE status = 'completed') AS scored
                   FROM experiment_items WHERE experiment_id = %s""",
                (run.experiment_id,),
            ).fetchone()
            if counts["scored"] == 0:
                status = "failed"
            elif counts["scored"] == counts["total"]:
                status = "completed"
            else:
                status = "part_completed"
            runs[-1].update(finished_at=now, experiment_url=experiment_url or runs[-1].get("experiment_url"), error=error)
            db.execute(
                "UPDATE experiments SET status = %s, updated_at = %s, langfuse_runs = %s WHERE id = %s",
                (status, now, Jsonb(runs), run.experiment_id),
            )
