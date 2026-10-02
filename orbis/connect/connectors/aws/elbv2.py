"""ELBv2 collector: load balancers, target groups, their tags, and what each target group routes to."""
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
ROUTES_TO = RelationshipType.ROUTES_TO

TAGS_PER_CALL = 20  # DescribeTags limit
ROUTABLE_TARGET_TYPES = {"instance", "lambda", "alb"}  # their target Ids are collected entities; "ip" targets aren't


class Elbv2Collector(Collector):
    def collect(self, ctx: AwsContext, region: str | None) -> list[Observation]:
        elb = ctx.client("elbv2", region)
        lbs = ctx.guarded("elbv2:DescribeLoadBalancers", region,
                          lambda: list(paginate(elb, "describe_load_balancers", "LoadBalancers")))
        tgs = ctx.guarded("elbv2:DescribeTargetGroups", region,
                          lambda: list(paginate(elb, "describe_target_groups", "TargetGroups")))
        arns = [lb["LoadBalancerArn"] for lb in lbs] + [tg["TargetGroupArn"] for tg in tgs]
        tags = dict(ctx.guarded("elbv2:DescribeTags", region, lambda: _tags(elb, arns)))
        targets = dict(ctx.guarded("elbv2:DescribeTargetHealth", region, lambda: _targets(elb, tgs)))

        observations = []
        for lb in lbs:
            arn = lb["LoadBalancerArn"]
            relationships = []
            if lb.get("VpcId"):
                relationships.append(edge(lb["VpcId"], CONTAINS, arn, "elbv2:DescribeLoadBalancers VpcId"))
            relationships += [
                edge(arn, ASSOCIATED_WITH, az["SubnetId"], "elbv2:DescribeLoadBalancers AvailabilityZones.SubnetId")
                for az in lb.get("AvailabilityZones", []) if az.get("SubnetId")
            ]
            relationships += [
                edge(arn, ASSOCIATED_WITH, g, "elbv2:DescribeLoadBalancers SecurityGroups")
                for g in lb.get("SecurityGroups", [])
            ]
            observations.append(ctx.observation(arn, EntityType.NETWORK, "AWS::ElasticLoadBalancingV2::LoadBalancer", region, {
                "arn": arn, "name": lb.get("LoadBalancerName"), "tags": tags.get(arn), "lb_type": lb.get("Type"),
                "scheme": lb.get("Scheme"), "dns_name": lb.get("DNSName"), "state": lb.get("State", {}).get("Code"),
            }, relationships))

        for tg in tgs:
            arn = tg["TargetGroupArn"]
            relationships = []
            if tg.get("VpcId"):
                relationships.append(edge(tg["VpcId"], CONTAINS, arn, "elbv2:DescribeTargetGroups VpcId"))
            relationships += [
                edge(lb_arn, ROUTES_TO, arn, "elbv2:DescribeTargetGroups LoadBalancerArns")
                for lb_arn in tg.get("LoadBalancerArns", [])
            ]
            relationships += [
                edge(arn, ROUTES_TO, target, "elbv2:DescribeTargetHealth Target.Id")
                for target in targets.get(arn, [])
            ]
            observations.append(ctx.observation(arn, EntityType.NETWORK, "AWS::ElasticLoadBalancingV2::TargetGroup", region, {
                "arn": arn, "name": tg.get("TargetGroupName"), "tags": tags.get(arn), "protocol": tg.get("Protocol"),
                "port": tg.get("Port"), "target_type": tg.get("TargetType"),
            }, relationships))

        return observations


def _tags(elb: ReadOnlyClient, arns: list[str]):
    for i in range(0, len(arns), TAGS_PER_CALL):
        for d in elb.describe_tags(ResourceArns=arns[i:i + TAGS_PER_CALL]).get("TagDescriptions", []):
            yield d["ResourceArn"], tag_dict(d.get("Tags"))


def _targets(elb: ReadOnlyClient, tgs: list[dict]):
    for tg in tgs:
        if tg.get("TargetType") not in ROUTABLE_TARGET_TYPES:
            continue
        health = elb.describe_target_health(TargetGroupArn=tg["TargetGroupArn"])
        ids = sorted({d["Target"]["Id"] for d in health.get("TargetHealthDescriptions", [])})
        yield tg["TargetGroupArn"], ids
