"""Bounded, source-backed working material belonging to one role matter."""

import re
from dataclasses import dataclass, field

from . import events, privacy
from .contracts import Event, stable_key
from .errors import AssistantError
from .governance import GovernanceRepository, GovernedContext
from .role_matters import contact_id
from .storage import search_terms


def _ref_key(ref):
    return stable_key("matter-passage", ref["event"], ref["version"], ref["quote"])


def _passages(text):
    if 0 < len(text) <= 200 and "\n" not in text and privacy.MASK not in text:
        return [text]
    passages = []
    for safe in text.split(privacy.MASK):
        for match in re.finditer(r"[^\r\n。！？!?；;]+[。！？!?；;]*", safe):
            sentence = match.group().strip()
            passages.extend(sentence[i : i + 128] for i in range(0, len(sentence), 128))
    return passages


def _source(store, ref):
    resource = "event/" + ref["event"]
    policy = GovernanceRepository(store).policy(resource)
    if (
        not policy
        or not policy.valid
        or policy.version != ref["policy"]
        or policy.classification not in {"personal", "conversation", "public"}
        or policy.sources
    ):
        return None
    try:
        record = events.get(store, ref["event"])
        if record["version"] != ref["version"]:
            return None
        event = Event.from_dict(record["event"])
        authority = GovernedContext(store, event)
        if (
            not authority.access.can_read(authority.request, resource)
            or not privacy.raw_allowed(store, authority.request, resource)
            or privacy.source_basis(store, event) != ref["basis"]
        ):
            return None
        if "history" in ref:
            turn, version = ref["history"]
            history = authority.repository.policy(turn)
            if (
                not history
                or history.version != version
                or not authority.access.can_read(authority.request, turn)
                or store.version("conversation_turns", turn.split("/", 1)[1]) != ref.get("turn_version")
                or not privacy.raw_allowed(store, authority.request, turn)
            ):
                return None
        return event
    except AssistantError:
        return None


def capture(store, body, sources, excerpts, proof, visible_history=()):
    """A model can nominate evidence, never an ungrounded cross-audience draft."""
    if excerpts is None and not body.get("form_purpose"):
        return {}
    body["form_purpose"] = True
    saved = body.setdefault("working_sources", [])
    repository = GovernanceRepository(store)
    quotes = list(dict.fromkeys(t.strip() for t in excerpts or () if t.strip()))[:5]
    current = {event.id for event, _ in sources}
    candidates = list(sources)
    # Keep nominations local. Only actual source passages receive persistent references.
    options = list(saved)
    matched = {q for q in quotes if any(q in ref["quote"] for ref in saved)}
    history_pins = {}
    anchor = sources[-1][0]
    if quotes:
        authority = GovernedContext(store, anchor)
        for turn, turn_version, identifier, content in visible_history:
            turn_key = "conversation_turns/" + turn
            if identifier in current or not any(q in content for q in quotes):
                continue
            key = "event/" + identifier
            turn_policy = repository.policy(turn_key)
            if (
                not turn_policy
                or key not in turn_policy.sources
                or store.version("conversation_turns", turn) != turn_version
                or not authority.access.can_read(authority.request, turn_key)
                or not privacy.raw_allowed(store, authority.request, turn_key)
            ):
                continue
            policy = repository.policy(key)
            if (
                not policy
                or policy.conversation != anchor.thread
                or anchor.actor.key not in policy.owners
                or not policy.valid
                or policy.sources
                or policy.classification not in {"personal", "conversation", "public"}
            ):
                continue
            if len(candidates) >= len(sources) + 24:
                break
            record = events.get(store, identifier)
            old = Event.from_dict(record["event"])
            if old.actor == anchor.actor and old.thread == anchor.thread:
                candidates.append((old, record["version"]))
                history_pins[identifier] = ([turn_key, turn_policy.version], turn_version)
    for source, revision in candidates:
        policy = repository.policy("event/" + source.id)
        basis = privacy.source_basis(store, source)
        if (
            not policy
            or not basis
            or not policy.valid
            or policy.classification not in {"personal", "conversation", "public"}
        ):
            continue
        raw = source.text.strip()
        safe = privacy.mask(raw)
        selected = [q for q in quotes if q in safe and privacy.MASK not in q and len(q) <= 200]
        matched.update(selected)
        single = source.id in current and len(sources) == 1
        base = dict(event=source.id, version=revision, policy=policy.version, basis=basis)
        if single:
            options.extend({**base, "quote": passage} for passage in _passages(safe))
        if single and not selected and 0 < len(raw) <= 200 and safe == raw and "\n" not in raw:
            selected.append(raw)
        for quote in selected:
            ref = {**base, "quote": quote}
            if source.id in history_pins:
                ref["history"], ref["turn_version"] = history_pins[source.id]
            if ref not in saved:
                saved.append(ref)
    bindings = {}
    added = 0
    unresolved = [q for q in quotes if q not in matched and privacy.mask(q) == q]
    indexed = [(ref, set(search_terms(ref["quote"]))) for ref in options] if unresolved else []
    for q in unresolved:
        if not indexed:
            break
        terms = set(search_terms(q))

        def score(entry):
            return sum(len(term) for term in terms & entry[1])

        best = max(indexed, key=score)
        # A short single turn can supply context for a wholly nonliteral intention.
        # For longer texts select attested overlapping passages only.
        if score(best) == 0 and len(indexed) != 1:
            continue
        ref = best[0]
        if ref not in saved:
            if added + len(ref["quote"]) > 400:
                continue
            saved.append(ref)
            added += len(ref["quote"])
        bindings[q] = _ref_key(ref)
    fragments = body.setdefault("working_fragments", [])
    for identifier, version in proof.get("privacy", ()):
        with store.db() as db:
            row = db.execute(
                "SELECT * FROM privacy_slices WHERE id=? AND version=? AND category='ordinary'",
                (identifier, version),
            ).fetchone()
        if row and quotes:
            value = privacy.unpack(store, row)
            if any(q in value["text"] for q in quotes) and [identifier, version] not in fragments:
                fragments.append([identifier, version])
    # The first turn anchors the matter. Keep it when recent progress rolls over.
    body["working_sources"] = saved[:2] + saved[max(2, len(saved) - 10) :]
    body["working_fragments"] = fragments[:2] + fragments[max(2, len(fragments) - 8) :]
    return bindings


