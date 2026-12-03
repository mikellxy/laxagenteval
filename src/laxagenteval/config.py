from pathlib import Path

from psycopg.conninfo import make_conninfo
from pydantic import AnyHttpUrl, BaseModel, Field, SecretStr, ValidationError

DEFAULT_CONFIG = Path("config/config.dev.json")


class LangfuseSettings(BaseModel):
    base_url: AnyHttpUrl
    public_key: SecretStr = Field(min_length=1)
    secret_key: SecretStr = Field(min_length=1)


class DatabaseSettings(BaseModel):
    host: str = "localhost"
    port: int = Field(default=5432, ge=1, le=65535)
    database: str = "laxagentcore"
    user: str = Field(min_length=1)
    password: SecretStr

    def conninfo(self) -> str:
        return make_conninfo(
            host=self.host, port=self.port, dbname=self.database,
            user=self.user, password=self.password.get_secret_value(),
        )


class Settings(BaseModel):
    langfuse: LangfuseSettings
    database: DatabaseSettings


def load_settings(path: Path) -> Settings:
    try:
        return Settings.model_validate_json(path.read_bytes())
    except OSError as error:
        raise ValueError(f"无法读取配置文件 {path}（{error.strerror}）") from None
    except ValidationError as error:
        fields = ", ".join(
            ".".join(map(str, issue["loc"])) or "JSON"
            for issue in error.errors(include_input=False)
        )
        raise ValueError(f"配置文件 {path} 中的字段无效（{fields}）") from None
