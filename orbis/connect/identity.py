"""
Identity resolution: decide which observations describe the same entity.

Deterministic scoring only -- no LLM, no randomness. Evidence is read from
these Observation attribute keys:

  strong  `arn`, `provider_id` (exact match), or the same (source, external_id)
  medium  `ip_addresses` (any overlap), `tags` (shared key=value pairs),
          `name` (exact), `region`, `account`
  weak    `name` similarity (difflib ratio >= NAME_SIMILARITY_MIN)

Two observations merge only on strong evidence or a combined score >=
MERGE_THRESHOLD. Evidence that proves two observations are different -- a
different arn/provider_id/region/account, or two different external_ids
from the same source -- blocks the merge outright, including transitively:
a merge never joins two groups that contain a provably-distinct pair. Pairs
that score >= CANDIDATE_THRESHOLD but don't merge stay separate and are
recorded as a CandidateMatch. False merges are worse than duplicates, so
anything short of the bar stays separate.

Observations are only compared within one entity type, except that the
generic `infrastructure` type (what IaC connectors emit) is compared with
every type, so a Terraform resource can match the AWS entity it manages. An
`infrastructure` observation may carry an `entity_type_hint` attribute (e.g.
Terraform's aws_instance -> "compute"); it is then treated as that type, so
its canonical ID doesn't change when the cloud entity is seen later. The
merged entity takes the specific type. Two different specific types are
provably distinct.

Only pairs that share a blocking key are compared at all: a strong identity,
an IP, a name or name stem ("web-1" and "web-2" share "web"), or a tag pair.
A non-strong key shared by more than BLOCK_LIMIT observations (env=prod) is
too common to discriminate and is ignored. This keeps resolution near-linear;
the one pair it can miss is a weak candidate whose only common evidence is a
similar name that differs by more than a trailing suffix.

Entity fields taken from attributes: `name`, `provider`, and `region` (as
location). All attributes are merged into `properties`, latest observation
winning per key.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher

from orbis.connect.models import Entity, EntityType, Observation, entity_id

STRONG_KEYS = ("arn", "provider_id")
DISTINGUISHING_KEYS = (*STRONG_KEYS, "region", "account")

MEDIUM_WEIGHTS = {"ip_addresses": 0.3, "tags": 0.2, "name": 0.2, "region": 0.1, "account": 0.1}
WEAK_NAME_WEIGHT = 0.1
NAME_SIMILARITY_MIN = 0.8

MERGE_THRESHOLD = 0.8
CANDIDATE_THRESHOLD = 0.3

BLOCK_LIMIT = 50

_NAME_SUFFIX = re.compile(r"[\W\d_]+$")


@dataclass
class MatchScore:
    strong: bool
    score: float
    reasons: list[str]
    conflicts: list[str]


@dataclass
class CandidateMatch:
    entity_a: str
    entity_b: str
    score: float
    reasons: list[str]


@dataclass
class IdentityResolution:
    entities: list[Entity]
    index: dict[tuple[str, str], str]  # (source, external_id) -> canonical entity id
    candidates: list[CandidateMatch]


def score_match(a: Observation, b: Observation) -> MatchScore:
    reasons: list[str] = []
    conflicts: list[str] = []
    strong = False

    if a.source == b.source:
        if a.external_id == b.external_id:
            strong = True
            reasons.append(f"same {a.source} external_id")
        else:
            conflicts.append(f"different {a.source} external_ids")

    for key in DISTINGUISHING_KEYS:
        va, vb = a.attributes.get(key), b.attributes.get(key)
        if not va or not vb:
            continue
        if va != vb:
            conflicts.append(f"{key} differs")
        elif key in STRONG_KEYS:
            strong = True
            reasons.append(f"same {key}")

    score = 0.0
    shared_ips = set(a.attributes.get("ip_addresses") or ()) & set(b.attributes.get("ip_addresses") or ())
    if shared_ips:
        score += MEDIUM_WEIGHTS["ip_addresses"]
        reasons.append(f"shared ip_addresses {sorted(shared_ips)}")

    tags_a = set((a.attributes.get("tags") or {}).items())
    tags_b = set((b.attributes.get("tags") or {}).items())
    shared_tags = tags_a & tags_b
    if shared_tags:
        overlap = len(shared_tags) / len(tags_a | tags_b)
        score += MEDIUM_WEIGHTS["tags"] * overlap
        reasons.append(f"shared tags {sorted(shared_tags)} ({overlap:.2f} overlap)")

    name_a, name_b = a.attributes.get("name"), b.attributes.get("name")
    if name_a and name_b:
        if name_a == name_b:
            score += MEDIUM_WEIGHTS["name"]
            reasons.append("same name")
        else:
            similarity = SequenceMatcher(None, name_a.casefold(), name_b.casefold()).ratio()
            if similarity >= NAME_SIMILARITY_MIN:
                score += WEAK_NAME_WEIGHT
                reasons.append(f"similar name ({similarity:.2f})")

    for key in ("region", "account"):
        if a.attributes.get(key) and a.attributes.get(key) == b.attributes.get(key):
            score += MEDIUM_WEIGHTS[key]
            reasons.append(f"same {key}")

    # rounded so float summation can't nudge a score across a threshold
    return MatchScore(strong, 1.0 if strong else round(score, 4), reasons, conflicts)


def effective_type(o: Observation) -> EntityType:
    if o.entity_type == EntityType.INFRASTRUCTURE:
        hint = o.attributes.get("entity_type_hint")
        if hint in EntityType._value2member_map_:
            return EntityType(hint)
    return o.entity_type


def _comparable(a: Observation, b: Observation) -> bool:
    types = {effective_type(a), effective_type(b)}
    return len(types) == 1 or EntityType.INFRASTRUCTURE in types


def _block_keys(o: Observation) -> tuple[list[tuple], list[tuple]]:
    """(strong keys, soft keys) -- observations sharing none of these can't reach the candidate bar."""
    a = o.attributes
    strong: list[tuple] = [("external_id", o.source, o.external_id)]
    strong += [(k, a[k]) for k in STRONG_KEYS if isinstance(a.get(k), str) and a[k]]
    soft: list[tuple] = [("ip", ip) for ip in a.get("ip_addresses") or () if isinstance(ip, str)]
    name = a.get("name")
    if isinstance(name, str) and name:
        soft.append(("name", name))
        stem = _NAME_SUFFIX.sub("", name.casefold())
        if stem:
            soft.append(("stem", stem))
    tags = a.get("tags")
    if isinstance(tags, dict):
        soft += [("tag", k, v) for k, v in tags.items() if isinstance(v, str)]
    return strong, soft


