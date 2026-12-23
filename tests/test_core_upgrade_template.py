"""Synthetic, provider-free coverage of the compatibility recipe."""

import base64
import json
from copy import deepcopy

import pytest

from opencdr_deploy.core_upgrade_template import build_upgrade_template
from opencdr_deploy.deployment_template import materialize
from opencdr_deploy.fleet_api import FleetManagerError

FIRST = "111111111111"
SECOND = "222222222222"
FLEET = "333333333333"
POST = "ApiGatewayMethodManagementResponderV1ManualDashresponsesOperationVarPost"
DEPLOYMENT = "ExistingApiDeployment"
SETTINGS = {"stage": "prod", "region": "us-east-1"}


def _grant(account=FIRST):
    platform, relay = ("A", "B") if account == FIRST else ("C", "D")
    return {
        "workspace_id": "1" * 64,
        "agent_id": f"core-{account}-us-east-1-prod",
        "role_arn": f"arn:aws:iam::{FLEET}:role/ocdr-fleet-response-AROA" + platform * 17,
        "principal": f"aws:{FLEET}:AROA" + relay * 17,
        "require_peer": account == SECOND,
        "user_arn": f"arn:aws:iam::{account}:user/test-response",
    }


def _role(*statements):
    return {
        "Type": "AWS::IAM::Role",
        "Properties": {
            "Policies": [{"PolicyDocument": {"Statement": list(statements)}}],
        },
    }


def _template(*, donor=False):
    runtime = ("a" if donor else "b") * 64
    version = "1.4.0" if donor else "1.3.1"
    resources = {
        "ProcessorLogGroup": {"Type": "AWS::Logs::LogGroup", "Properties": {"RetentionInDays": 30}},
        "ApiIamRoleLambdaExecution": _role({"Action": ["logs:PutLogEvents"]}),
        "ApiGatewayRestApi": {
            "Type": "AWS::ApiGateway::RestApi",
            "Properties": {"Policy": {"Statement": []}},
        },
        DEPLOYMENT: {
            "Type": "AWS::ApiGateway::Deployment",
            "DependsOn": ["StatusMethod"],
            "Properties": {
                "RestApiId": {"Ref": "ApiGatewayRestApi"},
                "StageName": {"Ref": "Stage"},
                "StageDescription": {"TracingEnabled": False},
            },
        },
        "UsagePlan": {"Type": "AWS::ApiGateway::UsagePlan", "DependsOn": DEPLOYMENT},
        "CaseTable": {
            "Type": "AWS::DynamoDB::Table",
            "DeletionPolicy": "Retain",
            "UpdateReplacePolicy": "Retain",
        },
        "SourceRule": {"Type": "AWS::Events::Rule", "Properties": {"State": "DISABLED"}},
    }
    outputs = {"CoreVersion": {"Value": version}, "XRayEnabled": {"Value": "false"}}
    names = [
        "Processor",
        "Api",
        "ManagementAdministrator",
        "ManagementObserver",
        "Responder",
        "RollbackHandler",
        *(f"Other{i}" for i in range(12)),
    ]
    if donor:
        names.extend(["LambdaHealth", "ManualResponse"])
    for name in names:
        fn = name + "LambdaFunction"
        version_id = name + ("NewVersion" if donor else "OldVersion")
        env = {
            "DETECTION_RUNTIME_ID": runtime,
            "DETECTION_ACTIVATION_REQUIRED": "true",
            "OPENCDR_CORE_VERSION": version,
            "DREDGE_DRY_RUN": "true",
        }
        if name == "ManualResponse":
            env.update(
                MANUAL_REQUEST_PRINCIPAL="donor-principal", MANUAL_RESPONSE_ROLE_ARN="donor-role"
            )
        resources[fn] = {
            "Type": "AWS::Lambda::Function",
            "Properties": {
                "Code": {"S3Bucket": {"Ref": "ArtifactBucket"}, "S3Key": {"Ref": "ArtifactKey"}},
                "Environment": {"Variables": env},
                "FunctionName": {"Fn::Sub": "opencdr-${Stage}-" + name},
                "Handler": "src." + name,
                "Runtime": "python3.12",
            },
        }
        resources[version_id] = {
            "Type": "AWS::Lambda::Version",
            "DeletionPolicy": "Retain",
            "Properties": {
                "FunctionName": {"Ref": fn},
                "CodeSha256": base64.b64encode(bytes.fromhex(runtime)).decode(),
            },
        }
        outputs[fn + "QualifiedArn"] = {"Value": {"Ref": version_id}}
    if donor:
        resources.update(
            {
                "ManualResponseLogGroup": {"Type": "AWS::Logs::LogGroup", "Properties": {}},
                "LambdaHealthLogGroup": {"Type": "AWS::Logs::LogGroup", "Properties": {}},
                "ManualResponseIamRoleLambdaExecution": _role(
                    {"Action": ["logs:PutLogEvents"]}, {"Action": ["dynamodb:PutItem"]}
                ),
                "ManualResponseKeyRole": {
                    "Condition": "ManualResponseArmed",
                    **_role({"Resource": "donor-target"}),
                },
                "ManualResponseAssumePolicy": {
                    "Type": "AWS::IAM::Policy",
                    "Condition": "ManualResponseArmed",
                },
                "ManualResponseLambdaPermissionApiGateway": {
                    "Type": "AWS::Lambda::Permission",
                    "Properties": {},
                },
                "LambdaHealthEventsRuleSchedule1": {
                    "Type": "AWS::Events::Rule",
                    "Properties": {"State": "ENABLED"},
                },
                "LambdaHealthLambdaPermissionEventsRuleSchedule1": {
                    "Type": "AWS::Lambda::Permission"
                },
                "LambdaHealthIamRoleLambdaExecution": _role(
                    {"Action": ["logs:PutLogEvents"]},
                    {
                        "Action": ["lambda:GetFunctionConfiguration"],
                        "Resource": [
                            {
                                "Fn::Sub": "arn:${AWS::Partition}:lambda:${AWS::Region}:"
                                "${AWS::AccountId}:function:opencdr-${Stage}-" + n
                            }
                            for n in names
                        ],
                    },
                    {
                        "Action": ["cloudwatch:GetMetricData"],
                        "Condition": {
                            "StringEquals": {"aws:RequestedRegion": {"Ref": "AWS::Region"}}
                        },
                    },
                    {
                        "Action": ["dynamodb:PutItem"],
                        "Effect": "Allow",
                        "Condition": {
                            "ForAllValues:StringEquals": {
                                "dynamodb:LeadingKeys": ["lambda-health#v1"]
                            }
                        },
                        "Resource": {"Fn::GetAtt": ["DetectionFeedTable", "Arn"]},
                    },
                    {"Action": ["xray:PutTraceSegments", "xray:PutTelemetryRecords"]},
                ),
                POST: {
                    "Type": "AWS::ApiGateway::Method",
                    "Properties": {
                        "AuthorizationType": "AWS_IAM",
                        "HttpMethod": "POST",
                        "RestApiId": {"Ref": "ApiGatewayRestApi"},
                    },
                },
                "ApiGatewayResourceManagementResponderV1": {"Type": "AWS::ApiGateway::Resource"},
                "ApiGatewayResourceManagementResponderV1ManualDashresponses": {
                    "Type": "AWS::ApiGateway::Resource"
                },
                "ApiGatewayResourceManagementResponderV1ManualDashresponsesOperationVar": {
                    "Type": "AWS::ApiGateway::Resource"
                },
                "ApiGatewayResourceManagementResponderV1ManualDashrequests": {
                    "Type": "AWS::ApiGateway::Resource"
                },
            }
        )
    return {
        "Resources": resources,
        "Parameters": {"Stage": {}, "ManualResponsePrincipal": {}} if donor else {"Stage": {}},
        "Metadata": {
            "OpenCDROwnership": {
                "schema": "opencdr.native-ownership/1",
                "module_sha256": "c" * 64,
                "runtime_sha256": runtime,
            }
        },
        "Outputs": outputs,
        "Conditions": {},
    }


