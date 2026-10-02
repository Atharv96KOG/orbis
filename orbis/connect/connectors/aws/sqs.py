"""SQS collector: queues, their tags and dead-letter queues."""
from __future__ import annotations

import json

from orbis.connect.connectors.aws.collector import AwsContext, Collector, edge, paginate
from orbis.connect.models import EntityType, Observation, RelationshipType


class SqsCollector(Collector):
    def collect(self, ctx: AwsContext, region: str | None) -> list[Observation]:
        sqs = ctx.client("sqs", region)
        observations = []
        for url in paginate(sqs, "list_queues", "QueueUrls"):
            # only these two attributes are requested -- never Policy
            attrs = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn", "RedrivePolicy"])["Attributes"]
            arn = attrs["QueueArn"]
            relationships = [edge(ctx.region_id(region), RelationshipType.CONTAINS, arn, "sqs:ListQueues")]
            dlq = json.loads(attrs["RedrivePolicy"]).get("deadLetterTargetArn") if attrs.get("RedrivePolicy") else None
            if dlq:
                relationships.append(edge(arn, RelationshipType.ROUTES_TO, dlq,
                                          "sqs:GetQueueAttributes RedrivePolicy.deadLetterTargetArn"))
            tags = sqs.list_queue_tags(QueueUrl=url).get("Tags", {})
            observations.append(ctx.observation(arn, EntityType.MESSAGING, "AWS::SQS::Queue", region, {
                "arn": arn, "provider_id": url, "name": arn.rsplit(":", 1)[-1], "tags": tags,
            }, relationships))
        return observations
