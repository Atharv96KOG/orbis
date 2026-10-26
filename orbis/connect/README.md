# Orbis connect

Collects what AWS, Terraform, GitHub and a repository's own files each know
about a system, resolves the overlap into one graph — one entity per real
resource, carrying every identity it's known by — validates it, and writes it
out. Everything is read-only.

It's two things:
- the graph library the Orbis platform's Discovery builds the System Graph
  with (the repository and Terraform connectors over the repositories it
  fetched: `orbis/platform/system_graph.py`), and
- `orbis-connect`, a command that runs any of the connectors, including the
  live AWS and GitHub ones, from a config file and writes the graph to disk.

```
connectors (aws, terraform, github, repository)  ->  observations
  -> identity resolution     which observations are the same thing       identity.py
  -> relationship resolution edges onto canonical IDs                    relationships.py
  -> validation + graph      no dangling edges, duplicate IDs, bad types validate.py, graph.py
```

## Install and try it

```bash
pip install -e ".[dev]"          # installs the `orbis-connect` command (or run ./orbis-connect from the repo root)
orbis-connect --config orbis-connect.example.yaml --dry-run
orbis-connect --config orbis-connect.example.yaml
```

The example config runs the Terraform and repository connectors on test
fixtures — no credentials needed.

## Configuration

A YAML file passed with `--config`. Paths are relative to the config file.
Every connector section takes `enabled` (default true when the section
exists) and `timeout_seconds` (default 1800; past it the connector is an
ERROR and the run carries on).

```yaml
output: orbis-output          # optional; --output overrides

connectors:
  aws:
    regions: [us-east-1]      # optional; omitted = every region enabled for each account
    accounts:                 # optional; omitted = only the account the credentials belong to
      role_name: OrbisReadOnly  # assumed in every account other than the caller's
      ids: ["222222222222"]     # explicit accounts, and/or
      organization: true        # every ACTIVE account in the AWS Organization (+ the org itself)

  terraform:
    root: ../infra            # required: the directory holding *.tf
    source: terraform         # optional; use a distinct name per Terraform root
    state: s3://tf-state/prod/terraform.tfstate   # optional; a local path or s3://; default <root>/terraform.tfstate
    state_region: us-east-1   # optional, for s3:// state
    state_profile: tf-reader  # optional; the AWS profile s3:// state is read with (default: the standard chain)
    repository_url: https://github.com/your-org/infra   # optional; the repo entity CONTAINS the root module
    # or, instead of root, several roots -- each its own source (terraform:infra, terraform:infra/bootstrap)
    # and each with its own state, state_region and state_profile:
    # roots:
    #   - root: ../infra
    #     state: s3://tf-state/cluster.tfstate
    #     state_profile: tf-reader
    #   - ../infra/bootstrap  # a bare path reads <root>/terraform.tfstate if present

  github:
    owner: your-org           # required: an org or user login
    include_codeowners: false # optional
    api_url: https://github.example.com/api/v3   # optional, GitHub Enterprise Server

  repository:
    root: ../web              # required: a checkout, read statically
    repository_url: https://github.com/your-org/web   # optional; links it to the GitHub repo entity
```

How the sources connect: identity resolution merges entities that share an
ARN or provider ID, so a Terraform resource whose state has an ARN is the same
entity AWS describes. A workload whose image is an ECR URI, directly or via
a kustomization's `images:` override, is DEPLOYED_FROM that ECR repository
(by ARN). And a relationship that names an ARN or cloud ID its own connector
didn't observe still resolves to the one entity that has it. So when AWS was
denied DescribeSubnets, its "subnet CONTAINS instance" lands on Terraform's
subnet.

| Flag | |
|---|---|
| `--config PATH` | required |
| `--connector aws\|terraform\|github\|repository\|all` | default `all` = every connector enabled in the config; naming a disabled one is an error |
| `--output DIR` | overrides the config's `output` |
| `--incremental` | reuse the previous run's observations for enabled connectors not run this time — `--connector aws --incremental` refreshes AWS and rebuilds the whole graph |
| `--verbose` | debug logging (Orbis only — botocore stays at WARNING, since its debug logs include signed request headers) |
| `--dry-run` | validate the config, show what would run; calls no APIs, writes nothing |

**Credentials never go in the config.** AWS uses the standard credential chain
(`AWS_PROFILE`, SSO, environment, instance/container role); GitHub uses
`GITHUB_TOKEN`. A config containing a credential-like key (`token`, `secret`,
`password`, `access_key`, …) or a token-shaped value is rejected. All logs and
output files additionally pass through a redactor for those environment
variables, for every credential a connector obtained while running (keys read
from `~/.aws/credentials`, assumed-role credentials, the GitHub token), and for
GitHub-token/AWS-key-shaped strings.

