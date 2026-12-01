"""Persistent Linux workbench and its fixed SSH stdio command."""
import argparse
import contextlib
import hashlib
import json
import os
import secrets
import select
import signal
import socket
import stat
import struct
import sys
import threading
from pathlib import Path
from uuid import uuid4

from companion_core.errors import AssistantError
from qiban.linux_bridge import __version__ as linux_version

READY = {"ready": True, "protocol_version": 1, "service": "qiban-management", "product_version": linux_version}
MAX_FRAME = 16 * 1024 * 1024


def error(code, message):
    return {"ok": False, "error": code, "message": message}


def read_frame(source):
    raw = source.readline(MAX_FRAME + 2)
    if not raw:
        return None
    if len(raw) > MAX_FRAME + 1 or not raw.endswith(b"\n"):
        raise ValueError("frame")
    return raw


def send(sink, value):
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    if len(data) > MAX_FRAME:
        data = b'{"ok":false,"error":"remote_response_limit","message":"Response exceeds transport limit"}'
    sink.write(data + b"\n")
    sink.flush()


def private_dir(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise AssistantError("remote_directory", "需要当前 Linux 用户的私有目录（0700）。")
    return path


def socket_dir():
    parent = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    if not parent.is_absolute():
        raise AssistantError("remote_directory", "Linux 运行目录必须是绝对路径。")
    private_dir(parent)
    directory = parent / "qiban-management"
    directory.mkdir(mode=0o700, exist_ok=True)
    return private_dir(directory)


def check_peer(conn):
    pid, uid, _gid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if pid <= 0 or uid != os.getuid():
        raise AssistantError("remote_identity", "Linux 管理连接的系统用户不匹配。")


def owner(store):
    from .desktop_management import DesktopManagement, provision_owner

    key = (store.root / "ledger.key").read_bytes()
    installation = hashlib.sha256(b"qiban-linux-management-v1\x00" + key).hexdigest()[:32]
    user = f"linux-uid:{os.getuid()}"
    provision_owner(store, installation, user)
    return DesktopManagement(store, installation, user)


class Session:
    """An SSH connection must unlock independently, while accepted jobs keep running."""

    def __init__(self, manager, folder, channel="ssh"):
        from .remote_host_files import Transfers
        from .remote_host_portable import portable_host

        self.manager = manager
        self.channel = channel
        self.files = Transfers(folder)
        self.portable = portable_host(manager)
        self.unlocked_revision = None
        self.bindings = {}
        self.aliases = {}
        self.restart_required = False
        self.login_views = {}

    def close(self):
        self.login_views.clear()
        self.portable.reset()
        self.files.close()

    def dispatch(self, message):
        # The role's own admitted work keeps its durable session across SSH
        # disconnects. Exposed room/session identifiers and preview capabilities
        # must instead expire with this management connection.
        if not isinstance(message, dict):
            return error("management_request", "管理请求格式无效。")
        args = message.get("arguments")
        external = {"session": "room_session", "token": "token", "ticket": "ticket", "challenge": "challenge"}
        if isinstance(args, dict):
            args = dict(args)
            for key in args.keys() & external.keys():
                if key == "ticket" and args[key] is None:
                    continue
                alias = (external[key], args[key])
                if not isinstance(args[key], str) or alias not in self.bindings:
                    return error("remote_session_expired", "本次连接的凭证已失效，请重新打开或预览。")
                args[key] = self.bindings[alias]
            message = {**message, "arguments": args}
        answer = self._dispatch(message)
        if answer.get("ok") is True and isinstance(answer.get("result"), dict):
            result = dict(answer["result"])
            if message.get("operation") in ("session.lock", "lock.enable", "lock.disable", "session.unlock"):
                self.bindings.clear()
                self.aliases.clear()
            for field in result.keys() & set(external.values()):
                value = result[field]
                if isinstance(value, str) and value:
                    alias = self.aliases.get((field, value))
                    if alias is None:
                        if len(self.aliases) >= 2048:
                            raise AssistantError("remote_session_full", "本次连接已达到预览上限，请重新连接。")
                        alias = secrets.token_hex(24)
                        self.aliases[field, value] = alias
                        self.bindings[field, alias] = value
                    result[field] = alias
            return {**answer, "result": result}
        return answer

    def _dispatch(self, message):
        if not isinstance(message, dict):
            return error("management_request", "管理请求格式无效。")
        if message == {"action": "status"}:
            self.manager.runtime.require_current()
            return READY
        action = message.get("action")
        if action not in ("management", "desktop-restore", "desktop-recovery", "desktop-portable", "remote-files"):
            return error("management_operation", "未知管理通道。")
        if action == "desktop-recovery":
            # A remote program can claim to have shown Windows Hello. Only a
            # real local shell owned by this Linux user can perform lock recovery.
            return error("remote_owner_required", "请在服务器使用栖伴的 Linux 账号运行 qiban-management reset-lock。")
        manager = self.manager
        op = message.get("operation")
        lock = manager._lock()
        locked = lock["enabled"] and self.unlocked_revision != lock["revision"]
        if action == "management" and op == "session.status":
            answer = manager.dispatch(message)
            if answer.get("ok"):
                answer["result"]["identity_source"] = self.channel + "-linux-peer-uid"
                if locked:
                    answer["result"].update(locked=True, room_session=None)
            return answer
        if locked and (action, op) != ("management", "session.unlock"):
            self.login_views.clear()
            return error("desktop_locked", "请先解锁栖伴管理功能。")
        if action == "management" and op in ("bridge.login_view", "bridge.login_close"):
            from time import monotonic

            from .linux_bridge.client_login_view import request_view

            manager.authority.require(manager.request(), administrator=True)
            args = message.get("arguments")
            if not isinstance(args, dict) or set(args) != {"platform"} or args["platform"] not in ("qq", "wechat"):
                return error("management_request", "请选择 QQ 或微信。")
            platform = args["platform"]
            if op == "bridge.login_close" or self.login_views.get(platform, 0) <= monotonic():
                self.login_views.pop(platform, None)
                return {"ok": True, "result": {"state": "unavailable", "message": "本次登录展示已结束。"}}
            result = request_view(platform)
            if result["state"] in ("complete", "unavailable"):
                self.login_views.pop(platform, None)
            return {"ok": True, "result": result}
        if action == "remote-files":
            if set(message) != {"action", "operation", "arguments"}:
                return error("management_request", "文件请求格式无效。")
            manager.authority.require(manager.request(), administrator=True)
            return {"ok": True, "result": self.files.command(op, message["arguments"])}
        if action == "desktop-restore":
            return manager.backups.dispatch(message)
        if action == "desktop-portable":
            answer = self.files.exchange(message, self.portable.dispatch)
            if op == "complete" and (answer.get("result", {}).get("restart_required") or
                                     answer.get("error") == "portable_switch_uncertain"):
                self.restart_required = True
            return answer
        result = self.files.exchange(message, manager.dispatch)
        if result.get("ok") and op in ("qq.client_login", "wechat.client_login"):
            from time import monotonic
            self.login_views = {op.split(".")[0]: monotonic() + 120}
        if result.get("ok") and op in ("session.unlock", "lock.enable", "lock.disable", "session.lock"):
            self.login_views.clear()
            self.unlocked_revision = None if result["result"]["locked"] else result["result"]["lock_revision"]
        return result


def handle_connection(lease, channel, manager, directory, reload_host, actions):
    conn = lease.conn
    with conn, conn.makefile("rb") as incoming, conn.makefile("wb") as outgoing:
        check_peer(conn)
        session = Session(manager, directory, channel)
        try:
            send(outgoing, READY)
            while (raw := read_frame(incoming)) is not None:
                try:
                    with actions:
                        if reload_host.is_set() or not lease.admit():
                            return
                        result = session.dispatch(json.loads(raw.decode("utf-8")))
                        if session.restart_required:
                            reload_host.set()
                except AssistantError as exc:
                    result = error(exc.code, str(exc))
                except (UnicodeError, ValueError, KeyError, TypeError, RecursionError):
                    result = error("management_request", "请求内容无效。")
                except Exception as exc:
                    # Never print submitted arguments or a DB/SSH exception that may contain credentials.
                    print(f"management operation failed ({type(exc).__name__})", file=sys.stderr, flush=True)
                    result = error("management_failed", "后台未能完成操作，请重新读取状态。")
                try:
                    send(outgoing, result)
                finally:
                    revoked = lease.finish()
                if reload_host.is_set() or revoked:
                    return
        finally:
            session.close()


@contextlib.contextmanager
def endpoint(path):
    if path.exists() or path.is_symlink():
        if not stat.S_ISSOCK(path.lstat().st_mode):
            raise AssistantError("remote_socket", "管理套接字位置被其他文件占用。")
        path.unlink()  # The per-user instance lock is already held.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(path))
        path.chmod(0o600)
        server.listen(4)
        try:
            yield server
        finally:
            path.unlink(missing_ok=True)


def listen(manager, directory, stopped):
    from .remote_host_access import ConnectionLease, TransportAccess

    access = TransportAccess(manager.store.root)
    reload_host = threading.Event()
    actions = threading.Lock()
    active = {}

    def exchange(lease, channel):
        with contextlib.suppress(OSError, ValueError, AssistantError):
            handle_connection(lease, channel, manager, directory, reload_host, actions)

    def configure_access(conn):
        with conn, conn.makefile("rb") as inp, conn.makefile("wb") as out:
            conn.settimeout(1)
            raw = inp.readline(50)
            if not raw.endswith(b"\n"):
                raise ValueError("access")
            result = access.command(raw[:-1].decode("ascii"))
            if not result["remote_enabled"] and active.get("ssh"):
                active["ssh"][0].revoke()
            send(out, {"ok": True, "result": result})

    with contextlib.ExitStack() as stack:
        servers = {stack.enter_context(endpoint(directory / name)): channel
                   for name, channel in (("host.sock", "ssh"), ("local.sock", "local"), ("access.sock", "access"))}
        try:
            while not stopped.is_set() and not reload_host.is_set():
                for server in select.select(list(servers), [], [], .4)[0]:
                    channel = servers[server]
                    conn, _ = server.accept()
                    try:
                        check_peer(conn)
                        if channel == "access":
                            configure_access(conn)
                            continue
                        denied = ("remote_disabled" if channel == "ssh" and not access.enabled else
                                  "remote_busy" if channel in active and active[channel][1].is_alive() else None)
                        if denied:
                            with conn, conn.makefile("wb") as out:
                                send(out, {"ready": False, "error": denied})
                            continue
                        lease = ConnectionLease(conn)
                        worker = threading.Thread(target=exchange, args=(lease, channel), name=f"qiban-{channel}")
                        active[channel] = lease, worker
                        worker.start()
                    except (OSError, ValueError, AssistantError):
                        conn.close()
        finally:
            for lease, _ in active.values():
                lease.revoke()
            for _, worker in active.values():
                worker.join()


def serve(root):
    from filelock import FileLock

    from .desktop_backups import finish_pending
    from .linux_bridge.host import configure
    from .linux_bridge.service import open_store

    directory = socket_dir()
    stopped = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopped.set())
    with FileLock(str(directory / "instance.lock"), timeout=0):
        store = open_store(root, initialize=True)
        with contextlib.ExitStack() as stack:
            stack.callback(store.database.close)
            # XDG_RUNTIME_DIR may differ across login managers; the database must
            # still have only one active DesktopRuntime, including during startup.
            stack.enter_context(FileLock(str(store.runtime / "management-host.lock"), timeout=0))
            stack.enter_context(FileLock(str(store.runtime / "bridge-watch.lock"), timeout=0))
            while not stopped.is_set():
                finish_pending(store)
                with contextlib.ExitStack() as lifetime:
                    manager = owner(store)
                    runtime = configure(manager, uuid4().hex)
                    for broker in (manager.codex, manager.bili, manager.qq):
                        if broker is not None and callable(getattr(broker, "close", None)):
                            lifetime.callback(broker.close)
                    lifetime.callback(runtime.close)
                    runtime.reconcile()
                    runtime.open()
                    listen(manager, directory, stopped)


