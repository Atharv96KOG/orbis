"""
Read-only AWS connector.

Uses boto3 and, unless a Session is passed in, the standard credential chain
(environment, shared config/credentials files, SSO, container and instance
roles). Every client is wrapped in ReadOnlyClient, so only describe_*/list_*/
get_* operations (plus sts:AssumeRole, to reach other accounts) can be
called -- nothing that creates, changes or deletes. Clients use botocore's
standard retry mode and connect/read timeouts.

By default it scans the account the credentials belong to. Given `accounts`
and/or `organization=True` it scans each of those accounts instead, assuming
`role_name` in every account other than the caller's own; with
`organization=True` it also emits the organization (org CONTAINS account),
listing ACTIVE accounts via organizations:ListAccounts. An account whose role
can't be assumed is skipped with a warning.

Per account it emits the account, its enabled regions (account CONTAINS
region), then whatever each collector finds. All relationships are
structural: each comes from a field in an API response that states it
directly, and carries that field as evidence. Access denied for any one part
of the scan is a warning, not a failure (see `warnings`).

Every credential it holds, including refreshed assumed-role credentials, is
registered with orbis.connect.secrets so the CLI can redact it.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

import boto3
import botocore.session
from botocore.config import Config
from botocore.credentials import (
    AssumeRoleCredentialFetcher,
    DeferredRefreshableCredentials,
)
from botocore.exceptions import ClientError

from orbis.connect import secrets
from orbis.connect.connectors.aws.awslambda import LambdaCollector
from orbis.connect.connectors.aws.collector import (
    DENIED_CODES,
    AwsContext,
    Collector,
    ReadOnlyClient,
    edge,
    error_code,
    paginate,
)
from orbis.connect.connectors.aws.dynamodb import DynamoDbCollector
from orbis.connect.connectors.aws.ec2 import Ec2Collector
from orbis.connect.connectors.aws.ecr import EcrCollector
from orbis.connect.connectors.aws.eks import EksCollector
from orbis.connect.connectors.aws.elbv2 import Elbv2Collector
from orbis.connect.connectors.aws.iam import IamCollector
from orbis.connect.connectors.aws.rds import RdsCollector
from orbis.connect.connectors.aws.route53 import Route53Collector
from orbis.connect.connectors.aws.s3 import S3Collector
from orbis.connect.connectors.aws.sns import SnsCollector
from orbis.connect.connectors.aws.sqs import SqsCollector
from orbis.connect.connectors.base import Connector
from orbis.connect.models import EntityType, Observation, RelationshipType

DEFAULT_COLLECTORS: tuple[type[Collector], ...] = (
    Ec2Collector, EksCollector, Elbv2Collector, RdsCollector, LambdaCollector, SqsCollector,
    SnsCollector, DynamoDbCollector, EcrCollector, S3Collector, Route53Collector, IamCollector,
)

CLIENT_CONFIG = Config(
    retries={"mode": "standard", "max_attempts": 8},
    connect_timeout=10,
    read_timeout=60,
    user_agent_extra="orbis-connect",
)

LOAD_BALANCER = "AWS::ElasticLoadBalancingV2::LoadBalancer"

SessionFactory = Callable[[str, str], boto3.Session]  # (account id, role ARN) -> session


def register_credentials(session: boto3.Session) -> None:
    """Tell the redactor about the credentials a session resolves to, wherever they came from."""
    creds = session.get_credentials()
    if creds is not None:
        frozen = creds.get_frozen_credentials()
        secrets.register(frozen.access_key, frozen.secret_key, frozen.token)


class AwsConnector(Connector):
    def __init__(self, session: boto3.Session | None = None, regions: list[str] | None = None,
                 collectors: tuple[type[Collector], ...] = DEFAULT_COLLECTORS, source: str = "aws",
                 accounts: list[str] | None = None, organization: bool = False, role_name: str | None = None,
                 session_factory: SessionFactory | None = None):
        if (accounts or organization) and not role_name and session_factory is None:
            raise ValueError("role_name is required to scan accounts other than the caller's")
        self.session = session or boto3.Session()
        self.regions = regions  # None = every region enabled for each account
        self.collectors = [c() for c in collectors]
        self.source = source
        self.accounts = accounts or []
        self.organization = organization
        self.role_name = role_name
        self.session_factory = session_factory or self._assume_role
        self.home_region = self.session.region_name or "us-east-1"
        self.partition = "aws"
        self._sessions: dict[str | None, boto3.Session] = {None: self.session}
        self._clients: dict[tuple[str | None, str, str], ReadOnlyClient] = {}

    def client(self, service: str, region: str | None = None, account: str | None = None) -> ReadOnlyClient:
        """A read-only client; account=None means the caller's own account."""
        key = (account, service, region or self.home_region)
        if key not in self._clients:
            session = self._session(account)
            self._clients[key] = ReadOnlyClient(session.client(service, region_name=key[2], config=CLIENT_CONFIG))
        return self._clients[key]

    def _session(self, account: str | None) -> boto3.Session:
        if account not in self._sessions:
            role_arn = f"arn:{self.partition}:iam::{account}:role/{self.role_name}"
            self._sessions[account] = self.session_factory(account, role_arn)
        return self._sessions[account]

    def _assume_role(self, account: str, role_arn: str) -> boto3.Session:
        """A session for `role_arn` whose credentials refresh themselves before they expire."""
        fetcher = AssumeRoleCredentialFetcher(
            client_creator=lambda service, **kwargs: self.client("sts"),
            source_credentials=self.session.get_credentials(),
            role_arn=role_arn,
            extra_args={"RoleSessionName": "orbis-connect"},
        )

        def refresh():
            creds = fetcher.fetch_credentials()
            secrets.register(creds["access_key"], creds["secret_key"], creds["token"])
            return creds

        assumed = botocore.session.Session()
        assumed._credentials = DeferredRefreshableCredentials(refresh_using=refresh, method="assume-role")
        return boto3.Session(botocore_session=assumed, region_name=self.home_region)

    def collect(self) -> list[Observation]:
        self._warnings: list[str] = []
        observed_at = datetime.now(UTC)
        register_credentials(self.session)

        caller = self.client("sts").get_caller_identity()
        base_account, self.partition = caller["Account"], caller["Arn"].split(":")[1]

        observations: list[Observation] = []
        names: dict[str, str | None] = {}
        targets = set(self.accounts)
        if self.organization:
            org_observation, names = self._organization(base_account, observed_at)
            observations.append(org_observation)
            targets |= set(names)
        targets = sorted(targets) or [base_account]

        for account in targets:
            key = None if account == base_account else account
            try:
                observations += self._collect_account(key, account, names.get(account), observed_at)
            except ClientError as e:
                if key is None or error_code(e) not in DENIED_CODES:
                    raise
                self._warnings.append(f"{account}: could not assume {self.role_name}: {error_code(e)}; skipped")

        _link_aliases(observations)
        return observations

    def _organization(self, base_account: str, observed_at: datetime) -> tuple[Observation, dict[str, str | None]]:
        orgs = self.client("organizations")
        org = orgs.describe_organization()["Organization"]
        members = {
            a["Id"]: a.get("Name")  # Email is never copied
            for a in paginate(orgs, "list_accounts", "Accounts")
            if (a.get("State") or a.get("Status")) == "ACTIVE"
        }
        ctx = AwsContext(self.source, base_account, self.partition, [], observed_at, self.client)
        observation = ctx.observation(org["Arn"], EntityType.CLOUD, "AWS::Organizations::Organization", None, {
            "arn": org["Arn"], "provider_id": org["Id"], "name": org["Id"],
            "management_account": org.get("MasterAccountId"),
        }, [edge(org["Arn"], RelationshipType.CONTAINS, a, "organizations:ListAccounts") for a in sorted(members)])
        return observation, members

    def _collect_account(self, key: str | None, account: str, name: str | None,
                         observed_at: datetime) -> list[Observation]:
        enabled = [r["RegionName"] for r in self.client("ec2", None, key).describe_regions()["Regions"]]
        regions = sorted(r for r in enabled if self.regions is None or r in self.regions)
        ctx = AwsContext(self.source, account, self.partition, regions, observed_at,
                         lambda service, region: self.client(service, region, key), self._warnings)
        if self.regions is not None and (missing := sorted(set(self.regions) - set(enabled))):
            self._warnings.append(f"{account}: regions not enabled, skipped: {', '.join(missing)}")

        observations = [ctx.observation(account, EntityType.CLOUD, "AWS::Account", None,
                                        {"provider_id": account, "name": name or account}, [])]
        observations += [
            ctx.observation(ctx.region_id(r), EntityType.CLOUD, "AWS::Region", r, {"name": r},
                            [edge(account, RelationshipType.CONTAINS, ctx.region_id(r), "ec2:DescribeRegions")])
            for r in regions
        ]
        for collector in self.collectors:
            for region in (regions if collector.regional else [None]):
                observations += ctx.guarded(type(collector).__name__, region,
                                            lambda: collector.collect(ctx, region))  # noqa: B023 -- called at once
        return observations


def _dns(name: str) -> str:
    return name.lower().rstrip(".").removeprefix("dualstack.")


def _link_aliases(observations: list[Observation]) -> None:
    """A Route53 alias names its target by DNS name; link it to the load balancer with that name."""
    load_balancers = {
        _dns(o.attributes["dns_name"]): o.external_id
        for o in observations
        if o.attributes.get("aws_type") == LOAD_BALANCER and o.attributes.get("dns_name")
    }
    for o in observations:
        target = load_balancers.get(o.attributes.get("alias_dns_name", ""))
        if target:
            o.relationships.append(edge(o.external_id, RelationshipType.ROUTES_TO, target,
                                        "route53:ListResourceRecordSets AliasTarget.DNSName"))
