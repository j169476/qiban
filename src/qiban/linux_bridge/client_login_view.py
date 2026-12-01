"""Show a regenerated official login QR, without exporting any window pixels or chat content."""
import base64
import io
import json
import re
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlsplit

from .managed_clients import CLIENTS, desktop_environment

WAIT = {"state": "waiting"}
UNAVAILABLE = {"state": "unavailable", "message": "客户端未提供可核实的登录二维码。请在官方客户端完成其他确认。"}


def login_url(platform, data):
    try:
        text = data.decode("ascii")
        if len(text) > 2048 or any(ord(c) <= 32 or ord(c) >= 127 for c in text):
            return None
        url = urlsplit(text)
        if url.username or url.password or url.port or url.fragment or url.scheme not in ("https", "http"):
            return None
        if (platform == "qq" and url.scheme == "https" and url.hostname == "txz.qq.com" and url.path == "/p"
                and len(parse_qs(url.query, max_num_fields=12).get("k", [])) == 1):
            return text
        if platform == "wechat" and (
            (url.hostname == "weixin.qq.com" and re.fullmatch(r"/x/[A-Za-z0-9_=-]+", url.path))
            or (url.scheme == "https" and url.hostname in ("login.weixin.qq.com", "login.wechat.com")
                and re.fullmatch(r"/l/[A-Za-z0-9_=-]+", url.path))
        ):
            return text
    except (UnicodeError, ValueError):
        pass
    return None


def render(platform, image):
    import qrcode
    from pyzbar.pyzbar import ZBarSymbol, decode

    urls = {u for code in decode(image, symbols=[ZBarSymbol.QRCODE]) if (u := login_url(platform, code.data))}
    if len(urls) != 1:
        return WAIT
    qr = qrcode.QRCode(box_size=5, border=4)
    qr.add_data(urls.pop())
    output = io.BytesIO()
    qr.make_image().save(output, format="PNG")
    return {"state": "scan", "image": "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")}


def read_view(platform):
    import gi
    gi.require_version("Atspi", "2.0")
    gi.require_version("GdkX11", "3.0")
    from gi.repository import Atspi, Gdk, GdkX11
    from PIL import Image

    from .atspi import children, role, walk
    from .managed_clients import owned_process
    from .x11 import containing_window, frame_window

    display = Gdk.Display.get_default() or Gdk.Display.open(desktop_environment()["DISPLAY"])
    if display is None:
        return UNAVAILABLE
    Atspi.set_timeout(400, 800)
    candidates = []
    for app in children(Atspi.get_desktop(0)):
        if not app or not owned_process(app.get_process_id(), platform):
            continue
        for frame in children(app):
            nodes = list(walk(frame)) if frame else []
            hints = {n.get_name().strip().casefold() for n in nodes if n.get_name()
                     and role(n) in ("label", "heading", "push-button", "image", "static", "frame")}
            if any((platform == "qq" and ("chat-msg-area__vlist" in (n.get_attributes() or {}).get("class", "").split()
                                          or (role(n) == "embedded" and n.get_name() == "会话列表")))
                   or (platform == "wechat" and role(n) == "list" and n.get_name() in
                       ("Messages", "消息列表", "消息", "Chats", "聊天", "会话列表")) for n in nodes):
                return {"state": "complete"}
            if not any(s in h for h in hints for s in ("扫码登录", "二维码登录", "扫描二维码", "扫码登入",
                                                       "scan qr", "scan the qr", "log in with qr", "scan to log in")):
                continue
            if platform == "qq" and "登录失败，请重新尝试。" in hints:
                return {"state": "unavailable", "message": "QQ 官方客户端提示登录失败，本次未取得二维码。请检查服务器网络后重新登录。"}
            rect = frame.get_component_iface().get_extents(Atspi.CoordType.SCREEN)
            if not (60 <= rect.width <= 1600 and 60 <= rect.height <= 1200):
                continue
            wid = frame_window(app.get_process_id(), (rect.x, rect.y, rect.width, rect.height))
            if wid:
                candidates.append((wid, app.get_process_id(), rect))
    if len(candidates) != 1:
        return WAIT
    wid, pid, rect = candidates[0]
    # Both clients share the private display. An obscured window can yield
    # blank or unrelated pixels, so bring this verified login surface forward.
    active = subprocess.run(["xdotool", "getactivewindow"], capture_output=True, timeout=2)
    if active.stdout.strip() != str(wid).encode():
        raised = subprocess.run(["xdotool", "windowactivate", "--sync", str(wid)], capture_output=True, timeout=2)
        if raised.returncode:
            return WAIT
    if containing_window(pid, rect.x + rect.width // 2, rect.y + rect.height // 2) != wid:
        return WAIT
    win = GdkX11.X11Window.foreign_new_for_display(display, wid)
    if win is None or not (60 <= win.get_width() <= 1600 and 60 <= win.get_height() <= 1200):
        return WAIT
    pixels = Gdk.pixbuf_get_from_window(win, 0, 0, win.get_width(), win.get_height())
    if not pixels:
        return WAIT
    mode = "RGBA" if pixels.get_has_alpha() else "RGB"
    image = Image.frombytes(mode, (pixels.get_width(), pixels.get_height()), bytes(pixels.get_pixels()),
                            "raw", mode, pixels.get_rowstride())
    return render(platform, image)


def image_worker():
    from filelock import FileLock, Timeout

    from .managed_clients import paths

    platform = sys.stdin.readline(16).strip()
    try:
        with FileLock(str(paths() / "native-ui.lock"), timeout=.2):
            result = read_view(platform) if platform in CLIENTS else UNAVAILABLE
    except (Timeout, subprocess.TimeoutExpired):
        result = WAIT
    except (ImportError, ValueError, OSError, RuntimeError):
        result = UNAVAILABLE
    print(json.dumps(result))
    return 0


def request_view(platform):
    try:
        r = subprocess.run(["/usr/bin/qiban-clients", "login-image"], env=desktop_environment(),
                           input=platform.encode() + b"\n", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=6)
        if r.returncode == 0 and len(r.stdout) < 512 * 1024:
            return json.loads(r.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return UNAVAILABLE


def terminal_login(platform):
    from PIL import Image

    if not sys.stdout.isatty():
        print("请在交互终端或 Windows 工作台查看登录二维码。", file=sys.stderr)
        return 1
    deadline = time.monotonic() + 120
    previous = None
    print("请扫描官方客户端的二维码并在手机确认。按 Ctrl+C 退出展示。")
    try:
        while time.monotonic() < deadline:
            view = request_view(platform)
            if view["state"] == "complete":
                print("官方客户端已进入会话。")
                return 0
            if view["state"] == "unavailable":
                print(view["message"])
                return 1
            if view["state"] == "scan" and previous != view["image"]:
                previous = view["image"]
                with Image.open(io.BytesIO(base64.b64decode(previous.split(",", 1)[1]))) as qr:
                    grid = qr.resize((qr.width // 5, qr.height // 5), Image.Resampling.NEAREST).convert("1")
                    for y in range(grid.height):
                        print("".join("██" if grid.getpixel((x, y)) else "  " for x in range(grid.width)))
            time.sleep(2)
    except KeyboardInterrupt:
        pass
    finally:
        if previous:
            print("\x1b[2J\x1b[H", end="", flush=True)
    return 1