@dataclass
class View:
    records: list
    source_pins: list
    fragment_pins: list
    positions: dict = field(default_factory=dict)

    @property
    def signature(self):
        return stable_key("matter-material", self.records, self.source_pins, self.fragment_pins)

    def footprint(self):
        return [
            stable_key("working-evidence", item)
            for item in [*self.records, *self.source_pins, *self.fragment_pins]
        ]

    def disclosure(self, proof):
        return {
            **proof,
            "pins": list(dict(proof["pins"] + self.source_pins).items()),
            "privacy": list(dict(proof["privacy"] + self.fragment_pins).items()),
        }


def _view(store, target, body):
    result = View([], [], [])
    if target.visibility not in {"private", "group"}:
        return result
    with store.db() as db:
        for ref in body.get("working_sources", ()):
            event = _source(store, ref)
            if event is None:
                continue
            quote = ref["quote"]
            resource = "event/" + event.id
            # Validate against the complete source before selecting a substring.
            if quote not in privacy.mask(event.text) or privacy.MASK in quote:
                continue
            job = db.execute(
                "SELECT complete FROM privacy_jobs WHERE resource=? AND source_version=?",
                (resource, ref["version"]),
            ).fetchone()
            classified = db.execute(
                "SELECT 1 FROM privacy_slices WHERE resource=? LIMIT 1", (resource,)
            ).fetchone()
            corrected = db.execute(
                "SELECT 1 FROM privacy_corrections WHERE resource=? LIMIT 1", (resource,)
            ).fetchone()
            matches = [(quote, None)]
            from .address_names import local_passage
            if classified or corrected or job and job[0]:
                visible, pins = privacy.project(store, target, [resource], limit=64)
                matches = [
                    (quote if quote in item["text"] else item["text"], pin)
                    for item, pin in zip(visible, pins)
                    if quote in item["text"] or item["text"] in quote
                ]
            for text, pin in matches:
                if local_passage(store, event, target, text):
                    continue
                record = {"text": text, "speaker": contact_id(event), "said_at": event.occurred_at}
                if record not in result.records:
                    result.records.append(record)
                result.positions.setdefault(_ref_key(ref), set()).add(result.records.index(record))
                if pin and pin not in result.fragment_pins:
                    result.fragment_pins.append(pin)
                if (resource, ref["policy"]) not in result.source_pins:
                    result.source_pins.append((resource, ref["policy"]))
                if "history" in ref and tuple(ref["history"]) not in result.source_pins:
                    result.source_pins.append(tuple(ref["history"]))
        for identifier, version in body.get("working_fragments", ()):
            row = db.execute(
                "SELECT * FROM privacy_slices WHERE id=? AND version=? AND category='ordinary'",
                (identifier, version),
            ).fetchone()
            if row:
                data = privacy.unpack(store, row)
                if privacy.visible_slice(store, row, data, target):
                    item = {
                        "text": privacy.mask(data["text"])[:200],
                        "said_at": data.get("at", ""),
                        "source": identifier,
                    }
                    if row["resource"].startswith("event/") and data.get("thread") and data.get("actor"):
                        item["speaker"] = stable_key("contact", data["thread"], data["actor"])
                    result.records.append(item)
                    result.fragment_pins.append((identifier, version))
    return result


def project(store, event, body):
    view = _view(store, event, body)

    def check():
        if _view(store, event, body) != view:
            raise AssistantError("context_changed", "事项所用材料已改变")

    return view, check
