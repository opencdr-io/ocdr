"""Narrow, offline Core 1.3.1 StackSet migration for the reviewed service release.

The caller authenticates the release, runtime and live StackSet before rendering
and materializes a fresh API deployment afterwards. Keep the existing template
as the baseline. Never transplant a donor's parameters, API policy, stack-wide
defaults or IAM user target.
"""

import base64
import re
from copy import deepcopy

from .detection_activation import guarded, runtime_functions
from .fleet_api import FleetManagerError

_MAPPING = "CoreResponseBindings"
_ACCOUNT = {"Ref": "AWS::AccountId"}
_METHOD = "ApiGatewayMethodManagementResponderV1ManualDashresponsesOperationVarPost"
_ROUTE = "ApiGatewayResourceManagementResponderV1"
_PATH = "/management/responder/v1/manual-responses/"
_NEW_FUNCTIONS = ("ManualResponseLambdaFunction", "LambdaHealthLambdaFunction")
_READERS = (
    "ApiLambdaFunction",
    "ManagementAdministratorLambdaFunction",
    "ManagementObserverLambdaFunction",
)
_SHARED = (
    *_NEW_FUNCTIONS,
    "LambdaHealthEventsRuleSchedule1",
    "LambdaHealthLambdaPermissionEventsRuleSchedule1",
    "LambdaHealthLogGroup",
    "LambdaHealthIamRoleLambdaExecution",
    "ManualResponseLogGroup",
    "ManualResponseIamRoleLambdaExecution",
)
_SERVICE = (
    _ROUTE,
    _ROUTE + "ManualDashresponses",
    _ROUTE + "ManualDashresponsesOperationVar",
    _METHOD,
    "ManualResponseLambdaPermissionApiGateway",
    "ManualResponseKeyRole",
    "ManualResponseAssumePolicy",
)


def _require(condition, message="Unsupported Core upgrade template"):
    if not condition:
        raise FleetManagerError(message)


def _bindings(bindings, stage, region):
    message = "Use one exact response grant and local IAM user per Core"
    _require(
        isinstance(bindings, dict)
        and all(isinstance(k, str) for k in bindings)
        and re.fullmatch(r"[a-z][a-z0-9-]{0,17}", stage)
        and re.fullmatch(r"[a-z]{2}-[a-z]+-[1-9][0-9]*", region),
        message,
    )
    rows = {}
    roles, principals, workspaces, fleets = set(), set(), set(), set()
    for account, grant in sorted(bindings.items()):
        _require(
            re.fullmatch(r"[0-9]{12}", account)
            and isinstance(grant, dict)
            and set(grant)
            == {"agent_id", "workspace_id", "role_arn", "principal", "require_peer", "user_arn"}
            and isinstance(grant["require_peer"], bool)
            and all(isinstance(v, str) for k, v in grant.items() if k != "require_peer"),
            message,
        )
        role = re.fullmatch(
            r"arn:aws:iam::([0-9]{12}):role/ocdr-fleet-response-(AROA[A-Z0-9]{17})",
            grant["role_arn"],
        )
        principal = re.fullmatch(r"aws:([0-9]{12}):(AROA[A-Z0-9]{17})", grant["principal"])
        _require(
            role
            and principal
            and role[1] == principal[1]
            and role[1] != account
            and role[2] != principal[2]
            and grant["agent_id"] == f"core-{account}-{region}-{stage}"
            and re.fullmatch(r"[a-f0-9]{64}", grant["workspace_id"])
            and re.fullmatch(
                r"arn:aws:iam::" + account + r":user/[A-Za-z0-9_+=,.@-]{1,64}", grant["user_arn"]
            ),
            message,
        )
        roles.add(role[2])
        principals.add(principal[2])
        workspaces.add(grant["workspace_id"])
        fleets.add(role[1])
        rows[account] = {
            "Workspace": grant["workspace_id"],
            "AgentId": grant["agent_id"],
            "RoleArn": grant["role_arn"],
            "Principal": grant["principal"],
            "RequirePeer": str(grant["require_peer"]).lower(),
            "UserArn": grant["user_arn"],
        }
    _require(
        len(roles) == len(principals) == len(rows)
        and roles.isdisjoint(principals)
        and len(fleets) <= 1
        and len(workspaces) <= 1,
        message,
    )
    return rows


