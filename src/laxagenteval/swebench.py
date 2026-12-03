from dataclasses import dataclass
from enum import StrEnum
from io import BytesIO
from threading import Lock

import httpx
from pyarrow import ArrowException
from pyarrow.parquet import ParquetFile

DATASET_NAME = "swe-bench/verified"
DATASET_REVISION = "78f471bf655a3137b2e8a75af1501690ec009ec3"
HARNESS_VERSION = "5.0.2"
PLATFORM = "linux/amd64"

VERIFIED_URL = (
    "https://huggingface.co/datasets/SWE-bench/SWE-bench_Verified"
    f"/resolve/{DATASET_REVISION}/data/test-00000-of-00001.parquet"
)


class VerifiedUnavailable(Exception):
    pass


class CaseType(StrEnum):
    SWE_BENCH = "swe-bench"


class Difficulty(StrEnum):
    EASY = "easy"
    MEDIUM = "medium"
    HARD = "hard"


DIFFICULTY_BY_HUMAN_TIME = {
    "<15 min fix": Difficulty.EASY,
    "15 min - 1 hour": Difficulty.MEDIUM,
    "1-4 hours": Difficulty.HARD,
    ">4 hours": Difficulty.HARD,
}


@dataclass(frozen=True)
class VerifiedCase:
    instance_id: str
    prompt: str
    image: str
    estimated_human_time: str
    difficulty: Difficulty


class VerifiedCatalog:
    def __init__(self, client: httpx.Client) -> None:
        self._client = client
        self._cases: dict[str, VerifiedCase] | None = None
        self._lock = Lock()

    def find(self, instance_id: str) -> VerifiedCase | None:
        with self._lock:
            if self._cases is None:
                self._cases = self._load()
            return self._cases.get(instance_id)

    def _load(self) -> dict[str, VerifiedCase]:
        columns = ["instance_id", "problem_statement", "image", "difficulty"]
        try:
            response = self._client.get(VERIFIED_URL)
            response.raise_for_status()
            with ParquetFile(BytesIO(response.content)) as parquet:
                rows = parquet.read(columns=columns).to_pylist()
        except (httpx.HTTPError, ArrowException, OSError, ValueError):
            raise VerifiedUnavailable("暂时无法读取官方 SWE-bench Verified 数据。请稍后重试。") from None

        cases: dict[str, VerifiedCase] = {}
        for row in rows:
            instance_id, prompt, image, estimated_human_time = (row.get(column) for column in columns)
            if not all(isinstance(value, str) and value.strip() for value in (instance_id, prompt, image)):
                raise VerifiedUnavailable("官方 Verified 数据缺少 Case 标识、任务原文或镜像标签。")
            if not isinstance(estimated_human_time, str) or estimated_human_time not in DIFFICULTY_BY_HUMAN_TIME:
                raise VerifiedUnavailable("官方 Verified 数据包含缺失或未知的预计人工解决时间。")
            if instance_id in cases:
                raise VerifiedUnavailable("官方 Verified 数据包含重复的 Case 标识。")
            cases[instance_id] = VerifiedCase(
                instance_id, prompt, image, estimated_human_time, DIFFICULTY_BY_HUMAN_TIME[estimated_human_time],
            )

        if not cases:
            raise VerifiedUnavailable("官方 Verified 数据为空。")
        return cases
