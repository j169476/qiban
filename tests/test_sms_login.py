from types import SimpleNamespace

import httpx
import pytest
from bilibili_api import login_v2

from bili_assistant.errors import AssistantError
from bili_assistant.qr_login import validate_credential
from bili_assistant.sms_login import complete_sms_login

PHONE = SimpleNamespace(number="0", code=86)
LANDING = "https://www.bilibili.com/?from=login-test"
COOKIES = [("set-cookie", "SESSDATA=synthetic-session; Domain=.bilibili.com; HttpOnly"),
           ("set-cookie", "bili_jct=synthetic-csrf; Domain=.bilibili.com"),
           ("set-cookie", "DedeUserID=101; Domain=.bilibili.com")]


async def test_pinned_sms_parser_and_shared_parser_for_header_only_completion(monkeypatch):
    body = {"code": 0, "data": {"status": 0, "url": LANDING, "refresh_token": "synthetic-refresh"}}

    async def fake_buvid():
        return "synthetic-device", ""

    async def fake_response(**kwargs):
        return httpx.Response(200, json=body, headers=COOKIES)

    monkeypatch.setattr(login_v2, "get_buvid", fake_buvid)
    monkeypatch.setattr(login_v2, "get_client", lambda: SimpleNamespace(request=fake_response))
    legacy = await login_v2.login_with_sms(PHONE, "000000", "example")
    with pytest.raises(AssistantError) as failure:
        validate_credential(legacy)
    assert failure.value.code == "credential_invalid"

    sent = []

    def handler(request):
        sent.append((request.method, request.url.host))
        return httpx.Response(200, json=body, headers=COOKIES)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await complete_sms_login(client, PHONE, "000000", "example", credential_factory=SimpleNamespace)
    assert (result.dedeuserid, result.sessdata, result.bili_jct) == ("101", "synthetic-session", "synthetic-csrf")
    assert sent == [("POST", "passport.bilibili.com")]


@pytest.mark.parametrize("cross_domain", [True, False])
async def test_sms_checked_redirect_and_legacy_completion(cross_domain):
    visited = []

    def handler(request):
        visited.append(request.method)
        if request.method == "GET":
            assert request.url.host == "passport.bilibili.com"
            return httpx.Response(200, headers=COOKIES)
        url = ("https://passport.bilibili.com/example?from=test" if cross_domain else
               "https://www.bilibili.com/?SESSDATA=synthetic-session&bili_jct=synthetic-csrf&DedeUserID=101")
        return httpx.Response(200, json={"code": 0, "data": {"status": 0, "url": url}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await complete_sms_login(client, PHONE, "000000", "example", credential_factory=SimpleNamespace)
    assert result.dedeuserid == "101" and visited == (["POST", "GET"] if cross_domain else ["POST"])


@pytest.mark.parametrize(("body", "expected"), [
    ({"code": -105, "message": "private example"}, "login_rejected"),
    ({"code": 0, "data": {"status": 0, "url": "https://example.invalid/?token=private"}}, "login_redirect_invalid"),
    ({"code": 0, "data": {"status": 5, "url": "https://example.invalid/?tmp_token=private"}}, "login_redirect_invalid"),
])
async def test_sms_refusal_stops_after_one_post(body, expected):
    sent = []

    def handler(request):
        sent.append(request.method)
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(AssistantError) as failure:
            await complete_sms_login(client, PHONE, "000000", "example")
    assert failure.value.code == expected
    assert "private" not in str(failure.value) and sent == ["POST"]


async def test_sms_uses_sdk_followup_when_account_requires_verification():
    data = {"status": 5, "url": "https://passport.bilibili.com/pc/safety?tmp_token=synthetic"}
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"code": 0, "data": data}))
    async with httpx.AsyncClient(transport=transport) as client:
        result = await complete_sms_login(client, PHONE, "000000", "example")
    assert isinstance(result, login_v2.LoginCheck)
