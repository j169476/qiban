"""Interactive Bilibili SMS login on the service user's desktop."""
import asyncio
from getpass import getpass
from urllib.parse import urlsplit

import httpx

from bili_assistant.credentials import bind_verified
from bili_assistant.qr_login import HEADERS
from bili_assistant.sms_login import complete_sms_login
from companion_core.errors import AssistantError


async def human_check(kind):
    from bilibili_api.utils.geetest import Geetest

    try:
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("WebKit2", "4.1")
        from gi.repository import Gtk, WebKit2
    except (ImportError, ValueError):
        raise AssistantError("desktop_unavailable", "短信验证需要 python3-gi、gir1.2-gtk-3.0 和 gir1.2-webkit2-4.1。") from None

    if not Gtk.init_check()[0]:
        raise AssistantError("desktop_unavailable", "短信验证需要当前用户的图形会话。可在终端使用 --method qr。")
    check = Geetest()
    await asyncio.wait_for(check.generate_test(kind), 30)
    window = None
    try:
        # The SDK starts a private loopback HTTP thread. Wait for its startup
        # before cancelling, so cleanup can always join the worker it created.
        starting = asyncio.create_task(asyncio.to_thread(check.start_geetest_server))
        try:
            await asyncio.shield(starting)
        except asyncio.CancelledError:
            await starting
            raise
        url = check.get_geetest_server_url()
        parsed = urlsplit(url)
        if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port:
            raise AssistantError("login_challenge", "未取得本机验证页")
        window = Gtk.Window(title="栖伴 · B站登录验证")
        view = WebKit2.WebView.new_with_context(WebKit2.WebContext.new_ephemeral())
        window.set_default_size(660, 460)
        window.add(view)
        window.show_all()
        view.load_uri(url)
        async with asyncio.timeout(240):
            while not check.has_done():
                if not window.get_visible():
                    raise AssistantError("login_cancelled", "登录窗口已关闭")
                while Gtk.events_pending():
                    Gtk.main_iteration_do(False)
                await asyncio.sleep(.05)
        return check
    finally:
        if window:
            window.destroy()
        if check.thread is not None:
            await asyncio.to_thread(check.close_geetest_server)


async def sms(store):
    from bilibili_api import login_v2
    from bilibili_api.utils.geetest import GeetestType

    version = store.version("manifest")
    cc = input("国际区号 [+86] ").strip().lstrip("+") or "86"
    number = getpass("角色号绑定的手机号 ").strip()
    if not (cc.isascii() and cc.isdigit() and number.isascii() and number.isdigit() and 5 <= len(number) <= 16):
        raise AssistantError("login_phone", "请核对手机号与区号")
    phone = login_v2.PhoneNumber(number, int(cc))
    challenge = await human_check(GeetestType.LOGIN)
    ticket = await asyncio.wait_for(login_v2.send_sms(phone, challenge), 30)
    code = getpass("短信验证码 ").strip()
    device_id, _ = await asyncio.wait_for(login_v2.get_buvid(), 20)
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=False, timeout=20) as client:
        if device_id:
            client.cookies.set("buvid3", device_id, domain="passport.bilibili.com", path="/")
        account = await complete_sms_login(client, phone, code, ticket)
    if isinstance(account, login_v2.LoginCheck):
        challenge = await human_check(GeetestType.VERIFY)
        await asyncio.wait_for(account.send_sms(challenge), 30)
        account = await asyncio.wait_for(account.complete_check(getpass("附加验证的短信码 ").strip()), 30)
    return await bind_verified(store, account, version)
