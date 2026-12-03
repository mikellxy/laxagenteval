import logging
from datetime import datetime
from functools import partial

from langfuse import Evaluation, Langfuse

from .config import LangfuseSettings
from .experiments import CASE_METADATA, CaseInput, ExperimentRound, ExperimentStore, utc_now
from .marathon import MARATHON_DATASET, MARATHON_SCORE, MarathonMetadata
from .marathon_runner import GradingRecovery, MarathonRunner
from .runner import SCORE_NAME, RunnerFailure, VerifiedRunner

log = logging.getLogger(__name__)


class ExperimentWorker:
    def __init__(
        self, store: ExperimentStore, config: LangfuseSettings, runner: VerifiedRunner,
        marathon_runner: MarathonRunner | None = None,
    ) -> None:
        self.store = store
        self.config = config
        self.runner = runner
        self.marathon_runner = marathon_runner
        self.langfuse: Langfuse | None = None

    def prepare_grading(self, run: ExperimentRound, item: dict) -> GradingRecovery:
        if self.marathon_runner is None:
            raise RunnerFailure("marathon_runner_unavailable", "Marathon runner 当前不可用。")
        return self.marathon_runner.prepare_grading(run.base_url, item)

    def run(self, run: ExperimentRound, recovery: GradingRecovery | None = None) -> None:
        url = None
        error = None
        grading_result = None
        try:
            if self.langfuse is None:
                self.langfuse = Langfuse(
                    base_url=str(self.config.base_url).rstrip("/"),
                    public_key=self.config.public_key.get_secret_value(),
                    secret_key=self.config.secret_key.get_secret_value(),
                    sample_rate=1,
                )
            dataset = self.langfuse.get_dataset(
                run.dataset_name, version=datetime.fromisoformat(run.dataset_version)
            )
            items = {item.id: item for item in dataset.items}
            dataset.items = []
            for item_id in run.item_ids:
                if item_id in items:
                    dataset.items.append(items[item_id])
                else:
                    self.store.update_item(
                        run, item_id, status="failed", stage="prepare",
                        error_code="dataset_item_missing",
                        error="固定版本的 Dataset 中找不到该 Case。", finished_at=utc_now(),
                    )
            if dataset.items:
                name_parts = [run.dataset_name]
                if run.name:
                    name_parts.append(run.name)
                name_parts.extend((run.experiment_id[:8], f"第 {run.round_no} 轮"))
                result = dataset.run_experiment(
                    name="SWE-Marathon" if run.dataset_name == MARATHON_DATASET else "SWE-bench",
                    run_name=" · ".join(name_parts),
                    experiment_id=run.langfuse_experiment_id,
                    task=partial(self._task, run, recovery=recovery),
                    evaluators=[self._evaluate],
                    max_concurrency=1,
                    metadata={
                        "local_experiment_id": run.experiment_id,
                        "round_no": str(run.round_no),
                        "dataset_version": run.dataset_version,
                    },
                )
                url = result.experiment_url
                self.langfuse.flush()
                if recovery is not None:
                    grading_result = self._grading_result(run, result)
        except Exception:
            log.exception("Experiment round %s/%s failed", run.experiment_id, run.round_no)
            error = "本轮执行或 Langfuse 上报中断，请查看服务日志。"
        finally:
            self.store.finish(run, experiment_url=url, error=error, grading_result=grading_result)

    def _grading_result(self, run: ExperimentRound, result) -> dict:
        if result.experiment_id != run.langfuse_experiment_id or len(result.item_results) != 1:
            raise RunnerFailure("marathon_publish", "原 Langfuse 轮次没有返回续跑评分。")
        item_result = result.item_results[0]
        scores = item_result.output.get("scores", {}) if isinstance(item_result.output, dict) else {}
        if item_result.item.id != run.item_ids[0] or MARATHON_SCORE not in scores or not any(
            score.name == MARATHON_SCORE and score.value == int(scores[MARATHON_SCORE]["value"])
            for score in item_result.evaluations
        ):
            raise RunnerFailure("marathon_publish", "原 Langfuse 轮次没有返回匹配的评分。")
        trace_id = item_result.trace_id
        trace_url = self.langfuse.get_trace_url(trace_id=trace_id) if trace_id else None
        return {"scores": scores, "trace_id": trace_id, "trace_url": trace_url}

    def _task(self, run: ExperimentRound, *, item, recovery: GradingRecovery | None = None, **_) -> dict:
        update = partial(self.store.update_item, run, item.id)
        if recovery is None:
            trace_id = self.langfuse.get_current_trace_id()
            trace_url = self.langfuse.get_trace_url(trace_id=trace_id) if trace_id else None
            update(status="running", stage="prepare", started_at=utc_now(), trace_id=trace_id, trace_url=trace_url)
        try:
            metadata = CASE_METADATA.validate_python(item.metadata)
            case_input = CaseInput.model_validate(item.input)
            if recovery is not None:
                if not isinstance(metadata, MarathonMetadata) or self.marathon_runner is None:
                    raise RunnerFailure("marathon_recovery_metadata", "原 Case 缺少可评分的 Marathon 配置。")
                resolved = self.marathon_runner.resume_grading(metadata, run.base_url, recovery, update)
                score_name = MARATHON_SCORE
            elif isinstance(metadata, MarathonMetadata):
                if self.marathon_runner is None:
                    raise RunnerFailure("marathon_runner_unavailable", "Marathon runner 当前不可用。")
                resolved = self.marathon_runner.run(metadata, case_input.prompt, run.base_url, update)
                score_name = MARATHON_SCORE
            else:
                resolved = self.runner.run(metadata, case_input.prompt, run.base_url, update)
                score_name = SCORE_NAME
        except RunnerFailure as error:
            update(status="failed", error_code=error.code, error=str(error), finished_at=utc_now())
            raise
        except Exception:
            log.exception("Case %s failed in round %s", item.id, run.round_no)
            error = RunnerFailure("case_error", "Case 执行异常，请查看服务日志。")
            update(status="failed", error_code=error.code, error=str(error), finished_at=utc_now())
            raise error from None

        scores = {score_name: {"data_type": "BOOLEAN", "value": resolved}}
        if recovery is None:
            update(status="completed", stage="done", scores=scores, finished_at=utc_now())
        else:
            update(stage="publishing_grade")
        return {"scores": scores}

    @staticmethod
    def _evaluate(*, output, **_) -> Evaluation:
        (name, score), = output["scores"].items()
        return Evaluation(name=name, data_type=score["data_type"], value=int(score["value"]))

    def close(self) -> None:
        if self.langfuse is not None:
            self.langfuse.shutdown()
