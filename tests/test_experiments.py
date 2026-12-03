import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import psycopg
from psycopg import sql

from laxagenteval.config import LangfuseSettings, load_settings
from laxagenteval.experiments import ExperimentConflict, ExperimentCreate, ExperimentStore
from laxagenteval.marathon import BIOFABRIC_CASE, MARATHON_DATASET, MARATHON_REVISION, MARATHON_SCORE
from laxagenteval.marathon_runner import GradingRecovery
from laxagenteval.runner import MODEL_NAME, SCORE_NAME, RunnerFailure, VerifiedRunner
from laxagenteval.swebench import DATASET_REVISION, HARNESS_VERSION
from laxagenteval.worker import ExperimentWorker

VERSION = "2026-11-25T10:00:00.000Z"
DATASET = "swe-bench/verified"
CASE_IDS = [("item-a", "example__test-1"), ("item-b", "example__test-2")]


class FakeLangfuse:
    def __init__(self):
        self.rounds = []
        self.items = [
            SimpleNamespace(
                id=item_id,
                metadata={
                    "type": "swe-bench", "instance_id": instance_id, "platform": "linux/amd64",
                    "image": "official:latest", "dataset_revision": DATASET_REVISION,
                    "harness_version": HARNESS_VERSION,
                },
                input={"prompt": instance_id},
            )
            for item_id, instance_id in CASE_IDS
        ]

    def get_dataset(self, name, *, version):
        self.dataset = SimpleNamespace(items=list(self.items), run_experiment=self.run_experiment)
        self.version = version
        return self.dataset

    def run_experiment(self, **kwargs):
        scores = {}
        item_results = []
        for item in self.dataset.items:
            try:
                output = kwargs["task"](item=item)
            except RunnerFailure:
                continue
            score = kwargs["evaluators"][0](output=output)
            scores[item.id] = (score.name, score.data_type, score.value)
            item_results.append(SimpleNamespace(item=item, output=output, evaluations=[score], trace_id="b" * 32))
        remote_id = kwargs["experiment_id"]
        self.rounds.append((remote_id, tuple(item.id for item in self.dataset.items), self.version, scores))
        return SimpleNamespace(
            experiment_url=f"http://localhost/experiments/{remote_id}",
            experiment_id=remote_id, item_results=item_results,
        )

    def get_current_trace_id(self):
        return "a" * 32

    def get_trace_url(self, *, trace_id):
        return f"http://localhost/tracing/{trace_id}"

    def flush(self):
        pass


class FakeRunner:
    def __init__(self):
        self.attempts = {}

    def run(self, case, prompt, base_url, update):
        count = self.attempts.get(case.instance_id, 0) + 1
        self.attempts[case.instance_id] = count
        update(stage="running_agent", task_id=count)
        if case.instance_id == "example__test-1":
            return False
        if count == 1:
            raise RunnerFailure("empty_patch", "Agent did not produce a patch")
        return True