def _lookup(key):
    return {"Fn::FindInMap": [_MAPPING, _ACCOUNT.copy(), key]}


def _version(template, name, runtime):
    logical = template["Outputs"][name + "QualifiedArn"]["Value"]["Ref"]
    _require(
        template["Resources"][logical]
        == {
            "Type": "AWS::Lambda::Version",
            "DeletionPolicy": "Retain",
            "Properties": {
                "CodeSha256": base64.b64encode(bytes.fromhex(runtime)).decode(),
                "FunctionName": {"Ref": name},
            },
        },
        "Core function version does not match its retained runtime",
    )
    return logical


def _runtime(result, release):
    resources = result["Resources"]
    before, after = runtime_functions(result), runtime_functions(release)
    source = result["Metadata"]["OpenCDROwnership"]
    target = release["Metadata"]["OpenCDROwnership"]
    version = release["Outputs"]["CoreVersion"]["Value"]
    _require(
        result["Outputs"]["CoreVersion"]["Value"] == "1.3.1"
        and re.fullmatch(r"1\.4\.0(?:-staging\.[a-f0-9]{7})?", version)
        and source["schema"] == "opencdr.native-ownership/1"
        and {**source, "runtime_sha256": target["runtime_sha256"]} == target
        and source != target
        and len(before) == 18
        and set(after) == set(before).union(_NEW_FUNCTIONS)
        and guarded(result)
        and guarded(release),
        "Expected the guarded Core 1.3.1 runtime and a compatible reviewed release",
    )
    for name in ("ResponderLambdaFunction", "RollbackHandlerLambdaFunction"):
        _require(
            before[name]["Environment"]["Variables"]["DREDGE_DRY_RUN"] == "true",
            "Upgrade requires automated responses and rollback in dry-run",
        )
    for name, prop in after.items():
        output = name + "QualifiedArn"
        new_id = _version(release, name, target["runtime_sha256"])
        donor = prop["Environment"]["Variables"]
        _require(
            donor["DETECTION_RUNTIME_ID"] == target["runtime_sha256"]
            and donor["OPENCDR_CORE_VERSION"] == version
            and prop["Code"]
            == {"S3Bucket": {"Ref": "ArtifactBucket"}, "S3Key": {"Ref": "ArtifactKey"}}
            and new_id not in resources,
        )
        if name in before:
            env = before[name]["Environment"]["Variables"]
            _require(
                all(
                    before[name][key] == prop[key]
                    for key in ("Code", "Handler", "FunctionName", "Runtime")
                )
                and env["DETECTION_RUNTIME_ID"] == source["runtime_sha256"]
                and env["OPENCDR_CORE_VERSION"] == "1.3.1",
                "Existing Core handler or runtime is incompatible",
            )
            # Retain the physical Lambda versions. Only their published refs advance.
            del resources[_version(result, name, source["runtime_sha256"])]
            result["Outputs"][output]["Value"] = {"Ref": new_id}
            env["DETECTION_RUNTIME_ID"] = target["runtime_sha256"]
            env["OPENCDR_CORE_VERSION"] = version
            if name in _READERS:
                env["OPENCDR_HEALTH_STACK_ID"] = {"Ref": "AWS::StackId"}
        else:
            _require(output not in result["Outputs"])
            result["Outputs"][output] = deepcopy(release["Outputs"][output])
        resources[new_id] = deepcopy(release["Resources"][new_id])
    source["runtime_sha256"] = target["runtime_sha256"]
    result["Outputs"]["CoreVersion"]["Value"] = version


def _statements(resources, name):
    return resources[name]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]


