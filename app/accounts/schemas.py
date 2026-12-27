"""请求只接受白名单字段。账号 ID、角色与内部登录信息不能由浏览器指定。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

Password = Annotated[str, Field(min_length=6, max_length=20, repr=False)]
Username = Annotated[str, StringConstraints(
    strip_whitespace=True, min_length=3, max_length=24, pattern=r"^[A-Za-z0-9_]+$"
)]


class Input(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Register(Input):
    username: Username
    password: Password


class Login(Register):
    remember_me: bool = False


class ChangePassword(Input):
    old_password: Password
    new_password: Password


class Profile(Input):
    display_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]

    @field_validator("display_name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("昵称不能含控制字符")
        return value


class Account(BaseModel):
    user_id: str
    username: str
    display_name: str
    role: Literal["user", "admin"]
