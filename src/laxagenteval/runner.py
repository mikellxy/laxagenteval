import json
import logging
import os
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import docker
import httpx
from docker.errors import DockerException, ImageNotFound
from pyarrow import ArrowException
from pyarrow.parquet import ParquetFile

from .experiments import CaseMetadata
from .swebench import PLATFORM

log = logging.getLogger(__name__)
WORKDIR = "/testbed"
MODEL_NAME = "laxagentcore"
SCORE_NAME = "swebench_resolved"


class RunnerFailure(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def docker_environment() -> dict[str, str]:
    env = os.environ.copy()
    try:
        if env.get("DOCKER_CONTEXT") or not env.get("DOCKER_HOST"):
            env["DOCKER_HOST"] = subprocess.check_output(
                ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                timeout=10,
                text=True,
            ).strip()
    except (OSError, subprocess.SubprocessError):
        raise RunnerFailure("docker_unavailable", "无法读取本机 Docker context。") from None
    env.pop("DOCKER_CONTEXT", None)
    return env


class AgentRunner:
    @staticmethod
    def _start_task(core: httpx.Client, container, workdir: str, prompt: str, update) -> tuple[int, int]:
        update(stage="creating_session")
        session_id = AgentRunner._post_id(
            core, "api/sessions", {"container_id": container.id, "workdir": workdir},
            "api/sessions", "container_id", container.id,
        )
        update(stage="creating_task", session_id=session_id)
        task_id = AgentRunner._post_id(
            core, "api/tasks", {"session_id": session_id, "prompt": prompt},
            f"api/sessions/{session_id}/tasks", "session_id", session_id,
        )
        update(stage="running_agent", task_id=task_id)
        return session_id, task_id

    @staticmethod
    def _post_id(
        core: httpx.Client, path: str, payload: dict, lookup_path: str, key: str, value: str | int
    ) -> int:
        try:
            response = core.post(path, json=payload)
            response.raise_for_status()
            return int(response.json()["id"])
        except httpx.RequestError:
            try:
                response = core.get(lookup_path)
                response.raise_for_status()
                matches = [row for row in response.json() if row.get(key) == value]
                if len(matches) == 1:
                    return int(matches[0]["id"])
            except (httpx.HTTPError, KeyError, TypeError, ValueError):
                pass
            raise RunnerFailure("core_request_uncertain", "无法确认 laxagentcore 创建请求的结果。") from None
        except httpx.HTTPStatusError as error:
            raise RunnerFailure(
                "core_http_error", f"laxagentcore 创建请求失败（HTTP {error.response.status_code}）。"
            ) from None
        except (KeyError, TypeError, ValueError):
            raise RunnerFailure("core_invalid_reply", "laxagentcore 没有返回有效标识。") from None

    @staticmethod
    def _wait_for_task(core: httpx.Client, task_id: int, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                response = core.get(f"api/tasks/{task_id}")
                response.raise_for_status()
                task = response.json()
                state = task["status"]
            except httpx.RequestError:
                time.sleep(2)
                continue
            except (httpx.HTTPStatusError, KeyError, TypeError, ValueError):
                raise RunnerFailure("core_task_error", "无法读取 laxagentcore 的任务状态。") from None
            if state == "completed":
                return
            if state not in {"pending", "running", "wait_take_over"}:
                failure_code = task.get("failure_code")
                raise RunnerFailure(
                    "core_task_error", f"任务进入异常状态：{state}。"
                    + (f" laxagentcore 错误码：{failure_code}。" if failure_code else ""),
                )
            time.sleep(2)
        try:
            core.post(f"api/tasks/{task_id}/cancel")
        except httpx.RequestError:
            pass
        raise RunnerFailure("task_timeout", "等待 laxagentcore 任务完成超时。")

    @staticmethod
    def _git(container, *args: str, workdir: str = WORKDIR) -> str:
        result = container.exec_run(["git", *args], workdir=workdir, demux=True)
        if result.exit_code != 0:
            raise RunnerFailure("git_error", f"容器内 Git {args[0]} 执行失败。")
        try:
            return (result.output[0] or b"").decode()
        except UnicodeDecodeError:
            raise RunnerFailure("git_error", "Git 输出无法编码为 UTF-8。") from None


class VerifiedRunner(AgentRunner):
    def __init__(
        self, directory: Path, *, task_timeout: float = 60 * 60, harness_timeout: int = 60 * 60
    ) -> None:
        self.directory = directory.resolve()
        self.task_timeout = task_timeout
        self.harness_timeout = harness_timeout

    def run(self, case: CaseMetadata, prompt: str, base_url: str, update) -> bool:
        update(stage="prepare")
        dataset = self._verified_data(case)
        run_id = uuid4().hex
        artifacts = self.directory / "artifacts" / run_id
        artifacts.mkdir(parents=True)
        update(artifact_id=run_id, stage="starting_container")
        env = docker_environment()

        try:
            with closing(docker.from_env(environment=env, timeout=60)) as daemon:
                self._ensure_image(daemon, case.image)
                patch = self._agent_patch(daemon, case, prompt, base_url, run_id, update)
        except DockerException:
            raise RunnerFailure("docker_error", "Docker 调用失败。请检查镜像和 Docker Desktop。") from None

        if not patch.strip():
            raise RunnerFailure("empty_patch", "Agent 已结束，但没有生成补丁。")

        update(stage="grading")
        return self._score(case.instance_id, patch, dataset, artifacts, run_id, env, update)

    def _verified_data(self, case: CaseMetadata) -> Path:
        cache = self.directory / "verified"
        cache.mkdir(parents=True, exist_ok=True)
        dataset = cache / f"{case.dataset_revision}.parquet"
        try:
            if not dataset.exists():
                url = (
                    "https://huggingface.co/datasets/SWE-bench/SWE-bench_Verified"
                    f"/resolve/{case.dataset_revision}/data/test-00000-of-00001.parquet"
                )
                with httpx.Client(
                    follow_redirects=True, timeout=httpx.Timeout(45, connect=10)
                ) as client:
                    response = client.get(url)
                    response.raise_for_status()
                temp = cache / f"{uuid4().hex}.download"
                try:
                    temp.write_bytes(response.content)
                    with ParquetFile(temp) as parquet:
                        parquet.metadata
                    temp.replace(dataset)
                finally:
                    temp.unlink(missing_ok=True)
            with ParquetFile(dataset) as parquet:
                rows = parquet.read(columns=["instance_id", "image"]).to_pylist()
        except (httpx.HTTPError, ArrowException, OSError, ValueError):
            raise RunnerFailure("dataset_unavailable", "无法读取固定版本的官方评分数据。") from None

        row = next((row for row in rows if row["instance_id"] == case.instance_id), None)
        if row is None or row["image"] != case.image:
            raise RunnerFailure("dataset_mismatch", "Case 与固定修订中的官方镜像不匹配。")
        return dataset

    @staticmethod
    def _ensure_image(daemon, name: str) -> None:
        try:
            image = daemon.images.get(name)
        except ImageNotFound:
            image = daemon.images.pull(name, platform=PLATFORM)
        if (image.attrs["Os"], image.attrs["Architecture"]) != ("linux", "amd64"):
            image = daemon.images.pull(name, platform=PLATFORM)
        if (image.attrs["Os"], image.attrs["Architecture"]) != ("linux", "amd64"):
            raise RunnerFailure("image_platform", "官方镜像的本地平台不是 linux/amd64。")

    def _agent_patch(
        self, daemon, case: CaseMetadata, prompt: str, base_url: str,
        run_id: str, update,
    ) -> str:
        container = daemon.containers.run(
            case.image,
            ["sleep", "infinity"],
            name=f"laxagenteval-{run_id}",
            platform=PLATFORM,
            working_dir=WORKDIR,
            detach=True,
            init=True,
            labels={"app": "laxagenteval", "case": case.instance_id},
        )
        try:
            baseline = self._git(container, "rev-parse", "HEAD").strip()
            if self._git(container, "status", "--porcelain"):
                raise RunnerFailure("unclean_worktree", "官方镜像的初始 Git 工作区有未提交改动。")
            with httpx.Client(
                base_url=base_url.rstrip("/") + "/", timeout=httpx.Timeout(15, connect=4),
                trust_env=False,
            ) as core:
                _, task_id = self._start_task(core, container, WORKDIR, prompt, update)
                self._wait_for_task(core, task_id, self.task_timeout)
            update(stage="exporting_patch")
            self._git(container, "add", "-N", "--", ".")
            return self._git(
                container, "diff", "--binary", "--no-ext-diff", "--no-textconv", baseline, "--", "."
            )
        finally:
            try:
                container.remove(force=True)
            except DockerException:
                log.warning("Could not clean up owned container %s", container.id, exc_info=True)

    def _score(
        self, instance_id: str, patch: str, dataset: Path, artifacts: Path,
        run_id: str, env: dict[str, str], update,
    ) -> bool:
        predictions = artifacts / "predictions.json"
        predictions.write_text(json.dumps([{
            "instance_id": instance_id,
            "model_name_or_path": MODEL_NAME,
            "model_patch": patch,
        }]), encoding="utf-8")
        report_path = artifacts / "logs" / "run_evaluation" / run_id / MODEL_NAME / instance_id / "report.json"
        try:
            with (artifacts / "harness.log").open("w") as output:
                subprocess.run(
                    [sys.executable, "-m", "swebench.harness.run_evaluation",
                     "--dataset_name", str(dataset), "--split", "test",
                     "--instance_ids", instance_id, "--predictions_path", str(predictions),
                     "--run_id", run_id, "--max_workers", "1",
                     "--timeout", str(self.harness_timeout)],
                    cwd=artifacts, env=env, stdin=subprocess.DEVNULL,
                    stdout=output, stderr=subprocess.STDOUT, timeout=self.harness_timeout + 5 * 60,
                )
        except subprocess.TimeoutExpired:
            raise RunnerFailure("harness_timeout", "SWE-bench harness 评分超时。") from None
        finally:
            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                report = None
            if isinstance(report, dict):
                update(report=report)
        return score_report(report, instance_id)


def score_report(report: object, instance_id: str) -> bool:
    case_report = report.get(instance_id) if isinstance(report, dict) else None
    if not (
        isinstance(case_report, dict)
        and case_report.get("patch_successfully_applied") is True
        and isinstance(case_report.get("tests_status"), dict)
        and case_report["tests_status"]
        and case_report.get("infra_failure") is not True
        and isinstance(case_report.get("resolved"), bool)
    ):
        raise RunnerFailure("invalid_grading_report", "Harness 没有给出有效评分，请查看本轮日志。")
    return case_report["resolved"]