def _statements(resources, role):
    return resources[role]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]


def _env(resources, name):
    return resources[name + "LambdaFunction"]["Properties"]["Environment"]["Variables"]


def test_armed_upgrade_is_surgical_and_per_account():
    current, release = _template(), _template(donor=True)
    snapshot = deepcopy((current, release))
    bindings = {SECOND: _grant(SECOND), FIRST: _grant()}
    result = build_upgrade_template(current, release, bindings=bindings, **SETTINGS)
    assert (current, release) == snapshot
    assert result == build_upgrade_template(
        current, release, bindings=dict(reversed(bindings.items())), **SETTINGS
    )
    assert result["Parameters"] == current["Parameters"]
    body = json.dumps(result)
    assert "donor-" not in body and "ManualDashrequests" not in body
    rows = result["Mappings"]["CoreResponseBindings"]
    assert rows[FIRST]["RequirePeer"] == "false" and rows[SECOND]["RequirePeer"] == "true"
    for account, grant in bindings.items():
        assert rows[account]["UserArn"] == grant["user_arn"]
        assert rows[account]["RoleArn"] == grant["role_arn"]
        assert rows[account]["Principal"] == grant["principal"]
    resources = result["Resources"]

    def lookup(key):
        return {"Fn::FindInMap": ["CoreResponseBindings", {"Ref": "AWS::AccountId"}, key]}

    env = _env(resources, "ManualResponse")
    for name, key in (
        ("PRINCIPAL", "Principal"),
        ("WORKSPACE_ID", "Workspace"),
        ("AGENT_ID", "AgentId"),
        ("REQUIRE_PEER", "RequirePeer"),
    ):
        assert env["MANUAL_RESPONSE_" + name] == lookup(key)
    assert env["DREDGE_DRY_RUN"] == {"Fn::If": ["ManualResponseArmed", "false", "true"]}
    assert _statements(resources, "ManualResponseKeyRole") == [
        {
            "Action": ["iam:ListAccessKeys", "iam:UpdateAccessKey"],
            "Resource": lookup("UserArn"),
            "Effect": "Allow",
        }
    ]
    statement = resources["ApiGatewayRestApi"]["Properties"]["Policy"]["Statement"][-1]
    assert statement["Principal"] == {"AWS": lookup("RoleArn")}
    assert {entry["Fn::Sub"].split("/")[-1] for entry in statement["Resource"]} == {
        "capabilities",
        "execute",
        "status",
        "rollback",
    }
    assert "StageDescription" not in resources[DEPLOYMENT]["Properties"]
    assert POST in resources[DEPLOYMENT]["DependsOn"]
    deployed = materialize(result, {"Stage": "prod"})["Resources"]
    assert deployed["UsagePlan"]["DependsOn"] in deployed and DEPLOYMENT not in deployed
    for key in ("CaseTable", "SourceRule"):
        assert resources[key] == current["Resources"][key]
    for key in ("Responder", "RollbackHandler"):
        assert _env(resources, key)["DREDGE_DRY_RUN"] == "true"
    for key in ("Api", "ManagementObserver", "ManagementAdministrator"):
        assert _env(resources, key)["OPENCDR_HEALTH_STACK_ID"] == {"Ref": "AWS::StackId"}
    assert _env(resources, "Processor")["DETECTION_RUNTIME_ID"] == "a" * 64
    assert "ProcessorNewVersion" in resources and "ProcessorOldVersion" not in resources
    assert result["Outputs"]["ProcessorLambdaFunctionQualifiedArn"]["Value"] == {
        "Ref": "ProcessorNewVersion"
    }
    assert resources["LambdaHealthLogGroup"]["Properties"]["RetentionInDays"] == 30
    reader = _statements(resources, "ApiIamRoleLambdaExecution")[-1]
    assert reader["Action"] == ["dynamodb:GetItem"]
    assert reader["Condition"]["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"] == [
        "lambda-health#v1"
    ]


