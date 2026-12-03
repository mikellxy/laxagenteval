import json
import tarfile
from concurrent.futures import Future
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient

from laxagenteval.app import create_app
from laxagenteval.config import Settings
from laxagenteval.experiments import ExperimentRound
from laxagenteval.marathon import (
    BIOFABRIC_CASE, MARATHON_DATASET, MARATHON_RAW, MARATHON_REVISION, MARATHON_SCORE, MarathonMetadata,
)
from laxagenteval.marathon_runner import MarathonRunner
from laxagenteval.runner import RunnerFailure
from laxagenteval.worker import ExperimentWorker

PROMPT = "Implement the library.\n"
TASK_CONFIG = b'[metadata]\ndifficulty = "hard"\nsolution_explanation = "reference notes"\n'


class MarathonIntakeTest(TestCase):
    def test_intake_picker_experiment_and_worker_use_the_marathon_case(self):
        def source(request):
            root = f"{MARATHON_RAW}/{MARATHON_REVISION}/tasks/"
            self.assertNotIn("authorization", request.headers)
            self.assertTrue(str(request.url).startswith(root))
            case_id, filename = str(request.url).removeprefix(root).split("/")
            if case_id == "missing-case":
                return httpx.Response(404)
            return httpx.Response(200, content={"task.toml": TASK_CONFIG, "instruction.md": PROMPT.encode()}[filename])

        dataset = {"name": MARATHON_DATASET, "id": "marathon-dataset"}
        items = {}

        def langfuse(request):
            if request.url.path == "/api/public/v2/datasets/swe-marathon":
                return httpx.Response(200, json=dataset)
            self.assertEqual(request.url.path, "/api/public/dataset-items")
            if request.method == "GET":
                return httpx.Response(200, json={"data": list(items.values()), "meta": {"totalPages": 1}})
            item = json.loads(request.content)
            self.assertEqual(item["datasetName"], MARATHON_DATASET)
            items[item["id"]] = dict(item, status="ACTIVE")
            return httpx.Response(200, json=item)

        def http_client(**kwargs):
            handler = langfuse if "base_url" in kwargs else source
            return httpx.Client(transport=httpx.MockTransport(handler), **kwargs)

        settings = Settings.model_validate({
            "langfuse": {"base_url": "http://langfuse.test", "public_key": "public", "secret_key": "secret"},
            "database": {"user": "test", "password": "test"},
        })
        with (
            TemporaryDirectory() as directory,
            patch("laxagenteval.app.Client", side_effect=http_client),
            patch("laxagenteval.app.ExperimentStore", autospec=True) as store,
        ):
            store.return_value.create.return_value = "experiment"
            store.return_value.detail.return_value = {"id": "experiment"}
            with TestClient(create_app(settings, data_dir=Path(directory))) as client:
                payload = {"type": MARATHON_DATASET, "instance_id": BIOFABRIC_CASE}
                first = client.post("/api/cases", json=payload)
                self.assertEqual(first.status_code, 200)
                self.assertEqual(client.post("/api/cases", json=payload).json(), first.json())
                self.assertEqual(client.post("/api/cases", json={**payload, "instance_id": "../bad"}).status_code, 422)
                self.assertEqual(client.post("/api/cases", json={**payload, "instance_id": "missing-case"}).status_code, 404)
                item = items[first.json()["item_id"]]
                self.assertEqual(item["input"], {"prompt": PROMPT})
                self.assertEqual(item["metadata"], {
                    "type": MARATHON_DATASET, "instance_id": BIOFABRIC_CASE,
                    "dataset_revision": MARATHON_REVISION, "difficulty": "hard",
                })
                unsupported = client.post("/api/cases", json={**payload, "instance_id": "another-case"}).json()
                picker = client.get("/api/dataset-items", params={"dataset_name": MARATHON_DATASET})
                self.assertEqual({entry["id"]: entry["runnable"] for entry in picker.json()}, {
                    item["id"]: True, unsupported["item_id"]: False,
                })
                experiment = {"dataset_name": MARATHON_DATASET, "base_url": "http://core.test"}
                denied = client.post("/api/experiments", json={**experiment, "dataset_item_ids": [unsupported["item_id"]]})
                self.assertEqual(denied.status_code, 422)
                accepted = client.post("/api/experiments", json={**experiment, "dataset_item_ids": [item["id"]]})
                self.assertEqual(accepted.status_code, 201)

            verified, marathon = Mock(), Mock()
            marathon.run.return_value = False
            worker = ExperimentWorker(store.return_value, settings.langfuse, verified, marathon)
            worker.langfuse = Mock()
            output = worker._task(SimpleNamespace(base_url="http://core.test"), item=SimpleNamespace(**item))
            verified.run.assert_not_called()
            self.assertEqual(marathon.run.call_args.args[1], PROMPT)
            self.assertEqual(output["scores"][MARATHON_SCORE]["value"], False)
            self.assertEqual(worker._evaluate(output=output).name, MARATHON_SCORE)


