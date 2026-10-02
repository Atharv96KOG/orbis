"""EKS collector: clusters and their managed node groups."""
from __future__ import annotations

from orbis.connect.connectors.aws.collector import AwsContext, Collector, edge, paginate
from orbis.connect.models import EntityType, Observation, RelationshipType

CONTAINS = RelationshipType.CONTAINS
ASSOCIATED_WITH = RelationshipType.ASSOCIATED_WITH


class EksCollector(Collector):
    def collect(self, ctx: AwsContext, region: str | None) -> list[Observation]:
        eks = ctx.client("eks", region)
        observations = []
        for name in paginate(eks, "list_clusters", "clusters"):
            # certificateAuthority, identity.oidc and endpoint are deliberately not copied
            cluster = eks.describe_cluster(name=name)["cluster"]
            arn, vpc = cluster["arn"], cluster.get("resourcesVpcConfig", {})
            relationships = []
            if vpc.get("vpcId"):
                relationships.append(edge(vpc["vpcId"], CONTAINS, arn, "eks:DescribeCluster resourcesVpcConfig.vpcId"))
            relationships += [
                edge(arn, ASSOCIATED_WITH, s, "eks:DescribeCluster resourcesVpcConfig.subnetIds")
                for s in vpc.get("subnetIds", [])
            ]
            relationships += [
                edge(arn, ASSOCIATED_WITH, g, "eks:DescribeCluster resourcesVpcConfig.securityGroupIds")
                for g in [*vpc.get("securityGroupIds", []), vpc.get("clusterSecurityGroupId")] if g
            ]
            if cluster.get("roleArn"):
                relationships.append(edge(arn, ASSOCIATED_WITH, cluster["roleArn"], "eks:DescribeCluster roleArn"))
            observations.append(ctx.observation(arn, EntityType.CONTAINER, "AWS::EKS::Cluster", region, {
                "arn": arn, "name": cluster["name"], "tags": cluster.get("tags"),
                "version": cluster.get("version"), "status": cluster.get("status"),
            }, relationships))

            for ng_name in paginate(eks, "list_nodegroups", "nodegroups", clusterName=name):
                ng = eks.describe_nodegroup(clusterName=name, nodegroupName=ng_name)["nodegroup"]
                ng_arn = ng["nodegroupArn"]
                ng_relationships = [edge(arn, CONTAINS, ng_arn, "eks:DescribeNodegroup clusterName")]
                ng_relationships += [
                    edge(ng_arn, ASSOCIATED_WITH, s, "eks:DescribeNodegroup subnets") for s in ng.get("subnets", [])
                ]
                if ng.get("nodeRole"):
                    ng_relationships.append(edge(ng_arn, ASSOCIATED_WITH, ng["nodeRole"], "eks:DescribeNodegroup nodeRole"))
                observations.append(ctx.observation(ng_arn, EntityType.COMPUTE, "AWS::EKS::Nodegroup", region, {
                    "arn": ng_arn, "name": ng["nodegroupName"], "tags": ng.get("tags"),
                    "status": ng.get("status"), "instance_types": ng.get("instanceTypes"),
                }, ng_relationships))
        return observations
