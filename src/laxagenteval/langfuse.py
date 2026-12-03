from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid5

import httpx

from .marathon import MARATHON_DATASET, MarathonCase
from .swebench import (
    DATASET_NAME,
    DATASET_REVISION,
    HARNESS_VERSION,
    PLATFORM,
    CaseType,
    VerifiedCase,
)

DATASETS_PATH = "/api/public/v2/datasets"
ITEMS_PATH = "/api/public/dataset-items"


class LangfuseUnavailable(Exception):
    pass


class LangfuseDatasets:
    def __init__(self, client: httpx.Client) -> None:
        self._client = client

    def list_datasets(self) -> list[dict]:
        return self._list(DATASETS_PATH)

    def list_items(self, dataset_name: str, *, version: str | None = None) -> list[dict]:
        params = {"datasetName": dataset_name}
        if version is not None:
            params["version"] = version
        return self._list(ITEMS_PATH, params)

    def _list(self, path: str, params: dict | None = None) -> list[dict]:
        rows = []
        page = 1
        try:
            while True:
                response = self._client.get(path, params={**(params or {}), "page": page, "limit": 100})
                response.raise_for_status()
                payload = response.json()
                rows.extend(payload["data"])
                if page >= payload["meta"]["totalPages"]:
                    return rows
                page += 1
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            raise LangfuseUnavailable("无法读取 Langfuse Dataset 数据。") from None

    def save(self, case: VerifiedCase | MarathonCase) -> str:
        if isinstance(case, MarathonCase):
            dataset_name = MARATHON_DATASET
            metadata = case.metadata.model_dump(mode="json")
        else:
            dataset_name = DATASET_NAME
            metadata = {
                "type": CaseType.SWE_BENCH.value,
                "instance_id": case.instance_id,
                "image": case.image,
                "platform": PLATFORM,
                "dataset_revision": DATASET_REVISION,
                "harness_version": HARNESS_VERSION,
                "estimated_human_time": case.estimated_human_time,
                "difficulty": case.difficulty.value,
            }
        try:
            dataset_id = self._ensure_dataset(dataset_name)
            item_id = str(uuid5(NAMESPACE_URL, f"laxagenteval:{dataset_id}:{metadata['instance_id']}"))
            response = self._client.post(
                ITEMS_PATH,
                json={
                    "id": item_id,
                    "datasetName": dataset_name,
                    "input": {"prompt": case.prompt},
                    "metadata": metadata,
                },
            )
            response.raise_for_status()
            if response.json()["id"] != item_id:
                raise ValueError("Unexpected dataset item ID")
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            if status in (401, 403):
                raise LangfuseUnavailable("Langfuse 拒绝了请求。请检查项目 API 密钥及权限。") from None
            raise LangfuseUnavailable(f"Langfuse 写入未确认（HTTP {status}）。") from None
        except httpx.RequestError:
            raise LangfuseUnavailable("无法确认 Langfuse 写入结果。请稍后重试。") from None
        except (KeyError, TypeError, ValueError):
            raise LangfuseUnavailable("Langfuse 返回了无法确认的写入结果。请稍后重试。") from None
        return item_id

    def _ensure_dataset(self, name: str) -> str:
        response = self._client.get(f"{DATASETS_PATH}/{quote(name, safe='')}")
        if response.status_code == 404:
            response = self._client.post(DATASETS_PATH, json={"name": name})
        response.raise_for_status()
        dataset = response.json()
        dataset_id = dataset["id"]
        if dataset["name"] != name or not isinstance(dataset_id, str) or not dataset_id:
            raise ValueError("Unexpected dataset response")
        return dataset_id