def gateway(incoming, outgoing, *, local=False):
    path = socket_dir() / ("local.sock" if local else "host.sock")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.connect(str(path))
        check_peer(conn)
        with conn.makefile("rb") as replies:
            while (reply := read_frame(replies)) is not None:
                outgoing.write(reply)
                outgoing.flush()
                # A stopped remote connection is visible even to an idle client.
                if conn in select.select([conn, incoming], [], [])[0]:
                    return
                request = read_frame(incoming)
                if request is None:
                    break
                conn.sendall(request)


def reset_lock(root):
    from getpass import getpass

    from .linux_bridge.service import open_store

    if not sys.stdin.isatty():
        raise AssistantError("terminal_required", "重设应用锁需要当前 Linux 账号的交互终端。")
    store = open_store(root)
    try:
        manager = owner(store)
        password = getpass("新应用密码：")
        if password != getpass("请再输入一次："):
            raise AssistantError("password_mismatch", "两次输入的密码不一致。")
        challenge = manager.begin_recovery(password)["challenge"]
        manager.finish_recovery(challenge)
        print("应用锁已重设。")
    finally:
        store.database.close()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="qiban-management")
    parser.add_argument("--version", action="version", version=f"%(prog)s {linux_version}")
    commands = parser.add_subparsers(dest="command", required=True)
    for op in ("serve", "gateway", "local", "reset-lock"):
        commands.add_parser(op)
    commands.add_parser("access").add_argument("operation", choices=("status", "enable-ssh", "disable-ssh"))
    args = parser.parse_args(argv)
    if sys.platform != "linux":
        parser.error("需要 Linux")
    os.umask(0o077)
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "qiban/bridges"
    try:
        if args.command in ("gateway", "local"):
            gateway(sys.stdin.buffer, sys.stdout.buffer, local=args.command == "local")
        elif args.command == "access":
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(5)
                conn.connect(str(socket_dir() / "access.sock"))
                check_peer(conn)
                conn.sendall(args.operation.encode("ascii") + b"\n")
                with conn.makefile("rb") as replies:
                    answer = read_frame(replies)
                    if not answer:
                        raise ValueError("access")
                    sys.stdout.buffer.write(answer)
                    sys.stdout.buffer.flush()
        elif args.command == "reset-lock":
            reset_lock(root)
        else:
            serve(root)
    except (OSError, ValueError, AssistantError, TimeoutError) as exc:
        code = exc.code if isinstance(exc, AssistantError) else "remote_unavailable"
        if args.command in ("gateway", "local", "access"):
            send(sys.stdout.buffer, {"ready": False, "error": code})
        else:
            print(f"{code} ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
