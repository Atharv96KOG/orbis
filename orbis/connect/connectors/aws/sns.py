"""SNS collector: topics, and the queues and functions subscribed to them."""
from __future__ import annotations

from orbis.connect.connectors.aws.collector import (
    AwsContext,
    Collector,
    edge,
    paginate,
    unqualified_lambda_arn,
)
from orbis.connect.models import EntityType, Observation, RelationshipType


class SnsCollector(Collector):
    def collect(self, ctx: AwsContext, region: str | None) -> list[Observation]:
        sns = ctx.client("sns", region)
        topics = {
            t["TopicArn"]: [edge(ctx.region_id(region), RelationshipType.CONTAINS, t["TopicArn"], "sns:ListTopics")]
            for t in paginate(sns, "list_topics", "Topics")
        }
        for sub in paginate(sns, "list_subscriptions", "Subscriptions"):
            # Endpoint is only read for sqs/lambda subscriptions, where it's a resource ARN.
            # http(s), email and sms endpoints (URLs with tokens, addresses, numbers) are never copied.
            protocol, topic = sub.get("Protocol"), sub.get("TopicArn")
            if protocol not in ("sqs", "lambda") or topic not in topics:
                continue
            target = sub["Endpoint"] if protocol == "sqs" else unqualified_lambda_arn(sub["Endpoint"])
            topics[topic].append(edge(topic, RelationshipType.ROUTES_TO, target, "sns:ListSubscriptions Endpoint"))

        return [
            ctx.observation(arn, EntityType.MESSAGING, "AWS::SNS::Topic", region,
                            {"arn": arn, "name": arn.rsplit(":", 1)[-1]}, relationships)
            for arn, relationships in topics.items()
        ]
