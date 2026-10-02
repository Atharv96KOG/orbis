"""
Route53 collector: hosted zones and their record sets. Global.

Record values are copied only where they're addresses (A/AAAA) or host names
(CNAME). TXT, MX, SRV and other values are never copied: TXT records in
particular routinely hold verification tokens and DKIM keys. An alias
record's target DNS name is kept so the connector can link it to the load
balancer with that name.
"""
from __future__ import annotations

from orbis.connect.connectors.aws.collector import AwsContext, Collector, edge, paginate
from orbis.connect.models import EntityType, Observation, RelationshipType

COPIED_VALUE_TYPES = {"A", "AAAA", "CNAME"}


class Route53Collector(Collector):
    regional = False

    def collect(self, ctx: AwsContext, region: str | None) -> list[Observation]:
        r53 = ctx.client("route53", None)
        observations = []
        for zone in paginate(r53, "list_hosted_zones", "HostedZones"):
            zone_id = zone["Id"].rsplit("/", 1)[-1]
            arn = f"arn:{ctx.partition}:route53:::hostedzone/{zone_id}"
            private = zone.get("Config", {}).get("PrivateZone", False)
            relationships = [edge(ctx.account, RelationshipType.CONTAINS, arn, "route53:ListHostedZones")]
            if private:
                relationships += [
                    edge(arn, RelationshipType.ASSOCIATED_WITH, v["VPCId"], "route53:GetHostedZone VPCs")
                    for v in r53.get_hosted_zone(Id=zone["Id"]).get("VPCs", [])
                ]
            observations.append(ctx.observation(arn, EntityType.NETWORK, "AWS::Route53::HostedZone", None, {
                "arn": arn, "provider_id": zone_id, "name": zone["Name"].rstrip("."), "private_zone": private,
            }, relationships))

            for rr in paginate(r53, "list_resource_record_sets", "ResourceRecordSets", HostedZoneId=zone["Id"]):
                name, rtype = rr["Name"].rstrip("."), rr["Type"]
                record_id = f"{zone_id}/{name}/{rtype}" + (f"/{rr['SetIdentifier']}" if rr.get("SetIdentifier") else "")
                attributes = {"name": name, "record_type": rtype}
                alias = rr.get("AliasTarget")
                if alias:
                    attributes["alias_dns_name"] = alias["DNSName"].lower().rstrip(".").removeprefix("dualstack.")
                elif rtype in COPIED_VALUE_TYPES:
                    attributes["values"] = [r["Value"] for r in rr.get("ResourceRecords", [])]
                observations.append(ctx.observation(record_id, EntityType.NETWORK, "AWS::Route53::RecordSet", None,
                                                    attributes, [edge(arn, RelationshipType.CONTAINS, record_id,
                                                                      "route53:ListResourceRecordSets")]))
        return observations
