"""Linux connection settings and live management status for the Qiban desktop."""
import argparse
import asyncio
import ipaddress
import json
import os
import re
import sys
import threading
from contextlib import suppress
from getpass import getpass
from pathlib import Path
from uuid import uuid4

MANAGEMENT = "/usr/bin/qiban-management"
SSH = "/usr/bin/ssh"
FRAME = 16 * 1024 * 1024


def profile_file(value, base):
    if not isinstance(value, str) or not value or any(ord(c) < 32 or c in '"%$\\' for c in value):
        raise ValueError("请指定有效的本机文件。")
    path = (base / Path(value).expanduser()).resolve(strict=True)
    if not path.is_file() or any(ord(c) < 32 or c in '"%$\\' for c in path.as_posix()):
        raise ValueError("文件路径无效。")
    return str(path)


def profile(values, directory):
    host, port, user = (values.get(k) for k in ("host", "port", "user"))
    if not isinstance(host, str) or len(host) > 253 or "%" in host:
        raise ValueError("主机地址无效。")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", p) for p in host.split(".")):
            raise ValueError("主机地址无效。") from None
    if not isinstance(user, str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_.-]{0,63}", user) or user == "qiban-status":
        raise ValueError("请填写运行栖伴的 Linux 用户。")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("端口范围为 1 至 65535。")
    return {"host": host, "port": port, "user": user,
            **{k: profile_file(values.get(k), directory) for k in ("identity_file", "known_hosts")}}


def from_file(filename):
    path = Path(filename).resolve(strict=True)
    if not path.is_file():
        raise ValueError("连接配置必须是普通文件。")
    with path.open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("连接文件超过 64 KiB。")
    value = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("连接文件格式无效。")
    return profile(value, path.parent)


def command(target):
    if target is None:
        return [MANAGEMENT, "local"]
    return [SSH, "-F", "none", "-T", "-a", "-x", "-o", "BatchMode=yes", "-o", "ConnectionAttempts=1",
            "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=8", "-o", "ServerAliveCountMax=2",
            "-o", "StrictHostKeyChecking=yes", "-o", "GlobalKnownHostsFile=none", "-o", "UpdateHostKeys=no",
            "-o", "VerifyHostKeyDNS=no", "-o", "IdentitiesOnly=yes", "-o", "PreferredAuthentications=publickey",
            "-o", "ClearAllForwardings=yes", "-o", f'UserKnownHostsFile="{target["known_hosts"]}"',
            "-i", target["identity_file"], "-p", str(target["port"]), "-l", target["user"],
            "--", target["host"], MANAGEMENT, "gateway"]


class Channel:
    def __init__(self):
        self.process = None

    async def read(self):
        line = await asyncio.wait_for(self.process.stdout.readline(), 18)
        if not line:
            raise ValueError("连接已断开。请核对服务、SSH 登录和已固定的主机公钥。")
        value = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError("管理服务响应格式无效。")
        return value

    async def query(self, operation, **arguments):
        message = {"action": "management", "request_id": uuid4().hex, "operation": operation, "arguments": arguments}
        self.process.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
        await self.process.stdin.drain()
        answer = await self.read()
        if not answer.get("ok"):
            raise ValueError(answer.get("message") or "管理服务拒绝了请求。")
        return answer["result"]

    async def connect(self, target):
        self.process = await asyncio.create_subprocess_exec(
            *command(target), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=FRAME + 1)
        hello = await self.read()
        if not (hello.get("ready") is True and hello.get("protocol_version") == 1 and
                hello.get("service") == "qiban-management"):
            if hello.get("error") == "remote_disabled":
                raise ValueError("此服务器已关闭 SSH 远程管理。")
            if hello.get("error") == "remote_busy":
                raise ValueError("此服务器的管理连接正在使用。")
            raise ValueError("栖伴管理服务尚未就绪。")
        self.version = hello.get("product_version", "")
        return await self.status()

    async def status(self):
        session = await self.query("session.status")
        result = {"version": self.version, "locked": session["locked"], "identity_source": session["identity_source"]}
        if not result["locked"]:
            result["runtime"] = await self.query("runtime.status")
        return result

    async def close(self):
        process = self.process
        if process and process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 2)
            except asyncio.TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()


