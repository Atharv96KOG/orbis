"""EC2 collector: VPCs, subnets, route tables, internet and NAT gateways, security groups, instances."""
from __future__ import annotations

from collections.abc import Iterator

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


class Ec2Collector(Collector):
    def collect(self, ctx: AwsContext, region: str | None) -> list[Observation]:
        ec2 = ctx.client("ec2", region)
        parts = [
            ("ec2:DescribeVpcs", _vpcs), ("ec2:DescribeSubnets", _subnets),
            ("ec2:DescribeRouteTables", _route_tables), ("ec2:DescribeInternetGateways", _internet_gateways),
            ("ec2:DescribeNatGateways", _nat_gateways), ("ec2:DescribeSecurityGroups", _security_groups),
            ("ec2:DescribeInstances", _instances),
        ]
        observations = []
        for label, part in parts:  # each part is denied (or not) on its own
            observations += ctx.guarded(label, region, lambda: part(ctx, ec2, region))  # noqa: B023 -- called at once
        return observations


def _vpcs(ctx: AwsContext, ec2: ReadOnlyClient, region: str) -> Iterator[Observation]:
    for vpc in paginate(ec2, "describe_vpcs", "Vpcs"):
        vpc_id, owner = vpc["VpcId"], vpc.get("OwnerId", ctx.account)
        tags = tag_dict(vpc.get("Tags"))
        yield ctx.observation(vpc_id, EntityType.NETWORK, "AWS::EC2::VPC", region, {
            "arn": ctx.arn("ec2", region, f"vpc/{vpc_id}", owner), "provider_id": vpc_id, "account": owner,
            "name": tags.get("Name"), "tags": tags,
            "cidr_block": vpc.get("CidrBlock"), "state": vpc.get("State"), "is_default": vpc.get("IsDefault"),
        }, [edge(ctx.region_id(region, owner), CONTAINS, vpc_id, "ec2:DescribeVpcs")])


def _subnets(ctx: AwsContext, ec2: ReadOnlyClient, region: str) -> Iterator[Observation]:
    for subnet in paginate(ec2, "describe_subnets", "Subnets"):
        subnet_id, owner = subnet["SubnetId"], subnet.get("OwnerId", ctx.account)
        tags = tag_dict(subnet.get("Tags"))
        yield ctx.observation(subnet_id, EntityType.NETWORK, "AWS::EC2::Subnet", region, {
            "arn": subnet.get("SubnetArn") or ctx.arn("ec2", region, f"subnet/{subnet_id}", owner),
            "provider_id": subnet_id, "account": owner, "name": tags.get("Name"), "tags": tags,
            "cidr_block": subnet.get("CidrBlock"), "availability_zone": subnet.get("AvailabilityZone"),
        }, [edge(subnet["VpcId"], CONTAINS, subnet_id, "ec2:DescribeSubnets VpcId")])


def _route_tables(ctx: AwsContext, ec2: ReadOnlyClient, region: str) -> Iterator[Observation]:
    for rt in paginate(ec2, "describe_route_tables", "RouteTables"):
        rt_id, owner = rt["RouteTableId"], rt.get("OwnerId", ctx.account)
        tags = tag_dict(rt.get("Tags"))
        relationships = [edge(rt["VpcId"], CONTAINS, rt_id, "ec2:DescribeRouteTables VpcId")]
        relationships += [
            edge(rt_id, ASSOCIATED_WITH, a["SubnetId"], "ec2:DescribeRouteTables Associations.SubnetId")
            for a in rt.get("Associations", []) if a.get("SubnetId")
        ]
        for route in rt.get("Routes", []):
            if route.get("GatewayId", "").startswith("igw-"):
                relationships.append(edge(rt_id, ROUTES_TO, route["GatewayId"], "ec2:DescribeRouteTables Routes.GatewayId"))
            if route.get("NatGatewayId"):
                relationships.append(edge(rt_id, ROUTES_TO, route["NatGatewayId"], "ec2:DescribeRouteTables Routes.NatGatewayId"))
        yield ctx.observation(rt_id, EntityType.NETWORK, "AWS::EC2::RouteTable", region, {
            "arn": ctx.arn("ec2", region, f"route-table/{rt_id}", owner), "provider_id": rt_id, "account": owner,
            "name": tags.get("Name"), "tags": tags,
        }, relationships)


