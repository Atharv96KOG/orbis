"""
Tests for orbis.connect.connectors.aws -- all AWS responses are botocore
Stubber mocks (validated against the real service models); no credentials,
no network.
"""
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import boto3
import pytest
from botocore.stub import Stubber

from orbis.connect import secrets
from orbis.connect.connectors.aws.collector import Collector
from orbis.connect.connectors.aws.connector import AwsConnector
from orbis.connect.connectors.aws.ec2 import Ec2Collector
from orbis.connect.connectors.terraform import TerraformConnector
from orbis.connect.models import EntityType, RelationshipClass, entity_id
from orbis.connect.pipeline import run_connect

FIXTURE_TF = Path(__file__).resolve().parent / "fixtures" / "terraform"

ACCOUNT = "111111111111"
OTHER_ACCOUNT = "222222222222"
REGION = "us-east-1"
SECRET = "SECRET-SENTINEL-must-never-be-collected"
FAKE_SECRET_KEY = "fake-secret-access-key-for-tests"
CREATED = datetime(2025, 1, 1, tzinfo=UTC)

VPC_ARN = f"arn:aws:ec2:{REGION}:{ACCOUNT}:vpc/vpc-0a1b2c3d"
SUBNET_ARN = f"arn:aws:ec2:{REGION}:{ACCOUNT}:subnet/subnet-0b2c3d4e"
WEB0_ARN = f"arn:aws:ec2:{REGION}:{ACCOUNT}:instance/i-0e1b2c3d0"
CLUSTER_ARN = f"arn:aws:eks:{REGION}:{ACCOUNT}:cluster/prod"
NODEGROUP_ARN = f"arn:aws:eks:{REGION}:{ACCOUNT}:nodegroup/prod/workers/0000"
ALB_ARN = f"arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:loadbalancer/app/web/0001"
ALB_DNS = "web-123456.us-east-1.elb.amazonaws.com"
TG_ARN = f"arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:targetgroup/web-tg/0002"
DB_ARN = f"arn:aws:rds:{REGION}:{ACCOUNT}:db:orders"
AURORA_ARN = f"arn:aws:rds:{REGION}:{ACCOUNT}:cluster:orders-aurora"
LAMBDA_ARN = f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:thumbnailer"
QUEUE_URL = f"https://sqs.{REGION}.amazonaws.com/{ACCOUNT}/jobs"
QUEUE_ARN = f"arn:aws:sqs:{REGION}:{ACCOUNT}:jobs"
DLQ_URL = f"https://sqs.{REGION}.amazonaws.com/{ACCOUNT}/jobs-dlq"
DLQ_ARN = f"arn:aws:sqs:{REGION}:{ACCOUNT}:jobs-dlq"
TOPIC_ARN = f"arn:aws:sns:{REGION}:{ACCOUNT}:events"
TABLE_ARN = f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/orders"
ECR_ARN = f"arn:aws:ecr:{REGION}:{ACCOUNT}:repository/web"
PUBLIC_ZONE_ARN = "arn:aws:route53:::hostedzone/Z1PUBLIC0001"
PRIVATE_ZONE_ARN = "arn:aws:route53:::hostedzone/Z2PRIVATE002"
WWW_RECORD = "Z1PUBLIC0001/www.example.com/A"
LAMBDA_ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/thumbnailer"
CLUSTER_ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/eks-cluster"
NODE_ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/eks-node"
WEB_ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/web"
PROFILE_ARN = f"arn:aws:iam::{ACCOUNT}:instance-profile/web"


@dataclass
class Fail:
    """A stubbed error response."""
    code: str


def tags(**kv):
    return [{"Key": k, "Value": v} for k, v in kv.items()]


def instance(instance_id, state="running", **extra):
    return {
        "InstanceId": instance_id, "InstanceType": "t3.micro", "ImageId": "ami-0123",
        "State": {"Code": 16, "Name": state}, "SubnetId": "subnet-0b2c3d4e", "VpcId": "vpc-0a1b2c3d",
        "Placement": {"AvailabilityZone": "us-east-1a"},
        "SecurityGroups": [{"GroupId": "sg-0f6a7b8c", "GroupName": "web"}],
        "Tags": tags(Name=f"web-{instance_id[-1]}"), **extra,
    }


def role(name, arn):
    return {"Path": "/", "RoleName": name, "RoleId": f"AROA{name.upper().replace('-', '')}".ljust(21, "0"), "Arn": arn,
            "CreateDate": CREATED}


IDENTITY = ("sts", "get_caller_identity",
            {"UserId": "AIDATEST", "Account": ACCOUNT, "Arn": f"arn:aws:iam::{ACCOUNT}:user/reader"}, {})
REGIONS = ("ec2", "describe_regions", {"Regions": [{"RegionName": REGION}, {"RegionName": "us-west-2"}]}, {})

