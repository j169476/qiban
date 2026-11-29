"""Private desktop text routes paired by an operator in the logged-in Linux desktop."""
import hashlib
import secrets
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import cached_property

from filelock import Timeout

from companion_core import events
from companion_core.contracts import ActionResult, ActorRef, Capability, Event, stable_key
from companion_core.errors import AssistantError
from companion_core.reply_authorization import ReplyAuthorizations, ReplyScope, ReplyTarget
from companion_core.reply_exclusion import ReplyExclusions, accepts
from companion_core.reply_policy import Participation
from companion_core.schema import obj


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Message:
    direction: str
    text: str


@dataclass(frozen=True)
class Route:
    platform: str
    account: str
    target: str
    title: str
    witness: str  # Digest of a single operator-verified message in this exact conversation.
    binding: str
    self_chat: bool = False
    incoming_prefix: str = ""

    @property
    def scope(self):
        return ReplyScope(self.platform, self.account, "private", self.target)

    @property
    def pending(self):
        return "linux-desktop-pending:" + self.binding

    @property
    def witness_id(self):
        return stable_key("ui-witness", self.platform, self.account, self.target, self.witness)


def route_key(platform, account):
    return stable_key("linux-desktop-routes", platform, account)


def routes(store, platform, account, db=None):
    return [Route(**v) for v in store.state(route_key(platform, account), {}, db=db).values()]


def timeline(route, messages):
    marks = [i for i, msg in enumerate(messages) if digest(msg.text) == route.witness]
    if len(marks) != 1:
        raise AssistantError("bridge_witness_missing", "当前会话的配对原话不可见或不唯一，请核对会话")
    chain = [route.binding]
    suffix = messages[marks[0] + 1:]
    for msg in suffix:
        chain.append(stable_key("ui-row", chain[-1], msg.direction, msg.text))
    return chain, suffix


def bind(store, ui, platform, account, target, title, witness, *, self_chat=False, incoming_prefix="",
         admit_witness=False):
    if (not 8 <= len(witness) <= 256 or not title.strip() or len(title) > 160
            or len(incoming_prefix) > 80):
        raise AssistantError("invalid_binding", "请填写窗口标题和可唯一核对的配对原话")
    route = Route(platform, account, target, title, digest(witness), secrets.token_hex(16), self_chat, incoming_prefix)
    scope = route.scope
    if self_chat and not ui.is_self_title(platform, title):
        raise AssistantError("invalid_binding", "设备自聊只用于客户端内置传输会话")
    if platform == "wechat" and not self_chat and not incoming_prefix.strip():
        raise AssistantError("sender_unavailable", "此微信客户端未提供发信方向，请为双方约定来信前缀")
    messages = getattr(ui, "open_route", ui.snapshot)(route).messages
    chain, suffix = timeline(route, messages)
    if admit_witness:
        message = next(m for m in messages if digest(m.text) == route.witness)
        if message.direction != "in" and not (message.direction == "unknown" and
                (self_chat or incoming_prefix and message.text.startswith(incoming_prefix))):
            raise AssistantError("sender_unavailable", "选中的原话未核实为来信")
    key = route_key(platform, account)
    with store.lock, store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        listing = dict(store.state(key, {}, db))
        if any(r["witness"] == route.witness and k != target for k, r in listing.items()):
            raise AssistantError("binding_collision", "该配对原话已有收件对象")
        auth = ReplyAuthorizations(store)
        record = auth.record(scope, db=db)
        if record["enabled"]:
            record = auth.update(scope, enabled=False, expected_version=record["version"], actor="linux-operator", db=db)
        auth.update(scope, enabled=True, expected_version=record["version"], actor="linux-operator", db=db)
        version = auth.version(scope, db=db)
        listing[target] = asdict(route)
        store.set_state(key, listing, db)
        store.set_state("linux-desktop-start:" + route.binding, [len(suffix), chain[-1], version], db)
        if admit_witness:
            if not version:
                raise AssistantError("reply_not_authorized", "该会话当前未获准收件。")
            event = incoming_event(route, route.witness_id, witness, datetime.now(timezone.utc).isoformat(), version)
            if not db.execute("SELECT 1 FROM core_events WHERE id=?", (event.id,)).fetchone():
                events.ingest(store, event)
    return scope.id


def incoming_event(route, row, text, occurred, version):
    return Event(route.platform, route.account, row, ActorRef(route.platform, route.target, route.account),
                 "private:" + route.target, occurred, text,
                 metadata={"binding":route.binding, "reply_authorization":version, "channel":"private",
                           "time_basis":"first_observed", "id_basis":"paired_ui_history"})


