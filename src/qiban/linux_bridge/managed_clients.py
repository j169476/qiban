"""Per-user, desktop-independent supervision of the two official Linux clients."""
import argparse
import contextlib
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

from companion_core.errors import AssistantError

CLIENTS = {"qq": ("/opt/QQ/qq", "/usr/bin/qq"), "wechat": ("/opt/wechat/wechat", "/usr/bin/wechat")}
GUI_PACKAGES = "xvfb xauth openbox dbus-daemon at-spi2-core python3-gi gir1.2-atspi-2.0 gir1.2-gtk-3.0 x11-utils xdotool python3-pyzbar"


def paths():
    root = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    directory = root / "qiban-clients"
    for parent in (root, directory):
        info = parent.lstat()
        if (not parent.is_absolute() or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise AssistantError("client_runtime", "客户端运行目录须由当前用户独占。")
    return directory


def official_binary(platform):
    for candidate in CLIENTS[platform]:
        path = Path(candidate)
        if path.is_file() and os.access(path, os.X_OK):
            return path
    raise AssistantError("client_missing", "请先在 Linux 安装此平台的官方客户端。")


def owned_process(pid, platform, *, managed=True):
    try:
        proc = Path("/proc") / str(int(pid))
        prefix = "/opt/qq/" if platform == "qq" else "/opt/wechat/"
        if proc.stat().st_uid != os.getuid() or not os.readlink(proc / "exe").lower().startswith(prefix):
            return False
        unit = f"qiban-client@{platform}.service"
        return not managed or any(unit in line.split(":")[-1].split("/")
                                  for line in (proc / "cgroup").read_text().splitlines())
    except (OSError, ValueError):
        return False


def check_existing(platform):
    if any(owned_process(p.name, platform, managed=False) and not owned_process(p.name, platform)
           for p in Path("/proc").iterdir() if p.name.isdigit()):
        raise AssistantError("client_external", "此用户的官方客户端已在其他会话运行。请从原客户端正常退出后再启动托管。")


def ctl(*args, check=True):
    result = subprocess.run(["systemctl", "--user", *args], capture_output=True, timeout=45)
    if check and result.returncode:
        raise AssistantError("client_service", "用户服务未就绪。请检查 systemctl --user status 和所需软件。")
    return result


def set_enabled(platform, enabled):
    if platform not in CLIENTS or type(enabled) is not bool:
        raise AssistantError("client_platform", "请选择 QQ 或微信。")
    unit = f"qiban-client@{platform}.service"
    if not enabled:
        ctl("disable", "--now", unit)
        return
    start_client(platform)
    ctl("enable", unit)


def start_client(platform):
    official_binary(platform)
    check_existing(platform)
    for tool in ("Xvfb", "xvfb-run", "openbox", "xauth", "xprop", "xdotool", "dbus-daemon"):
        if not shutil.which(tool):
            raise AssistantError("client_dependencies", "请安装官方客户端托管组件：" + GUI_PACKAGES)
    ctl("start", f"qiban-client@{platform}.service")


def desktop_environment():
    try:
        directory = paths()
        display = (directory / "display").read_text(encoding="ascii").strip()
        if not re.fullmatch(r":[0-9]{1,5}", display):
            raise ValueError()
        if not (directory / "bus").is_socket() or not (directory / "xauth").is_file():
            raise ValueError()
    except (OSError, ValueError):
        raise AssistantError("client_display", "托管显示会话尚未就绪。请先启动对应客户端。") from None
    env = os.environ.copy()
    for key in ("WAYLAND_DISPLAY", "AT_SPI_BUS_ADDRESS", "SESSION_MANAGER", "DBUS_STARTER_ADDRESS", "NOTIFY_SOCKET"):
        env.pop(key, None)
    env.update(DISPLAY=display, XAUTHORITY=str(directory / "xauth"),
               DBUS_SESSION_BUS_ADDRESS="unix:path=" + str(directory / "bus"), XDG_SESSION_TYPE="x11",
               QT_QPA_PLATFORM="xcb", GDK_BACKEND="x11", QT_LINUX_ACCESSIBILITY_ALWAYS_ON="1", NO_AT_BRIDGE="0")
    return env


def display_server():
    directory = paths()
    authority = directory / "xauth"
    authority.touch(mode=0o600)
    env = os.environ.copy()
    # Only the worker which has verified the session may announce readiness.
    if address := env.pop("NOTIFY_SOCKET", None):
        env["QIBAN_DISPLAY_NOTIFY"] = address
    os.execvpe("xvfb-run", ["xvfb-run", "-a", "-f", str(authority), "-s",
                           "-screen 0 1280x800x24 -dpi 96 -nolisten tcp", "/usr/bin/qiban-clients", "display-ready"], env)


def display_ready():
    directory = paths()
    env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS="unix:path=" + str(directory / "bus"))
    notify = env.pop("QIBAN_DISPLAY_NOTIFY", None)
    env.pop("NOTIFY_SOCKET", None)
    env.pop("SESSION_MANAGER", None)
    env.pop("WAYLAND_DISPLAY", None)
    stopped = False

    def stop(*_):
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with contextlib.ExitStack() as stack:
        processes = []
        for args in (["dbus-daemon", "--session", "--nofork", "--nopidfile", "--address=" + env["DBUS_SESSION_BUS_ADDRESS"]],
                     ["openbox", "--sm-disable"]):
            child = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL)
            processes.append(child)
            stack.callback(child.wait, 5)
            stack.callback(child.terminate)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if stopped or any(p.poll() is not None for p in processes):
                return 1
            prop = subprocess.run(["xprop", "-root", "_NET_SUPPORTING_WM_CHECK"], env=env,
                                  capture_output=True, timeout=2)
            if b"window id # 0x" in prop.stdout and (directory / "bus").is_socket():
                break
            time.sleep(.15)
        else:
            return 1
        (directory / "display").write_text(env["DISPLAY"], encoding="ascii")
        stack.callback((directory / "display").unlink, missing_ok=True)
        if notify:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                sock.sendto(b"READY=1", "\0" + notify[1:] if notify.startswith("@") else notify)
        while not stopped and all(p.poll() is None for p in processes):
            time.sleep(.3)
        return 0 if stopped else 1


