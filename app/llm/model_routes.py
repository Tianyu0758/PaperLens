"""模型设置的私有接口。登录身份来自服务端，所有测试均需显式提交并受账号和来源限速。"""

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.accounts.auth import AuthError
from app.llm.model_configs import ModelConfigs
from app.llm.model_schemas import DeleteConfig, Draft, EditConfig, NewConfig, PublicConfig, Report, Version
from app.accounts.security import RateLimiter


def model_router(configs: ModelConfigs, limits: RateLimiter) -> APIRouter:
    router = APIRouter(prefix="/me/model-configs")

    def owner(request: Request) -> str:
        identity = request.app.state.auth.current(request.cookies.get("pl_session"), touch=True)
        user_id = identity.account.user_id
        # 在另一个标签页切换账号后，拒绝旧页面提交的草稿。此请求头不赋予访问权限。
        expected = request.headers.get("X-PaperLens-Account")
        if expected is not None and expected != user_id:
            raise AuthError(401, "账号已切换，请重新打开模型设置。")
        return user_id

    def before_test(request: Request):
        identity = request.app.state.auth.current(request.cookies.get("pl_session"))
        ip = request.client.host if request.client else "unknown"
        if not limits.allow(("model:ip", ip), 30) or not limits.allow(("model:user", identity.account.user_id), 6):
            raise HTTPException(429, "测试过于频繁，请稍后再试。", headers={"Retry-After": "60"})

        def verify():
            request.app.state.auth.current(request.cookies.get("pl_session"))

        return verify

    @router.get("")
    def list_configs(user_id: str = Depends(owner)) -> list[PublicConfig]:
        return configs.list_for(user_id)

    @router.get("/{config_id}/impact")
    def impact(config_id: str, user_id: str = Depends(owner)):
        return configs.impact(user_id, config_id)

    @router.post("", status_code=201)
    def create(data: NewConfig, user_id: str = Depends(owner)) -> PublicConfig:
        return configs.create(user_id, data)

    @router.post("/test")
    def test_draft(data: Draft, request: Request, user_id: str = Depends(owner)) -> Report:
        return Report.model_validate(configs.check_draft(user_id, data, before_test(request)))

    @router.patch("/{config_id}")
    def edit(config_id: str, data: EditConfig, user_id: str = Depends(owner)) -> PublicConfig:
        return configs.edit(user_id, config_id, data)

    @router.post("/{config_id}/default")
    def choose(config_id: str, data: Version, user_id: str = Depends(owner)) -> PublicConfig:
        return configs.set_default(user_id, config_id, data)

    @router.post("/{config_id}/test")
    def test_saved(config_id: str, data: Version, request: Request,
                   user_id: str = Depends(owner)) -> PublicConfig:
        return configs.check_saved(user_id, config_id, data, before_test(request))

    @router.delete("/{config_id}", status_code=204)
    def delete(config_id: str, data: DeleteConfig, user_id: str = Depends(owner)) -> Response:
        configs.delete(user_id, config_id, data)
        return Response(status_code=204)

    return router