def _health(resources):
    # The legacy stack uses literal configuration. Do not import new parameters.
    retention = resources["ProcessorLogGroup"]["Properties"]["RetentionInDays"]
    for prefix in ("LambdaHealth", "ManualResponse"):
        resources[prefix + "LogGroup"]["Properties"]["RetentionInDays"] = retention
        props = resources[prefix + "LambdaFunction"]["Properties"]
        props.pop("TracingConfig", None)
        env = props["Environment"]["Variables"]
        env["AWS_XRAY_SDK_ENABLED"] = "false"
        env.pop("OPENCDR_CUSTOM_METRICS_ENABLED", None)
    health = _statements(resources, "LambdaHealthIamRoleLambdaExecution")
    logs, functions, metrics, write, trace = health
    names = {
        "arn:${AWS::Partition}:lambda:${AWS::Region}:${AWS::AccountId}:function:"
        + entry["Properties"]["FunctionName"]["Fn::Sub"]
        for entry in resources.values()
        if entry["Type"] == "AWS::Lambda::Function"
    }
    _require(
        len(names) == 20
        and functions["Action"] == ["lambda:GetFunctionConfiguration"]
        and {row["Fn::Sub"] for row in functions["Resource"]} == names
        and metrics["Action"] == ["cloudwatch:GetMetricData"]
        and metrics["Condition"]
        == {"StringEquals": {"aws:RequestedRegion": {"Ref": "AWS::Region"}}}
        and write
        == {
            "Effect": "Allow",
            "Action": ["dynamodb:PutItem"],
            "Condition": {
                "ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["lambda-health#v1"]}
            },
            "Resource": {"Fn::GetAtt": ["DetectionFeedTable", "Arn"]},
        }
        and trace["Action"] == ["xray:PutTraceSegments", "xray:PutTelemetryRecords"]
        and resources["LambdaHealthEventsRuleSchedule1"]["Properties"]["State"] == "ENABLED",
        "Unsupported Core health schedule or permissions",
    )
    health[:] = [logs, functions, metrics, write]
    _statements(resources, "ApiIamRoleLambdaExecution").append(
        {**deepcopy(write), "Action": ["dynamodb:GetItem"]}
    )


def _deployment(result, tracing_enabled):
    deployments = [
        r
        for r in result["Resources"].values()
        if r["Type"] in {"AWS::ApiGateway::Deployment", "AWS::ApiGateway::Stage"}
    ]
    _require(len(deployments) == 1 and deployments[0]["Type"] == "AWS::ApiGateway::Deployment")
    deployment = deployments[0]
    props = deployment["Properties"]
    # API Gateway rejects stage updates bundled into a new deployment of an
    # existing stage. Omission preserves its current tracing configuration.
    _require(
        tracing_enabled is False
        and result["Outputs"]["XRayEnabled"]["Value"] == "false"
        and (
            "StageDescription" not in props
            or props["StageDescription"] == {"TracingEnabled": False}
        )
        and props["StageName"] == {"Ref": "Stage"}
        and props["RestApiId"] == {"Ref": "ApiGatewayRestApi"}
        and isinstance(deployment["DependsOn"], list),
        "Cannot safely preserve this existing API stage or its tracing settings",
    )
    props.pop("StageDescription", None)
    return deployment


