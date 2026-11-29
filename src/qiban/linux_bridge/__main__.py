"""Run with python -m qiban.linux_bridge, or the qiban-bridges console script."""
import argparse
import asyncio
import json
import os
import signal
import sys
from getpass import getpass
from pathlib import Path

from filelock import FileLock

from companion_core.contracts import Event
from companion_core.errors import AssistantError
from companion_core.reply_authorization import ReplyAuthorizations
from qiban.linux_bridge import __version__

from . import service
from .desktop import bind, routes


def arguments(argv):
    parser = argparse.ArgumentParser(prog="qiban-bridges", description="栖伴 Linux 本机桥接管理")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    default = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "qiban/bridges"
    parser.add_argument("--state-dir", default=default)
    subs = parser.add_subparsers(dest="op", required=True)
    for op in ("init", "status"):
        subs.add_parser(op)
    watch = subs.add_parser("watch")
    watch.add_argument("--interval", type=int, default=20, choices=range(5, 601), metavar="5..600")
    login = subs.add_parser("login")
    login.add_argument("platform", choices=["bilibili"])
    login.add_argument("--method", choices=["qr", "sms"], default="qr")
    pair = subs.add_parser("pair")
    pair.add_argument("platform", choices=["qq", "wechat"])
    pair.add_argument("--account", required=True)
    pair.add_argument("--target", required=True)
    pair.add_argument("--title", required=True)
    pair.add_argument("--self-chat", action="store_true")
    pair.add_argument("--incoming-prefix", default="")
    pair.add_argument("--witness-stdin", action="store_true")
    pair.add_argument("--admit-witness", action="store_true", help="也将已核对的这一条原话作为入站")
    revoke = subs.add_parser("revoke")
    revoke.add_argument("platform", choices=["qq", "wechat"])
    revoke.add_argument("target")
    for op in ("start", "stop", "poll", "inbox", "reply"):
        cmd = subs.add_parser(op)
        cmd.add_argument("platform", choices=service.PLATFORMS)
        if op == "inbox":
            cmd.add_argument("--show-text", action="store_true")
        if op == "reply":
            cmd.add_argument("event")
            cmd.add_argument("--retry-unsent", action="store_true", help="仅重试已确认在提交前取消的动作")
    return parser.parse_args(argv)


def output(data):
    print(json.dumps(data, ensure_ascii=False), flush=True)


async def operate(args, store):
    op = args.op
    if op == "init":
        return {"initialized":True, "backend":store.backend}
    if op == "status":
        return {p:service.status(store, p) for p in service.PLATFORMS}
    if op == "login":
        if args.method == "sms":
            from .login import sms
            return await sms(store)
        from bili_assistant.credentials import login
        return await login(store)
    if op == "pair":
        from .desktop import desktop_ui
        ui = desktop_ui(store)
        witness = sys.stdin.readline().rstrip("\r\n") if args.witness_stdin else getpass("已从对端核实的唯一配对消息 ")
        key = "linux-desktop-account:" + args.platform
        with store.lock:
            if store.state(key) not in (None, args.account):
                raise AssistantError("account_changed", "该平台已有配对账号，请为另一账号使用独立资料库")
            sid = bind(store, ui, args.platform, args.account, args.target, args.title, witness,
                       self_chat=args.self_chat, incoming_prefix=args.incoming_prefix, admit_witness=args.admit_witness)
            store.set_state(key, args.account)
        return {"paired":sid}
    if op == "revoke":
        account = store.state("linux-desktop-account:" + args.platform)
        route = next((r for r in routes(store, args.platform, account) if r.target == args.target), None)
        if not route:
            raise AssistantError("unknown_route", "该目标尚未配对")
        auth = ReplyAuthorizations(store)
        previous = auth.record(route.scope)
        auth.update(route.scope, enabled=False, expected_version=previous["version"], actor="linux-operator")
        return {"enabled":False}
    if op == "watch":
        stop = asyncio.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        with FileLock(str(store.runtime / "bridge-watch.lock"), timeout=0):
            await service.watch(store, args.interval, stop, output)
        return {"watching":False}
    if op == "stop":
        # Stopping must also work after logout or loss of the desktop session.
        from companion_core.runtime import Companion
        ports = [service.adapter(store, args.platform)] if (
            args.platform == "bilibili" and store.read("manifest")["data"]["account_uid"]) else []
        core = Companion(store, None, service.LocalOwner(), ports, run_key="linux-bridge-run:" + args.platform)
        result = core.stop("operator_stop")
        if args.platform in ("qq", "wechat"):
            from .managed_clients import set_enabled
            set_enabled(args.platform, False)
        return result
    if op == "start":
        if args.platform in ("qq", "wechat"):
            from .managed_clients import set_enabled
            core = service.runtime(store, args.platform, client_control=set_enabled)
        else:
            core = service.runtime(store, args.platform)
        return core.start()
    core = service.runtime(store, args.platform)
    if op == "poll":
        return await service.poll(core)
    if op == "reply":
        text = sys.stdin.read(1002).removesuffix("\n") if not sys.stdin.isatty() else input("回复原文 ")
        outcome = await service.reply(core, args.event, text, retry_unsent=args.retry_unsent)
        return {"id":outcome["id"], "status":outcome["status"], "receipt":outcome.get("receipt", {}),
                "error":outcome.get("error", "")}
    port = core.platforms.all()[0]
    with store.db() as db:
        rows = db.execute("SELECT body FROM core_events WHERE platform=? AND account=? AND deleted=0 "
                          "ORDER BY occurred::timestamptz DESC,id DESC LIMIT 30", (port.platform, port.account))
        listed = []
        for row in rows:
            event = Event.from_dict(store.ledger_decode("core_events.body", row[0]))
            if hasattr(port, "validate_event"):
                try:
                    port.validate_event(event)
                except AssistantError:
                    continue
            item = {"event":event.id, "received":event.occurred_at, "audience":event.visibility}
            if args.show_text:
                item["text"] = event.text
            listed.append(item)
        return listed


def main(argv=None):
    args = arguments(argv)
    if sys.platform != "linux":
        output({"error":"Linux 桥接管理需要在 Linux 运行"})
        return 2
    os.umask(0o077)
    store = None
    try:
        store = service.open_store(args.state_dir, initialize=args.op == "init")
        output(asyncio.run(operate(args, store)))
        return 0
    except AssistantError as exc:
        output(exc.as_dict())
    except Exception as exc:
        # Upstream exceptions sometimes contain request headers or message text.
        output({"error":type(exc).__name__})
    finally:
        if store is not None:
            store.database.close()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
