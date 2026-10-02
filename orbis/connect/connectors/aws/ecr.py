"""ECR collector: container image repositories."""
from __future__ import annotations

from orbis.connect.connectors.aws.collector import AwsContext, Collector, edge, paginate
from orbis.connect.models import EntityType, Observation, RelationshipType


class EcrCollector(Collector):
    def collect(self, ctx: AwsContext, region: str | None) -> list[Observation]:
        ecr = ctx.client("ecr", region)
        observations = []
        for repo in paginate(ecr, "describe_repositories", "repositories"):
            arn = repo["repositoryArn"]
            observations.append(ctx.observation(arn, EntityType.CONTAINER, "AWS::ECR::Repository", region, {
                "arn": arn, "name": repo["repositoryName"], "uri": repo.get("repositoryUri"),
                "image_tag_mutability": repo.get("imageTagMutability"),
            }, [edge(ctx.region_id(region), RelationshipType.CONTAINS, arn, "ecr:DescribeRepositories")]))
        return observations
