"""Source-grounded forms of address. Never use the spelling of a name to choose a person."""

import re

from . import privacy

LABEL = re.compile(r"[\w·-]{1,24}")
INTRO = re.compile(
    r"(?:(?:我希望|我喜欢|我想让|请|以后|今后|现在|大家|朋友们|朋友|别人|他们|平时|通常|还是|你|可以|就|只能|只|仅限|仅|"
    r"我在|在这个群里|在这个群|在群里|群里|这个群里|在私聊里|私聊里|私聊|私下里|私下|单独聊天时|在这里|这里|改成|改为|改|也)*"
    r"(?:叫我|喊我|称呼我)|我叫|我的(?:昵称|网名|名字)是|我的昵称改成)"
    r"(?P<label>[\w·-]{1,24}?)(?:就好[了啦]?|就行[了啦]?|吧)?"
)
PRIVATE = re.compile(r"私下|私聊|单独聊天")
GROUP = re.compile(r"这个群|群里")
GROUP_ONLY = re.compile(r"(?:只(?:能)?|仅(?:限)?)在(?:这个)?群")
SOLE_NAME = re.compile(r"(?:只(?:能)?|仅)(?:叫我|喊我|称呼我)$")
QUOTING = re.compile(r'[“”‘’「」『』"]|转述|转发|听说|假如|假设|如果|(?:他|她|朋友)说')
VOCATIVE = re.compile(r"^\s*@?([\w·-]{1,24})\s*[，,、！!:：]\s*\S")


def self_names(text, visibility):
    """Only complete first-person clauses, with explicit venue qualifiers kept intact."""
    if QUOTING.search(text) or "？" in text or "?" in text:
        return []
    names = []
    for part in re.split(r"[。！!\n；;，,]", text):
        clause = part.strip()
        match = INTRO.fullmatch(clause) if 0 < len(clause) <= 96 else None
        if not match or privacy.mask(clause) != clause:
            continue
        if (
            PRIVATE.search(clause)
            and visibility != "private"
            or GROUP.search(clause)
            and visibility != "group"
        ):
            continue
        label = match["label"]
        if label.isdecimal() or label.startswith(("http", "contact-", "actor-")):
            continue
        names.append((label, clause))
    return names


def immediate_name_quote(text, quote, value, visibility):
    """Ground a proposed name to a complete current declaration, retaining its venue qualifiers."""
    if not quote or text.count(quote) != 1 or not LABEL.fullmatch(value):
        return None
    # A model may quote several sentences around the assertion. Never discard a
    # preceding condition, or read a name extracted from inside another clause.
    names = self_names(text, visibility)
    matches = [(name, clause) for name, clause in names if clause in quote]
    if len(matches) != 1 or matches[0][0] != value:
        return None
    clause = matches[0][1]
    if quote.count(clause) != 1:
        return None
    lead, _, after = quote.partition(clause)
    if lead.strip() and not re.fullmatch(r"\s*(?:对了|其实)\s*[，,]\s*", lead):
        return None
    at = text.index(quote) + quote.index(clause)
    before = re.split(r"[。！？!?；;\n]", text[:at])[-1].strip()
    if before and not re.fullmatch(r"(?:对了|其实)[，,]\s*", before):
        return None
    # Only a self-contained sentence can stand on its own as the stored quote.
    endings = "。！!；;\n"
    remainder = text[at + len(clause):].lstrip(" \t")
    if remainder and remainder[0] not in endings:
        return None
    # A shortened quote must not drop an immediate retraction in the source.
    if re.match(r"(?:只是(?:打个比方|举个例子|开个玩笑)|开玩笑的|还没(?:决定|确定)(?:叫|用))",
                remainder.lstrip(endings + " \t")):
        return None
    if (
        PRIVATE.search(after)
        or GROUP.search(after)
        or re.search(r"[?？]|不|没|别|只|假|曾|以前|玩笑|举例|比如|\d{4}-\d{2}-\d{2}", after)
    ):
        return None
    return clause + (after[0] if after and after[0] in endings else "")


def vocative(event):
    if event.platform != "qq" or event.visibility != "group" or QUOTING.search(event.text):
        return None
    # Some normalizers retain the verified @ element before the written vocative.
    text = event.text.strip()
    if not VOCATIVE.match(text):
        text = re.sub(r"^@[^\s，,！!：:]+\s+", "", text, count=1)
    match = VOCATIVE.match(text)
    if not match or privacy.mask(text) != text:
        return None
    value = match[1]
    if value.isdecimal() or value in {"你好", "大家好", "请问", "谢谢", "好的", "对了", "早", "晚安"}:
        return None
    return value