def _service(result, rows, stage, region, deployment):
    resources = result["Resources"]
    env = resources["ManualResponseLambdaFunction"]["Properties"]["Environment"]["Variables"]
    for key in list(env):
        if key.startswith("MANUAL_"):
            del env[key]
    env["DREDGE_DRY_RUN"] = "true"
    env["MANUAL_RESPONSE_ENABLED"] = "false"
    if not rows:
        # Health verifies the full release inventory, including the disabled
        # function. It has no route and no data or assume-role permissions.
        permissions = _statements(resources, "ManualResponseIamRoleLambdaExecution")
        _require(permissions and all(a.startswith("logs:") for a in permissions[0]["Action"]))
        del permissions[1:]
        return

    _require(
        _MAPPING not in result.get("Mappings", {})
        and "ManualResponseArmed" not in result["Conditions"]
    )
    result.setdefault("Mappings", {})[_MAPPING] = rows
    result["Conditions"]["ManualResponseArmed"] = {
        "Fn::And": [
            {"Fn::Equals": [{"Ref": "AWS::Region"}, region]},
            {"Fn::Equals": [{"Ref": "Stage"}, stage]},
        ]
    }
    env.update(
        DREDGE_DRY_RUN={"Fn::If": ["ManualResponseArmed", "false", "true"]},
        MANUAL_RESPONSE_ENABLED={"Fn::If": ["ManualResponseArmed", "true", "false"]},
        MANUAL_RESPONSE_ROLE_ARN={
            "Fn::If": ["ManualResponseArmed", {"Fn::GetAtt": ["ManualResponseKeyRole", "Arn"]}, ""]
        },
        MANUAL_RESPONSE_WORKSPACE_ID=_lookup("Workspace"),
        MANUAL_RESPONSE_AGENT_ID=_lookup("AgentId"),
        MANUAL_RESPONSE_PRINCIPAL=_lookup("Principal"),
        MANUAL_RESPONSE_REQUIRE_PEER=_lookup("RequirePeer"),
    )
    method = resources[_METHOD]["Properties"]
    _require(
        method["AuthorizationType"] == "AWS_IAM"
        and method["HttpMethod"] == "POST"
        and method["RestApiId"] == {"Ref": "ApiGatewayRestApi"}
        and resources["ManualResponseKeyRole"]["Condition"] == "ManualResponseArmed"
        and resources["ManualResponseAssumePolicy"]["Condition"] == "ManualResponseArmed",
        "Unrecognized Core manual response service configuration",
    )
    # Replace the entire donor statement, never just substitute an account ID.
    _statements(resources, "ManualResponseKeyRole")[:] = [
        {
            "Action": ["iam:ListAccessKeys", "iam:UpdateAccessKey"],
            "Effect": "Allow",
            "Resource": _lookup("UserArn"),
        }
    ]
    permission = resources["ManualResponseLambdaPermissionApiGateway"]["Properties"]
    permission["SourceAccount"] = _ACCOUNT.copy()
    permission["SourceArn"] = {
        "Fn::Sub": (
            "arn:${AWS::Partition}:execute-api:${AWS::Region}:${AWS::AccountId}:"
            "${ApiGatewayRestApi}/${Stage}/POST" + _PATH + "*"
        )
    }
    resources["ApiGatewayRestApi"]["Properties"]["Policy"]["Statement"].append(
        {
            "Action": ["execute-api:Invoke"],
            "Effect": "Allow",
            "Principal": {"AWS": _lookup("RoleArn")},
            "Condition": {
                "StringEquals": {"aws:PrincipalArn": _lookup("RoleArn")},
                "StringNotEquals": {"aws:PrincipalAccount": _ACCOUNT.copy()},
            },
            "Resource": [
                {"Fn::Sub": "execute-api:/${Stage}/POST" + _PATH + op}
                for op in ("capabilities", "execute", "status", "rollback")
            ],
        }
    )
    deployment["DependsOn"].append(_METHOD)


def build_upgrade_template(current, release, *, stage, region, bindings, tracing_enabled=False):
    """Render a release-pinned upgrade without mutating either input template."""
    try:
        rows = _bindings(bindings, stage, region)
        result = deepcopy(current)
        resources = result["Resources"]
        deployment = _deployment(result, tracing_enabled)
        _require(not set(resources).intersection((*_SHARED, *_SERVICE)))
        _runtime(result, release)
        for name in _SHARED + (_SERVICE if rows else ()):
            resources[name] = deepcopy(release["Resources"][name])
        _health(resources)
        _service(result, rows, stage, region, deployment)
        return result
    except (KeyError, TypeError, IndexError, ValueError, AttributeError) as exc:
        raise FleetManagerError("Malformed or incompatible Core upgrade template") from exc