def main(argv=None):
    parser = argparse.ArgumentParser(prog="qiban-clients", description="通过 Linux 用户服务托管官方 QQ 和微信")
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("start", "stop", "status", "login", "run"):
        sub.add_parser(name).add_argument("platform", choices=CLIENTS)
    for name in ("display", "display-ready", "io", "login-image"):
        sub.add_parser(name)
    args = parser.parse_args(argv)
    try:
        if args.action == "display":
            display_server()
        elif args.action == "display-ready":
            return display_ready()
        elif args.action == "io":
            from .desktop_worker import worker
            return worker()
        elif args.action == "login-image":
            from .client_login_view import image_worker
            return image_worker()
        elif args.action == "run":
            check_existing(args.platform)
            binary = str(official_binary(args.platform))
            flags = ["--force-renderer-accessibility"] if args.platform == "qq" else []
            os.execve(binary, [binary, *flags], desktop_environment())
        elif args.action == "status":
            return _status(args.platform)
        else:
            if args.action == "login":
                start_client(args.platform)
                from .client_login_view import terminal_login
                return terminal_login(args.platform)
            set_enabled(args.platform, args.action == "start")
        return 0
    except (AssistantError, OSError, subprocess.SubprocessError) as exc:
        print(str(exc) if isinstance(exc, AssistantError) else "Linux 用户服务不可用，请核对 systemd 及所需组件。", file=sys.stderr)
        return 78


def _status(platform):
    result = ctl("show", f"qiban-client@{platform}.service", "-p", "ActiveState", "-p", "SubState", check=False)
    sys.stdout.buffer.write(result.stdout)
    return result.returncode