def _candidate_pairs(obs: list[Observation]) -> list[tuple[int, int]]:
    strong_blocks: dict[tuple, list[int]] = defaultdict(list)
    soft_blocks: dict[tuple, list[int]] = defaultdict(list)
    for i, o in enumerate(obs):
        strong, soft = _block_keys(o)
        for key in strong:
            strong_blocks[key].append(i)
        for key in soft:
            soft_blocks[key].append(i)

    pairs: set[tuple[int, int]] = set()
    blocks = [*strong_blocks.values(), *(m for m in soft_blocks.values() if len(m) <= BLOCK_LIMIT)]
    for members in blocks:
        for x in range(len(members)):
            for y in range(x + 1, len(members)):
                pairs.add((members[x], members[y]))
    return sorted(pairs)


def resolve_identities(observations: list[Observation]) -> IdentityResolution:
    obs = sorted(observations, key=lambda o: (o.entity_type, o.source, o.external_id, o.observed_at))
    n = len(obs)
    parent = list(range(n))
    members = {i: [i] for i in range(n)}
    confidence = {i: 1.0 for i in range(n)}

    def find(i: int) -> int:
        while parent[i] != i:
            i = parent[i]
        return i

    distinct_memo: dict[tuple[int, int], bool] = {}

    def distinct(i: int, j: int) -> bool:
        key = (min(i, j), max(i, j))
        if key not in distinct_memo:
            a, b = obs[key[0]], obs[key[1]]
            distinct_memo[key] = not _comparable(a, b) or bool(score_match(a, b).conflicts)
        return distinct_memo[key]

    scored: list[tuple[int, int, MatchScore]] = []
    for i, j in _candidate_pairs(obs):
        if not _comparable(obs[i], obs[j]):
            distinct_memo[(i, j)] = True
            continue
        m = score_match(obs[i], obs[j])
        distinct_memo[(i, j)] = bool(m.conflicts)
        if not m.conflicts:
            scored.append((i, j, m))

    def provably_distinct(ri: int, rj: int) -> bool:
        return any(distinct(x, y) for x in members[ri] for y in members[rj])

    # Strongest evidence first, so a score-based merge can't claim an
    # observation that an exact ID match would have placed elsewhere.
    scored.sort(key=lambda t: (not t[2].strong, -t[2].score, t[0], t[1]))
    for i, j, m in scored:
        if not (m.strong or m.score >= MERGE_THRESHOLD):
            continue
        ri, rj = find(i), find(j)
        if ri == rj or provably_distinct(ri, rj):
            continue
        parent[rj] = ri
        members[ri] += members.pop(rj)
        confidence[ri] = min(confidence[ri], confidence.pop(rj), m.score)

    entities: list[Entity] = []
    index: dict[tuple[str, str], str] = {}
    root_ids: dict[int, str] = {}
    for root, idxs in members.items():
        group = [obs[k] for k in idxs]
        entity = _build_entity(group, confidence[root])
        entities.append(entity)
        root_ids[root] = entity.id
        for o in group:
            index[(o.source, o.external_id)] = entity.id

    candidates: dict[tuple[str, str], CandidateMatch] = {}
    for i, j, m in scored:  # still strongest-first, so the first hit per pair is its best
        ri, rj = find(i), find(j)
        if ri == rj or m.score < CANDIDATE_THRESHOLD or provably_distinct(ri, rj):
            continue
        a, b = sorted((root_ids[ri], root_ids[rj]))
        candidates.setdefault((a, b), CandidateMatch(a, b, m.score, m.reasons))

    return IdentityResolution(
        entities=sorted(entities, key=lambda e: e.id),
        index=index,
        candidates=[candidates[k] for k in sorted(candidates)],
    )


