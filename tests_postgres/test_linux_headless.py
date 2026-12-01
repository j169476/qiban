"""Native clients follow actual run permission; paired but idle routes remain headless."""
from types import SimpleNamespace

from companion_core.errors import AssistantError
from qiban.desktop_management import DesktopManagement, provision_owner
from qiban.linux_bridge import managed_clients
from qiban.linux_bridge.__main__ import operate
from qiban.linux_bridge.host import configure
from tests_postgres.test_bili_governance import pg_profile as pg_profile
from tests_postgres.test_desktop_management import call


def test_owner_start_stop_with_stopped_paired_bridges(pg_store, monkeypatch):
    calls = []
    for platform in ("qq", "wechat"):
        pg_store.set_state("linux-desktop-account:" + platform, "only-a-test")
    monkeypatch.setattr(managed_clients, "set_enabled", lambda platform, enabled: calls.append((platform, enabled)))
    monkeypatch.delenv("QIBAN_PLATFORM_API_KEY", raising=False)
    monkeypatch.delenv("QIBAN_PLATFORM_MODEL", raising=False)
    provision_owner(pg_store, "headless", "test-administrator")
    manager = DesktopManagement(pg_store, "headless", "test-administrator")
    runtime = configure(manager, "simulated-login")
    try:
        runtime.reconcile()
        for platform in ("qq", "wechat"):
            port = runtime.cores[platform].platforms.all()[0]
            assert "ui" not in vars(port)
            assert not call(manager, "bridge.status", {"platform": platform})["result"]["running"]
            assert call(manager, "runtime.control", {"platform": platform, "action": "start"})["error"] == "model_unavailable"
        assert not calls and manager.bili.broker is None
        runtime.external_model = object()
        def control(action):
            return call(manager, "runtime.control", {"platform": "qq", "action": action})
        assert control("start")["ok"] and calls == [("qq", True)]
        assert control("stop")["ok"] and calls == [("qq", True), ("qq", False)]
        assert not manager.linux_platforms.status("qq")["running"]
        def unavailable(*_):
            raise AssistantError("client_service", "synthetic service manager unavailable")
        monkeypatch.setattr(managed_clients, "set_enabled", unavailable)
        assert control("start")["error"] == "client_service"
        assert not manager.linux_platforms.status("qq")["running"]
        assert manager.bili.broker is None
    finally:
        runtime.close()
        manager.codex.close()
        manager.bili.close()


async def test_terminal_start_stop_uses_same_client_controller(pg_store, monkeypatch):
    calls = []
    pg_store.set_state("linux-desktop-account:wechat", "only-a-test")
    monkeypatch.setattr(managed_clients, "set_enabled", lambda platform, enabled: calls.append((platform, enabled)))
    await operate(SimpleNamespace(op="start", platform="wechat"), pg_store)
    await operate(SimpleNamespace(op="stop", platform="wechat"), pg_store)
    assert calls == [("wechat", True), ("wechat", False)]
    assert pg_store.state("linux-bridge-run:wechat")["status"] == "paused"


def test_empty_history_never_loads_an_encoder_and_nonempty_history_keeps_fallback(monkeypatch):
    from companion_core import hybrid_history

    attempts = []
    def unavailable(path):
        attempts.append(path)
        raise OSError("unit fixture")
    monkeypatch.setattr(hybrid_history, "shared_encoder", unavailable)
    rank = hybrid_history.HybridHistory.configured()
    assert rank([], "南桥") == {} and not attempts
    rows = [{"kind": "conversation_turns", "version": "1", "data": {"id": "one", "content": "碰头在南桥"}}]
    assert rank(rows, "南桥") and rank(rows, "南桥")
    assert len(attempts) == 1
