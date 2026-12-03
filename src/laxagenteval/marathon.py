import tomllib
from dataclasses import dataclass
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from .swebench import Difficulty

MARATHON_DATASET = "swe-marathon"
MARATHON_REVISION = "c7c8a8e33a918b26022340dbdec585731751396e"
MARATHON_REPO = "https://github.com/abundant-ai/swe-marathon.git"
MARATHON_RAW = "https://raw.githubusercontent.com/abundant-ai/swe-marathon"
MARATHON_ID_PATTERN = r"^[a-z0-9]+(-[a-z0-9]+)*$"
MARATHON_SCORE = "swe_marathon_resolved"
BIOFABRIC_CASE = "biofabric-rust-rewrite"


class MarathonUnavailable(Exception):
    pass


class MarathonMetadata(BaseModel):
    type: Literal["swe-marathon"] = "swe-marathon"
    instance_id: str = Field(pattern=MARATHON_ID_PATTERN, max_length=128)
    dataset_revision: str = Field(pattern=r"^[a-f0-9]{40}$")
    difficulty: Difficulty | None = None

    @property
    def task_directory(self) -> str:
        return f"tasks/{self.instance_id}"

    @property
    def locally_runnable(self) -> bool:
        return self.instance_id == BIOFABRIC_CASE


@dataclass(frozen=True)
class MarathonCase:
    prompt: str
    metadata: MarathonMetadata


class MarathonCatalog:
    def __init__(self, client: httpx.Client) -> None:
        self.client = client

    def find(self, instance_id: str) -> MarathonCase | None:
        root = f"{MARATHON_RAW}/{MARATHON_REVISION}/tasks/{instance_id}"
        try:
            task = self.client.get(f"{root}/task.toml")
            if task.status_code == 404:
                return None
            task.raise_for_status()
            config = tomllib.loads(task.text)
            instruction = self.client.get(f"{root}/instruction.md")
            instruction.raise_for_status()
            if not instruction.text.strip():
                raise ValueError("Empty instruction.md")
            difficulty = config.get("metadata", {}).get("difficulty")
            metadata = MarathonMetadata(
                instance_id=instance_id,
                dataset_revision=MARATHON_REVISION,
                difficulty=difficulty if difficulty in tuple(Difficulty) else None,
            )
        except (httpx.HTTPError, ValueError, AttributeError) as error:
            raise MarathonUnavailable("无法读取固定版本的 SWE-Marathon 题面或配置。") from error
        return MarathonCase(instruction.text, metadata)