def _internet_gateways(ctx: AwsContext, ec2: ReadOnlyClient, region: str) -> Iterator[Observation]:
    for igw in paginate(ec2, "describe_internet_gateways", "InternetGateways"):
        igw_id, owner = igw["InternetGatewayId"], igw.get("OwnerId", ctx.account)
        tags = tag_dict(igw.get("Tags"))
        relationships = [edge(ctx.region_id(region, owner), CONTAINS, igw_id, "ec2:DescribeInternetGateways")]
        relationships += [
            edge(igw_id, ASSOCIATED_WITH, a["VpcId"], "ec2:DescribeInternetGateways Attachments.VpcId")
            for a in igw.get("Attachments", []) if a.get("VpcId")
        ]
        yield ctx.observation(igw_id, EntityType.NETWORK, "AWS::EC2::InternetGateway", region, {
            "arn": ctx.arn("ec2", region, f"internet-gateway/{igw_id}", owner), "provider_id": igw_id,
            "account": owner, "name": tags.get("Name"), "tags": tags,
        }, relationships)


def _nat_gateways(ctx: AwsContext, ec2: ReadOnlyClient, region: str) -> Iterator[Observation]:
    for nat in paginate(ec2, "describe_nat_gateways", "NatGateways"):
        if nat.get("State") == "deleted":  # still listed for a while after deletion
            continue
        nat_id = nat["NatGatewayId"]
        tags = tag_dict(nat.get("Tags"))
        ips = [ip for a in nat.get("NatGatewayAddresses", []) for ip in (a.get("PrivateIp"), a.get("PublicIp")) if ip]
        yield ctx.observation(nat_id, EntityType.NETWORK, "AWS::EC2::NatGateway", region, {
            "arn": ctx.arn("ec2", region, f"natgateway/{nat_id}"), "provider_id": nat_id,
            "name": tags.get("Name"), "tags": tags, "state": nat.get("State"), "ip_addresses": ips,
        }, [edge(nat["SubnetId"], CONTAINS, nat_id, "ec2:DescribeNatGateways SubnetId")])


def _security_groups(ctx: AwsContext, ec2: ReadOnlyClient, region: str) -> Iterator[Observation]:
    for sg in paginate(ec2, "describe_security_groups", "SecurityGroups"):
        sg_id, owner = sg["GroupId"], sg.get("OwnerId", ctx.account)
        tags = tag_dict(sg.get("Tags"))
        relationships = [edge(sg["VpcId"], CONTAINS, sg_id, "ec2:DescribeSecurityGroups VpcId")] if sg.get("VpcId") else []
        yield ctx.observation(sg_id, EntityType.NETWORK, "AWS::EC2::SecurityGroup", region, {
            "arn": sg.get("SecurityGroupArn") or ctx.arn("ec2", region, f"security-group/{sg_id}", owner),
            "provider_id": sg_id, "account": owner, "name": sg.get("GroupName"), "tags": tags,
        }, relationships)


def _instances(ctx: AwsContext, ec2: ReadOnlyClient, region: str) -> Iterator[Observation]:
    for reservation in paginate(ec2, "describe_instances", "Reservations"):
        owner = reservation.get("OwnerId", ctx.account)
        for inst in reservation.get("Instances", []):
            state = inst.get("State", {}).get("Name")
            if state == "terminated":  # gone, but listed for a while; its IPs may already be reused
                continue
            inst_id = inst["InstanceId"]
            tags = tag_dict(inst.get("Tags"))
            relationships = []
            if inst.get("SubnetId"):
                relationships.append(edge(inst["SubnetId"], CONTAINS, inst_id, "ec2:DescribeInstances SubnetId"))
            relationships += [
                edge(inst_id, ASSOCIATED_WITH, g["GroupId"], "ec2:DescribeInstances SecurityGroups")
                for g in inst.get("SecurityGroups", [])
            ]
            profile = inst.get("IamInstanceProfile", {}).get("Arn")
            if profile:
                relationships.append(edge(inst_id, ASSOCIATED_WITH, profile,
                                          "ec2:DescribeInstances IamInstanceProfile.Arn"))
            yield ctx.observation(inst_id, EntityType.COMPUTE, "AWS::EC2::Instance", region, {
                "arn": ctx.arn("ec2", region, f"instance/{inst_id}", owner), "provider_id": inst_id,
                "account": owner, "name": tags.get("Name"), "tags": tags,
                "instance_type": inst.get("InstanceType"), "state": state, "image_id": inst.get("ImageId"),
                "availability_zone": inst.get("Placement", {}).get("AvailabilityZone"),
                "ip_addresses": [ip for ip in (inst.get("PrivateIpAddress"), inst.get("PublicIpAddress")) if ip],
            }, relationships)
