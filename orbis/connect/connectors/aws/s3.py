"""S3 collector: buckets and their tags. Global -- one ListBuckets call covers every region."""
from __future__ import annotations

from botocore.exceptions import ClientError

from orbis.connect.connectors.aws.collector import (
    DENIED_CODES,
    AwsContext,
    Collector,
    ReadOnlyClient,
    edge,
    error_code,
    paginate,
    tag_dict,
)
from orbis.connect.models import EntityType, Observation, RelationshipType


class S3Collector(Collector):
    regional = False

    def collect(self, ctx: AwsContext, region: str | None) -> list[Observation]:
        # Bucket names, regions and tags only: no objects, policies or ACLs are read.
        s3 = ctx.client("s3", None)
        observations = []
        tags_denied = 0
        for bucket in paginate(s3, "list_buckets", "Buckets"):
            name = bucket["Name"]
            bucket_region = bucket.get("BucketRegion") or _location(s3, name)
            if bucket_region not in ctx.regions:
                continue
            tags = _tags(s3, name)
            tags_denied += tags is None
            arn = bucket.get("BucketArn") or f"arn:{ctx.partition}:s3:::{name}"
            observations.append(ctx.observation(arn, EntityType.STORAGE, "AWS::S3::Bucket", bucket_region, {
                "arn": arn, "provider_id": name, "name": name, "tags": tags,
            }, [edge(ctx.region_id(bucket_region), RelationshipType.CONTAINS, arn, "s3:ListBuckets BucketRegion")]))
        if tags_denied:
            ctx.denied(f"s3:GetBucketTagging for {tags_denied} buckets", None, "AccessDenied")
        return observations


def _location(s3: ReadOnlyClient, name: str) -> str:
    # Older API responses omit BucketRegion; GetBucketLocation reports us-east-1
    # as an empty constraint and eu-west-1 as the legacy "EU".
    constraint = s3.get_bucket_location(Bucket=name).get("LocationConstraint")
    return {None: "us-east-1", "": "us-east-1", "EU": "eu-west-1"}.get(constraint, constraint)


def _tags(s3: ReadOnlyClient, name: str) -> dict[str, str] | None:
    """The bucket's tags; {} if it has none; None if reading them was denied."""
    try:
        return tag_dict(s3.get_bucket_tagging(Bucket=name).get("TagSet"))
    except ClientError as e:
        if error_code(e) == "NoSuchTagSet":
            return {}
        if error_code(e) in DENIED_CODES:
            return None
        raise
