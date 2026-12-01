"""Production platform and model assembly for the per-user Linux management daemon."""
import asyncio
import os
from threading import Lock
from urllib.parse import urlsplit

from companion_core.errors import AssistantError
from companion_core.observability import current_stage, measure
from qiban.desktop_model import DesktopModel, ModelAccess
from qiban.desktop_runtime import DesktopRuntime
from qiban.desktop_siwc_accounts import DesktopSiwcAccounts


class BiliAccount:
    """Keep the login broker and credential libraries out of an unused daemon."""

    def __init__(self, manager):
        self.manager = manager
        self.broker = None
        self._init_lock = Lock()

    def __getattr__(self, name):
        with self._init_lock:
            if self.broker is None:
                from .bili_account import LinuxBili
                self.broker = LinuxBili(self.manager, self.manager.store.runtime)
            return getattr(self.broker, name)

    def close(self):
        with self._init_lock:
            if self.broker is not None:
                self.broker.close()


class LinuxAccounts(DesktopSiwcAccounts):
    def status(self):
        return {**super().status(), "credential_store": "encrypted_database_linux_key"}

    def complete_login(self, path):
        # The callback is bound to the very same nonce, state, PKCE verifier and
        # single-use slot as the official loopback listener. No arbitrary URL is fetched.
        with self.lock:
            self.open_login()
            consumer = getattr(self, "_pending_callback", None)
            try:
                if (not callable(consumer) or not isinstance(path, str) or len(path) > 16000
                        or not path.isascii() or not path.startswith("/auth/callback?")
                        or any(ord(ch) < 33 or ord(ch) > 126 for ch in path)):
                    raise ValueError()
                parsed = urlsplit(path)
                if parsed.path != "/auth/callback" or parsed.fragment:
                    raise ValueError()
                consumer(path)
            except (ValueError, TypeError):
                raise AssistantError("model_login_callback", "授权回调已失效或不属于当前登录。") from None
            return {"received": True}


class ProjectModel:
    """Explicit, separately billed API project for third-party platform events."""
    supported_native = frozenset({"web"})

    def __init__(self, token, model, effort=None, *, transport=None):
        self.access = ModelAccess("linux-api-project", token)
        self.model = model
        self.effort = effort
        self.transport = transport
        self.capacity = asyncio.Semaphore(1)

    async def generate_role(self, *args, **kwargs):
        return await self.generate(*args, **kwargs)

    async def generate(self, instructions, context, output_schema, images=(), *, native=None,
                       store, policy, guard, phase=lambda value: None):
        from companion_codex.plan_web import generate

        if native is not None and native not in self.supported_native:
            raise AssistantError("model_capability_unavailable", "此模型入口未配置所选工具。")
        async with self.capacity:
            with measure(store, current_stage(), kind="model") as observation:
                return await generate(instructions, context, output_schema, images, policy=policy,
                                      guard=guard, phase=phase, observation=observation,
                                      access=self.access, model=self.model, reasoning_effort=self.effort,
                                      transport=self.transport, web=native == "web")


class OwnerModel(DesktopModel):
    """Explicit owner tasks and room replies use Responses on the Linux host."""
    async def generate(self, *args, **options):
        return await super().generate(*args, **{**options, "role_request": True})


class LinuxRuntime(DesktopRuntime):
    def __init__(self, *args, external_model=None, **kwargs):
        self.external_model = external_model
        super().__init__(*args, **kwargs)

    def platform_model(self, platform):
        # Remote room input is authored by the SSH-authenticated owner. QQ, WeChat
        # and Bilibili never gain access to their owner's subscription via selection.
        return self.model if platform in (None, "local") else self.external_model

    def uses_subscription(self, platform):
        return platform in (None, "local")

    def model_ready(self, platform=None):
        if platform in (None, "local"):
            return super().model_ready(platform)
        return self.platform_model(platform) is not None

    def control(self, request, platform, action):
        result = super().control(request, platform, action)
        if platform in ("qq", "wechat") and platform in self.cores and action == "stop":
            # Commit role stop and close admission even if the user service
            # manager cannot currently stop the official client. Stop is retryable.
            self.management.linux_platforms.set_client_enabled(platform, False)
        return result


def configure(management, application_session):
    from .management import BridgeManagement

    store = management.store
    management.codex = LinuxAccounts(store.root / "siwc-account", store)
    management.bili = BiliAccount(management)
    management.linux_platforms = BridgeManagement(management)
    adapters = [management.room]
    for platform in ("wechat", "qq"):
        if store.state("linux-desktop-account:" + platform):
            adapters.append(management.linux_platforms.adapter(platform))
    if store.read("manifest")["data"]["account_uid"]:
        from qiban.desktop_bili_connector import adapter as bili_adapter

        try:
            bound = bili_adapter(management.bili)
        except AssistantError as exc:
            # A locked/unavailable keyring must leave the rest of the workspace accessible.
            management.notifications.record(exc.code, application_session, "bilibili")
        else:
            if bound is not None:
                adapters.append(bound)
    token = os.environ.get("QIBAN_PLATFORM_API_KEY")
    model = os.environ.get("QIBAN_PLATFORM_MODEL")
    external = ProjectModel(token, model, os.environ.get("QIBAN_PLATFORM_EFFORT") or None) if token and model else None
    return LinuxRuntime(management, application_session, model=OwnerModel(management.codex),
                        external_model=external, adapters=tuple(adapters))