class ExperimentsTest(TestCase):
    def setUp(self):
        config_path = os.environ.get("LAXAGENTEVAL_TEST_CONFIG")
        if not config_path:
            self.skipTest("Set LAXAGENTEVAL_TEST_CONFIG to run PostgreSQL integration tests")
        conninfo = load_settings(Path(config_path)).database.conninfo()
        schema = f"laxagenteval_test_{uuid4().hex}"
        connection = self.enterContext(psycopg.connect(conninfo, connect_timeout=10, autocommit=True))
        self.addCleanup(connection.execute, sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        self.store = ExperimentStore(conninfo, schema=schema)
        self.store.initialize()
        request = ExperimentCreate(
            dataset_name=DATASET,
            dataset_item_ids=[row[0] for row in CASE_IDS],
            base_url="http://localhost:8728",
        )
        self.experiment_id = self.store.create(request, VERSION, CASE_IDS)

    def test_migration_is_repeatable_and_name_and_description_are_saved(self):
        self.store.initialize()
        unnamed = self.store.detail(self.experiment_id)
        self.assertIsNone(unnamed["name"])
        self.assertIsNone(unnamed["description"])
        self.assertEqual([item["dataset_item_id"] for item in unnamed["items"]], ["item-a", "item-b"])

        request = ExperimentCreate(
            name="  回归评测  ",
            description="  首轮验证\n复用已选 Case  ",
            dataset_name=DATASET,
            dataset_item_ids=["item-a"],
            base_url="http://localhost:8728",
        )
        experiment_id = self.store.create(request, VERSION, CASE_IDS[:1])
        expected = ("回归评测", "首轮验证\n复用已选 Case")
        batches = {batch["id"]: batch for batch in self.store.list()}
        for batch in (self.store.detail(experiment_id), batches[experiment_id]):
            self.assertEqual((batch["name"], batch["description"]), expected)

    def test_concurrent_starts_only_create_one_round(self):
        def claim():
            try:
                return self.store.claim(self.experiment_id)
            except ExperimentConflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            rounds = list(pool.map(lambda _: claim(), range(2)))
        self.assertEqual(sum(run is not None for run in rounds), 1)
        self.assertEqual(len(self.store.detail(self.experiment_id)["langfuse_runs"]), 1)

    def test_only_failed_item_is_rerun_and_false_is_a_valid_score(self):
        fake = FakeLangfuse()
        settings = LangfuseSettings(base_url="http://localhost", public_key="pk", secret_key="sk")
        worker = ExperimentWorker(self.store, settings, FakeRunner())
        worker.langfuse = fake
        first = self.store.claim(self.experiment_id)
        worker.run(first)
        partial = self.store.detail(self.experiment_id)
        a, b = partial["items"]
        self.assertEqual(partial["status"], "part_completed")
        self.assertEqual(a["scores"], {SCORE_NAME: {"data_type": "BOOLEAN", "value": False}})
        self.assertEqual(b["scores"], {})
        self.assertEqual(b["error_code"], "empty_patch")

        second = self.store.claim(self.experiment_id)
        self.assertEqual(second.item_ids, ("item-b",))
        worker.run(second)
        completed = self.store.detail(self.experiment_id)
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["items"][0], a)
        self.assertEqual(completed["items"][1]["round_no"], 2)
        self.assertIsNone(completed["items"][1]["error_code"])
        self.assertTrue(completed["items"][1]["scores"][SCORE_NAME]["value"])
        self.assertNotEqual(first.langfuse_experiment_id, second.langfuse_experiment_id)
        self.assertEqual(fake.rounds[0][2], datetime.fromisoformat(VERSION))
        self.assertEqual(fake.rounds[0][2], fake.rounds[1][2])
        self.assertEqual(fake.rounds[0][3], {"item-a": (SCORE_NAME, "BOOLEAN", 0)})
        self.assertEqual(fake.rounds[1][3], {"item-b": (SCORE_NAME, "BOOLEAN", 1)})
        self.assertEqual([run["case_count"] for run in completed["langfuse_runs"]], [2, 1])
        with self.assertRaises(ExperimentConflict):
            self.store.claim(self.experiment_id)

    def test_round_with_no_grades_is_failed_and_rerunnable(self):
        run = self.store.claim(self.experiment_id)
        self.store.finish(run, experiment_url=None, error="setup failed")
        detail = self.store.detail(self.experiment_id)
        self.assertEqual(detail["status"], "failed")
        self.assertEqual([item["scores"] for item in detail["items"]], [{}, {}])
        self.assertEqual(self.store.claim(self.experiment_id).item_ids, run.item_ids)

    def test_grading_resume_preserves_original_round_and_can_retry_publication(self):
        request = ExperimentCreate(
            dataset_name=MARATHON_DATASET, dataset_item_ids=["biofabric"], base_url="http://localhost:8728",
        )
        experiment_id = self.store.create(request, VERSION, [("biofabric", BIOFABRIC_CASE)])
        original = self.store.claim(experiment_id)
        self.store.update_item(
            original, "biofabric", status="running", stage="running_agent",
            session_id=100, task_id=98, artifact_id="a" * 32,
        )
        run, item = self.store.grading_candidate(experiment_id)
        self.assertEqual(run, original)
        self.store.begin_grading(run, item)
        settings = LangfuseSettings(base_url="http://localhost", public_key="pk", secret_key="sk")
        verified, marathon = Mock(), Mock()
        report = {"phase": "complete", "reward": 0}

        def score(_case, _url, recovery, update):
            if recovery.report is None:
                update(stage="grading", report=report)
            return False

        marathon.resume_grading.side_effect = score
        worker = ExperimentWorker(self.store, settings, verified, marathon)
        fake = FakeLangfuse()
        fake.items = [SimpleNamespace(
            id="biofabric",
            metadata={"type": MARATHON_DATASET, "instance_id": BIOFABRIC_CASE, "dataset_revision": MARATHON_REVISION},
            input={"prompt": "Implement the library."},
        )]
        worker.langfuse = fake
        recovery = GradingRecovery(Path("artifacts"), {})
        with patch.object(fake, "flush", side_effect=RuntimeError("simulated publish failure")), self.assertLogs(
            "laxagenteval.worker", level="ERROR"
        ):
            worker.run(run, recovery)

        retry, item = self.store.grading_candidate(experiment_id)
        self.assertEqual(retry, original)
        self.assertEqual((item["status"], item["stage"], item["report"]), ("failed", "publishing_grade", report))
        self.store.begin_grading(retry, item)
        worker.run(retry, GradingRecovery(Path("artifacts"), {}, report=item["report"]))

        completed = self.store.detail(experiment_id)
        item, = completed["items"]
        self.assertEqual(completed["status"], "completed")
        self.assertEqual([r["experiment_id"] for r in completed["langfuse_runs"]], [original.langfuse_experiment_id])
        self.assertEqual((item["session_id"], item["task_id"], item["artifact_id"]), (100, 98, "a" * 32))
        self.assertEqual(item["scores"], {MARATHON_SCORE: {"data_type": "BOOLEAN", "value": False}})
        self.assertEqual(fake.rounds[-1][3], {"biofabric": (MARATHON_SCORE, "BOOLEAN", 0)})
        marathon.run.assert_not_called()
        verified.run.assert_not_called()
        with self.assertRaisesRegex(ExperimentConflict, "已经取得评分"):
            self.store.grading_candidate(experiment_id)


class RunnerTest(TestCase):
    def test_false_report_requires_tests_and_no_infra_failure(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        instance_id = "example__test-1"
        run_id = "test-run"
        path = directory / "logs" / "run_evaluation" / run_id / MODEL_NAME / instance_id / "report.json"
        path.parent.mkdir(parents=True)
        runner = VerifiedRunner(directory)
        update = Mock()
        args = (instance_id, "patch", directory / "data.parquet", directory, run_id, {}, update)
        report = {
            "resolved": False,
            "patch_successfully_applied": True,
            "tests_status": {"FAIL_TO_PASS": {"failure": ["test"]}},
        }
        with patch("laxagenteval.runner.subprocess.run"):
            path.write_text(json.dumps({instance_id: report}))
            self.assertIs(runner._score(*args), False)
            update.assert_called_once_with(report={instance_id: report})
            for change in ({"infra_failure": True}, {"tests_status": {}}, {"patch_successfully_applied": False}):
                update.reset_mock()
                contents = {instance_id: report | change}
                path.write_text(json.dumps(contents))
                with self.assertRaises(RunnerFailure):
                    runner._score(*args)
                update.assert_called_once_with(report=contents)
