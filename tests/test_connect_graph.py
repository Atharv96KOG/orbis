"""Tests for orbis.connect.graph and the end-to-end pipeline."""
import pytest
from connect_fixtures import (
    ACCOUNT,
    REGION,
    SUBNET_ARN,
    WEB_ARN,
    aws_subnet,
    aws_web,
    make_obs,
    member_of,
    tf_subnet,
    tf_web,
)

from orbis.connect.graph import build_graph
from orbis.connect.identity import resolve_identities
from orbis.connect.models import EntityType, entity_id
from orbis.connect.pipeline import run_connect
from orbis.connect.relationships import resolve_relationships
from orbis.connect.validate import GraphValidationError

WEB_ID = entity_id(EntityType.COMPUTE, "arn", WEB_ARN)
SUBNET_ID = entity_id(EntityType.NETWORK, "arn", SUBNET_ARN)


def test_pipeline_builds_graph_from_fixture_observations():
    result = run_connect([
        aws_web(relationships=[member_of(SUBNET_ARN, "structural")]),
        aws_subnet(),
        tf_web(relationships=[member_of("aws_subnet.main", "declared")]),
        tf_subnet(),
        make_obs("github", "acme/web", name="web-1", region=REGION, account=ACCOUNT),
    ])
    g = result.graph

    assert set(g.nodes) == {WEB_ID, SUBNET_ID, entity_id(EntityType.COMPUTE, "github", "acme/web")}
    assert g.nodes[WEB_ID]["sources"] == ["aws", "terraform"]
    assert g.number_of_edges(WEB_ID, SUBNET_ID) == 2  # one per reporting source

    # the GitHub record looks like web-1 but isn't proven to be: kept apart, flagged
    [candidate] = result.candidates
    assert WEB_ID in (candidate.entity_a, candidate.entity_b)
    assert result.unresolved == []


def test_pipeline_surfaces_unresolved_references():
    result = run_connect([aws_web(relationships=[member_of("nope", "structural")])])
    assert result.graph.number_of_edges() == 0
    assert len(result.unresolved) == 1


def test_build_graph_refuses_invalid_input():
    observations = [aws_web(relationships=[member_of(SUBNET_ARN, "structural")]), aws_subnet()]
    identity = resolve_identities(observations)
    rels, _ = resolve_relationships(observations, identity.index)
    without_subnet = [e for e in identity.entities if e.id != SUBNET_ID]

    with pytest.raises(GraphValidationError):
        build_graph(without_subnet, rels)
