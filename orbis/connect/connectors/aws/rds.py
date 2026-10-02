"""RDS collector: DB instances and DB clusters (Aurora, and the Neptune/DocumentDB clusters RDS also reports)."""
from __future__ import annotations

from orbis.connect.connectors.aws.collector import (
    AwsContext,
    Collector,
    ReadOnlyClient,
    edge,
    paginate,
    tag_dict,
)
from orbis.connect.models import EntityType, Observation, RelationshipType

CONTAINS = RelationshipType.CONTAINS
ASSOCIATED_WITH = RelationshipType.ASSOCIATED_WITH


class RdsCollector(Collector):
    def collect(self, ctx: AwsContext, region: str | None) -> list[Observation]:
        rds = ctx.client("rds", region)
        return [
            *ctx.guarded("rds:DescribeDBInstances", region, lambda: _instances(ctx, rds, region)),
            *ctx.guarded("rds:DescribeDBClusters", region, lambda: _clusters(ctx, rds, region)),
        ]


def _instances(ctx: AwsContext, rds: ReadOnlyClient, region: str):
    for db in paginate(rds, "describe_db_instances", "DBInstances"):
        # MasterUsername, MasterUserSecret and Endpoint are deliberately not copied
        arn = db["DBInstanceArn"]
        relationships = []
        vpc_id = db.get("DBSubnetGroup", {}).get("VpcId")
        if vpc_id:
            relationships.append(edge(vpc_id, CONTAINS, arn, "rds:DescribeDBInstances DBSubnetGroup.VpcId"))
        relationships += [
            edge(arn, ASSOCIATED_WITH, g["VpcSecurityGroupId"], "rds:DescribeDBInstances VpcSecurityGroups")
            for g in db.get("VpcSecurityGroups", [])
        ]
        yield ctx.observation(arn, EntityType.DATABASE, "AWS::RDS::DBInstance", region, {
            "arn": arn, "provider_id": db.get("DbiResourceId"), "name": db["DBInstanceIdentifier"],
            "tags": tag_dict(db.get("TagList")), "engine": db.get("Engine"),
            "engine_version": db.get("EngineVersion"), "instance_class": db.get("DBInstanceClass"),
            "status": db.get("DBInstanceStatus"), "availability_zone": db.get("AvailabilityZone"),
            "cluster": db.get("DBClusterIdentifier"),
        }, relationships)


def _clusters(ctx: AwsContext, rds: ReadOnlyClient, region: str):
    for cluster in paginate(rds, "describe_db_clusters", "DBClusters"):
        # MasterUsername, MasterUserSecret and the endpoints are deliberately not copied
        arn = cluster["DBClusterArn"]
        relationships = [edge(ctx.region_id(region), CONTAINS, arn, "rds:DescribeDBClusters")]
        relationships += [
            edge(arn, CONTAINS, ctx.arn("rds", region, f"db:{m['DBInstanceIdentifier']}"),
                 "rds:DescribeDBClusters DBClusterMembers")
            for m in cluster.get("DBClusterMembers", [])
        ]
        relationships += [
            edge(arn, ASSOCIATED_WITH, g["VpcSecurityGroupId"], "rds:DescribeDBClusters VpcSecurityGroups")
            for g in cluster.get("VpcSecurityGroups", [])
        ]
        yield ctx.observation(arn, EntityType.DATABASE, "AWS::RDS::DBCluster", region, {
            "arn": arn, "provider_id": cluster.get("DbClusterResourceId"), "name": cluster["DBClusterIdentifier"],
            "tags": tag_dict(cluster.get("TagList")), "engine": cluster.get("Engine"),
            "engine_version": cluster.get("EngineVersion"), "status": cluster.get("Status"),
        }, relationships)
