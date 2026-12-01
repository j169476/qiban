"""Operator-owned Linux bridge runtime. Polling and manual replies require no model."""
import asyncio
import os
import secrets
import stat
from pathlib import Path

from filelock import FileLock

from bili_assistant.connector import BilibiliConnector
from companion_core import events
from companion_core.contracts import Event
from companion_core.errors import AssistantError
from companion_core.postgres import PostgresStore
from companion_core.reply_authorization import ReplyAuthorizations
from companion_core.runtime import Companion

from .desktop import DesktopPort, desktop_ui, routes

PLATFORMS = ("qq", "wechat", "bilibili")


def open_store(root, *, initialize=False):
    from qiban.remote_host_profile import linux_profile

    root = Path(root).expanduser().absolute()
    if initialize:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not root.is_dir() or root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise AssistantError("bridge_directory", "桥接资料目录必须属于当前用户，权限为 0700")
    key = root / "ledger.key"
    options = {"dbname":os.environ.get("PGDATABASE") or "qiban_bridges", "application_name":"qiban-bridges"}
    if initialize and not key.exists():
        import psycopg

        with psycopg.connect(**options) as db:
            if db.execute("SELECT to_regclass('schema_migrations')").fetchone()[0]:
                raise AssistantError("bridge_key_missing", "数据库已存在，请提供原资料目录与密钥")
        fd = os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(secrets.token_bytes(32))
            stream.flush()
            os.fsync(stream.fileno())
    if not key.exists() or key.is_symlink():
        raise AssistantError("bridge_not_initialized", "请先初始化独立桥接数据库")
    info = key.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size != 32:
        raise AssistantError("bridge_key_permissions", "请核对桥接密钥文件")
    store = PostgresStore(root, options, key.read_bytes(), linux_profile())
    if initialize:
        store.migrate()
        if not store.initialize()["ok"]:
            raise AssistantError("bridge_invalid_store", "桥接资料未通过校验")
    return store


class ReplyBilibiliPort(BilibiliConnector):
    """Keep the shared inbox, target derivation, limits, execution and platform receipts."""

    def capabilities(self):
        return [c for c in super().capabilities() if c.name == "message.reply"]

    def validate_event(self, event):
        kind = event.metadata.get("kind")
        preferences = self.engine.store.read("preferences")["data"]
        if ((event.account, event.platform) != (self.account, self.platform)
                or (kind, event.visibility) not in (("reply","public"), ("dm_reply","private"))
                or event.actor.user_id in [self.account, *preferences["blocked_uids"]]
                or not self.engine.store.read("policy")["data"]["actions"][kind]["enabled"]
                or any(t.casefold() in event.text.casefold() for t in preferences["blocked_topics"] if t)):
            raise AssistantError("reply_not_authorized", "原来信不在当前 B 站回复范围内")

    guard_reply_commit = validate_event

    async def receive(self, cursor):
        await self.engine.adapter.maintain_credentials(self.account)
        return await super().receive(cursor)

    def workflow(self, core):
        # Use the unified inbox/conversation workflow even when attached to a model host.
        from companion_core.orchestration import Flow, Stage, Workflow
        from companion_core.reply_batch import handle_batch

        async def incoming(_):
            batch = await core.poll()
            allowed = []
            for event in batch:
                try:
                    self.validate_event(event)
                except AssistantError:
                    from companion_core import delivery
                    delivery.finish(core, event, events.get(core.store, event.id)["version"], core.guard(), "ineligible")
                    continue
                allowed.append(event)
            if allowed:
                await handle_batch(core, allowed[:core.store.read("policy")["data"]["items_per_cycle"]])
            return Flow.STOP

        return Workflow(self.platform, self.account, (Stage("role_inbox", incoming, 0, "prepare"),))


class LocalOwner:
    def identity(self):
        return "linux-bridge-operator"

    def require_active(self, thread_id=None):
        if thread_id is not None and thread_id != self.identity():
            raise AssistantError("not_owner", "当前进程不属于该桥接运行")


