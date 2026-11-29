"""Authenticated remote controls for the logged-in Linux user's desktop bridges."""
from companion_core.errors import AssistantError
from companion_core.reply_authorization import ReplyAuthorizations

from . import service
from .desktop import bind, desktop_ui, routes


class BridgeManagement:
    fields = {
        "linux.model_callback": {"path"},
        "bridge.status": {"platform"},
        "bridge.pair": {"platform", "account", "target", "title", "witness", "self_chat", "incoming_prefix", "expected"},
        "bridge.revoke": {"platform", "account", "target", "expected"},
        "wechat.client_login": set(),
        "qq.client_login": set(),
    }

    def __init__(self, manager, *, ui=desktop_ui):
        self.manager = manager
        self.store = manager.store
        self.ui = ui

    def refresh(self, platform):
        runtime = self.manager.runtime
        if runtime and platform not in runtime.cores:
            runtime.configure_platform(platform, self.adapter(platform))

    @staticmethod
    def set_client_enabled(platform, enabled):
        from .managed_clients import set_enabled
        return set_enabled(platform, enabled)

    def adapter(self, platform):
        return service.adapter(self.store, platform, ui_factory=self.ui,
                               client_control=self.set_client_enabled)

    def accounts(self, db=None):
        result = []
        for platform in ("qq", "wechat"):
            account = self.store.state("linux-desktop-account:" + platform, db=db)
            if account:
                paired = routes(self.store, platform, account, db=db)
                result.append({"platform": platform, "account": account, "account_identity": account,
                               "label": account, "selected": True, "names": {r.target: r.title for r in paired},
                               "targets": {r.target: "private" for r in paired}})
        return result

    def status(self, platform):
        account = self.store.state("linux-desktop-account:" + platform)
        auth = ReplyAuthorizations(self.store)
        paired = []
        for route in routes(self.store, platform, account) if account else ():
            record = auth.record(route.scope)
            paired.append({"target": route.target, "title": route.title, "self_chat": route.self_chat,
                           "enabled": record["enabled"], "version": record["version"],
                           "view": self.store.state("linux-desktop-health:" + route.binding, "not_sampled")})
        return {"platform": platform, "account": account, "routes": paired,
                "running": self.store.state("core-run:" + platform, {}).get("status") == "active",
                "model_ready": self.manager.runtime.model_ready(platform)}

    def operation(self, op, args):
        if op == "linux.model_callback":
            return self.manager.codex.complete_login(args["path"])
        platform = args.get("platform", op.split(".")[0])
        if platform not in ("qq", "wechat"):
            raise AssistantError("management_request", "请选择 QQ 或微信。")
        if op.endswith(".client_login"):
            from .managed_clients import start_client
            start_client(platform)
            return {"opened": True}
        if op == "bridge.status":
            return self.status(platform)
        for name in ("account", "target"):
            value = args[name]
            if not isinstance(value, str) or not value.strip() or len(value) > 128 or any(ord(c) < 32 for c in value):
                raise AssistantError("management_request", "账号和目标标识必须是有效的单行文本。")
        key = "linux-desktop-account:" + platform
        account = self.store.state(key)
        if account and account != args["account"]:
            raise AssistantError("account_changed", "平台登录账号与已配对账号不同。")
        route = next((r for r in routes(self.store, platform, account) if r.target == args["target"]), None)
        auth = ReplyAuthorizations(self.store)
        previous = auth.record(route.scope) if route else None
        if args["expected"] != (previous["version"] if previous else None):
            raise AssistantError("edit_conflict", "会话配对已更新，请刷新。")
        if op == "bridge.revoke":
            if not route:
                raise AssistantError("unknown_route", "没有此会话的配对。")
            auth.update(route.scope, enabled=False, expected_version=args["expected"], actor=self.manager.actor.key)
        else:
            if self.store.state("core-run:" + platform, {}).get("status") == "active":
                raise AssistantError("platform_stop_required", "请先停止该平台，再更改配对。")
            if (type(args["self_chat"]) is not bool or
                    any(not isinstance(args[name], str) for name in ("title", "witness", "incoming_prefix"))):
                raise AssistantError("management_request", "会话配对参数无效。")
            ui = self.ui(self.store)
            with ui.writer():
                bind(self.store, ui, platform, args["account"], args["target"], args["title"],
                     args["witness"], self_chat=args["self_chat"], incoming_prefix=args["incoming_prefix"])
            self.store.set_state(key, args["account"])
        return {"target": args["target"], "enabled": op == "bridge.pair"}
