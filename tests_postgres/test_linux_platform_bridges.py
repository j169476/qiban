from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from bili_assistant.engine import Engine
from companion_core import events
from companion_core.contracts import stable_key
from companion_core.errors import AssistantError
from companion_core.reply_authorization import ReplyAuthorizations
from companion_core.runtime import Companion
from qiban.linux_bridge import service
from qiban.linux_bridge.desktop import DesktopPort, Message, bind, routes, timeline
from tests_postgres.test_bili_governance import NOW, Platform, patch
from tests_postgres.test_bili_governance import pg_profile as pg_profile

MARK = "operator-verified-pairing-token"


def test_remote_management_pair_revoke_quota_and_model_routes(pg_store, monkeypatch):
    from qiban.desktop_management import DesktopManagement, provision_owner
    from qiban.linux_bridge.host import configure
    from tests_postgres.test_desktop_management import call

    provision_owner(pg_store, "remote-test", "linux-test-owner")
    manager = DesktopManagement(pg_store, "remote-test", "linux-test-owner")
    monkeypatch.delenv("QIBAN_PLATFORM_API_KEY", raising=False)
    monkeypatch.delenv("QIBAN_PLATFORM_MODEL", raising=False)
    runtime = configure(manager, "authorized-test")
    ui = Desktop("wechat")
    manager.linux_platforms.ui = lambda store: ui
    try:
        assert runtime.platform_model("local") is not None
        for platform in ("qq", "bilibili", "wechat"):
            assert runtime.platform_model(platform) is None and not runtime.model_ready(platform)
        pair = dict(platform="wechat", account="self", target="peer", title="own chat", witness=MARK,
                    self_chat=True, incoming_prefix="", expected=None)
        assert call(manager, "bridge.pair", pair)["ok"]
        assert "wechat" in runtime.cores
        status = call(manager, "bridge.status", {"platform": "wechat"})["result"]
        assert status["routes"][0]["enabled"] and MARK not in str(status)
        summary = call(manager, "reply_quota.summary", {"after": ""})["result"]
        assert "self" in str(summary)
        revoke = {k: pair[k] for k in ("platform", "account", "target")}
        assert call(manager, "bridge.revoke", {**revoke, "expected": "stale"})["error"] == "edit_conflict"
        assert call(manager, "bridge.revoke", {**revoke, "expected": status["routes"][0]["version"]})["ok"]
        assert not call(manager, "bridge.status", {"platform": "wechat"})["result"]["routes"][0]["enabled"]
    finally:
        runtime.close()
        manager.codex.close()


def test_linux_bili_remote_web_login_can_rebind_missing_secret(pg_store, monkeypatch):
    from bili_assistant import credentials
    from qiban.desktop_management import DesktopManagement, provision_owner
    from qiban.linux_bridge.bili_account import LinuxBili
    from tests_postgres.test_desktop_management import call

    provision_owner(pg_store, "linux-bili-test", "owner")
    manager = DesktopManagement(pg_store, "linux-bili-test", "owner")
    secret_service = {}
    monkeypatch.setattr(credentials.keyring, "get_password", lambda name, key: secret_service.get((name, key)))
    monkeypatch.setattr(credentials.keyring, "set_password", lambda name, key, val: secret_service.update({(name, key): val}))
    patch(pg_store, "manifest", account_uid="123")
    async def verify(fields):
        assert fields["sessdata"] == "synthetic-session"
        return {"uid": "123", "name": "测试角色"}
    manager.bili = LinuxBili(manager, pg_store.runtime, browser_verify=verify)
    session = {"session": manager.session_id}
    before = call(manager, "bili.status", session)["result"]
    assert before["current"]["uid"] == "123" and "重新登录" in before["message"]
    with pytest.raises(AssistantError):
        manager.bili.require_run_account([["bilibili", "123"]])
    started = call(manager, "bili.browser", session)["result"]
    saved = call(manager, "bili.browser_complete", {**session, "ticket": started["ticket"],
                 "cookies": {"sessdata": "synthetic-session", "bili_jct": "synthetic-csrf"}})
    assert saved["ok"] and saved["result"]["current"] == {"uid": "123", "name": "测试角色"}
    assert len(secret_service) == 1 and manager.bili.credential_provider("123").load().sessdata == "synthetic-session"
    assert "synthetic-session" not in str(saved) and not manager.bili.path.exists()
    assert call(manager, "bili.browser_complete", {**session, "ticket": started["ticket"],
                "cookies": {"sessdata": "synthetic-session", "bili_jct": "synthetic-csrf"}})["error"] == "bili_stale"
    manager.bili.close()