async def local_access(operation):
    if operation not in ("status", "enable-ssh", "disable-ssh"):
        raise ValueError("不支持的本机操作。")
    process = await asyncio.create_subprocess_exec(MANAGEMENT, "access", operation, stdout=asyncio.subprocess.PIPE,
                                                   stderr=asyncio.subprocess.DEVNULL)
    try:
        output, _ = await asyncio.wait_for(process.communicate(), 8)
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    if process.returncode or len(output) > 65536:
        raise ValueError("无法连接本机栖伴管理服务。")
    reply = json.loads(output)
    if not reply.get("ok"):
        raise ValueError("本机管理服务未就绪。")
    return reply["result"]


def window(Gtk, GLib, initial, once=None):
    # The GTK thread only paints results. SSH, local IPC and idle refresh run
    # on one asyncio loop, with each connection owning its own child process.
    loop = asyncio.new_event_loop()
    worker = threading.Thread(target=loop.run_forever, daemon=True)
    worker.start()
    win = Gtk.Window(title="栖伴 · 连接与远程管理")
    win.set_border_width(18)
    win.set_default_size(540, 440)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    win.add(box)

    def label(value):
        widget = Gtk.Label(label=value, xalign=0, wrap=True)
        box.pack_start(widget, False, False, 0)
        return widget

    def row():
        widget = Gtk.Box(spacing=8)
        box.pack_start(widget, False, False, 0)
        return widget

    def button(line, text, handler):
        widget = Gtk.Button(label=text)
        widget.connect("clicked", lambda _: handler())
        line.pack_start(widget, False, False, 0)
        return widget

    label("连接到")
    choices = row()
    mode = Gtk.ComboBoxText()
    mode.append("local", "本机 Linux")
    mode.append("ssh", "通过 SSH 连接其他 Linux 主机")
    choices.pack_start(mode, True, True, 0)
    grid = Gtk.Grid(column_spacing=12, row_spacing=6)
    box.pack_start(grid, False, False, 0)
    entries = {}
    for n, (name, title) in enumerate((("host", "主机"), ("port", "端口"), ("user", "用户"),
                                       ("identity_file", "私钥文件"), ("known_hosts", "已确认的主机公钥文件"))):
        grid.attach(Gtk.Label(label=title, xalign=0), 0, n, 1, 1)
        field = Gtk.Entry(hexpand=True)
        grid.attach(field, 1, n, 1, 1)
        entries[name] = field
    entries["port"].set_text("22")
    buttons = row()
    connection = label("尚未连接")
    service = label("")
    secret = Gtk.Entry(visibility=False, placeholder_text="应用锁密码")
    box.pack_start(secret, False, False, 0)

    def load_values(value):
        for k, entry in entries.items():
            entry.set_text(str(value[k]))
        mode.set_active_id("ssh")

    def choose():
        dialog = Gtk.FileChooserDialog(title="选择 SSH 连接文件", transient_for=win, action=Gtk.FileChooserAction.OPEN)
        dialog.add_buttons("取消", Gtk.ResponseType.CANCEL, "打开", Gtk.ResponseType.OK)
        if dialog.run() == Gtk.ResponseType.OK:
            try:
                load_values(from_file(dialog.get_filename()))
            except (OSError, ValueError) as exc:
                connection.set_text(str(exc))
        dialog.destroy()

    importer = button(choices, "导入连接文件", choose)
    channel = None
    pending = None
    locked = False
    closed = False

    def refresh_controls():
        ssh = mode.get_active_id() == "ssh"
        grid.set_visible(ssh)
        for widget in (grid, mode, importer, start):
            widget.set_sensitive(channel is None)
        for widget in (secret, unlock):
            widget.set_visible(channel is not None and locked)
        end.set_sensitive(channel is not None)
        refresh.set_sensitive(channel is not None and pending is None)

    def disconnect(message="已断开连接。"):
        nonlocal channel, pending, locked
        if pending:
            pending.cancel()
        if channel:
            asyncio.run_coroutine_threadsafe(channel.close(), loop)
        channel, pending, locked = None, None, False
        secret.set_text("")
        connection.set_text(message)
        service.set_text("")
        refresh_controls()

    def paint(task, owner):
        nonlocal pending, locked
        if closed or channel is not owner or task is not pending:
            return False
        pending = None
        try:
            result = task.result()
            locked = result["locked"]
            identity = "本机" if result["identity_source"] == "local-linux-peer-uid" else "SSH"
            connection.set_text(f'已连接 · {identity} · 栖伴 {result["version"]}')
            if locked:
                service.set_text("管理会话已锁定。")
            else:
                platforms = result["runtime"].get("platforms", [])
                names = {"local": "会客室", "bilibili": "B 站", "qq": "QQ", "wechat": "微信"}
                def platform_line(item):
                    status = "未接入" if not item["available"] else "运行中" if item["status"] == "active" else "已暂停"
                    return names.get(item["platform"], item["platform"]) + " · " + status
                service.set_text("   ".join(map(platform_line, platforms)))
        except Exception as exc:
            disconnect(str(exc) or "管理请求超时。")
            if once is not None:
                once.update(ok=False, message=connection.get_text())
                win.destroy()
                return False
        else:
            if once is not None and not locked:
                once.update(ok=True, result=result)
                win.destroy()
                return False
        refresh_controls()
        return False

    def run(operation):
        nonlocal pending
        owner = channel
        pending = asyncio.run_coroutine_threadsafe(operation, loop)
        pending.add_done_callback(lambda task: GLib.idle_add(paint, task, owner))
        refresh_controls()

    def connect():
        nonlocal channel
        try:
            values = None
            if mode.get_active_id() == "ssh":
                raw = {k: entry.get_text() for k, entry in entries.items()}
                raw["port"] = int(raw["port"])
                values = profile(raw, Path.cwd())
            channel = Channel()
            connection.set_text("正在连接…")
            run(channel.connect(values))
        except (OSError, ValueError) as exc:
            disconnect(str(exc))
            if once is not None:
                once.update(ok=False, message=connection.get_text())
                win.destroy()

    def unlock_app():
        if pending or not channel:
            return
        owner, password = channel, secret.get_text()
        secret.set_text("")

        async def attempt():
            await owner.query("session.unlock", password=password)
            return await owner.status()
        run(attempt())

    start = button(buttons, "连接", connect)
    end = button(buttons, "断开", disconnect)
    refresh = button(buttons, "刷新", lambda: run(channel.status()) if channel and not pending else None)
    unlock = button(buttons, "解锁", unlock_app)
    box.pack_start(Gtk.Separator(), False, False, 2)
    label("本机 SSH 远程管理")
    access_note = label("正在读取本机设置…")
    access_bar = row()
    access_controls = []
    access_busy = False

    def access(operation):
        nonlocal access_busy
        if access_busy:
            return
        access_busy = True
        access_bar.set_sensitive(False)

        def shown(task):
            nonlocal access_busy
            if closed:
                return False
            access_busy = False
            access_bar.set_sensitive(True)
            try:
                enabled = task.result()["remote_enabled"]
                access_note.set_text("允许通过 SSH 连接本机。" if enabled else "仅允许本机管理。")
                access_controls[0].set_sensitive(not enabled)
                access_controls[1].set_sensitive(enabled)
            except Exception as exc:
                access_note.set_text(str(exc))
                for widget in access_controls:
                    widget.set_sensitive(False)
            return False
        future = asyncio.run_coroutine_threadsafe(local_access(operation), loop)
        future.add_done_callback(lambda task: GLib.idle_add(shown, task))

    for text, op in (("开启 SSH", "enable-ssh"), ("关闭 SSH", "disable-ssh")):
        access_controls.append(button(access_bar, text, lambda op=op: access(op)))
    button(access_bar, "刷新本机状态", lambda: access("status"))
    mode.connect("changed", lambda _: refresh_controls())
    mode.set_active_id("local")
    if initial:
        load_values(initial)

    def tick():
        if channel and not pending and not closed:
            run(channel.status())
        return not closed

    def destroy(_):
        nonlocal closed
        closed = True
        if pending:
            pending.cancel()
        async def settle():
            if channel:
                await channel.close()
            remaining = asyncio.all_tasks() - {asyncio.current_task()}
            if remaining:
                await asyncio.gather(*remaining, return_exceptions=True)
        with suppress(Exception):
            asyncio.run_coroutine_threadsafe(settle(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)
        worker.join(timeout=2)
        if not worker.is_alive():
            loop.close()
        if Gtk.main_level():
            Gtk.main_quit()

    win.connect("destroy", destroy)
    win.show_all()
    refresh_controls()
    GLib.timeout_add_seconds(5, tick)
    access("status")
    return win


async def terminal(args):
    if args.access:
        return await local_access(args.access)
    target = args.profile
    action = "start" if args.start else "stop" if args.stop else None
    if target is None and not args.once and not action and sys.stdin.isatty():
        choice = input("连接方式 [1 本机 / 2 SSH / 3 本机 SSH 远程管理设置]（默认 1） ").strip() or "1"
        if choice == "3":
            actions = {"1": "status", "2": "enable-ssh", "3": "disable-ssh"}
            return await local_access(actions[input("1 查看 / 2 开启 / 3 关闭 ").strip()])
        if choice == "2":
            file = input("连接文件路径（留空手动填写） ").strip()
            if file:
                target = from_file(file)
            else:
                target = profile({"host": input("主机 ").strip(), "port": int(input("端口 [22] ").strip() or 22),
                                  "user": input("Linux 用户 ").strip(), "identity_file": input("私钥文件 ").strip(),
                                  "known_hosts": input("已确认的主机公钥文件 ").strip()}, Path.cwd())
        elif choice != "1":
            raise ValueError("请选择一种连接方式。")
    channel = Channel()
    try:
        state = await channel.connect(target)
        if action:
            if state["locked"]:
                if not sys.stdin.isatty():
                    raise ValueError("此工作台已锁定。请在交互终端解锁后操作。")
                await channel.query("session.unlock", password=getpass("应用锁密码 "))
            return await channel.query("runtime.control", platform=args.start or args.stop, action=action)
        if args.once or not sys.stdin.isatty():
            return state
        while True:
            print(json.dumps(state, ensure_ascii=False, indent=2))
            choices = "1 刷新 / 2 解锁 / q 断开" if state["locked"] else "1 刷新 / q 断开"
            command = input(choices + " ").strip()
            if command.lower() == "q":
                return {"disconnected": True}
            if state["locked"] and command == "2":
                await channel.query("session.unlock", password=getpass("应用锁密码 "))
            state = await channel.status()
    finally:
        await channel.close()


def main(argv=None):
    from . import __version__
    parser = argparse.ArgumentParser(description="栖伴 Linux 连接与远程管理")
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    parser.add_argument("--profile", type=from_file, help="SSH 连接文件")
    interface = parser.add_mutually_exclusive_group()
    interface.add_argument("--terminal", action="store_true", help="在终端连接和查看状态")
    interface.add_argument("--gui", action="store_true", help="在当前图形会话显示连接窗口")
    parser.add_argument("--once", action="store_true", help="读取一次连接状态并退出")
    parser.add_argument("--access", choices=("status", "enable-ssh", "disable-ssh"), help="设置本机远程管理并退出")
    actions = parser.add_mutually_exclusive_group()
    for action, title in (("start", "启动"), ("stop", "停止")):
        actions.add_argument("--" + action, choices=("qq", "wechat", "bilibili", "local"),
                             help=title + "持久工作台中的指定平台")
    args = parser.parse_args(argv)
    if (args.start or args.stop) and (args.access or args.gui or args.once):
        parser.error("平台操作请单独使用，可加 --profile 选择服务器")
    if args.access and (args.profile or args.gui):
        parser.error("--access 用于本机终端设置")
    graphical = os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    if args.terminal or args.access or args.start or args.stop or (not args.gui and (
            not graphical or sys.stdin.isatty() or not sys.stdout.isatty())):
        try:
            print(json.dumps(asyncio.run(terminal(args)), ensure_ascii=False))
            return 0
        except (KeyError, OSError, EOFError, ValueError) as exc:
            print(str(exc) or "管理请求未完成。", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            return 130
    if not graphical:
        parser.error("--gui 需要当前 Linux 用户已登录的图形会话；可用 --terminal")
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        from gi.repository import GLib, Gtk
    except (ImportError, ValueError):
        parser.exit(1, "图形入口需要 python3-gi 和 gir1.2-gtk-3.0。也可运行 qiban-connect --terminal。\n")
    if not Gtk.init_check()[0]:
        parser.exit(1, "无法连接当前图形会话。可运行 qiban-connect --terminal。\n")
    once = {} if args.once else None
    window(Gtk, GLib, args.profile, once)
    Gtk.main()
    if once is not None:
        print(json.dumps(once or {"ok": False, "message": "操作已取消。"}, ensure_ascii=False))
        return 0 if once.get("ok") else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
