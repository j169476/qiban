"""Complete one user-initiated SMS sign-in using Bilibili's web response."""

import httpx

from .errors import AssistantError
from .qr_login import WebLoginResponse, _checked_url, _data


async def complete_sms_login(client, phone, code, captcha_id, *, credential_factory=None):
    from bilibili_api.login_v2 import LoginCheck
    from bilibili_api.utils.utils import get_api

    url = get_api("login")["sms"]["login"]["url"]
    _checked_url(url, {"passport.bilibili.com"})
    fields = {"tel": phone.number, "cid": str(phone.code), "code": code,
              "source": "main_web", "captcha_key": captcha_id, "keep": "true"}
    try:
        response = await client.post(url, data=fields, follow_redirects=False)
    except httpx.HTTPError:
        raise AssistantError("sms_result_unknown", "未收到本次登录的完整回执") from None
    if response.status_code != 200:
        error = AssistantError("login_http_error", f"B站登录请求返回 HTTP {response.status_code}")
        error.diagnostics = {"http_status": response.status_code}
        raise error
    data = _data(response)
    status = data.get("status")
    if type(status) is not int:
        raise AssistantError("login_response_invalid", "登录响应缺少状态")
    if status in (1, 2, 5):
        location = _checked_url(data.get("url"), {"passport.bilibili.com", "www.bilibili.com"})
        try:
            return LoginCheck(location.geturl())
        except (KeyError, ValueError):
            raise AssistantError("login_response_invalid", "无法识别 B 站追加的账号验证") from None
    if status != 0:
        raise AssistantError("login_rejected", f"B站登录返回状态 {status}")
    return await WebLoginResponse(client, credential_factory).credential_from_response(data, response)