def test_linux_role_tools_report_the_paired_transport(pg_store):
    from qiban.desktop_management import DesktopManagement, provision_owner
    from qiban.desktop_role_tools import remember_directory
    from qiban.linux_bridge.management import BridgeManagement
    from tests_postgres.test_desktop_management import call

    provision_owner(pg_store, "bridge-capabilities", "test-owner")
    manager = DesktopManagement(pg_store, "bridge-capabilities", "test-owner")
    manager.linux_platforms = BridgeManagement(manager)
    capabilities = call(manager, "reminders.list", {"after": None})["result"]["capabilities"]
    assert capabilities == {"qq": {"private": False, "group": False},
                            "wechat": {"private": False, "group": False},
                            "bilibili": {"private": True, "group": False}}
    for platform in ("qq", "wechat"):
        pg_store.set_state("linux-desktop-account:" + platform, "paired-account")
        remember_directory(pg_store, platform, "paired-account", {"old-group": "Old directory"})
        scope = {"platform": platform, "account": "paired-account"}
        assert call(manager, "group_modes.list", {**scope, "after": None})["result"] == {"items": [], "next": None}
        change = {**scope, "target": "old-group", "expected": None, "listen": True, "proactive": True}
        assert call(manager, "group_modes.save", change)["error"] == "group_unknown"
        assert call(manager, "group_modes.list", {**scope, "account": "old-account", "after": None})["error"] == "edit_conflict"


class Desktop:
    def __init__(self, platform):
        self.messages = [Message("in" if platform == "qq" else "unknown", MARK)]
        self.sent = []
        self.echo = "out" if platform == "qq" else "unknown"
        self.before = lambda: None
        self.lose_ack = False

    def writer(self):
        return nullcontext()

    def is_self_title(self, platform, title):
        return title == "own chat"

    def snapshot(self, route):
        return SimpleNamespace(messages=list(self.messages))

    def send(self, route, text, last, submit):
        assert timeline(route, self.messages)[0][-1] == last
        self.before()

        def click():
            self.sent.append((route.target, text))
            self.messages.append(Message(self.echo, text))
            if self.lose_ack:
                raise AssistantError("desktop_gone", "窗口已关闭")
        submit(click)


@pytest.mark.parametrize("condition", ["return_to_A", "revoked", "ambiguous", "draft", "unknown"])
async def test_two_paired_chats_only_reselect_the_verified_author_before_send(pg_store, condition):
    class TwoChats(Desktop):
        def __init__(self):
            super().__init__("qq")
            self.current = "a"
            self.opened = []
            self.refusal = None
            self.history = {key: [Message("in", MARK + key)] for key in ("a", "b")}

        def snapshot(self, route):
            if self.current != route.target:
                raise AssistantError("bridge_chat_not_identified", "目标私聊未打开")
            self.messages = self.history[route.target]
            return super().snapshot(route)

        def open_route(self, route):
            if self.current != route.target:
                if self.refusal:
                    raise AssistantError(self.refusal, "当前无法安全选择会话")
                self.current = route.target
                self.opened.append(self.current)
            return self.snapshot(route)

    ui = TwoChats()
    for key in ("a", "b"):
        bind(pg_store, ui, "qq", "desk", key, "好友"+key, MARK+key)
    pg_store.set_state("linux-desktop-account:qq", "desk")
    core = service.runtime(pg_store, "qq", ui=ui)
    core.start()
    ui.history["a"].append(Message("in", "A 的来信"))
    await service.poll(core)
    event, = await core.poll(receive=False)
    assert event.actor.user_id == "a" and ui.current == "b"
    ui.opened.clear()
    a = next(r for r in routes(pg_store, "qq", "desk") if r.target == "a")
    if condition == "revoked":
        auth = ReplyAuthorizations(pg_store)
        auth.update(a.scope, expected_version=auth.record(a.scope)["version"], enabled=False, actor="owner")
    if condition == "ambiguous":
        ui.refusal = "bridge_ambiguous_chat"
    if condition == "draft":
        ui.refusal = "desktop_existing_draft"
    ui.lose_ack = condition == "unknown"
    if condition == "revoked":
        with pytest.raises(AssistantError):
            await service.reply(core, event.id, "只发给 A")
        assert not ui.opened and not ui.sent
        return
    outcome = await service.reply(core, event.id, "只发给 A")
    if ui.refusal:
        assert outcome["status"] == "cancelled" and not ui.sent and not ui.opened
        return
    assert ui.opened == ["a"] and ui.sent == [("a", "只发给 A")]
    if condition == "unknown":
        assert outcome["status"] == "uncertain"
        ui.current = "b"
        assert (await service.reply(core, event.id, "再试一次", retry_unsent=True))["duplicate"]
        assert ui.opened == ["a"] and len(ui.sent) == 1
    else:
        assert outcome["status"] == "succeeded"