Unknown keys, wrong types and missing required keys are config errors (exit 2)
and nothing runs.

## Minimum permissions

### AWS

Attach this policy to the role or user the connector runs as. It is exactly
the set of calls the connector makes. Prefer it over `ReadOnlyAccess`, which
also grants object reads (`s3:GetObject`), secret values and much more.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "OrbisConnectReadOnly",
      "Effect": "Allow",
      "Action": [
        "ec2:DescribeRegions",
        "ec2:DescribeVpcs",
        "ec2:DescribeSubnets",
        "ec2:DescribeRouteTables",
        "ec2:DescribeInternetGateways",
        "ec2:DescribeNatGateways",
        "ec2:DescribeSecurityGroups",
        "ec2:DescribeInstances",
        "eks:ListClusters",
        "eks:DescribeCluster",
        "eks:ListNodegroups",
        "eks:DescribeNodegroup",
        "elasticloadbalancing:DescribeLoadBalancers",
        "elasticloadbalancing:DescribeTargetGroups",
        "elasticloadbalancing:DescribeTargetHealth",
        "elasticloadbalancing:DescribeTags",
        "rds:DescribeDBInstances",
        "rds:DescribeDBClusters",
        "lambda:ListFunctions",
        "lambda:ListEventSourceMappings",
        "sqs:ListQueues",
        "sqs:GetQueueAttributes",
        "sqs:ListQueueTags",
        "sns:ListTopics",
        "sns:ListSubscriptions",
        "dynamodb:ListTables",
        "dynamodb:DescribeTable",
        "ecr:DescribeRepositories",
        "s3:ListAllMyBuckets",
        "s3:GetBucketLocation",
        "s3:GetBucketTagging",
        "route53:ListHostedZones",
        "route53:GetHostedZone",
        "route53:ListResourceRecordSets",
        "iam:ListRoles",
        "iam:ListUsers",
        "iam:ListInstanceProfiles"
      ],
      "Resource": "*"
    }
  ]
}
```

Notes:

- `sts:GetCallerIdentity` is also called but needs no permission.
- A denied action doesn't fail the scan: that part is skipped and the AWS
  connector reports WARNING with what was skipped. So you can grant less, at
  the cost of a less complete graph.
- `lambda:ListFunctions` returns functions' environment variables; the
  connector discards them, but the caller's role can see them. If that's not
  acceptable, deny it and accept the warning.
- The client wrapper refuses any operation not named `describe_*`, `list_*` or
  `get_*` (plus `sts:AssumeRole`), so even an over-privileged role can't be
  used to write.

**Multiple accounts.** The calling identity also needs `sts:AssumeRole` on
`arn:aws:iam::*:role/<role_name>`, and with `organization: true`,
`organizations:DescribeOrganization` and `organizations:ListAccounts` (in the
management account or a delegated administrator). Each member account's
`<role_name>` needs the policy above and a trust policy allowing the caller:

```json
{"Effect": "Allow", "Principal": {"AWS": "arn:aws:iam::<scanning-account>:root"}, "Action": "sts:AssumeRole"}
```

**Terraform state in S3** needs `s3:GetObject` on the state object (and
`kms:Decrypt` if it's encrypted with a KMS key).

### GitHub

A **fine-grained personal access token** (or a GitHub App installation token)
scoped to the org's repositories, with **read-only** repository permissions:

| Permission | Why |
|---|---|
| Metadata: read | org, repos (mandatory for every fine-grained token) |
| Actions: read | `GET /repos/{repo}/actions/workflows` |
| Contents: read | workflow files and CODEOWNERS, via the contents and git-blob APIs |

No organization permissions and no write access are needed. GitHub can't
narrow Contents to specific paths, so the token *could* read any file; the
connector only ever requests `.github/workflows/*` and the three CODEOWNERS
locations, and never clones. Avoid classic tokens: their `repo` scope includes
write access. On GitHub Enterprise Server, the same permissions apply.

## Running against real accounts

```bash
pip install -e .
cp orbis-connect.example.yaml orbis-connect.yaml
# edit orbis-connect.yaml:
#   aws.enabled: true, your regions, and accounts: if you scan more than one
#   terraform.root: your Terraform root (and state: if it's remote)
#   github.enabled: true and github.owner: your org
#   repository.root: a checkout, and repository_url: to link it to GitHub

export AWS_PROFILE=orbis-readonly        # a profile whose role has the policy above
aws sso login --profile orbis-readonly   # only if it's an SSO profile
read -rs GITHUB_TOKEN && export GITHUB_TOKEN   # paste the token; not echoed, not saved to history

orbis-connect --config orbis-connect.yaml --dry-run
orbis-connect --config orbis-connect.yaml --output orbis-output
```

Later, refresh one source without re-scanning the rest:

```bash
orbis-connect --config orbis-connect.yaml --output orbis-output --connector aws --incremental
```

The connector never runs `terraform`. For a remote backend other than S3, pull
a copy yourself (`terraform state pull > terraform.tfstate`) — state files
contain secrets: the connector copies only `arn` and `id` from them, but keep
the pulled file out of git and delete it afterwards.

## Output

```
<output>/observations/{aws,terraform,github,repository}.json  raw observations, per connector
<output>/graph/system_graph.json                         networkx node-link graph + {complete, failed_connectors}
<output>/graph/entities.json                             canonical entities
<output>/graph/relationships.json                        relationships
<output>/graph/explorer.html                             the graph explorer: open it in a browser
<output>/reports/summary.json                            statuses, counts, changes, candidate matches, unresolved references
<output>/reports/summary.txt                             the same, for people (also printed at the end)
<output>/reports/diff.json                               entities/relationships added, removed, changed since the last run
```

Each connector is reported **SUCCESS**, **WARNING** or **ERROR**:

- WARNING: it ran but reported something it worked around (access denied for
  one service, a Terraform block it couldn't parse, an account whose role
  couldn't be assumed), collected nothing, left relationships pointing at
  entities nobody collected, or — with `--incremental` — wasn't run and its
  previous observations were reused.
- ERROR: it failed or exceeded `timeout_seconds`. The graph is built from the
  rest and marked `"complete": false`.

If the graph fails validation, no graph files are written. Files a run doesn't
produce are removed so a previous run's output can't be mistaken for this
one's. Exit codes: `0` complete, `1` a connector errored or the graph was
invalid, `2` bad config or usage.

**Candidate matches** in the summary are pairs that looked alike but lacked
the evidence to merge. They're kept separate on purpose: a duplicate is
cheaper than a false merge. Review them; don't assume they're wrong.

The graph is persisted as these JSON files; `diff.json` and `--incremental`
build on that. There is no graph database backend.

## The graph explorer

Every run writes `graph/explorer.html`: one self-contained file with the
graph, the run's status and everything needed to explore it. Open it straight
from disk — no server, no install. Its Content-Security-Policy forbids network
access, so it can't send your infrastructure data anywhere; the font is
embedded and nothing loads from a CDN.

- **Graph view.** Each entity is a disc with a glyph for its type. The arcs
  around it are its sources — blue AWS, plum Terraform, green GitHub, neutral
  for anything else — so a merged entity shows one arc per source.
  Relationship lines are solid (structural, proved by an API), dashed
  (declared in config or code) or dotted (observed at runtime).
- **Inspector.** Select an entity to see every ID each source knows it by,
  its relationships in both directions, possible duplicates kept apart for
  review, and its properties.
- **List view.** The same entities as a sortable table: the keyboard- and
  screen-reader-friendly way through the graph.
- **Search** (`/`) matches names, IDs and ARNs. Filters in the left rail hide
  entity types, sources or relationship classes.
- **Links.** The URL records the selected entity, the view, the filters and
  the list search, so `explorer.html#entity=…` opens on that entity and Back
  steps through earlier selections.
- **Themes.** Light and dark, following the OS until you choose; the choice is
  remembered in the browser. Motion is reduced when the OS asks for it.

To build an explorer for an existing output directory (e.g. from before this
existed): `python3 -m orbis.connect.explorer <output-dir>`. Without data the
page offers to open a `graph/system_graph.json`.

Served by the Orbis app (`./orbis-serve`, see `orbis/platform/README.md`), the
same explorer is the whole UI at http://127.0.0.1:8008, showing the project's
System Graph as its Discovered run mapped it.
- It leads with inference: the model calls Discovery found are overlaid on the
  graph, in the orb's color. Infrastructure mapped from Terraform has its own
  view, module by module.
- It gains a **Phases** view beside Graph and List, where repositories are
  connected and Discovery and the phases after it run.

The script is the files in `ui/js`, concatenated in order into one closure by
`explorer.py` (no build step), so both pages stay a single self-contained file.

The standalone file has neither and still works offline.

## What each connector collects

| Connector | Collects | Relationships |
|---|---|---|
| aws | account, regions, (organization); VPCs, subnets, route tables, internet/NAT gateways, security groups, EC2 instances; EKS clusters and node groups; ALB/NLB and target groups; RDS instances and clusters; Lambda; SQS; SNS; DynamoDB; ECR; S3; Route53 zones and records; IAM roles, users, instance profiles | structural only, each with the API field that proves it: containment (account → region → VPC → subnet → instance, …), security groups, IAM roles and instance profiles, ALB → target group → targets, Lambda event sources, SNS → SQS, SQS → dead-letter queue, Route53 alias → load balancer |
| terraform | modules, resources, data sources (config + state) | declared `REFERENCES` between blocks |
| github | org/user, repos, workflows, deploy targets, CODEOWNERS | org/repo/workflow containment; `DEPLOYED_TO` only for explicit targets; reusable-workflow `CALLS`; `OWNED_BY` |
| repository | repositories; components (directories with a build or package marker); compose services and Kubernetes Deployments, StatefulSets, DaemonSets, Jobs and CronJobs; ECR image repositories | repository `CONTAINS`; workload `DEPENDS_ON` workload (compose `depends_on`, or an env URL whose host is that workload or a Service selecting it), `RUNS` component (compose `build:`), `DEPLOYED_FROM` image repository. Each cites file:line; an ambiguous name links nothing |

Secret-bearing fields are never copied: EKS certificate data, RDS master
users and endpoints, Lambda environment variables, SNS HTTP/email endpoints,
Route53 TXT values, IAM keys and policies, and every Terraform state attribute
except `arn` and `id`.

## Adding a connector

### A new AWS service

1. Add `orbis/connect/connectors/aws/<service>.py` with a `Collector` subclass
   (set `regional = False` for a global service):

   ```python
   class KinesisCollector(Collector):
       def collect(self, ctx: AwsContext, region: str | None) -> list[Observation]:
           kinesis = ctx.client("kinesis", region)
           observations = []
           for name in paginate(kinesis, "list_streams", "StreamNames"):
               arn = ctx.arn("kinesis", region, f"stream/{name}")
               observations.append(ctx.observation(
                   arn, EntityType.MESSAGING, "AWS::Kinesis::Stream", region, {"arn": arn, "name": name},
                   [edge(ctx.region_id(region), RelationshipType.CONTAINS, arn, "kinesis:ListStreams")],
               ))
           return observations
   ```

2. Add it to `DEFAULT_COLLECTORS` in `connectors/aws/connector.py`. Access
   denied is handled for you (the collector is skipped with a warning); for
   finer-grained skipping, wrap each part in `ctx.guarded(...)` as `ec2.py`
   does.
3. Add the IAM actions it calls to the policy above.
4. Test it with `botocore.stub.Stubber` responses, as `tests/test_connect_aws.py` does.

### A new top-level connector

1. Add `orbis/connect/connectors/<name>.py` with a class implementing
   `Connector.collect() -> list[Observation]`. The contract:
   - **Read-only**, and no secret values in any observation. Register any
     credential you hold with `orbis.connect.secrets.register(...)`.
   - **`source`**: a stable name (`"aws"`, `"github"`, …).
   - **`external_id`**: unique *within the source* across every kind of thing
     it emits — namespace it (`repo:101`, `workflow:202`) if IDs could collide,
     because the same `(source, external_id)` always merges.
   - **`entity_type`**: one of `EntityType`. Use `infrastructure` only for
     IaC-style records that should be matchable against any type, and give
     them an `entity_type_hint` attribute when the real type is known.
   - **Identity evidence in `attributes`**: `arn` and `provider_id` merge on
     their own; `ip_addresses`, `tags`, `name`, `region` and `account` score
     toward a merge, and a *differing* `arn`/`provider_id`/`region`/`account`
     blocks one. Only set `provider_id` if it's truly unique.
   - **`relationships`**: dicts with `relationship_type`, `target` (an
     external_id), `relationship_class` (`structural`/`declared`/`observed`),
     and optionally `from` (default: this observation), `target_source` /
     `from_source` (to point at another connector's entity), `confidence` and
     `evidence`. Only emit what the source actually states.
   - **Partial failures**: append to `self._warnings` and carry on; the CLI
     reports them as WARNING.
2. Register it in `orbis/connect/cli.py`: add the name to `CONNECTOR_NAMES`,
   its config keys to `SCHEMA` (and `REQUIRED`), a factory to `FACTORIES`, and
   a line in `_plan` for `--dry-run`. The `--connector` choice and the
   `observations/<name>.json` file follow from the name.
3. Test it against mocked responses only. If it describes resources another
   connector also sees, extend the end-to-end fixture in `tests/fixtures/e2e/`.

## Development

```bash
python3 -m pytest -q                          # everything, including the end-to-end fixture
ruff check .                                  # lint (ruff defaults; config in pyproject.toml)
python3 tests/connect_e2e.py /tmp/orbis-e2e   # the end-to-end fixture through the real CLI
```

`tests/fixtures/e2e/` has AWS, Terraform and GitHub describe overlapping
resources: the Terraform `aws_instance.web` and the AWS instance `i-0e1b2c3d0`
resolve to one entity with both identities, and the EKS cluster to one entity
known to all three. `tests/test_connect_e2e.py` runs it twice in separate
processes (with different hash seeds) and requires byte-identical output.
Output is deterministic for the same inputs and clock; real runs differ only
in their timestamps.
