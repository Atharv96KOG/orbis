"""Tests for orbis.connect.identity -- matching, ambiguity, duplicates, provenance."""
from connect_fixtures import (
    ACCOUNT,
    OTHER_WEB_ARN,
    REGION,
    T0,
    T1,
    WEB_ARN,
    aws_web,
    make_obs,
    tf_web,
)

from orbis.connect.identity import resolve_identities
from orbis.connect.models import EntityType, entity_id

WEB_ID = entity_id(EntityType.COMPUTE, "arn", WEB_ARN)


# --- matching ---------------------------------------------------------------

def test_exact_arn_merges():
    res = resolve_identities([aws_web(), tf_web()])
    assert [e.id for e in res.entities] == [WEB_ID]
    assert res.entities[0].confidence == 1.0
    assert res.candidates == []


def test_exact_provider_id_merges():
    res = resolve_identities([
        aws_web(arn=None, provider_id="i-0aaa", ip_addresses=None, tags=None, name="a"),
        tf_web(arn=None, provider_id="i-0aaa", ip_addresses=None, tags=None, name="b"),
    ])
    assert len(res.entities) == 1


def test_high_combined_score_merges_without_strong_evidence():
    # ip 0.3 + tags 0.2 + name 0.2 + region 0.1 + account 0.1 = 0.9 >= 0.8
    res = resolve_identities([aws_web(), tf_web(arn=None)])
    assert len(res.entities) == 1
    assert res.entities[0].confidence == 0.9


def test_canonical_id_is_a_hash_and_stable_across_sources():
    aws_only = resolve_identities([aws_web()]).entities[0].id
    tf_only = resolve_identities([tf_web()]).entities[0].id
    both = resolve_identities([aws_web(), tf_web()]).entities[0].id
    assert aws_only == tf_only == both == WEB_ID
    assert WEB_ARN not in WEB_ID and "i-0aaa" not in WEB_ID


def test_resolution_is_independent_of_input_order():
    observations = [aws_web(), tf_web(arn=None),
                    make_obs("aws", OTHER_WEB_ARN, **{**dict(aws_web().attributes), "arn": OTHER_WEB_ARN}),
                    make_obs("github", "acme/web", name="web-1", region=REGION, account=ACCOUNT)]
    forward, backward = resolve_identities(observations), resolve_identities(observations[::-1])
    assert forward.entities == backward.entities
    assert forward.candidates == backward.candidates


def test_generic_infrastructure_matches_a_specific_type_and_takes_it():
    iac = make_obs("terraform", "aws_instance.web", entity_type=EntityType.INFRASTRUCTURE, arn=WEB_ARN)
    [entity] = resolve_identities([iac, aws_web()]).entities
    assert entity.type == EntityType.COMPUTE
    assert entity.id == WEB_ID


def test_different_specific_types_never_merge_even_via_infrastructure():
    # the IaC record matches both by name/region/account... and by ARN to one.
    # It may join one of them, but a compute and a network entity never merge.
    iac = make_obs("terraform", "x", entity_type=EntityType.INFRASTRUCTURE, arn=WEB_ARN,
                   name="web-1", region=REGION, account=ACCOUNT)
    network = make_obs("aws", "net", entity_type=EntityType.NETWORK, arn=WEB_ARN,
                       name="web-1", region=REGION, account=ACCOUNT)
    res = resolve_identities([iac, aws_web(), network])
    assert sorted(e.type for e in res.entities) == [EntityType.COMPUTE, EntityType.NETWORK]


# --- ambiguous matching -------------------------------------------------------

def test_medium_evidence_below_threshold_stays_separate_as_candidate():
    # name 0.2 + region 0.1 + account 0.1 = 0.4: suggestive, not enough to merge
    tf = make_obs("terraform", "aws_instance.web", name="web-1", region=REGION, account=ACCOUNT)
    res = resolve_identities([aws_web(), tf])
    assert len(res.entities) == 2
    [candidate] = res.candidates
    assert candidate.score == 0.4
    assert {candidate.entity_a, candidate.entity_b} == {e.id for e in res.entities}
    assert set(candidate.reasons) == {"same name", "same region", "same account"}


def test_name_similarity_alone_is_not_even_a_candidate():
    res = resolve_identities([
        make_obs("aws", "x", name="web-1"),
        make_obs("terraform", "y", name="web-2"),
    ])
    assert len(res.entities) == 2
    assert res.candidates == []


def test_conflicting_region_never_merges():
    # everything else matches (score would be 0.8), but a different region
    # proves these are different resources
    res = resolve_identities([aws_web(), tf_web(arn=None, region="eu-west-1")])
    assert len(res.entities) == 2
    assert res.candidates == []


def test_different_arns_never_merge():
    res = resolve_identities([aws_web(), tf_web(arn=OTHER_WEB_ARN)])
    assert len(res.entities) == 2


