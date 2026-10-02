"""DynamoDB collector: tables."""
from __future__ import annotations

from orbis.connect.connectors.aws.collector import AwsContext, Collector, edge, paginate
from orbis.connect.models import EntityType, Observation, RelationshipType


class DynamoDbCollector(Collector):
    def collect(self, ctx: AwsContext, region: str | None) -> list[Observation]:
        ddb = ctx.client("dynamodb", region)
        observations = []
        for name in paginate(ddb, "list_tables", "TableNames"):
            table = ddb.describe_table(TableName=name)["Table"]  # metadata only; items are never read
            arn = table["TableArn"]
            observations.append(ctx.observation(arn, EntityType.DATABASE, "AWS::DynamoDB::Table", region, {
                "arn": arn, "name": table["TableName"], "status": table.get("TableStatus"),
                "billing_mode": table.get("BillingModeSummary", {}).get("BillingMode"),
            }, [edge(ctx.region_id(region), RelationshipType.CONTAINS, arn, "dynamodb:ListTables")]))
        return observations
