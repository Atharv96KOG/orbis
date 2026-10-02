"""
IAM collector: roles, users and instance profiles. Global.

Only names, IDs and ARNs are read. Access keys, login profiles, MFA devices
and policy documents are never listed or copied.
"""
from __future__ import annotations

from orbis.connect.connectors.aws.collector import AwsContext, Collector, edge, paginate
from orbis.connect.models import EntityType, Observation, RelationshipType

CONTAINS = RelationshipType.CONTAINS


class IamCollector(Collector):
    regional = False

    def collect(self, ctx: AwsContext, region: str | None) -> list[Observation]:
        iam = ctx.client("iam", None)
        observations = []
        for role in paginate(iam, "list_roles", "Roles"):  # AssumeRolePolicyDocument is not copied
            observations.append(ctx.observation(role["Arn"], EntityType.IDENTITY, "AWS::IAM::Role", None, {
                "arn": role["Arn"], "provider_id": role["RoleId"], "name": role["RoleName"], "path": role.get("Path"),
            }, [edge(ctx.account, CONTAINS, role["Arn"], "iam:ListRoles")]))
        for user in paginate(iam, "list_users", "Users"):
            observations.append(ctx.observation(user["Arn"], EntityType.IDENTITY, "AWS::IAM::User", None, {
                "arn": user["Arn"], "provider_id": user["UserId"], "name": user["UserName"], "path": user.get("Path"),
            }, [edge(ctx.account, CONTAINS, user["Arn"], "iam:ListUsers")]))
        for profile in paginate(iam, "list_instance_profiles", "InstanceProfiles"):
            arn = profile["Arn"]
            relationships = [edge(ctx.account, CONTAINS, arn, "iam:ListInstanceProfiles")]
            relationships += [edge(arn, CONTAINS, r["Arn"], "iam:ListInstanceProfiles Roles")
                              for r in profile.get("Roles", [])]
            observations.append(ctx.observation(arn, EntityType.IDENTITY, "AWS::IAM::InstanceProfile", None, {
                "arn": arn, "provider_id": profile["InstanceProfileId"], "name": profile["InstanceProfileName"],
            }, relationships))
        return observations
