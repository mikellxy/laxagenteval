import json
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx
from pyarrow import table
from pyarrow.parquet import write_table

from laxagenteval.app import create_app
from laxagenteval.config import Settings
from laxagenteval.swebench import DATASET_REVISION, HARNESS_VERSION, VERIFIED_URL

CASE_ID = "sympy__sympy-20590"
IMAGE = "swebench/sweb.eval.x86_64.sympy_1776_sympy-20590:latest"
PROMPT = "Issue title\n\nTask description\n"
PAYLOAD = {"type": "swe-bench", "instance_id": CASE_ID}
DIFFICULTIES = {
    CASE_ID: ("15 min - 1 hour", "medium"),
    "sympy__sympy-20916": ("<15 min fix", "easy"),
    "example__repo-1": ("1-4 hours", "hard"),
    "example__repo-2": (">4 hours", "hard"),
}


class IntakeTest(IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        parquet = BytesIO()
        write_table(
            table({
                "instance_id": list(DIFFICULTIES),
                "problem_statement": [PROMPT] * len(DIFFICULTIES),
                "image": [IMAGE] * len(DIFFICULTIES),
                "difficulty": [estimate for estimate, _ in DIFFICULTIES.values()],
            }),
            parquet,
        )
        cls.verified_parquet = parquet.getvalue()

    async def asyncSetUp(self) -> None:
        self.source_requests = 0
        self.source_status = 200
        self.langfuse_requests = []
        self.dataset_exists = False
        self.dataset_creations = 0
        self.items = {}
        self.fail_item_write = False
        self.lose_item_response = False
        settings = Settings.model_validate(
            {
                "langfuse": {
                    "base_url": "http://langfuse.test",
                    "public_key": "test-public",
                    "secret_key": "test-secret",
                },
                "database": {"user": "test", "password": "test"},
            }
        )
        self.enterContext(patch("laxagenteval.app.Client", side_effect=self._http_client))
        self.enterContext(patch("laxagenteval.app.ExperimentStore", autospec=True))
        app = create_app(settings, data_dir=Path(self.enterContext(TemporaryDirectory())))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")
        )

    def _http_client(self, **kwargs) -> httpx.Client:
        handler = self._langfuse_response if "base_url" in kwargs else self._source_response
        return httpx.Client(transport=httpx.MockTransport(handler), **kwargs)

    def _source_response(self, request: httpx.Request) -> httpx.Response:
        self.source_requests += 1
        self.assertEqual(request.method, "GET")
        self.assertEqual(str(request.url), VERIFIED_URL)
        self.assertNotIn("authorization", request.headers)
        return httpx.Response(self.source_status, content=self.verified_parquet)

    def _langfuse_response(self, request: httpx.Request) -> httpx.Response:
        self.langfuse_requests.append(request)
        self.assertEqual(request.headers["authorization"], "Basic dGVzdC1wdWJsaWM6dGVzdC1zZWNyZXQ=")
        dataset = {"id": "verified-dataset-id", "name": "swe-bench/verified"}
        if request.url.raw_path == b"/api/public/v2/datasets/swe-bench%2Fverified":
            self.assertEqual(request.method, "GET")
            return httpx.Response(200, json=dataset) if self.dataset_exists else httpx.Response(404)
        if request.url.path == "/api/public/v2/datasets":
            self.assertEqual(request.method, "POST")
            self.assertEqual(json.loads(request.content), {"name": "swe-bench/verified"})
            self.dataset_exists = True
            self.dataset_creations += 1
            return httpx.Response(200, json=dataset)
        self.assertEqual(request.url.path, "/api/public/dataset-items")
        self.assertTrue(self.dataset_exists)
        if request.method == "GET":
            self.assertEqual(request.url.params["datasetName"], dataset["name"])
            return httpx.Response(200, json={
                "data": [{**item, "status": "ACTIVE"} for item in self.items.values()],
                "meta": {"totalPages": 1},
            })
        self.assertEqual(request.method, "POST")
        if self.fail_item_write:
            return httpx.Response(503)
        item = json.loads(request.content)
        self.items[item["id"]] = item
        if self.lose_item_response:
            raise httpx.ReadTimeout("Test response lost", request=request)
        return httpx.Response(200, json=item)

    async def test_form_loads(self) -> None:
        response = await self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn('value="swe-bench"', response.text)
        self.assertIn('id="swe-bench-fields" hidden', response.text)
        self.assertEqual(self.source_requests, 0)

    async def test_valid_case_uses_official_source_and_is_deduplicated(self) -> None:
        first = await self.client.post("/api/cases", json=PAYLOAD)
        second = await self.client.post("/api/cases", json={**PAYLOAD, "instance_id": f" {CASE_ID} "})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.json(), first.json())
        self.assertEqual(first.json()["dataset_name"], "swe-bench/verified")
        self.assertEqual(first.json()["instance_id"], CASE_ID)
        self.assertEqual(self.dataset_creations, 1)
        self.assertEqual(self.source_requests, 1)
        self.assertEqual(len(self.items), 1)
        item = self.items[first.json()["item_id"]]
        self.assertEqual(item["input"], {"prompt": PROMPT})
        self.assertEqual(item["datasetName"], "swe-bench/verified")
        self.assertEqual(
            item["metadata"],
            {
                "type": "swe-bench",
                "instance_id": CASE_ID,
                "image": IMAGE,
                "platform": "linux/amd64",
                "dataset_revision": DATASET_REVISION,
                "harness_version": HARNESS_VERSION,
                "estimated_human_time": "15 min - 1 hour",
                "difficulty": "medium",
            },
        )

    async def test_case_picker_receives_mapped_difficulty(self) -> None:
        for case_id, (estimate, difficulty) in DIFFICULTIES.items():
            response = await self.client.post("/api/cases", json={**PAYLOAD, "instance_id": case_id})
            self.assertEqual(response.status_code, 200)
            metadata = self.items[response.json()["item_id"]]["metadata"]
            self.assertEqual((metadata["estimated_human_time"], metadata["difficulty"]), (estimate, difficulty))

        response = await self.client.get("/api/dataset-items", params={"dataset_name": "swe-bench/verified"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {item["instance_id"]: item["difficulty"] for item in response.json()},
            {case_id: difficulty for case_id, (_, difficulty) in DIFFICULTIES.items()},
        )

    async def test_invalid_input_is_rejected_before_any_upstream_request(self) -> None:
        for payload in (
            {"type": "other", "instance_id": CASE_ID},
            {"type": "swe-bench"},
            {**PAYLOAD, "instance_id": "bad/id"},
            {**PAYLOAD, "instance_id": 12},
            {**PAYLOAD, "image": "untrusted"},
        ):
            with self.subTest(payload=payload):
                response = await self.client.post("/api/cases", json=payload)
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.json()["detail"]["code"], "invalid_request")
        self.assertEqual(self.source_requests, 0)
        self.assertEqual(self.langfuse_requests, [])

    async def test_unknown_case_does_not_write_to_langfuse(self) -> None:
        response = await self.client.post(
            "/api/cases", json={**PAYLOAD, "instance_id": "unknown__repo-123"}
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"]["code"], "case_not_found")
        self.assertEqual(self.langfuse_requests, [])

    async def test_failed_verified_lookup_can_recover(self) -> None:
        self.source_status = 503
        response = await self.client.post("/api/cases", json=PAYLOAD)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"]["code"], "verified_unavailable")
        self.assertEqual(self.langfuse_requests, [])
        self.source_status = 200
        retry = await self.client.post("/api/cases", json=PAYLOAD)
        self.assertEqual(retry.status_code, 200)

    async def test_item_failure_reuses_dataset_on_retry(self) -> None:
        self.fail_item_write = True
        response = await self.client.post("/api/cases", json=PAYLOAD)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"]["code"], "langfuse_unavailable")
        self.assertEqual(self.items, {})
        self.fail_item_write = False
        retry = await self.client.post("/api/cases", json=PAYLOAD)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(self.dataset_creations, 1)
        self.assertEqual(len(self.items), 1)

    async def test_item_committed_with_lost_response_uses_same_id_on_retry(self) -> None:
        self.lose_item_response = True
        response = await self.client.post("/api/cases", json=PAYLOAD)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"]["code"], "langfuse_unavailable")
        recorded_id = next(iter(self.items))
        self.lose_item_response = False
        retry = await self.client.post("/api/cases", json=PAYLOAD)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json()["item_id"], recorded_id)
        self.assertEqual(len(self.items), 1)
