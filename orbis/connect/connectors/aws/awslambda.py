"""Lambda collector: functions, and the SQS queues / DynamoDB streams they consume."""
from __future__ import annotations

from orbis.connect.connectors.aws.collector import (
    AwsContext,
    Collector,
    edge,
    paginate,
    unqualified_lambda_arn,
)
from orbis.connect.models import EntityType, Observation, RelationshipType

CONTAINS = RelationshipType.CONTAINS
ASSOCIATED_WITH = RelationshipType.ASSOCIATED_WITH


class LambdaCollector(Collector):
    def collect(self, ctx: AwsContext, region: str | None) -> list[Observation]:
        lam = ctx.client("lambda", region)
        functions: dict[str, tuple[dict, list]] = {}
        for fn in paginate(lam, "list_functions", "Functions"):
            # ListFunctions returns Environment (variables often hold secrets); it is never copied.
            arn = unqualified_lambda_arn(fn["FunctionArn"])
            vpc = fn.get("VpcConfig") or {}
            if vpc.get("VpcId"):
                relationships = [edge(vpc["VpcId"], CONTAINS, arn, "lambda:ListFunctions VpcConfig.VpcId")]
            else:
                relationships = [edge(ctx.region_id(region), CONTAINS, arn, "lambda:ListFunctions")]
            relationships += [edge(arn, ASSOCIATED_WITH, s, "lambda:ListFunctions VpcConfig.SubnetIds")
                              for s in vpc.get("SubnetIds", [])]
            relationships += [edge(arn, ASSOCIATED_WITH, g, "lambda:ListFunctions VpcConfig.SecurityGroupIds")
                              for g in vpc.get("SecurityGroupIds", [])]
            if fn.get("Role"):
                relationships.append(edge(arn, ASSOCIATED_WITH, fn["Role"], "lambda:ListFunctions Role"))
            functions[arn] = (fn, relationships)

        for mapping in paginate(lam, "list_event_source_mappings", "EventSourceMappings"):
            fn_arn = unqualified_lambda_arn(mapping.get("FunctionArn", ""))
            consumed = _consumed(mapping.get("EventSourceArn", ""))
            if fn_arn in functions and consumed:
                functions[fn_arn][1].append(edge(fn_arn, RelationshipType.CONSUMES, consumed,
                                                 "lambda:ListEventSourceMappings EventSourceArn"))

        return [
            ctx.observation(arn, EntityType.COMPUTE, "AWS::Lambda::Function", region, {
                "arn": arn, "name": fn["FunctionName"], "runtime": fn.get("Runtime"),
                "package_type": fn.get("PackageType"),
            }, relationships)
            for arn, (fn, relationships) in functions.items()
        ]


def _consumed(source_arn: str) -> str | None:
    """The collected entity an event source belongs to: an SQS queue, or the table behind a DynamoDB stream."""
    if ":sqs:" in source_arn:
        return source_arn
    if ":dynamodb:" in source_arn and "/stream/" in source_arn:
        return source_arn.split("/stream/", 1)[0]
    return None  # Kinesis, Kafka, MQ...: not collected, so no edge