def test_same_source_different_external_ids_never_merge():
    # two distinct AWS resources that look identical on every soft signal
    attrs = {**dict(aws_web().attributes), "arn": None}
    res = resolve_identities([make_obs("aws", "i-1", **attrs), make_obs("aws", "i-2", **attrs)])
    assert len(res.entities) == 2
    assert res.candidates == []


def test_merges_never_chain_two_distinct_entities_together():
    # The Terraform view (no ARN) scores 0.9 against BOTH AWS instances, which
    # are provably different. It may join one of them -- never both.
    other = make_obs("aws", OTHER_WEB_ARN, **{**dict(aws_web().attributes), "arn": OTHER_WEB_ARN})
    res = resolve_identities([aws_web(), other, tf_web(arn=None)])
    assert len(res.entities) == 2
    arns = [e.properties["arn"] for e in res.entities]
    assert sorted(arns) == sorted([WEB_ARN, OTHER_WEB_ARN])
    assert sorted(len(e.sources) for e in res.entities) == [1, 2]


# --- duplicate prevention -----------------------------------------------------

def test_same_resource_observed_twice_is_one_entity():
    res = resolve_identities([aws_web(observed_at=T0), aws_web(observed_at=T1)])
    [entity] = res.entities
    assert entity.first_seen == T0 and entity.last_seen == T1
    assert entity.external_identities == {"aws": WEB_ARN}


def test_entity_ids_are_unique():
    res = resolve_identities([aws_web(), aws_web(observed_at=T1), tf_web(), tf_web(arn=None)])
    ids = [e.id for e in res.entities]
    assert len(ids) == len(set(ids)) == 1


def test_every_observation_is_indexed_to_its_entity():
    res = resolve_identities([aws_web(), tf_web()])
    assert res.index == {("aws", WEB_ARN): WEB_ID, ("terraform", "aws_instance.web"): WEB_ID}


# --- provenance ---------------------------------------------------------------

def test_merged_entity_keeps_all_identities_and_sources():
    [entity] = resolve_identities([aws_web(observed_at=T0), tf_web(observed_at=T1)]).entities
    assert entity.external_identities == {"aws": WEB_ARN, "terraform": "aws_instance.web"}
    assert entity.sources == ["aws", "terraform"]
    assert entity.first_seen == T0 and entity.last_seen == T1
    assert entity.name == "web-1" and entity.provider == "aws" and entity.location == REGION


def test_merged_properties_prefer_the_latest_observation():
    [entity] = resolve_identities([
        aws_web(observed_at=T0, tags={"env": "prod"}),
        tf_web(observed_at=T1, tags={"env": "staging"}),
    ]).entities
    assert entity.properties["tags"] == {"env": "staging"}


# --- scaling (blocking) -------------------------------------------------------

def test_resolution_does_not_compare_every_pair(monkeypatch):
    from orbis.connect import identity

    calls = []
    real = identity.score_match
    monkeypatch.setattr(identity, "score_match", lambda a, b: calls.append(1) or real(a, b))
    n = 2000
    observations = [make_obs("aws", f"i-{i:08x}", name=f"host{i:05d}x", region=REGION, account=ACCOUNT,
                             ip_addresses=[f"10.{i // 250}.{i % 250}.1"]) for i in range(n)]
    entities = identity.resolve_identities(observations).entities
    assert len(entities) == n
    assert len(calls) < n  # all-pairs would be ~2,000,000


def test_a_key_shared_by_too_many_observations_is_ignored(monkeypatch):
    from orbis.connect import identity

    calls = []
    real = identity.score_match
    monkeypatch.setattr(identity, "score_match", lambda a, b: calls.append(1) or real(a, b))
    observations = [make_obs("aws", f"x{i}", tags={"env": "prod"}) for i in range(identity.BLOCK_LIMIT + 10)]
    identity.resolve_identities(observations)
    assert calls == []  # env=prod alone discriminates nothing


def test_numbered_names_are_still_compared():
    # "web-1" and "web-2" share the stem "web": similar name + region + account = 0.3, a candidate
    res = resolve_identities([
        make_obs("aws", "x", name="web-1", region=REGION, account=ACCOUNT),
        make_obs("terraform", "y", name="web-2", region=REGION, account=ACCOUNT),
    ])
    [candidate] = res.candidates
    assert candidate.score == 0.3


def test_entity_type_hint_sets_the_type_without_the_cloud_entity():
    iac = make_obs("terraform", "aws_instance.web", entity_type=EntityType.INFRASTRUCTURE, arn=WEB_ARN,
                   entity_type_hint="compute")
    [entity] = resolve_identities([iac]).entities
    assert entity.type == EntityType.COMPUTE and entity.id == WEB_ID
