import json
import logging
import re
import subprocess
import tarfile
import tomllib
from contextlib import closing, contextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import docker
import httpx
from docker.errors import DockerException, NotFound

from .marathon import MARATHON_REPO, MarathonMetadata
from .runner import AgentRunner, RunnerFailure, docker_environment
from .swebench import PLATFORM

log = logging.getLogger(__name__)
WORKDIR = "/app"
VERIFIER_DIR = "/logs/verifier"
PATCH_PATHS = (".", ":(exclude)target")
VERIFIER_TIMEOUT = 60 * 60


@dataclass(frozen=True)
class GradingRecovery:
    artifacts: Path
    metadata: dict
    container_id: str | None = None
    report: dict | None = None


class MarathonRunner(AgentRunner):
    def __init__(self, directory: Path) -> None:
        self.directory = directory.resolve()

    def run(self, case: MarathonMetadata, prompt: str, base_url: str, update) -> bool:
        if not case.locally_runnable:
            raise RunnerFailure("unsupported_marathon_case", "本地 Marathon runner 目前仅支持 biofabric-rust-rewrite。")
        run_id = uuid4().hex
        artifacts = self.directory / "artifacts" / run_id
        artifacts.mkdir(parents=True)
        update(artifact_id=run_id, stage="prepare")
        env = docker_environment()

        with TemporaryDirectory(prefix="marathon-", dir=self.directory) as checkout:
            task = self._checkout(case, Path(checkout), artifacts, env)
            try:
                config = tomllib.loads((task / "task.toml").read_text(encoding="utf-8"))
                environment = config["environment"]
                build_timeout = float(environment["build_timeout_sec"])
                agent_timeout = float(config["agent"]["timeout_sec"])
                limits = self._limits(environment)
                if (task / "instruction.md").read_bytes().decode("utf-8") != prompt:
                    raise ValueError("Dataset prompt does not match the official instruction")
                verifier = (task / "tests" / "test.sh").read_bytes()
            except (KeyError, TypeError, ValueError, OSError) as error:
                raise RunnerFailure("marathon_config", "Marathon Case 与固定版本的官方题面或配置不匹配。") from error

            update(stage="building_image")
            image_id_file = artifacts / "image-id.txt"
            self._command(
                ["docker", "build", "--platform", PLATFORM, "--iidfile", str(image_id_file), str(task / "environment")],
                env, artifacts / "build.log", build_timeout, "marathon_build",
            )
            image_id = image_id_file.read_text(encoding="utf-8").strip()

        try:
            update(stage="starting_container")
            with closing(docker.from_env(environment=env, timeout=60)) as daemon:
                with self._container(daemon, image_id, f"{run_id}-agent", limits) as agent:
                    patch = self._agent_patch(agent, case, image_id, prompt, base_url, agent_timeout, artifacts, update)
                return self._grade(daemon, image_id, run_id, limits, patch, verifier, env, artifacts, update)
        except DockerException as error:
            raise RunnerFailure("docker_error", "Marathon 容器操作失败，请检查 Docker 和产物日志。") from error

    @staticmethod
    def _limits(environment: dict) -> dict:
        if environment.get("gpus", 0) != 0:
            raise ValueError("GPU task")
        return {"nano_cpus": int(environment["cpus"] * 1e9), "mem_limit": f"{environment['memory_mb']}m"}

    def prepare_grading(self, base_url: str, item: dict) -> GradingRecovery:
        artifact_id = item["artifact_id"]
        if not re.fullmatch(r"[0-9a-f]{32}", artifact_id):
            raise RunnerFailure("marathon_recovery_metadata", "原产物编号无效。")
        artifacts = self.directory / "artifacts" / artifact_id
        try:
            metadata = json.loads((artifacts / "metadata.json").read_bytes())
            if (
                any(metadata[key] != item[key] for key in ("instance_id", "session_id", "task_id"))
                or metadata["workdir"] != WORKDIR
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", metadata["image_id"])
                or not re.fullmatch(r"[0-9a-f]{40}", metadata["baseline"])
            ):
                raise ValueError("Metadata mismatch")
        except (KeyError, OSError, TypeError, ValueError) as error:
            raise RunnerFailure("marathon_recovery_metadata", "缺少原产物记录，或记录与原任务不一致。") from error

        try:
            with httpx.Client(base_url=base_url.rstrip("/") + "/", timeout=10, trust_env=False) as core:
                task = core.get(f"api/tasks/{item['task_id']}").raise_for_status().json()
                if task["status"] != "completed" or task["session_id"] != item["session_id"]:
                    raise RunnerFailure("core_task_not_completed", "原 core 任务需已完成，且必须属于原 Session。")
                report = item["report"]
                if item["stage"] == "publishing_grade" and isinstance(report, dict):
                    if report.get("phase") == "complete" and report.get("reward") in (0, 1):
                        return GradingRecovery(artifacts, metadata, report=report)
                sessions = core.get("api/sessions").raise_for_status().json()
                session = next((entry for entry in sessions if entry["id"] == item["session_id"]), None)
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
            raise RunnerFailure("core_recovery_unavailable", "无法查询原 core Task 或 Session。") from error

        if not session or not session.get("container_id") or session.get("workdir") != WORKDIR:
            raise RunnerFailure("marathon_recovery_workspace", "原 Session 缺少 /app 工作区容器。")
        recovery = GradingRecovery(artifacts, metadata, container_id=session["container_id"])
        env = docker_environment()
        try:
            with closing(docker.from_env(environment=env, timeout=10)) as daemon:
                self._recovery_container(daemon, recovery)
        except DockerException as error:
            raise RunnerFailure("docker_error", "无法检查原 Docker 工作区，请确认 Docker 正在运行。") from error
        return recovery

    def _recovery_container(self, daemon, recovery: GradingRecovery):
        try:
            container = daemon.containers.get(recovery.container_id)
            daemon.images.get(recovery.metadata["image_id"])
        except NotFound as error:
            raise RunnerFailure("marathon_recovery_workspace", "找不到原 agent 容器或其镜像。") from error
        if container.status != "running" or container.attrs["Image"] != recovery.metadata["image_id"]:
            raise RunnerFailure("marathon_recovery_workspace", "原 agent 容器需在运行，且镜像必须匹配。")
        baseline = container.exec_run(
            ["git", "cat-file", "-e", recovery.metadata["baseline"] + "^{commit}"], workdir=WORKDIR,
        )
        if baseline.exit_code:
            raise RunnerFailure("marathon_recovery_workspace", "原 agent 工作区缺少 Git 基线。")
        return container

    def resume_grading(self, case: MarathonMetadata, base_url: str, recovery: GradingRecovery, update) -> bool:
        metadata = recovery.metadata
        if (
            not case.locally_runnable or case.instance_id != metadata["instance_id"]
            or case.dataset_revision != metadata.get("dataset_revision")
        ):
            raise RunnerFailure("marathon_recovery_metadata", "原产物记录与固定版本的 Case 不一致。")
        if recovery.report is not None:
            return recovery.report["reward"] == 1

        artifacts = recovery.artifacts
        env = docker_environment()
        with TemporaryDirectory(prefix="marathon-", dir=self.directory) as checkout:
            task = self._checkout(case, Path(checkout), artifacts, env)
            try:
                config = tomllib.loads((task / "task.toml").read_text(encoding="utf-8"))
                limits = self._limits(config["environment"])
                verifier = (task / "tests" / "test.sh").read_bytes()
            except (KeyError, TypeError, ValueError, OSError) as error:
                raise RunnerFailure("marathon_config", "无法读取固定版本的 Marathon verifier 配置。") from error
        try:
            with closing(docker.from_env(environment=env, timeout=60)) as daemon:
                container = self._recovery_container(daemon, recovery)
                update(stage="exporting_patch")
                patch = self._export_patch(container, metadata["baseline"], artifacts)
                with httpx.Client(base_url=base_url.rstrip("/") + "/", timeout=30, trust_env=False) as core:
                    self._save_trace(core, metadata["session_id"], metadata["task_id"], metadata, artifacts)
                temp = artifacts / "metadata.json.tmp"
                temp.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
                temp.replace(artifacts / "metadata.json")
                return self._grade(
                    daemon, metadata["image_id"], f"{artifacts.name}-{uuid4().hex[:8]}",
                    limits, patch, verifier, env, artifacts, update,
                )
        except DockerException as error:
            raise RunnerFailure("docker_error", "Marathon 容器操作失败，请检查 Docker 和产物日志。") from error

    def _grade(self, daemon, image_id, run_id, limits, patch, verifier, env, artifacts, update) -> bool:
        update(stage="grading")
        with self._container(daemon, image_id, f"{run_id}-verifier", limits) as grader:
            return self._score(grader, patch, verifier, env, artifacts, VERIFIER_TIMEOUT, update)

    def _checkout(self, case: MarathonMetadata, root: Path, artifacts: Path, env: dict) -> Path:
        for args in (
            ["init", "--quiet"],
            ["remote", "add", "origin", MARATHON_REPO],
            ["sparse-checkout", "set", "--cone", case.task_directory],
            ["fetch", "--depth=1", "--filter=blob:none", "origin", case.dataset_revision],
            ["checkout", "--quiet", "--detach", case.dataset_revision],
        ):
            self._command(["git", "-C", str(root), *args], env, artifacts / "source.log", 600, "marathon_source")
        return root / case.task_directory

    @staticmethod
    def _command(args: list[str], env: dict, log_path: Path, timeout: float, error_code: str) -> None:
        try:
            with log_path.open("ab") as output:
                subprocess.run(
                    args, env=env, stdout=output, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, timeout=timeout, check=True,
                )
        except subprocess.TimeoutExpired as error:
            raise RunnerFailure(f"{error_code}_timeout", f"执行超时，请查看 {log_path.name}。") from error
        except (OSError, subprocess.CalledProcessError) as error:
            raise RunnerFailure(error_code, f"执行失败，请查看 {log_path.name}。") from error

    @staticmethod
    @contextmanager
    def _container(daemon, image_id: str, name: str, limits: dict):
        container = daemon.containers.run(
            image_id, ["sleep", "infinity"], name=f"laxagenteval-marathon-{name}",
            platform=PLATFORM, working_dir=WORKDIR, detach=True, init=True,
            network_mode="none", labels={"app": "laxagenteval", "benchmark": "swe-marathon"}, **limits,
        )
        try:
            yield container
        finally:
            try:
                container.remove(force=True)
            except DockerException:
                log.warning("Could not clean up Marathon container %s", container.id, exc_info=True)

    def _agent_patch(
        self, container, case: MarathonMetadata, image_id: str, prompt: str, base_url: str,
        timeout: float, artifacts: Path, update,
    ) -> bytes:
        self._git(container, "init", "--quiet", workdir=WORKDIR)
        self._git(container, "add", "--all", "--", *PATCH_PATHS, workdir=WORKDIR)
        self._git(
            container, "-c", "user.name=laxagenteval", "-c", "user.email=eval@localhost",
            "commit", "--quiet", "--allow-empty", "-m", "Marathon starter", workdir=WORKDIR,
        )
        baseline = self._git(container, "rev-parse", "HEAD", workdir=WORKDIR).strip()
        with httpx.Client(base_url=base_url.rstrip("/") + "/", timeout=30, trust_env=False) as core:
            session_id, task_id = self._start_task(core, container, WORKDIR, prompt, update)
            metadata = {
                "instance_id": case.instance_id, "dataset_revision": case.dataset_revision,
                "image_id": image_id, "workdir": WORKDIR, "baseline": baseline,
                "session_id": session_id, "task_id": task_id,
            }
            metadata_path = artifacts / "metadata.json"
            metadata_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
            try:
                self._wait_for_task(core, task_id, timeout)
            except RunnerFailure as error:
                metadata["agent_error"] = error.code
                metadata["agent_error_message"] = str(error)
                try:
                    self._export_patch(container, baseline, artifacts)
                except (RunnerFailure, DockerException, OSError):
                    log.warning("Could not export partial Marathon patch for task %s", task_id, exc_info=True)
                raise
            else:
                update(stage="exporting_patch")
                return self._export_patch(container, baseline, artifacts)
            finally:
                self._save_trace(core, session_id, task_id, metadata, artifacts)
                metadata_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")

    def _export_patch(self, container, baseline: str, artifacts: Path) -> bytes:
        self._git(container, "add", "-N", "--", *PATCH_PATHS, workdir=WORKDIR)
        patch = self._git(
            container, "diff", "--binary", "--no-ext-diff", "--no-textconv", baseline, "--", *PATCH_PATHS, workdir=WORKDIR,
        ).encode("utf-8")
        temp = artifacts / "workspace.patch.tmp"
        temp.write_bytes(patch)
        temp.replace(artifacts / "workspace.patch")
        return patch

    @staticmethod
    def _save_trace(core: httpx.Client, session_id: int, task_id: int, metadata: dict, artifacts: Path) -> None:
        try:
            trace = core.get(f"api/sessions/{session_id}/tasks/{task_id}/trace").raise_for_status().json()
            (artifacts / "histories.jsonl").write_text(trace["jsonl"], encoding="utf-8")
            metadata.update(react_rounds=trace["react_rounds"], tool_calls=len(trace["tool_calls"]))
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError):
            log.warning("Could not save Marathon trace for task %s", task_id, exc_info=True)

    def _score(
        self, container, patch: bytes, verifier: bytes, env: dict, artifacts: Path,
        timeout: float, update,
    ) -> bool:
        bundle = BytesIO()
        with tarfile.open(fileobj=bundle, mode="w") as archive:
            for name, data in (("workspace.patch", patch), ("marathon-test.sh", verifier)):
                member = tarfile.TarInfo(name)
                member.size = len(data)
                archive.addfile(member, BytesIO(data))
        if not container.put_archive("/tmp", bundle.getvalue()):
            raise RunnerFailure("marathon_verifier", "无法把补丁和判题脚本复制到 verifier 容器。")

        exec_prefix = ["docker", "exec", "--workdir", WORKDIR, container.id]
        verifier_log = artifacts / "verifier.log"
        if patch.strip():
            self._command(
                [*exec_prefix, "git", "apply", "--binary", "/tmp/workspace.patch"],
                env, verifier_log, 60, "marathon_patch_apply",
            )
        self._command([*exec_prefix, "bash", "/tmp/marathon-test.sh"], env, verifier_log, timeout, "marathon_verifier")
        try:
            for name in ("reward.txt", "metrics.json"):
                chunks, _ = container.get_archive(f"{VERIFIER_DIR}/{name}")
                with tarfile.open(fileobj=BytesIO(b"".join(chunks))) as archive:
                    member = archive.getmember(name)
                    if not member.isfile():
                        raise ValueError("Invalid verifier artifact")
                    with archive.extractfile(member) as source:
                        (artifacts / name).write_bytes(source.read())
            reward = (artifacts / "reward.txt").read_text(encoding="utf-8").strip()
            metrics = json.loads((artifacts / "metrics.json").read_bytes())
            if reward not in {"0", "1"} or not isinstance(metrics, dict):
                raise ValueError("Invalid verifier reward")
            update(report=metrics)
            if metrics.get("phase") != "complete" or metrics.get("reward") != int(reward):
                raise ValueError("Verifier did not complete with a consistent reward")
        except (DockerException, KeyError, ValueError, OSError, tarfile.TarError) as error:
            raise RunnerFailure("invalid_marathon_report", "Verifier 没有给出有效评分，请查看 verifier.log。") from error
        return reward == "1"
