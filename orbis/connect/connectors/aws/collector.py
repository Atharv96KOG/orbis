"""
Collector interface for the AWS connector, plus the context and helpers all
collectors share.

A collector covers one AWS service. Adding one is: subclass Collector in its
own module, then list it in `connector.DEFAULT_COLLECTORS`. Regional
collectors run once per scanned region; global ones (S3, Route53, IAM) set
`regional = False` and run once per account with region=None.

Collectors copy an explicit allowlist of fields from each response, never a
whole response, so a secret-bearing field can't slip in by default.

An access-denied error doesn't fail the scan: `AwsContext.guarded` records it
as a warning and the scan carries on without that part. Any other error
propagates.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from botocore.exceptions import ClientError

from orbis.connect.models import (
    EntityType,
    Observation,
    RelationshipClass,
    RelationshipType,
)

READ_ONLY_PREFIXES = ("describe_", "list_", "get_")
# Not describe/list/get, but read-only in effect: they only obtain credentials.
READ_ONLY_EXCEPTIONS = {("sts", "assume_role")}

DENIED_CODES = {
    "AccessDenied", "AccessDeniedException", "UnauthorizedOperation", "AuthorizationError",
    "AuthorizationErrorException", "UnauthorizedException", "OptInRequired", "SubscriptionRequiredException",
}


def error_code(e: ClientError) -> str:
    return e.response.get("Error", {}).get("Code", "")


class ReadOnlyClient:
    """A boto3 client that refuses every operation not named describe_*/list_*/get_*."""

    def __init__(self, client):
        self._client = client

    def __getattr__(self, name: str):
        service = self._client.meta.service_model.service_name
        if (name in ("meta", "exceptions", "can_paginate") or name.startswith(READ_ONLY_PREFIXES)
                or (service, name) in READ_ONLY_EXCEPTIONS):
            return getattr(self._client, name)
        raise PermissionError(f"AWS connector is read-only: refusing {service}.{name}")


@dataclass
class AwsContext:
    source: str
    account: str
    partition: str
    regions: list[str]
    observed_at: datetime
    client: Callable[[str, str | None], ReadOnlyClient]
    warnings: list[str] = field(default_factory=list)

    def arn(self, service: str, region: str, resource: str, account: str | None = None) -> str:
        return f"arn:{self.partition}:{service}:{region}:{account or self.account}:{resource}"

    def region_id(self, region: str, account: str | None = None) -> str:
        return f"{account or self.account}:{region}"

    def guarded(self, label: str, region: str | None,
                produce: Callable[[], Iterable[Observation]]) -> list[Observation]:
        """Run one part of a scan; on access denied, warn and return nothing instead of failing."""
        try:
            return list(produce())
        except ClientError as e:
            if error_code(e) not in DENIED_CODES:
                raise
            self.denied(label, region, error_code(e))
            return []

    def denied(self, label: str, region: str | None, code: str) -> None:
        self.warnings.append(f"{self.account}/{region or 'global'}: {label}: {code}; skipped")

    def observation(self, external_id: str, entity_type: EntityType, aws_type: str, region: str | None,
                    attributes: dict[str, Any], relationships: list[dict[str, Any]]) -> Observation:
        attrs = {"provider": "aws", "aws_type": aws_type, "account": self.account, "region": region, **attributes}
        return Observation(
            source=self.source,
            source_type="api",
            observed_at=self.observed_at,
            external_id=external_id,
            entity_type=entity_type,
            attributes={k: v for k, v in attrs.items() if v is not None},
            relationships=relationships,
            provenance={"aws_type": aws_type, "region": region},
        )


class Collector(ABC):
    regional = True

    @abstractmethod
    def collect(self, ctx: AwsContext, region: str | None) -> list[Observation]:
        """Observations for this service in `region` (None for a global collector)."""


def edge(source: str, relationship_type: RelationshipType, target: str, evidence: str) -> dict[str, Any]:
    """A structural relationship between two external IDs, with the API field that proves it."""
    return {
        "from": source,
        "relationship_type": relationship_type,
        "target": target,
        "relationship_class": RelationshipClass.STRUCTURAL,
        "evidence": [evidence],
    }


def paginate(client: ReadOnlyClient, operation: str, key: str, **params) -> Iterator[dict[str, Any]]:
    for page in client.get_paginator(operation).paginate(**params):
        yield from page.get(key, [])


def tag_dict(tags: list[dict[str, str]] | None) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in tags or []}


def unqualified_lambda_arn(arn: str) -> str:
    # arn:aws:lambda:region:account:function:name[:version-or-alias] -> without the qualifier
    return ":".join(arn.split(":")[:7])