class MarathonVerifierTest(TestCase):
    def test_reads_binary_reward_and_rejects_incomplete_verification(self):
        container = Mock(id="grader")
        patch_bytes = b"nonempty patch"
        script = b"official verifier"

        def get_archive(path):
            name = Path(path).name
            data = b"0\n" if name == "reward.txt" else json.dumps(metrics).encode()
            archive = BytesIO()
            with tarfile.open(fileobj=archive, mode="w") as tar:
                member = tarfile.TarInfo(name)
                member.size = len(data)
                tar.addfile(member, BytesIO(data))
            return iter([archive.getvalue()]), {}

        container.get_archive.side_effect = get_archive
        with TemporaryDirectory() as directory:
            artifacts = Path(directory)
            runner = MarathonRunner(artifacts)
            with patch.object(runner, "_command") as command:
                metrics = {"phase": "complete", "reward": 0, "passed": 3}
                update = Mock()
                self.assertFalse(runner._score(container, patch_bytes, script, {}, artifacts, 20, update))
                update.assert_called_once_with(report=metrics)
                self.assertEqual(command.call_args_list[0].args[0][-3:], ["apply", "--binary", "/tmp/workspace.patch"])
                self.assertEqual(command.call_args_list[1].args[0][-2:], ["bash", "/tmp/marathon-test.sh"])
                with tarfile.open(fileobj=BytesIO(container.put_archive.call_args.args[1])) as bundle:
                    self.assertEqual(bundle.extractfile("workspace.patch").read(), patch_bytes)
                    self.assertEqual(bundle.extractfile("marathon-test.sh").read(), script)
                metrics["phase"] = "setup_failed"
                with self.assertRaisesRegex(RunnerFailure, "有效评分"):
                    runner._score(container, b"", script, {}, artifacts, 20, update)

    def test_resume_uses_original_agent_workspace_and_shared_verifier_timeout(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        runner = MarathonRunner(root)
        item = {
            "instance_id": BIOFABRIC_CASE, "session_id": 100, "task_id": 98,
            "artifact_id": "a" * 32, "stage": "running_agent", "report": None,
        }
        artifacts = root / "artifacts" / item["artifact_id"]
        artifacts.mkdir(parents=True)
        image_id = "sha256:" + "b" * 64
        (artifacts / "metadata.json").write_text(json.dumps({
            **item, "image_id": image_id, "baseline": "c" * 40,
            "workdir": "/app", "dataset_revision": MARATHON_REVISION,
        }))
        source = root / "official-task"
        (source / "tests").mkdir(parents=True)
        (source / "tests" / "test.sh").write_bytes(b"verifier")
        (source / "task.toml").write_text("[environment]\ncpus=4\nmemory_mb=16384\n")

        state = "running"
        calls = []

        def core(request):
            calls.append((request.method, request.url.path))
            payload = {
                "/api/tasks/98": {"status": state, "session_id": 100},
                "/api/sessions": [{"id": 100, "container_id": "original-agent", "workdir": "/app"}],
                "/api/sessions/100/tasks/98/trace": {"jsonl": "", "react_rounds": 413, "tool_calls": []},
            }[request.url.path]
            return httpx.Response(200, json=payload)

        http_client = httpx.Client
        daemon = Mock()
        agent = Mock(status="running", attrs={"Image": image_id})
        agent.exec_run.return_value.exit_code = 0
        daemon.containers.get.return_value = agent
        verifier = daemon.containers.run.return_value
        self.enterContext(patch(
            "laxagenteval.marathon_runner.httpx.Client",
            side_effect=lambda **kwargs: http_client(transport=httpx.MockTransport(core), **kwargs),
        ))
        self.enterContext(patch("laxagenteval.marathon_runner.docker_environment", return_value={}))
        self.enterContext(patch("laxagenteval.marathon_runner.docker.from_env", return_value=daemon))
        self.enterContext(patch.object(runner, "_checkout", return_value=source))
        export = self.enterContext(patch.object(runner, "_export_patch", return_value=b"patch"))
        score = self.enterContext(patch.object(runner, "_score", return_value=False))

        base_url = "http://core.test/"
        with self.assertRaisesRegex(RunnerFailure, "原 core 任务需已完成"):
            runner.prepare_grading(base_url, item)
        daemon.containers.get.assert_not_called()
        state = "completed"
        recovery = runner.prepare_grading(base_url, item)
        case = MarathonMetadata(instance_id=BIOFABRIC_CASE, dataset_revision=MARATHON_REVISION)
        update = Mock()
        self.assertFalse(runner.resume_grading(case, base_url, recovery, update))
        export.assert_called_once_with(agent, "c" * 40, artifacts)
        score.assert_called_once_with(verifier, b"patch", b"verifier", {}, artifacts, 3600, update)
        self.assertEqual(daemon.containers.run.call_args.args[0], image_id)
        agent.remove.assert_not_called()
        self.assertTrue(all(method == "GET" for method, _ in calls))
        self.assertEqual(json.loads((artifacts / "metadata.json").read_text())["react_rounds"], 413)

        calls.clear()
        daemon.reset_mock()
        report = {"phase": "complete", "reward": 0}
        recovery = runner.prepare_grading(base_url, {**item, "stage": "publishing_grade", "report": report})
        self.assertFalse(runner.resume_grading(case, base_url, recovery, update))
        self.assertEqual(calls, [("GET", "/api/tasks/98")])
        daemon.containers.get.assert_not_called()
        score.assert_called_once()

    def test_resume_endpoint_rejects_duplicate_and_normal_start_while_queued(self):
        settings = Settings.model_validate({
            "langfuse": {"base_url": "http://langfuse.test", "public_key": "public", "secret_key": "secret"},
            "database": {"user": "test", "password": "test"},
        })
        store = self.enterContext(patch("laxagenteval.app.ExperimentStore", autospec=True)).return_value
        app = create_app(settings)
        with TestClient(app) as client:
            jobs = Mock()
            jobs.submit.return_value = Future()
            app.state.experiment_jobs = jobs
            worker = app.state.experiment_worker = Mock()
            run = ExperimentRound("batch", 1, "original", MARATHON_DATASET, "version", "http://core.test", ("case",))
            item = {"task_id": 98}
            store.grading_candidate.return_value = run, item
            worker.prepare_grading.side_effect = RunnerFailure("core_task_not_completed", "原任务未完成")
            url = "/api/experiments/batch/resume-grading"
            response = client.post(url)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["detail"]["code"], "core_task_not_completed")
            jobs.submit.assert_not_called()
            store.begin_grading.assert_not_called()

            worker.prepare_grading.side_effect = None
            self.assertEqual(client.post(url).status_code, 202)
            self.assertEqual(client.post(url).status_code, 409)
            self.assertEqual(client.post("/api/experiments/batch/start").status_code, 409)
            store.begin_grading.assert_called_once_with(run, item)
            jobs.submit.assert_called_once_with(worker.run, run, worker.prepare_grading.return_value)
