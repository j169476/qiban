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