def setup(store, platform="qq", *, private=False, admit=False):
    ui = Desktop(platform)
    bind(store, ui, platform, "desk", "peer", "paired friend" if private else "own chat", MARK,
         self_chat=not private, incoming_prefix="桥：" if private else "", admit_witness=admit)
    store.set_state("linux-desktop-account:" + platform, "desk")
    core = service.runtime(store, platform, ui=ui)
    core.start()
    return core, ui


@pytest.mark.parametrize("platform", ["qq", "wechat"])
async def test_duplicate_text_and_reopen_do_not_reply_to_own_echo(pg_store, platform):
    core, ui = setup(pg_store, platform)
    direction = ui.messages[0].direction
    ui.messages.extend([Message(direction, "同一句"), Message(direction, "同一句")])
    await service.poll(core)
    port = core.platforms.all()[0]
    pos = pg_store.state(stable_key("cursor", platform, "desk"))
    seen = await core.poll(receive=False)
    assert len(seen) == 2 and seen[0].id != seen[1].id
    # Replay the checkpoint prior to persistence: stable occurrence time and event body.
    replay, _ = await port.receive({})
    assert {e.id:events.get(pg_store, e.id)["event"]["occurred_at"] for e in replay} == {
        e.id:e.occurred_at for e in seen}
    assert (await port.receive(pos))[0] == []
    answer = await service.reply(core, seen[0].id, "收到了。")
    assert answer["status"] == "succeeded" and answer["receipt"]["confirmation"] == "client_history"
    core.stop()
    again = service.runtime(pg_store, platform, ui=ui)
    again.start()
    assert (await service.reply(again, seen[0].id, "不应重发"))["id"] == answer["id"]
    await service.poll(again)
    with pg_store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM core_events").fetchone()[0] == 2
        assert db.execute("SELECT COUNT(*) FROM core_actions").fetchone()[0] == 1
    assert ui.sent == [("peer", "收到了。")]


async def test_unconfirmed_and_revoked_before_submit(pg_store):
    core, ui = setup(pg_store, "wechat", admit=True)
    route = routes(pg_store,"wechat","desk")[0]
    eid = stable_key("event","wechat","desk",route.witness_id)
    ui.lose_ack = True
    outcome = await service.reply(core, eid, "只有一次")
    assert outcome["status"] == "uncertain"
    assert (await service.reply(core, eid, "再试", retry_unsent=True))["duplicate"] and len(ui.sent) == 1
    await service.poll(core)
    assert not pg_store.state(route.pending)
    ui.lose_ack = False
    ui.messages.append(Message("unknown","下一件事"))
    await service.poll(core)
    pending = await core.poll(receive=False)
    other = next(e for e in pending if e.text == "下一件事")
    auth = ReplyAuthorizations(pg_store)
    ui.before = lambda: auth.update(route.scope, enabled=False, expected_version=auth.record(route.scope)["version"],
                                    actor="operator")
    assert (await service.reply(core, other.id, "不能发出"))["status"] == "cancelled"
    assert len(ui.sent) == 1