def desktop_ui(store):
    from .desktop_worker import ManagedDesktop
    return ManagedDesktop(store.runtime / "desktop-ui.lock")


class DesktopPort:
    def __init__(self, store, ui, platform, account, *, ui_factory=desktop_ui, client_control=None):
        self.store, self.ui_factory = store, ui_factory
        self.client_control = client_control
        if ui is not None:
            self.ui = ui
        self.platform, self.account = platform, account
        self.auth = ReplyAuthorizations(store)
        self.core = None
        self.participation = None

    @cached_property
    def ui(self):
        # Paired routes survive a restart even on hosts where no GUI is running.
        # Loading a connector or inspecting its status never opens the display.
        return self.ui_factory(self.store)

    def bind_runtime(self, core):
        self.core = core
        self.participation = Participation(self.store, clock=core.clock)

    def validate_start(self):
        if self.client_control is not None:
            self.client_control(self.platform, True)

    def capabilities(self):
        return [Capability("message.reply", "回复已配对私聊中的这条来信",
                           obj({"text": {"type": "string", "minLength": 1, "maxLength": 1000}}))]

    def reply_targets(self):
        return tuple(ReplyTarget(r.scope, r.title, self.account) for r in routes(self.store, self.platform, self.account))

    async def read(self, reference):
        raise AssistantError("unsupported_content", "Linux 桌面文本桥仅提供已配对会话的来信")

    def _route(self, event):
        if (event.platform, event.account, event.visibility) != (self.platform, self.account, "private"):
            raise AssistantError("connector_scope", "来信的平台、账号或受众不符")
        route = next((r for r in routes(self.store, self.platform, self.account)
                      if r.binding == event.metadata.get("binding") and event.conversation == "private:" + r.target), None)
        if not route or event.actor != ActorRef(self.platform, route.target, self.account):
            raise AssistantError("connector_scope", "配对已改变或发信人不符")
        self.auth.check(route.scope, event.metadata.get("reply_authorization"))
        if not accepts(self.store, route.scope, datetime.fromisoformat(event.occurred_at).timestamp()):
            raise AssistantError("reply_not_authorized", "该私聊已排除，或来信早于本次重新授权。")
        return route

    def validate_event(self, event):
        self._route(event)

    guard_reply_commit = validate_event
    validate_context_event = validate_event

    def conversation_scope(self, event):
        return {"account": self.account, "channel": self.platform + "_private", "key": event.actor.user_id,
                "message_id": event.native_id, "sender_uid": event.actor.user_id}

    def _settle(self, route, chain, messages):
        pending = self.store.state(route.pending)
        if not pending:
            return None
        n = pending["after"]
        if n >= len(chain) or chain[n] != pending["anchor"]:
            return pending
        matches = [i for i, m in enumerate(messages[n:], n)
                   if m.direction != "in" and digest(m.text) == pending["text"]]
        if len(matches) == 1:
            row = chain[matches[0] + 1]
            with self.store.db() as db:
                self.store.set_state("linux-desktop-echo:" + row, True, db)
                self.store.set_state(route.pending, None, db)
            return row
        return pending

    def _capture(self, route, cursor, version):
        chain, messages = timeline(route, self._active_history(route).messages)
        start = cursor.get(route.binding) or self.store.state("linux-desktop-start:" + route.binding)
        if not start or not 0 <= start[0] < len(chain) or chain[start[0]] != start[1]:
            raise AssistantError("bridge_history_changed", "可见历史发生变化，请在原会话重新配对")
        position = [len(messages), chain[-1], version]
        # The official desktop exposes no trustworthy reception time. Never
        # date the backlog accumulated during a revoked permit as a fresh arrival.
        if (len(start) > 2 and start[2] != version or
                len(start) == 2 and ReplyExclusions(self.store).record(route.scope)["version"] is not None):
            return [], position
        pending = self._settle(route, chain, messages)
        if isinstance(pending, dict) and self.platform == "wechat":
            raise AssistantError("delivery_pending", "上一条提交的本机回显尚未核实")
        incoming = []
        for i in range(start[0], len(messages)):
            msg, row = messages[i], chain[i + 1]
            if msg.direction == "out" or msg.direction == "skip" or self.store.state("linux-desktop-echo:" + row):
                continue
            if msg.direction == "unknown" and not (route.self_chat or
                    (route.incoming_prefix and msg.text.startswith(route.incoming_prefix))):
                continue
            key = "linux-desktop-observed:" + row
            occurred = self.store.state(key)
            if not occurred:
                occurred = datetime.now(timezone.utc).isoformat()
                self.store.set_state(key, occurred)
            if accepts(self.store, route.scope, datetime.fromisoformat(occurred).timestamp()):
                incoming.append(incoming_event(route, row, msg.text, occurred, version))
        return incoming, position

    def _active_history(self, route):
        # A pending submission can only be reconciled on the current, verified
        # screen. Never navigate in an attempt to resolve a missing receipt.
        if self.store.state(route.pending):
            return self.ui.snapshot(route)
        return getattr(self.ui, "open_route", self.ui.snapshot)(route)

    async def receive(self, cursor):
        result, updated = [], dict(cursor)
        for route in routes(self.store, self.platform, self.account):
            version = self.auth.version(route.scope)
            if not version:
                continue
            try:
                with self.ui.writer():
                    incoming, position = self._capture(route, cursor, version)
                    self.auth.check(route.scope, version)
            except (AssistantError, Timeout) as exc:
                self._health(route, getattr(exc, "code", "desktop_busy"))
                continue
            self._health(route, "ready")
            updated[route.binding] = position
            result.extend(incoming)
        return result, updated

    def _health(self, route, state):
        key = "linux-desktop-health:" + route.binding
        if self.store.state(key) != state:
            self.store.set_state(key, state)

    async def execute(self, capability, arguments, *, guard):
        if capability != "message.reply":
            return ActionResult("cancelled", error="unknown_capability")
        attempted = False
        reservation = None
        outcome = "cancelled"
        try:
            event = Event.from_dict(arguments["_event"])
            text = arguments["text"]
            if not isinstance(text, str) or not text.strip() or len(text) > 1000 or "\x00" in text:
                return ActionResult("cancelled", error="invalid_text")
            if Event.from_dict(events.get(self.store, event.id)["event"]) != event:
                return ActionResult("cancelled", error="context_changed")
            route = self._route(event)
            guard()
            with self.ui.writer():
                # The durable input, original recipient and live permit have all
                # been checked. Recheck after acquiring the shared desktop lock
                # before returning from the last-polled chat to this event.
                guard()
                route = self._route(event)
                chain, messages = timeline(route, self._active_history(route).messages)
                witness = event.native_id == route.witness_id and digest(event.text) == route.witness
                if (not witness and event.native_id not in chain) or isinstance(self._settle(route, chain, messages), dict):
                    return ActionResult("cancelled", error="bridge_history_unconfirmed")
                def submit(click):
                    nonlocal attempted, reservation
                    with self.auth.submission(route.scope, event.metadata["reply_authorization"]):
                        guard()
                        if self.participation:
                            generation = self.core.guard()["generation"]
                            ticket = self.participation.admit(route.scope, event.id, "private", generation,
                                                              message_time=datetime.fromisoformat(event.occurred_at).timestamp())
                            if ticket is None:
                                raise AssistantError("reply_quota_exhausted", "该私聊当前无法使用回复额度。")
                            key = stable_key("dispatch", event.platform, event.account, event.id, capability)
                            with self.store.db() as db:
                                row = db.execute("SELECT id FROM core_actions WHERE dedupe=? AND generation=? "
                                                 "AND status='dispatching'", (key, generation)).fetchone()
                            if not row:
                                raise AssistantError("context_changed", "此消息的派送记录已改变。")
                            self.participation.reserve(ticket, generation, row[0])
                            reservation = row[0]
                        self.store.set_state(route.pending, {"after":len(messages), "anchor":chain[-1], "text":digest(text)})
                        attempted = True
                        click()

                self.ui.send(route, text, chain[-1], submit)
                chain, observed = timeline(route, self.ui.snapshot(route).messages)
                receipt = self._settle(route, chain, observed)
                if isinstance(receipt, str):
                    outcome = "succeeded"
                    return ActionResult("succeeded", {"local_row":receipt, "confirmation":"client_history"})
                return ActionResult("uncertain", error="no_client_echo")
        except Exception as exc:
            reason = exc.code if isinstance(exc, AssistantError) else type(exc).__name__
            return ActionResult("uncertain" if attempted else "cancelled", error=reason)
        finally:
            if reservation is not None:
                self.participation.settle(reservation, "uncertain" if attempted and outcome != "succeeded" else outcome)
