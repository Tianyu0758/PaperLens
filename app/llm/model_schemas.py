"""模型设置请求与响应的白名单。未提交 Key 表示保留，空值和显式 null 不能替代新 Key。"""

from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, Field, SecretStr, StringConstraints, model_validator

from app.llm.provider import normalize
from app.accounts.schemas import Input


def printable(value: str) -> str:
    if not value.isprintable():
        raise ValueError("不能包含控制字符")
    return value


def valid_secret(value: SecretStr) -> SecretStr:
    key = value.get_secret_value()
    if not 1 <= len(key) <= 4096 or not all(33 <= ord(ch) <= 126 for ch in key):
        raise ValueError("请检查密钥格式")
    return value


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40),
                 AfterValidator(printable)]
Model = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256),
                  AfterValidator(printable)]
BaseURL = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024),
                    AfterValidator(normalize)]
Key = Annotated[SecretStr, AfterValidator(valid_secret)]
Revision = Annotated[int, Field(ge=1, le=2**63 - 1)]
UpdatedAt = Annotated[str, Field(min_length=1, max_length=40)]
ConfigID = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")]


class NewConfig(Input):
    config_name: Name
    base_url: BaseURL
    model_name: Model
    api_key: Key


class Version(Input):
    revision: Revision
    updated_at: UpdatedAt


class EditConfig(Version):
    config_name: Name | None = None
    base_url: BaseURL | None = None
    model_name: Model | None = None
    api_key: Key | None = None

    @model_validator(mode="after")
    def check_changes(self) -> Self:
        changes = self.model_fields_set - {"revision", "updated_at"}
        if not changes or any(getattr(self, field) is None for field in changes):
            raise ValueError("请提交有效修改")
        return self


class DeleteConfig(Version):
    replacement_config_id: ConfigID | None = None


class Draft(Input):
    base_url: BaseURL
    model_name: Model
    api_key: Key | None = None
    source_config_id: ConfigID | None = None
    revision: Revision | None = None
    updated_at: UpdatedAt | None = None

    @model_validator(mode="after")
    def source_version(self) -> Self:
        if "api_key" in self.model_fields_set and self.api_key is None:
            raise ValueError("密钥不可为空")
        if self.source_config_id:
            if self.revision is None or not self.updated_at:
                raise ValueError("需要原配置版本")
        elif self.api_key is None or self.revision is not None or self.updated_at is not None:
            raise ValueError("新配置需要密钥且不能指定版本")
        return self


class Check(BaseModel):
    status: Literal["passed", "failed", "unknown", "not_tested"]
    reason: str | None = None


class Report(BaseModel):
    chat: Check
    tools: Check
    json_output: Check = Field(alias="json")


class PublicConfig(BaseModel):
    config_id: str
    config_name: str
    base_url: str
    model_name: str
    key_configured: bool
    is_default: bool
    revision: int
    created_at: str
    updated_at: str
    last_test_at: str | None
    last_test_result: Report | None