def adapter(store, platform, *, ui=None, ui_factory=desktop_ui, client_control=None):
    if platform == "bilibili":
        from bili_assistant.bilibili import Bilibili
        from bili_assistant.engine import Engine
        uid = store.read("manifest")["data"]["account_uid"]
        if not uid:
            raise AssistantError("login_required", "请为长期运行的桥接器登录 B 站账号")
        return ReplyBilibiliPort(Engine(store, None, Bilibili(store)), account=uid)
    account = store.state("linux-desktop-account:" + platform)
    if not account:
        raise AssistantError("bridge_unpaired", "尚未配对该客户端的会话")
    return DesktopPort(store, ui, platform, account, ui_factory=ui_factory, client_control=client_control)


def runtime(store, platform, *, ui=None, client_control=None):
    port = adapter(store, platform, ui=ui, client_control=client_control)
    return Companion(store, None, LocalOwner(), [port], run_key="linux-bridge-run:" + platform)


def status(store, platform):
    run = store.state("linux-bridge-run:" + platform, {})
    result = {"platform":platform, "state":run.get("status", "paused"),
              "last_poll":store.state("linux-bridge-poll:" + platform)}
    if platform == "bilibili":
        result["bound"] = bool(store.read("manifest")["data"]["account_uid"])
    else:
        account = store.state("linux-desktop-account:" + platform)
        result["routes"] = [{"target":r.target, "enabled":ReplyAuthorizations(store).record(r.scope)["enabled"],
                             "view":store.state("linux-desktop-health:" + r.binding, "not_sampled"),
                             "awaiting_echo":bool(store.state(r.pending))}
                            for r in routes(store, platform, account)] if account else []
    return result


async def poll(core):
    port = core.platforms.all()[0]
    with FileLock(str(core.store.runtime / ("bridge-poll-" + port.platform + ".lock")), timeout=2):
        run = core.guard()
        await core._poll_adapter(port, run)
    return {"platform":port.platform, "state":"sampled"}


async def watch(store, interval, stop, notify):
    from datetime import datetime, timezone

    async def worker(platform):
        core, generation, failures = None, None, 0
        while not stop.is_set():
            run = store.state("linux-bridge-run:" + platform, {})
            if run.get("status") == "active":
                try:
                    if generation != run["generation"]:
                        core = runtime(store, platform)
                        generation = run["generation"]
                    await poll(core)
                    state, failures = "sampled", 0
                except Exception as exc:
                    state = exc.code if isinstance(exc, AssistantError) else type(exc).__name__
                    failures = min(failures + 1, 4)
                report = {"state":state, "at":datetime.now(timezone.utc).isoformat()}
                store.set_state("linux-bridge-poll:" + platform, report)
                notify({"platform":platform, **report})
            else:
                core, generation, failures = None, None, 0
            try:
                await asyncio.wait_for(stop.wait(), min(600, interval * 2**failures))
            except TimeoutError:
                pass
    await asyncio.gather(*(worker(platform) for platform in PLATFORMS))


async def reply(core, event_id, text, *, retry_unsent=False):
    stored = events.get(core.store, event_id)
    event = Event.from_dict(stored["event"])
    port = core.platforms.all()[0]
    if (event.platform, event.account) != (port.platform, port.account):
        raise AssistantError("connector_scope", "回复目标与所选桥接账号不符")

    def check():
        if events.versions(core.store, [event_id])[event_id] != stored["version"]:
            raise AssistantError("context_changed", "原来信已修改或删除")
        if hasattr(port, "validate_event"):
            port.validate_event(event)

    check()
    return await core.dispatch(event, {"capability":"message.reply", "arguments":{"text":text}},
                               context_guard=check, retry_unsent=retry_unsent,
                               operator_retry_cancelled=retry_unsent and isinstance(port, DesktopPort))