def _entity_type(group: list[Observation]) -> EntityType:
    # at most one specific type, since different specific types never merge
    specific = {effective_type(o) for o in group} - {EntityType.INFRASTRUCTURE}
    return specific.pop() if specific else EntityType.INFRASTRUCTURE


def _canonical_id(group: list[Observation]) -> str:
    # Prefer a strong provider identity so the same resource gets the same
    # ID whether it was seen via AWS, Terraform, or both.
    entity_type = _entity_type(group)
    for key in STRONG_KEYS:
        values = sorted({o.attributes[key] for o in group if o.attributes.get(key)})
        if values:
            return entity_id(entity_type, key, values[0])
    source, external_id = min((o.source, o.external_id) for o in group)
    return entity_id(entity_type, source, external_id)


def _build_entity(group: list[Observation], confidence: float) -> Entity:
    group = sorted(group, key=lambda o: (o.observed_at, o.source, o.external_id))
    properties: dict = {}
    for o in group:
        properties.update(o.attributes)
    return Entity(
        id=_canonical_id(group),
        type=_entity_type(group),
        name=properties.get("name") or group[-1].external_id,
        provider=properties.get("provider"),
        location=properties.get("region"),
        properties=properties,
        external_identities={o.source: o.external_id for o in group},
        sources=sorted({o.source for o in group}),
        confidence=confidence,
        first_seen=group[0].observed_at,
        last_seen=group[-1].observed_at,
    )