async def test_operator_can_retry_a_proven_pre_submit_failure_once(pg_store):
    core, ui = setup(pg_store, "qq", admit=True)
    route = routes(pg_store, "qq", "desk")[0]
    eid = stable_key("event", "qq", "desk", route.witness_id)

    def failed_editor():
        raise RuntimeError("local editor did not accept the draft")

    ui.before = failed_editor
    original = await service.reply(core, eid, "测试")
    assert original["status"] == "cancelled" and not ui.sent
    ui.before = lambda: None
    assert (await service.reply(core, eid, "测试"))["id"] == original["id"]
    retried = await service.reply(core, eid, "测试", retry_unsent=True)
    assert retried["status"] == "succeeded" and retried["id"] != original["id"]
    assert (await service.reply(core, eid, "再试", retry_unsent=True))["id"] == retried["id"]
    assert ui.sent == [("peer", "测试")]


async def test_unattributed_private_text_and_ambiguous_history_are_not_ingested(pg_store):
    core, ui = setup(pg_store, "wechat", private=True)
    port = core.platforms.all()[0]
    ui.messages += [Message("unknown","另一台设备输入的文字"),Message("unknown","桥：给你的话")]
    incoming, pos = await port.receive({})
    assert [e.text for e in incoming] == ["桥：给你的话"]
    ui.messages += [Message("unknown", MARK), Message("unknown","桥：在别处")]
    assert await port.receive(pos) == ([], pos)
    ui.messages[:] = [Message("unknown",MARK),Message("unknown","桥：被修改的历史")]
    assert await port.receive(pos) == ([], pos)
    assert isinstance(port, DesktopPort)


async def test_excluded_desktop_history_is_not_given_a_fresh_timestamp_after_lift(pg_store):
    import time

    from companion_core.reply_exclusion import ReplyExclusions

    core, ui = setup(pg_store)
    port, = core.platforms.all()
    route, = routes(pg_store, "qq", "desk")
    # Native timestamps have conservative whole-second exclusion boundaries.
    # The first genuinely new message below is read after that boundary.
    auth = ReplyExclusions(pg_store, clock=lambda: time.time() - 5)
    _, position = await port.receive({})
    denied = auth.update(route.scope, excluded=True, expected_version=None, actor="operator")
    ui.messages.append(Message("in", "暂停期间收到"))
    assert await port.receive(position) == ([], position)
    auth.update(route.scope, excluded=False, expected_version=denied["version"], actor="operator")
    batch, resumed = await port.receive(position)
    assert not batch
    ui.messages.append(Message("in", "恢复后的一条新来信"))
    batch, _ = await port.receive(resumed)
    assert [event.text for event in batch] == ["恢复后的一条新来信"]
    port.validate_event(batch[0])


@pytest.mark.parametrize(("index","kind"), [(0,"dm_reply"),(-1,"reply")])
async def test_shared_bili_port_grounds_private_and_nested_reply(pg_store, index, kind):
    patch(pg_store,"manifest", account_uid="123")
    patch(pg_store,"policy", min_action_interval_seconds=0)
    wire, host = Platform(), service.LocalOwner()
    wire.incoming = [wire.incoming[index]]

    async def credentials(uid):
        assert uid == "123"
    wire.maintain_credentials = credentials
    port = service.ReplyBilibiliPort(Engine(pg_store, host, wire), account="123")
    core = Companion(pg_store,None,host,[port],clock=lambda:NOW,run_key="linux-bridge-run:bilibili")
    core.start()
    assert [cap.name for cap in port.capabilities()] == ["message.reply"]
    await service.poll(core)
    await service.poll(core)
    batch = await core.poll(receive=False)
    assert len(batch) == 1
    outcome = await service.reply(core, batch[0].id, "收到")
    assert outcome["status"] == "succeeded"
    assert (await service.reply(core, batch[0].id, "第二份"))["duplicate"]
    assert [k for k,_ in wire.sent] == [kind]
    grounded = wire.sent[0][1]["_event"]
    assert grounded["uid"] == wire.incoming[0]["uid"]
    if kind == "reply":
        assert (grounded["root"], grounded["parent"]) == ("200", "200")