def test_no_grants_enables_health_without_manual_response_authority():
    result = build_upgrade_template(_template(), _template(donor=True), bindings={}, **SETTINGS)
    resources = result["Resources"]
    assert "Mappings" not in result
    assert not {
        "ManualResponseKeyRole",
        "ManualResponseAssumePolicy",
        "ManualResponseLambdaPermissionApiGateway",
        POST,
    }.intersection(resources)
    assert resources["ApiGatewayRestApi"]["Properties"]["Policy"]["Statement"] == []
    assert _env(resources, "ManualResponse")["MANUAL_RESPONSE_ENABLED"] == "false"
    assert _env(resources, "ManualResponse")["DREDGE_DRY_RUN"] == "true"
    assert resources["LambdaHealthEventsRuleSchedule1"]["Properties"]["State"] == "ENABLED"
    assert _statements(resources, "ManualResponseIamRoleLambdaExecution") == [
        {"Action": ["logs:PutLogEvents"]}
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"require_peer": "false"},
        {"workspace_id": "not-bound"},
        {"user_arn": _grant(SECOND)["user_arn"]},
        {"user_arn": f"arn:aws:iam::{FIRST}:user/*"},
        {"agent_id": _grant(SECOND)["agent_id"]},
        {"principal": "aws:999999999999:AROA" + "D" * 17},
        {"role_arn": "*"},
        {"extra": True},
        {"role_arn": _grant(SECOND)["role_arn"]},
        {"principal": _grant(SECOND)["principal"]},
        {"workspace_id": "f" * 64},
    ],
)
def test_reject_invalid_or_shared_grant(change):
    bindings = {FIRST: {**_grant(), **change}, SECOND: _grant(SECOND)}
    with pytest.raises(FleetManagerError):
        build_upgrade_template(_template(), _template(donor=True), bindings=bindings, **SETTINGS)


@pytest.mark.parametrize(
    "invalid", ["handler", "arming", "guard", "trace", "route", "version", "health", "storage"]
)
def test_reject_incompatible_source_or_donor(invalid):
    current, release = _template(), _template(donor=True)
    old, new = current["Resources"], release["Resources"]
    if invalid == "handler":
        old["ProcessorLambdaFunction"]["Properties"]["Handler"] = "src.wrong"
    elif invalid == "arming":
        _env(old, "Responder")["DREDGE_DRY_RUN"] = "false"
    elif invalid == "guard":
        _env(new, "Processor")["DETECTION_ACTIVATION_REQUIRED"] = "false"
    elif invalid == "trace":
        old[DEPLOYMENT]["Properties"]["StageDescription"] = {"TracingEnabled": True}
    elif invalid == "route":
        new[POST]["Properties"]["AuthorizationType"] = "NONE"
    elif invalid == "version":
        old["ProcessorOldVersion"]["DeletionPolicy"] = "Delete"
    elif invalid == "health":
        _statements(new, "LambdaHealthIamRoleLambdaExecution")[1]["Resource"].pop()
    else:
        release["Metadata"]["OpenCDROwnership"]["module_sha256"] = "d" * 64
    with pytest.raises(FleetManagerError):
        build_upgrade_template(current, release, bindings={FIRST: _grant()}, **SETTINGS)