# The mocked account, in the exact order the connector makes its calls on each client.
# (client, operation, response or Fail, expected params)
SCENARIO = [
    IDENTITY,
    REGIONS,

    # EC2 -- VPCs and instances arrive over two pages each
    ("ec2", "describe_vpcs",
     {"Vpcs": [{"VpcId": "vpc-0a1b2c3d", "OwnerId": ACCOUNT, "CidrBlock": "10.0.0.0/16", "State": "available",
                "IsDefault": False, "Tags": tags(Name="main")}], "NextToken": "vpcs-2"}, {}),
    ("ec2", "describe_vpcs",
     {"Vpcs": [{"VpcId": "vpc-0z9", "OwnerId": ACCOUNT, "IsDefault": True}]}, {"NextToken": "vpcs-2"}),
    ("ec2", "describe_subnets",
     {"Subnets": [{"SubnetId": "subnet-0b2c3d4e", "SubnetArn": SUBNET_ARN, "VpcId": "vpc-0a1b2c3d", "OwnerId": ACCOUNT,
                   "CidrBlock": "10.0.1.0/24", "AvailabilityZone": "us-east-1a", "Tags": tags(Name="private")}]}, {}),
    ("ec2", "describe_route_tables",
     {"RouteTables": [{"RouteTableId": "rtb-0c3", "VpcId": "vpc-0a1b2c3d", "OwnerId": ACCOUNT,
                       "Associations": [{"SubnetId": "subnet-0b2c3d4e", "Main": False}, {"Main": True}],
                       "Routes": [{"DestinationCidrBlock": "10.0.0.0/16", "GatewayId": "local"},
                                  {"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-0d4"},
                                  {"DestinationCidrBlock": "10.9.0.0/16", "NatGatewayId": "nat-0e5"}]}]}, {}),
    ("ec2", "describe_internet_gateways",
     {"InternetGateways": [{"InternetGatewayId": "igw-0d4", "OwnerId": ACCOUNT,
                            "Attachments": [{"VpcId": "vpc-0a1b2c3d", "State": "available"}]}]}, {}),
    ("ec2", "describe_nat_gateways",
     {"NatGateways": [
         {"NatGatewayId": "nat-0e5", "SubnetId": "subnet-0b2c3d4e", "VpcId": "vpc-0a1b2c3d", "State": "available",
          "NatGatewayAddresses": [{"PrivateIp": "10.0.1.99", "PublicIp": "203.0.113.9"}]},
         {"NatGatewayId": "nat-0dead", "SubnetId": "subnet-0b2c3d4e", "VpcId": "vpc-0a1b2c3d", "State": "deleted"},
     ]}, {}),
    ("ec2", "describe_security_groups",
     {"SecurityGroups": [{"GroupId": "sg-0f6a7b8c", "GroupName": "web", "VpcId": "vpc-0a1b2c3d", "OwnerId": ACCOUNT,
                          "Description": "web tier", "IpPermissions": [{"IpProtocol": "tcp", "FromPort": 443,
                                                                         "ToPort": 443}]}]}, {}),
    ("ec2", "describe_instances",
     {"Reservations": [{"OwnerId": ACCOUNT, "Instances": [
         instance("i-0e1b2c3d0", PrivateIpAddress="10.0.1.10", PublicIpAddress="203.0.113.10",
                  IamInstanceProfile={"Arn": PROFILE_ARN, "Id": "AIPAWEB"})]}],
      "NextToken": "inst-2"}, {}),
    ("ec2", "describe_instances",
     {"Reservations": [{"OwnerId": ACCOUNT, "Instances": [
         instance("i-0e1b2c3d1", PrivateIpAddress="10.0.1.11"), instance("i-0gone", state="terminated")]}]},
     {"NextToken": "inst-2"}),

    # EKS
    ("eks", "list_clusters", {"clusters": ["prod"]}, {}),
    ("eks", "describe_cluster",
     {"cluster": {"name": "prod", "arn": CLUSTER_ARN, "version": "1.31", "status": "ACTIVE",
                  "roleArn": CLUSTER_ROLE_ARN, "endpoint": "https://example.eks.amazonaws.com",
                  "certificateAuthority": {"data": SECRET},
                  "resourcesVpcConfig": {"vpcId": "vpc-0a1b2c3d", "subnetIds": ["subnet-0b2c3d4e"],
                                         "securityGroupIds": ["sg-0f6a7b8c"]},
                  "tags": {"team": "platform"}}}, {"name": "prod"}),
    ("eks", "list_nodegroups", {"nodegroups": ["workers"]}, {"clusterName": "prod"}),
    ("eks", "describe_nodegroup",
     {"nodegroup": {"nodegroupName": "workers", "nodegroupArn": NODEGROUP_ARN, "clusterName": "prod",
                    "status": "ACTIVE", "instanceTypes": ["m6i.large"], "subnets": ["subnet-0b2c3d4e"],
                    "nodeRole": NODE_ROLE_ARN}},
     {"clusterName": "prod", "nodegroupName": "workers"}),

    # ELBv2
    ("elbv2", "describe_load_balancers",
     {"LoadBalancers": [{"LoadBalancerArn": ALB_ARN, "LoadBalancerName": "web", "Type": "application",
                         "Scheme": "internet-facing", "VpcId": "vpc-0a1b2c3d", "State": {"Code": "active"},
                         "DNSName": ALB_DNS,
                         "AvailabilityZones": [{"ZoneName": "us-east-1a", "SubnetId": "subnet-0b2c3d4e"}],
                         "SecurityGroups": ["sg-0f6a7b8c"]}]}, {}),
    ("elbv2", "describe_target_groups",
     {"TargetGroups": [{"TargetGroupArn": TG_ARN, "TargetGroupName": "web-tg", "Protocol": "HTTP", "Port": 80,
                        "VpcId": "vpc-0a1b2c3d", "TargetType": "instance", "LoadBalancerArns": [ALB_ARN]}]}, {}),
    ("elbv2", "describe_tags",
     {"TagDescriptions": [{"ResourceArn": ALB_ARN, "Tags": tags(app="web")},
                          {"ResourceArn": TG_ARN, "Tags": tags(app="web", tier="frontend")}]},
     {"ResourceArns": [ALB_ARN, TG_ARN]}),
    ("elbv2", "describe_target_health",
     {"TargetHealthDescriptions": [{"Target": {"Id": "i-0e1b2c3d0", "Port": 80},
                                    "TargetHealth": {"State": "healthy"}}]},
     {"TargetGroupArn": TG_ARN}),

    # RDS -- an instance, and an Aurora cluster that contains it
    ("rds", "describe_db_instances",
     {"DBInstances": [{"DBInstanceIdentifier": "orders", "DBInstanceArn": DB_ARN, "DbiResourceId": "db-ORDERS",
                       "Engine": "aurora-postgresql", "EngineVersion": "16.4", "DBInstanceClass": "db.r7g.large",
                       "DBInstanceStatus": "available", "AvailabilityZone": "us-east-1a",
                       "DBClusterIdentifier": "orders-aurora",
                       "MasterUsername": SECRET, "Endpoint": {"Address": "orders.example.rds.amazonaws.com"},
                       "DBSubnetGroup": {"VpcId": "vpc-0a1b2c3d", "Subnets": [{"SubnetIdentifier": "subnet-0b2c3d4e"}]},
                       "VpcSecurityGroups": [{"VpcSecurityGroupId": "sg-0f6a7b8c", "Status": "active"}],
                       "TagList": tags(app="orders")}]}, {}),
    ("rds", "describe_db_clusters",
     {"DBClusters": [{"DBClusterIdentifier": "orders-aurora", "DBClusterArn": AURORA_ARN,
                      "DbClusterResourceId": "cluster-ORDERS", "Engine": "aurora-postgresql",
                      "EngineVersion": "16.4", "Status": "available", "MasterUsername": SECRET,
                      "Endpoint": "orders-aurora.cluster.example.rds.amazonaws.com",
                      "DBClusterMembers": [{"DBInstanceIdentifier": "orders", "IsClusterWriter": True}],
                      "VpcSecurityGroups": [{"VpcSecurityGroupId": "sg-0f6a7b8c", "Status": "active"}],
                      "TagList": tags(app="orders")}]}, {}),

    # Lambda -- in the VPC, with secrets in its environment, consuming the jobs queue
    ("lambda", "list_functions",
     {"Functions": [{"FunctionName": "thumbnailer", "FunctionArn": LAMBDA_ARN, "Runtime": "python3.12",
                     "Role": LAMBDA_ROLE_ARN, "PackageType": "Zip",
                     "Environment": {"Variables": {"DB_PASSWORD": SECRET}},
                     "VpcConfig": {"SubnetIds": ["subnet-0b2c3d4e"], "SecurityGroupIds": ["sg-0f6a7b8c"],
                                   "VpcId": "vpc-0a1b2c3d"}}]}, {}),
    ("lambda", "list_event_source_mappings",
     {"EventSourceMappings": [{"UUID": "00000000-0000-0000-0000-000000000001", "EventSourceArn": QUEUE_ARN, "FunctionArn": LAMBDA_ARN,
                               "State": "Enabled"}]}, {}),

    # SQS -- a queue with a dead-letter queue
    ("sqs", "list_queues", {"QueueUrls": [QUEUE_URL, DLQ_URL]}, {}),
    ("sqs", "get_queue_attributes",
     {"Attributes": {"QueueArn": QUEUE_ARN, "RedrivePolicy": json.dumps(
         {"deadLetterTargetArn": DLQ_ARN, "maxReceiveCount": 5})}},
     {"QueueUrl": QUEUE_URL, "AttributeNames": ["QueueArn", "RedrivePolicy"]}),
    ("sqs", "list_queue_tags", {"Tags": {"app": "jobs"}}, {"QueueUrl": QUEUE_URL}),
    ("sqs", "get_queue_attributes", {"Attributes": {"QueueArn": DLQ_ARN}},
     {"QueueUrl": DLQ_URL, "AttributeNames": ["QueueArn", "RedrivePolicy"]}),
    ("sqs", "list_queue_tags", {}, {"QueueUrl": DLQ_URL}),

    # SNS -- the topic feeds the queue, and a webhook whose URL carries a token
    ("sns", "list_topics", {"Topics": [{"TopicArn": TOPIC_ARN}]}, {}),
    ("sns", "list_subscriptions",
     {"Subscriptions": [
         {"SubscriptionArn": f"{TOPIC_ARN}:sub-1", "Protocol": "sqs", "Endpoint": QUEUE_ARN, "TopicArn": TOPIC_ARN},
         {"SubscriptionArn": f"{TOPIC_ARN}:sub-2", "Protocol": "https",
          "Endpoint": f"https://hooks.example.com/notify?token={SECRET}", "TopicArn": TOPIC_ARN},
     ]}, {}),

    # DynamoDB, ECR
    ("dynamodb", "list_tables", {"TableNames": ["orders"]}, {}),
    ("dynamodb", "describe_table",
     {"Table": {"TableName": "orders", "TableArn": TABLE_ARN, "TableStatus": "ACTIVE",
                "BillingModeSummary": {"BillingMode": "PAY_PER_REQUEST"}}}, {"TableName": "orders"}),
    ("ecr", "describe_repositories",
     {"repositories": [{"repositoryArn": ECR_ARN, "repositoryName": "web", "registryId": ACCOUNT,
                        "repositoryUri": f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/web"}]}, {}),

    # S3 -- two pages; one bucket in an unscanned region, one without BucketRegion or tags
    ("s3", "list_buckets",
     {"Buckets": [{"Name": "acme-assets", "BucketRegion": REGION},
                  {"Name": "acme-logs", "BucketRegion": "us-west-2"}], "ContinuationToken": "b-2"}, {}),
    ("s3", "get_bucket_tagging", {"TagSet": tags(app="web")}, {"Bucket": "acme-assets"}),
    ("s3", "list_buckets", {"Buckets": [{"Name": "acme-legacy"}]}, {"ContinuationToken": "b-2"}),
    ("s3", "get_bucket_location", {"LocationConstraint": ""}, {"Bucket": "acme-legacy"}),
    ("s3", "get_bucket_tagging", Fail("NoSuchTagSet"), {"Bucket": "acme-legacy"}),

    # Route53 -- a public zone aliasing www to the ALB (plus a TXT with a token), a private zone in the VPC
    ("route53", "list_hosted_zones",
     {"HostedZones": [
         {"Id": "/hostedzone/Z1PUBLIC0001", "Name": "example.com.", "CallerReference": "r1",
          "Config": {"PrivateZone": False}},
         {"Id": "/hostedzone/Z2PRIVATE002", "Name": "internal.example.com.", "CallerReference": "r2",
          "Config": {"PrivateZone": True}},
     ], "Marker": "", "IsTruncated": False, "MaxItems": "100"}, {}),
    ("route53", "list_resource_record_sets",
     {"ResourceRecordSets": [
         {"Name": "www.example.com.", "Type": "A",
          "AliasTarget": {"HostedZoneId": "Z35SXDOTRQ7X7K", "DNSName": f"dualstack.{ALB_DNS}.",
                          "EvaluateTargetHealth": False}},
         {"Name": "example.com.", "Type": "TXT", "TTL": 300, "ResourceRecords": [{"Value": f'"{SECRET}"'}]},
         {"Name": "api.example.com.", "Type": "A", "TTL": 300, "ResourceRecords": [{"Value": "203.0.113.50"}]},
     ], "IsTruncated": False, "MaxItems": "300"}, {"HostedZoneId": "/hostedzone/Z1PUBLIC0001"}),
    ("route53", "get_hosted_zone",
     {"HostedZone": {"Id": "/hostedzone/Z2PRIVATE002", "Name": "internal.example.com.", "CallerReference": "r2"},
      "VPCs": [{"VPCRegion": REGION, "VPCId": "vpc-0a1b2c3d"}]}, {"Id": "/hostedzone/Z2PRIVATE002"}),
    ("route53", "list_resource_record_sets", {"ResourceRecordSets": [], "IsTruncated": False, "MaxItems": "300"},
     {"HostedZoneId": "/hostedzone/Z2PRIVATE002"}),

    # IAM
    ("iam", "list_roles", {"Roles": [role("thumbnailer", LAMBDA_ROLE_ARN), role("eks-cluster", CLUSTER_ROLE_ARN),
                                     role("eks-node", NODE_ROLE_ARN), role("web", WEB_ROLE_ARN)]}, {}),
    ("iam", "list_users", {"Users": [{"Path": "/", "UserName": "reader", "UserId": "AIDAREADER00000000000",
                                      "Arn": f"arn:aws:iam::{ACCOUNT}:user/reader", "CreateDate": CREATED}]}, {}),
    ("iam", "list_instance_profiles",
     {"InstanceProfiles": [{"Path": "/", "InstanceProfileName": "web", "InstanceProfileId": "AIPAWEB00000000000000",
                            "Arn": PROFILE_ARN, "CreateDate": CREATED, "Roles": [role("web", WEB_ROLE_ARN)]}]}, {}),
]


@pytest.fixture(scope="module", autouse=True)
def no_real_aws(tmp_path_factory):
    """Point boto3 away from any real config/credentials on this machine.
    Module-scoped so it is in place before the module-scoped fixtures below."""
    empty = tmp_path_factory.mktemp("aws")
    with pytest.MonkeyPatch.context() as mp:
        for var in ("AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
            mp.delenv(var, raising=False)
        mp.setenv("AWS_CONFIG_FILE", str(empty / "no-config"))
        mp.setenv("AWS_SHARED_CREDENTIALS_FILE", str(empty / "no-credentials"))
        mp.setenv("AWS_EC2_METADATA_DISABLED", "true")
        yield


def fake_session(secret=FAKE_SECRET_KEY):
    return boto3.Session(aws_access_key_id="AKIDTESTONLY", aws_secret_access_key=secret, region_name=REGION)


def stub(connector, scenario, account=None):
    stubbers = {}
    for service, operation, response, params in scenario:
        if service not in stubbers:
            stubbers[service] = Stubber(connector.client(service, REGION, account)._client)
        if isinstance(response, Fail):
            stubbers[service].add_client_error(operation, service_error_code=response.code, expected_params=params)
        else:
            stubbers[service].add_response(operation, response, params)
    for s in stubbers.values():
        s.activate()
    return stubbers


def stubbed(scenario, **connector_kwargs):
    connector = AwsConnector(session=fake_session(), **{"regions": [REGION], **connector_kwargs})
    return connector, stub(connector, scenario)


def assert_all_consumed(stubbers):
    for s in stubbers.values():
        s.assert_no_pending_responses()


@pytest.fixture(scope="module")
def scan():
    connector, stubbers = stubbed(SCENARIO)
    observations = connector.collect()
    assert_all_consumed(stubbers)  # every page of every call was consumed
    return connector, observations


@pytest.fixture(scope="module")
def collected(scan):
    return scan[1]


def by_id(observations):
    return {o.external_id: o for o in observations}


# --- coverage ---------------------------------------------------------------------

def test_collects_every_in_scope_resource_type(collected):
    assert {o.attributes["aws_type"] for o in collected} == {
        "AWS::Account", "AWS::Region",
        "AWS::EC2::VPC", "AWS::EC2::Subnet", "AWS::EC2::RouteTable", "AWS::EC2::InternetGateway",
        "AWS::EC2::NatGateway", "AWS::EC2::SecurityGroup", "AWS::EC2::Instance",
        "AWS::EKS::Cluster", "AWS::EKS::Nodegroup",
        "AWS::ElasticLoadBalancingV2::LoadBalancer", "AWS::ElasticLoadBalancingV2::TargetGroup",
        "AWS::RDS::DBInstance", "AWS::RDS::DBCluster", "AWS::S3::Bucket",
        "AWS::Lambda::Function", "AWS::SQS::Queue", "AWS::SNS::Topic", "AWS::DynamoDB::Table",
        "AWS::ECR::Repository", "AWS::Route53::HostedZone", "AWS::Route53::RecordSet",
        "AWS::IAM::Role", "AWS::IAM::User", "AWS::IAM::InstanceProfile",
    }
    assert all(o.source == "aws" and o.attributes["provider"] == "aws" for o in collected)


def test_a_clean_scan_has_no_warnings(scan):
    assert scan[0].warnings == []


def test_follows_pagination(collected):
    obs = by_id(collected)
    assert {"vpc-0a1b2c3d", "vpc-0z9"} <= obs.keys()  # page 1, page 2
    assert {"i-0e1b2c3d0", "i-0e1b2c3d1"} <= obs.keys()
    assert "arn:aws:s3:::acme-legacy" in obs


def test_ids_arns_and_identity_attributes(collected):
    vpc = by_id(collected)["vpc-0a1b2c3d"]
    assert vpc.entity_type == EntityType.NETWORK
    assert vpc.attributes["arn"] == VPC_ARN and vpc.attributes["provider_id"] == "vpc-0a1b2c3d"
    assert (vpc.attributes["account"], vpc.attributes["region"]) == (ACCOUNT, REGION)
    assert vpc.attributes["name"] == "main" and vpc.attributes["tags"] == {"Name": "main"}

    web0 = by_id(collected)["i-0e1b2c3d0"]
    assert web0.entity_type == EntityType.COMPUTE
    assert web0.attributes["ip_addresses"] == ["10.0.1.10", "203.0.113.10"]


def test_load_balancer_and_bucket_tags(collected):
    obs = by_id(collected)
    assert obs[ALB_ARN].attributes["tags"] == {"app": "web"}
    assert obs[TG_ARN].attributes["tags"] == {"app": "web", "tier": "frontend"}
    assert obs["arn:aws:s3:::acme-assets"].attributes["tags"] == {"app": "web"}
    assert obs["arn:aws:s3:::acme-legacy"].attributes["tags"] == {}  # NoSuchTagSet


def test_only_scanned_regions_are_emitted(collected):
    regions = [o for o in collected if o.attributes["aws_type"] == "AWS::Region"]
    assert [o.attributes["name"] for o in regions] == [REGION]
    assert "arn:aws:s3:::acme-logs" not in by_id(collected)  # lives in us-west-2


def test_bucket_region_falls_back_to_get_bucket_location(collected):
    assert by_id(collected)["arn:aws:s3:::acme-legacy"].attributes["region"] == "us-east-1"


def test_skips_resources_that_no_longer_exist(collected):
    assert "i-0gone" not in by_id(collected)
    assert "nat-0dead" not in by_id(collected)


def test_route53_records_keep_addresses_but_not_txt_values(collected):
    obs = by_id(collected)
    assert obs["Z1PUBLIC0001/api.example.com/A"].attributes["values"] == ["203.0.113.50"]
    assert "values" not in obs["Z1PUBLIC0001/example.com/TXT"].attributes
    assert obs[WWW_RECORD].attributes["alias_dns_name"] == ALB_DNS


# --- secrets & read-only --------------------------------------------------------------

def test_never_collects_secret_values(collected):
    dumped = json.dumps([o.__dict__ for o in collected], default=str)
    assert SECRET not in dumped  # EKS CA, RDS master user, Lambda env, SNS webhook URL, TXT record
    assert "orders.example.rds.amazonaws.com" not in dumped  # endpoints not copied either
    assert "IpPermissions" not in dumped and "443" not in dumped
    assert "DB_PASSWORD" not in dumped


def test_credentials_are_registered_for_redaction(scan):
    assert FAKE_SECRET_KEY in secrets.known()


@pytest.mark.parametrize("service, operation", [
    ("ec2", "terminate_instances"), ("ec2", "run_instances"), ("ec2", "create_vpc"),
    ("s3", "delete_bucket"), ("s3", "put_object"), ("rds", "delete_db_instance"),
    ("eks", "update_cluster_config"), ("elbv2", "delete_load_balancer"),
    ("lambda", "invoke"), ("sqs", "send_message"), ("sns", "publish"), ("iam", "create_access_key"),
    ("dynamodb", "put_item"), ("route53", "change_resource_record_sets"), ("sts", "decode_authorization_message"),
])
def test_clients_refuse_mutating_operations(service, operation):
    client = AwsConnector(session=fake_session()).client(service)
    with pytest.raises(PermissionError, match="read-only"):
        getattr(client, operation)


def test_clients_allow_reads_and_assume_role():
    connector = AwsConnector(session=fake_session())
    assert callable(connector.client("ec2").describe_vpcs) and connector.client("ec2").can_paginate("describe_vpcs")
    assert callable(connector.client("sts").assume_role)  # only obtains credentials


def test_clients_use_standard_retries_and_timeouts():
    config = AwsConnector(session=fake_session()).client("ec2").meta.config
    assert config.retries["mode"] == "standard"
    assert (config.connect_timeout, config.read_timeout) == (10, 60)


# --- partial access -----------------------------------------------------------------

def test_access_denied_for_one_part_is_a_warning_and_the_rest_is_collected():
    scenario = [IDENTITY, REGIONS,
                ("ec2", "describe_vpcs", {"Vpcs": [{"VpcId": "vpc-0a1b2c3d", "OwnerId": ACCOUNT}]}, {}),
                ("ec2", "describe_subnets", Fail("UnauthorizedOperation"), {}),
                ("ec2", "describe_route_tables", {"RouteTables": []}, {}),
                ("ec2", "describe_internet_gateways", {"InternetGateways": []}, {}),
                ("ec2", "describe_nat_gateways", {"NatGateways": []}, {}),
                ("ec2", "describe_security_groups", {"SecurityGroups": []}, {}),
                ("ec2", "describe_instances", {"Reservations": []}, {}),
                ("s3", "list_buckets", Fail("AccessDenied"), {})]
    from orbis.connect.connectors.aws.s3 import S3Collector
    connector, stubbers = stubbed(scenario, collectors=(Ec2Collector, S3Collector))
    observations = connector.collect()
    assert_all_consumed(stubbers)
    assert "vpc-0a1b2c3d" in by_id(observations)
    assert connector.warnings == [
        f"{ACCOUNT}/us-east-1: ec2:DescribeSubnets: UnauthorizedOperation; skipped",
        f"{ACCOUNT}/global: S3Collector: AccessDenied; skipped",
    ]


def test_other_errors_still_fail():
    scenario = [IDENTITY, REGIONS, ("ec2", "describe_vpcs", Fail("InternalError"), {})]
    connector, _ = stubbed(scenario, collectors=(Ec2Collector,))
    with pytest.raises(Exception, match="InternalError"):
        connector.collect()


def test_regions_not_enabled_are_a_warning():
    connector, _ = stubbed([IDENTITY, REGIONS], regions=[REGION, "ap-south-2"], collectors=())
    observations = connector.collect()
    assert [o.attributes["name"] for o in observations if o.attributes["aws_type"] == "AWS::Region"] == [REGION]
    assert connector.warnings == [f"{ACCOUNT}: regions not enabled, skipped: ap-south-2"]


# --- multiple accounts ----------------------------------------------------------------

def ec2_only(account):
    return [("ec2", "describe_regions", {"Regions": [{"RegionName": REGION}]}, {}),
            ("ec2", "describe_vpcs", {"Vpcs": [{"VpcId": f"vpc-{account[:4]}", "OwnerId": account}]}, {}),
            ("ec2", "describe_subnets", {"Subnets": []}, {}),
            ("ec2", "describe_route_tables", {"RouteTables": []}, {}),
            ("ec2", "describe_internet_gateways", {"InternetGateways": []}, {}),
            ("ec2", "describe_nat_gateways", {"NatGateways": []}, {}),
            ("ec2", "describe_security_groups", {"SecurityGroups": []}, {}),
            ("ec2", "describe_instances", {"Reservations": []}, {})]


def multi_account(accounts=None, organization=False, extra_base=(), failing=()):
    roles = []
    connector = AwsConnector(
        session=fake_session(), regions=[REGION], collectors=(Ec2Collector,), accounts=accounts,
        organization=organization, role_name="OrbisReadOnly",
        session_factory=lambda account, role_arn: roles.append(role_arn) or fake_session(f"secret-of-{account}"),
    )
    stubbers = [stub(connector, [IDENTITY, *extra_base, *ec2_only(ACCOUNT)])]
    for account in [OTHER_ACCOUNT, *failing]:
        scenario = ec2_only(account) if account not in failing else \
            [("ec2", "describe_regions", Fail("AccessDenied"), {})]
        stubbers.append(stub(connector, scenario, account=account))
    return connector, stubbers, roles


def test_scans_each_listed_account_through_its_role():
    connector, stubbers, roles = multi_account(accounts=[ACCOUNT, OTHER_ACCOUNT])
    observations = connector.collect()
    for s in stubbers:
        assert_all_consumed(s)
    obs = by_id(observations)
    assert {ACCOUNT, OTHER_ACCOUNT} <= obs.keys()
    assert obs["vpc-2222"].attributes["account"] == OTHER_ACCOUNT
    assert obs[f"{OTHER_ACCOUNT}:{REGION}"].relationships[0]["from"] == OTHER_ACCOUNT
    assert roles == [f"arn:aws:iam::{OTHER_ACCOUNT}:role/OrbisReadOnly"]  # never for the caller's own account


def test_an_account_whose_role_cant_be_assumed_is_skipped_with_a_warning():
    connector, _, _ = multi_account(accounts=[ACCOUNT, OTHER_ACCOUNT, "333333333333"], failing=("333333333333",))
    observations = connector.collect()
    assert OTHER_ACCOUNT in by_id(observations) and "333333333333" not in by_id(observations)
    assert connector.warnings == ["333333333333: could not assume OrbisReadOnly: AccessDenied; skipped"]


def test_organization_mode_lists_active_accounts():
    org = [("organizations", "describe_organization",
            {"Organization": {"Id": "o-abc123", "Arn": f"arn:aws:organizations::{ACCOUNT}:organization/o-abc123",
                              "MasterAccountId": ACCOUNT}}, {}),
           ("organizations", "list_accounts",
            {"Accounts": [{"Id": ACCOUNT, "Name": "management", "Email": "root@example.com", "State": "ACTIVE"},
                          {"Id": OTHER_ACCOUNT, "Name": "prod", "Email": "prod@example.com", "State": "ACTIVE"},
                          {"Id": "444444444444", "Name": "closed", "Email": "x@example.com", "State": "SUSPENDED"}]},
            {})]
    connector, stubbers, _ = multi_account(organization=True, extra_base=org)
    observations = connector.collect()
    for s in stubbers:
        assert_all_consumed(s)
    obs = by_id(observations)
    org_obs = obs[f"arn:aws:organizations::{ACCOUNT}:organization/o-abc123"]
    assert sorted(r["target"] for r in org_obs.relationships) == [ACCOUNT, OTHER_ACCOUNT]
    assert obs[OTHER_ACCOUNT].attributes["name"] == "prod"
    assert "444444444444" not in obs
    assert "example.com" not in json.dumps([o.__dict__ for o in observations], default=str)  # emails never copied


def test_scanning_other_accounts_requires_a_role_name():
    with pytest.raises(ValueError, match="role_name"):
        AwsConnector(session=fake_session(), accounts=[OTHER_ACCOUNT])


def test_assumed_role_credentials_are_fetched_on_use_and_registered():
    connector = AwsConnector(session=fake_session(), role_name="OrbisReadOnly")
    role_arn = f"arn:aws:iam::{OTHER_ACCOUNT}:role/OrbisReadOnly"
    sts = Stubber(connector.client("sts")._client)
    sts.add_response("assume_role", {
        "Credentials": {"AccessKeyId": "ASIATESTONLY00000000", "SecretAccessKey": "assumed-secret-for-tests",
                        "SessionToken": "assumed-session-token-for-tests",
                        "Expiration": datetime(2099, 1, 1, tzinfo=UTC)},
    }, {"RoleArn": role_arn, "RoleSessionName": "orbis-connect"})
    sts.activate()

    session = connector._assume_role(OTHER_ACCOUNT, role_arn)
    frozen = session.get_credentials().get_frozen_credentials()
    sts.assert_no_pending_responses()
    assert frozen.secret_key == "assumed-secret-for-tests"
    assert {"assumed-secret-for-tests", "assumed-session-token-for-tests"} <= set(secrets.known())


# --- relationships ----------------------------------------------------------------

@pytest.fixture(scope="module")
def graph(collected):
    result = run_connect(collected)
    assert result.unresolved == []  # every relationship lands on a collected entity
    return result.graph


def node_for(g, external_id):
    [n] = [n for n, d in g.nodes(data=True) if d["external_identities"].get("aws") == external_id]
    return n


EXPECTED_EDGES = [
    (ACCOUNT, "CONTAINS", f"{ACCOUNT}:{REGION}"),
    (f"{ACCOUNT}:{REGION}", "CONTAINS", "vpc-0a1b2c3d"),
    ("vpc-0a1b2c3d", "CONTAINS", "subnet-0b2c3d4e"),
    ("vpc-0a1b2c3d", "CONTAINS", "rtb-0c3"),
    ("rtb-0c3", "ASSOCIATED_WITH", "subnet-0b2c3d4e"),
    ("rtb-0c3", "ROUTES_TO", "igw-0d4"),
    ("rtb-0c3", "ROUTES_TO", "nat-0e5"),
    ("igw-0d4", "ASSOCIATED_WITH", "vpc-0a1b2c3d"),
    ("subnet-0b2c3d4e", "CONTAINS", "nat-0e5"),
    ("vpc-0a1b2c3d", "CONTAINS", "sg-0f6a7b8c"),
    ("subnet-0b2c3d4e", "CONTAINS", "i-0e1b2c3d0"),
    ("i-0e1b2c3d0", "ASSOCIATED_WITH", "sg-0f6a7b8c"),
    ("i-0e1b2c3d0", "ASSOCIATED_WITH", PROFILE_ARN),
    (PROFILE_ARN, "CONTAINS", WEB_ROLE_ARN),
    ("vpc-0a1b2c3d", "CONTAINS", CLUSTER_ARN),
    (CLUSTER_ARN, "ASSOCIATED_WITH", "subnet-0b2c3d4e"),
    (CLUSTER_ARN, "ASSOCIATED_WITH", CLUSTER_ROLE_ARN),
    (CLUSTER_ARN, "CONTAINS", NODEGROUP_ARN),
    (NODEGROUP_ARN, "ASSOCIATED_WITH", NODE_ROLE_ARN),
    ("vpc-0a1b2c3d", "CONTAINS", ALB_ARN),
    (ALB_ARN, "ASSOCIATED_WITH", "sg-0f6a7b8c"),
    (ALB_ARN, "ROUTES_TO", TG_ARN),
    (TG_ARN, "ROUTES_TO", "i-0e1b2c3d0"),
    ("vpc-0a1b2c3d", "CONTAINS", DB_ARN),
    (DB_ARN, "ASSOCIATED_WITH", "sg-0f6a7b8c"),
    (f"{ACCOUNT}:{REGION}", "CONTAINS", AURORA_ARN),
    (AURORA_ARN, "CONTAINS", DB_ARN),
    ("vpc-0a1b2c3d", "CONTAINS", LAMBDA_ARN),
    (LAMBDA_ARN, "ASSOCIATED_WITH", LAMBDA_ROLE_ARN),
    (LAMBDA_ARN, "CONSUMES", QUEUE_ARN),
    (f"{ACCOUNT}:{REGION}", "CONTAINS", QUEUE_ARN),
    (QUEUE_ARN, "ROUTES_TO", DLQ_ARN),
    (TOPIC_ARN, "ROUTES_TO", QUEUE_ARN),
    (f"{ACCOUNT}:{REGION}", "CONTAINS", TABLE_ARN),
    (f"{ACCOUNT}:{REGION}", "CONTAINS", ECR_ARN),
    (f"{ACCOUNT}:{REGION}", "CONTAINS", "arn:aws:s3:::acme-assets"),
    (ACCOUNT, "CONTAINS", PUBLIC_ZONE_ARN),
    (PUBLIC_ZONE_ARN, "CONTAINS", WWW_RECORD),
    (WWW_RECORD, "ROUTES_TO", ALB_ARN),
    (PRIVATE_ZONE_ARN, "ASSOCIATED_WITH", "vpc-0a1b2c3d"),
    (ACCOUNT, "CONTAINS", LAMBDA_ROLE_ARN),
]


@pytest.mark.parametrize("source, rtype, target", EXPECTED_EDGES)
def test_structural_relationship(graph, source, rtype, target):
    edges = graph.get_edge_data(node_for(graph, source), node_for(graph, target)) or {}
    [edge] = [e for e in edges.values() if e["relationship_type"] == rtype]
    assert edge["relationship_class"] == RelationshipClass.STRUCTURAL
    assert edge["source"] == "aws"
    assert len(edge["evidence"]) == 2  # the asserting observation + the API field


def test_relationship_evidence_names_the_api_field(graph):
    vpc, subnet = node_for(graph, "vpc-0a1b2c3d"), node_for(graph, "subnet-0b2c3d4e")
    [edge] = graph.get_edge_data(vpc, subnet).values()
    assert edge["evidence"] == ["aws:subnet-0b2c3d4e", "ec2:DescribeSubnets VpcId"]


def test_every_relationship_is_structural(graph):
    assert {d["relationship_class"] for _, _, d in graph.edges(data=True)} == {RelationshipClass.STRUCTURAL}


# --- extensibility ----------------------------------------------------------------

def test_additional_collectors_plug_in():
    calls = []

    class KinesisCollector(Collector):  # stands in for a future regional collector
        def collect(self, ctx, region):
            calls.append(region)
            return [ctx.observation(ctx.arn("kinesis", region, "stream/events"), EntityType.MESSAGING,
                                    "AWS::Kinesis::Stream", region, {"name": "events"}, [])]

    class GlobalCollector(Collector):  # stands in for a future global collector
        regional = False

        def collect(self, ctx, region):
            calls.append(region)
            return []

    connector, _ = stubbed([IDENTITY, REGIONS], collectors=(KinesisCollector, GlobalCollector))
    observations = connector.collect()
    assert calls == [REGION, None]
    assert f"arn:aws:kinesis:{REGION}:{ACCOUNT}:stream/events" in by_id(observations)


# --- with Terraform ---------------------------------------------------------------

def test_terraform_state_merges_with_aws_entities(collected):
    result = run_connect([*collected, *TerraformConnector(FIXTURE_TF).collect()])
    g = result.graph

    vpc = g.nodes[entity_id(EntityType.NETWORK, "arn", VPC_ARN)]
    assert vpc["sources"] == ["aws", "terraform"]
    assert vpc["external_identities"] == {"aws": "vpc-0a1b2c3d", "terraform": "aws_vpc.main"}

    web0 = g.nodes[entity_id(EntityType.COMPUTE, "arn", WEB0_ARN)]
    assert web0["external_identities"] == {"aws": "i-0e1b2c3d0", "terraform": "aws_instance.web[0]"}

    # Terraform's declared reference and AWS's structural containment both land on the merged entities
    vpc_id, subnet_id = entity_id(EntityType.NETWORK, "arn", VPC_ARN), entity_id(EntityType.NETWORK, "arn", SUBNET_ARN)
    [declared] = g.get_edge_data(subnet_id, vpc_id).values()
    assert (declared["relationship_type"], declared["relationship_class"]) == ("REFERENCES", RelationshipClass.DECLARED)
    [structural] = g.get_edge_data(vpc_id, subnet_id).values()
    assert (structural["relationship_type"], structural["relationship_class"]) == ("CONTAINS", RelationshipClass.STRUCTURAL)

    # the default VPC has no Terraform counterpart and stays AWS-only
    assert g.nodes[entity_id(EntityType.NETWORK, "arn", f"arn:aws:ec2:{REGION}:{ACCOUNT}:vpc/vpc-0z9")]["sources"] == ["aws"]