def direct_use(store, event, db, version):
    """Verify who was addressed independently of the reviewer's reading of the vocative."""
    name = vocative(event)
    meta = event.metadata.get("qq", {})
    if not name or meta.get("identity_quality") != "verified":
        return None
    members = set(meta.get("addressed_members", ()))
    deps = []
    link = store.state("address-reply:" + event.id, None, db)
    if store.state("address-quoted:" + event.id, None, db) == version and (
        not link or link["version"] != version
    ):
        return None
    if link and link["version"] == version:
        row = db.execute(
            "SELECT actor,conversation FROM core_events WHERE id=? AND version=? AND deleted=0",
            (link["id"], link["revision"]),
        ).fetchone()
        if not row or row["conversation"] != event.thread:
            return None
        from .governance import GovernanceRepository

        policy = GovernanceRepository(store).policy("event/" + link["id"])
        if not policy or not policy.valid or policy.version != link["revision"]:
            return None
        members.add(row["actor"])
        deps.append((policy.resource, policy.version))
    if len(members) == 1 and event.actor.key not in members:
        return members.pop(), name, deps, []
    if not members and not link:
        return known_use(store, event, db, name)
    return None


def known_use(store, event, db, name):
    """Resolve a bare vocative only against this group's already established, live usage."""
    from .address_profile import group_address
    from .matter_speakers import _ambiguous

    key = store.state("privacy-index-key", None, db)
    if not key or not name:
        return None
    rows = db.execute(
        "SELECT DISTINCT ON (d.derived,e.actor) s.* FROM privacy_slices s "
        "JOIN privacy_dependencies d ON d.fragment=s.id AND d.derived LIKE 'address-profile-%' "
        "JOIN core_events e ON s.resource='event/'||e.id "
        "AND s.source_version=e.version WHERE e.conversation=? AND e.deleted=0 "
        "AND s.category='name' AND s.fingerprint=? ORDER BY d.derived,e.actor,e.occurred DESC,s.id LIMIT 129",
        (event.thread, privacy.value_fingerprint(key, name)),
    ).fetchall()
    if len(rows) > 128:
        return None
    subjects = set()
    for row in rows:
        b = privacy.unpack(store, row)
        if (
            b.get("address_subject")
            and not b.get("address_pins")
            and row["level"] != "credential"
            and not (row["status"] == "corrected" and row["level"] == "private")
            and privacy.live_source(store, row, b)
        ):
            subjects.add(b["address_subject"])
    if len(subjects) != 1 or event.actor.key in subjects:
        return None
    subject = subjects.pop()
    current = group_address(store, db, event, event, {subject})
    if current and name in current and not _ambiguous(store, db, event, {subject}, name, key):
        return subject, name, [], current[name].pins
    return None


def local_names(event):
    """Names requested for this private relationship must not enter another audience's materials."""
    if event.visibility != "private":
        return []
    return [
        label
        for label, clause in self_names(event.text, "private")
        if PRIVATE.search(clause)
        or re.search(r"叫我|喊我|称呼我", clause)
        and not re.match(r"(?:大家|朋友们|别人|他们|平时)", clause)
    ]


def local_passage(store, event, target, text):
    if event.thread == target.thread:
        return False
    if event.visibility == "group":
        return bool(GROUP_ONLY.search(event.text)) and any(label in text and GROUP_ONLY.search(clause[:clause.rindex(label)])
                   for label, clause in self_names(event.text, "group"))
    if event.visibility != "private":
        return False
    return any(
        label in text and PRIVATE.search(clause) for label, clause in self_names(event.text, "private")
    ) or private_fragment(store, event.id, text)


def private_fragment(store, source_id, text):
    """A later review or a source replay must respect an already recorded private address preference."""
    with store.db() as db:
        rows = db.execute(
            "SELECT i.id FROM content_records c JOIN personal_fact_index i USING(kind,id) "
            "WHERE c.source_ref=? AND i.attribute='preferred_name'",
            (source_id,),
        ).fetchall()
        for row in rows:
            fact = store.read("memories", row["id"])["data"]["fact"]
            if (
                fact["value"] in text
                and (fact.get("name_usage") or usage(fact["quote"], "private")) == "private"
            ):
                return True
    return False


def usage(quote, visibility):
    if PRIVATE.search(quote):
        return "private"
    if GROUP.search(quote):
        return "group"
    if re.search(r"(?:叫我|喊我|称呼我)", quote) and not re.search(r"大家|别人|朋友们|他们|平时", quote):
        return visibility
    return "general"
