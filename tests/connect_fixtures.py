"""
Static fixture data for the orbis.connect tests -- no live AWS/Terraform/GitHub.

The scenario: one EC2 instance ("web-1") in one subnet, seen by an AWS API
connector and by a Terraform state connector.
"""
from datetime import UTC, datetime

from orbis.connect.models import EntityType, Observation

T0 = datetime(2026, 1, 1, tzinfo=UTC)
T1 = datetime(2026, 1, 2, tzinfo=UTC)

ACCOUNT = "111111111111"
REGION = "us-east-1"
WEB_ARN = f"arn:aws:ec2:{REGION}:{ACCOUNT}:instance/i-0aaa"
OTHER_WEB_ARN = f"arn:aws:ec2:{REGION}:{ACCOUNT}:instance/i-0ccc"
SUBNET_ARN = f"arn:aws:ec2:{REGION}:{ACCOUNT}:subnet/subnet-0bbb"

WEB = {
    "arn": WEB_ARN, "name": "web-1", "provider": "aws", "region": REGION, "account": ACCOUNT,
    "ip_addresses": ["10.0.1.5"], "tags": {"app": "web", "env": "prod"},
}


def make_obs(source, external_id, *, entity_type=EntityType.COMPUTE, observed_at=T0,
             relationships=(), **attributes) -> Observation:
    """Build an Observation; an attribute passed as None is left out."""
    return Observation(
        source=source,
        source_type={"aws": "api", "terraform": "iac"}.get(source, "fixture"),
        observed_at=observed_at,
        external_id=external_id,
        entity_type=entity_type,
        attributes={k: v for k, v in attributes.items() if v is not None},
        relationships=list(relationships),
        provenance={"fixture": "connect_fixtures"},
    )


def aws_web(**overrides) -> Observation:
    attrs = {**WEB, **overrides}
    return make_obs("aws", attrs.pop("external_id", WEB_ARN), **attrs)


def tf_web(**overrides) -> Observation:
    attrs = {**WEB, "observed_at": T1, **overrides}
    return make_obs("terraform", attrs.pop("external_id", "aws_instance.web"), **attrs)


def aws_subnet(**overrides) -> Observation:
    attrs = {"arn": SUBNET_ARN, "name": "main", "provider": "aws", "region": REGION, "account": ACCOUNT}
    return make_obs("aws", SUBNET_ARN, entity_type=EntityType.NETWORK, **{**attrs, **overrides})


def tf_subnet(**overrides) -> Observation:
    attrs = {"arn": SUBNET_ARN, "name": "main", "provider": "aws", "region": REGION, "account": ACCOUNT}
    return make_obs("terraform", "aws_subnet.main", entity_type=EntityType.NETWORK,
                    observed_at=T1, **{**attrs, **overrides})


def member_of(target, relationship_class, **extra) -> dict:
    return {"relationship_type": "MEMBER_OF", "target": target,
            "relationship_class": relationship_class, **extra}
