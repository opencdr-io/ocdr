"""Offline standalone upgrade tests, including activation and rollback recovery."""

import base64
import json
from argparse import Namespace
from copy import deepcopy
from unittest.mock import Mock

import pytest
import test_stackset_deploy as stacksets
from test_config_deploy import SingleStack, migration, values
from test_detection_activation import head, prepare
from test_detection_activation import system as system
from test_guided_install import ACCOUNT, REGION
from test_storage_bindings import binding as binding
from test_storage_bindings import template as template

from opencdr_deploy import artifacts, existing_stage, storage_cutover, storage_quarantine
from opencdr_deploy import detection_activation as activation
from opencdr_deploy.deployment_template import materialize
from opencdr_deploy.fleet_api import FleetManagerError

PREFIX = f"arn:aws:cloudformation:{REGION}:{ACCOUNT}:"
API = "ApiGatewayRestApi"
DEPLOYMENT = "ApiDeploymentA"
TRACE = {"Fn::If": ["CoreXRayEnabled", True, False]}


def api(template, *, existing=False):
    template["Resources"][API] = {"Type": "AWS::ApiGateway::RestApi"}
    props = {"RestApiId": {"Ref": API}, "StageName": {"Ref": "Stage"}}
    if not existing:
        template["Conditions"] = {
            "CoreXRayEnabled": {"Fn::Equals": [{"Ref": "XRayEnabled"}, "true"]}
        }
        props["StageDescription"] = {"TracingEnabled": deepcopy(TRACE)}
    template["Resources"][DEPLOYMENT] = {"Type": "AWS::ApiGateway::Deployment", "Properties": props}
    template["Outputs"]["DeploymentId"] = {"Value": {"Ref": DEPLOYMENT}}


def wire(provider, stage="prod"):
    client = provider.session.client.side_effect
    gateway = Mock()
    provider.session.client.side_effect = lambda service, **kw: (
        gateway if service == "apigateway" else client(service, **kw)
    )
    gateway.get_stage.return_value = {
        "stageName": stage,
        "tracingEnabled": False,
        "deploymentId": "dep123",
    }

    def resource(StackName, LogicalResourceId):
        kind, physical = (
            ("RestApi", "abcdefghij") if LogicalResourceId == API else ("Deployment", "dep123")
        )
        return {
            "StackResourceDetail": {
                "PhysicalResourceId": physical,
                "StackId": StackName,
                "LogicalResourceId": LogicalResourceId,
                "ResourceStatus": "CREATE_COMPLETE",
                "ResourceType": "AWS::ApiGateway::" + kind,
            }
        }

    provider.cfn.describe_stack_resource.side_effect = resource
    return gateway.get_stage.return_value


@pytest.fixture
def upgrade(tmp_path, monkeypatch):
    aws = SingleStack(monkeypatch)
    aws.stack, previous, target = migration(False)
    aws.stack["StackId"] = PREFIX + "stack/opencdr-prod/stack"
    aws.stack["Parameters"].append({"ParameterKey": "Stage", "ParameterValue": "prod"})
    api(previous, existing=True)
    api(target)
    aws.cfn.get_template.return_value = {"TemplateBody": previous}
    stage = wire(aws)

    def release(template):
        target["Parameters"].update(template["Parameters"])
        template.update(target)

    directory, sha = stacksets.release(tmp_path / "runtime", mutate=release)
    arn = PREFIX + "changeSet/opencdr-upgrade/uuid"
    args = Namespace(
        account_id=ACCOUNT,
        region=REGION,
        stage="prod",
        artifact_bucket=stacksets.BUCKET,
        directory=directory,
        sha256=sha,
        principal_arn=None,
        legacy_api=None,
        change_set_arn=arn,
    )
    aws.cfn.create_change_set.side_effect = None
    aws.cfn.create_change_set.return_value = {"Id": arn}
    aws.cfn.describe_change_set.side_effect = lambda **_: {
        "Parameters": aws.cfn.create_change_set.call_args.kwargs["Parameters"],
        "StackName": "opencdr-prod",
        "StackId": aws.stack["StackId"],
        "Status": "CREATE_COMPLETE",
        "ExecutionStatus": "AVAILABLE",
        "Changes": [],
    }
    return aws, args, previous, target, stage


def test_standalone_upgrade_and_repeat_use_recomputed_deployment_id(upgrade):
    aws, args, previous, release, _ = upgrade
    artifacts.prepare_change(args, aws.session)
    request = aws.cfn.create_change_set.call_args.kwargs
    deployed = json.loads(aws.data[request["TemplateURL"].split(".amazonaws.com/")[1]])
    settings = values(request["Parameters"])
    expected = deepcopy(release)
    del expected["Resources"][DEPLOYMENT]["Properties"]["StageDescription"]
    assert deployed == materialize(expected, settings)
    assert (
        deployed["Outputs"]["DeploymentId"]
        != materialize(release, settings)["Outputs"]["DeploymentId"]
    )
    aws.cfn.get_template.side_effect = lambda **kw: {
        "TemplateBody": deployed if "ChangeSetName" in kw else previous
    }
    artifacts.execute_change(args, aws.session)
    aws.cfn.execute_change_set.assert_called_once()
    aws.stack["Parameters"] = request["Parameters"]
    saved = artifacts._upgrade_settings(aws.stack, deployed, release)
    assert (
        existing_stage.preserve(aws.session, aws.cfn, aws.stack, deployed, release, saved)
        == expected
    )
    assert "StageDescription" in release["Resources"][DEPLOYMENT]["Properties"]


@pytest.mark.parametrize(
    "mismatch",
    [
        {"stageName": "other"},
        {"deploymentId": "other"},
        {"tracingEnabled": True},
        {"tracingEnabled": None},
        {"tracingEnabled": 0},
        {"canarySettings": {"percentTraffic": 1}},
    ],
)
def test_stage_drift_before_plan_or_execution_stops_before_writes(upgrade, mismatch):
    aws, args, previous, _, stage = upgrade
    original = stage.copy()
    stage.update(mismatch)
    with pytest.raises(FleetManagerError, match="API Gateway stage"):
        artifacts.prepare_change(args, aws.session)
    aws.s3.put_object.assert_not_called()
    stage.clear()
    stage.update(original)
    artifacts.prepare_change(args, aws.session)
    request = aws.cfn.create_change_set.call_args.kwargs
    deployed = json.loads(aws.data[request["TemplateURL"].split(".amazonaws.com/")[1]])
    aws.cfn.get_template.side_effect = lambda **kw: {
        "TemplateBody": deployed if "ChangeSetName" in kw else previous
    }
    stage.update(mismatch)
    with pytest.raises(FleetManagerError, match="API Gateway stage"):
        artifacts.execute_change(args, aws.session)
    aws.cfn.execute_change_set.assert_not_called()


@pytest.mark.parametrize(
    "description",
    [
        {"TracingEnabled": True},
        {"TracingEnabled": TRACE, "Variables": {}},
        {"TracingEnabled": {"Fn::If": ["CoreXRayEnabled", False, True]}},
        {"TracingEnabled": 0},
        {},
        None,
    ],
)
def test_only_recognized_unchanged_tracing_can_be_omitted(upgrade, description):
    aws, _, previous, release, _ = upgrade
    release["Resources"][DEPLOYMENT]["Properties"]["StageDescription"] = description
    settings = {"XRayEnabled": "false", "Stage": "prod"}
    with pytest.raises(FleetManagerError, match="API Gateway stage"):
        existing_stage.preserve(aws.session, aws.cfn, aws.stack, previous, release, settings)


@pytest.mark.parametrize("variant", ["upgrade", "create", "wrong-id", "other-change", "tracing"])
def test_activation_checks_complete_materialized_template_and_actual_stage(system, variant):
    release = deepcopy(system.template)
    release.update(Outputs={}, Parameters={"Stage": {}, "XRayEnabled": {}})
    api(release)
    settings = {"Stage": "dev", "XRayEnabled": "false"}
    system.stack["Parameters"] = [
        {"ParameterKey": k, "ParameterValue": v} for k, v in settings.items()
    ]
    source = deepcopy(release)
    if variant not in {"create", "wrong-id"}:
        del source["Resources"][DEPLOYMENT]["Properties"]["StageDescription"]
    deployed = materialize(source, settings)
    if variant == "wrong-id":
        name = deployed["Outputs"]["DeploymentId"]["Value"]["Ref"]
        del deployed["Resources"][name]["Properties"]["StageDescription"]
    if variant == "other-change":
        deployed["Description"] = "unexpected"
    stage = wire(system, stage="dev")
    if variant == "tracing":
        stage["tracingEnabled"] = True
    system.cfn.get_template.return_value = {"TemplateBody": deployed}
    manifest, _ = artifacts.load_release(None, None)
    if variant in {"upgrade", "create"}:
        activation.observe(
            system.session, "opencdr-dev", "activate", "history", (manifest, release)
        )
    else:
        with pytest.raises(FleetManagerError, match="does not match|API Gateway stage"):
            activation.observe(
                system.session, "opencdr-dev", "activate", "history", (manifest, release)
            )


@pytest.mark.parametrize(
    "mismatch",
    [
        None,
        "other-stack",
        "other-id",
        "available",
        "other-owner",
        "running",
        "unknown",
        "raced",
    ],
)
def test_claim_after_rollback_requires_exact_failed_execution_and_no_running_change(
    system, mismatch
):
    stack = system.stack["StackId"]
    pending = stack.split(":stack/")[0] + ":changeSet/opencdr-old/id"
    activation.claim_deployment(system.session, stack, system.template, pending)
    before = head(system)
    system.stack.update(StackStatus="UPDATE_ROLLBACK_COMPLETE")
    if mismatch == "other-owner":
        system.stack["ChangeSetId"] = pending + "2"
    failed = {
        "ChangeSetId": pending + "2" if mismatch == "other-id" else pending,
        "StackId": stack + "2" if mismatch == "other-stack" else stack,
        "Status": "CREATE_COMPLETE",
        "ExecutionStatus": "AVAILABLE" if mismatch == "available" else "EXECUTE_FAILED",
    }
    system.cfn.describe_change_set.return_value = failed
    other = dict(failed, ChangeSetId=pending + "2", ExecutionStatus="AVAILABLE")
    if mismatch in {"running", "unknown"}:
        other["ExecutionStatus"] = "EXECUTE_IN_PROGRESS" if mismatch == "running" else None
    system.cfn.list_change_sets.side_effect = [
        {"Summaries": [failed], "NextToken": "more"},
        {"Summaries": [other]},
    ]
    if mismatch == "raced":
        system.cfn.describe_stacks.side_effect = [
            {"Stacks": [system.stack]},
            {"Stacks": [dict(system.stack, StackStatus="UPDATE_IN_PROGRESS")]},
        ]
    if mismatch:
        with pytest.raises(FleetManagerError, match="owns the deployment barrier"):
            activation.claim_deployment(
                system.session, stack, system.template, other["ChangeSetId"]
            )
        assert head(system) == before
        return
    activation.claim_deployment(system.session, stack, system.template, other["ChangeSetId"])
    assert head(system)["deployment_pending"] == other["ChangeSetId"]
    assert head(system)["activation_revision"] == before["activation_revision"] + 1
    system.stack.update(StackStatus="UPDATE_COMPLETE")
    with pytest.raises(FleetManagerError, match="not completed"):
        prepare(system)


@pytest.mark.parametrize("scenario", ["upgrade", "tracing", "tamper", "new-writer", "wrong-id"])
def test_storage_inventory_pins_complete_upgrade_and_writer_contract(monkeypatch, scenario):
    q = storage_quarantine
    client = {
        name: Mock() for name in ["sts", "lambda", "s3", "dynamodb", "cloudformation", "events"]
    }
    session = Mock()
    session.client.side_effect = lambda service, **_: client[service]
    cfn, lambdas, ddb = client["cloudformation"], client["lambda"], client["dynamodb"]
    stage = wire(Namespace(session=session, cfn=cfn))
    settings = {"Stage": "prod", "XRayEnabled": "false"}
    live = {
        "StackId": PREFIX + "stack/opencdr-prod/id",
        "StackStatus": "UPDATE_COMPLETE",
        "Parameters": [{"ParameterKey": k, "ParameterValue": v} for k, v in settings.items()],
    }
    release = {"Outputs": {}, "Parameters": {"Stage": {}, "XRayEnabled": {}}, "Resources": {}}
    api(release)
    names = q.CORE_FUNCTIONS | ({"UnknownLambdaFunction"} if scenario == "new-writer" else set())
    for name in names:
        release["Resources"][name] = {
            "Type": "AWS::Lambda::Function",
            "Properties": {
                "Handler": "src.example.handler",
                "Environment": {"Variables": {"DETECTION_ACTIVATION_REQUIRED": "true"}},
            },
        }
    for name in q.CORE_TABLES:
        release["Resources"][name] = {"Type": "AWS::DynamoDB::Table", "Properties": {}}
    for name in ("CaseBucket", "LibraryBucket", "IngestionBucket"):
        release["Resources"][name] = {"Type": "AWS::S3::Bucket", "Properties": {}}
    source = deepcopy(release)
    del source["Resources"][DEPLOYMENT]["Properties"]["StageDescription"]
    deployed = materialize(source, settings)
    if scenario == "tracing":
        stage["tracingEnabled"] = True
    if scenario == "tamper":
        deployed["Description"] = "out of band change"
    if scenario == "wrong-id":
        deployed = materialize(release, settings)
        name = deployed["Outputs"]["DeploymentId"]["Value"]["Ref"]
        del deployed["Resources"][name]["Properties"]["StageDescription"]
    client["sts"].get_caller_identity.return_value = {"Account": ACCOUNT}
    cfn.describe_stacks.return_value = {"Stacks": [live]}
    cfn.get_template.return_value = {"TemplateBody": deployed}
    cfn.list_stack_resources.return_value = {
        "StackResourceSummaries": [
            {"LogicalResourceId": k, "PhysicalResourceId": k} for k in deployed["Resources"]
        ]
    }
    manifest = {"product": "opencdr", "files": {"runtime.zip": "a" * 64}}
    monkeypatch.setattr(q, "load_release", lambda *_: (manifest, release))
    lambdas.get_function_configuration.side_effect = lambda FunctionName: {
        "State": "Active",
        "LastUpdateStatus": "Successful",
        "FunctionArn": "arn:aws:lambda:us-east-1:111111111111:function:" + FunctionName,
        "RevisionId": "id",
        "Timeout": 30,
        "CodeSha256": base64.b64encode(bytes.fromhex("a" * 64)).decode(),
    }
    lambdas.get_function_concurrency.return_value = {}
    lambdas.list_event_source_mappings.return_value = {"EventSourceMappings": []}
    ddb.describe_table.side_effect = lambda TableName: {
        "Table": {"TableStatus": "ACTIVE", "TableId": TableName}
    }
    ddb.get_item.return_value = {}
    kwargs = dict(
        stack_name="opencdr-prod",
        account_id=ACCOUNT,
        region=REGION,
        directory="release",
        reason="Test storage inventory",
        bucket="private-recovery",
        release_sha256="b" * 64,
    )
    if scenario == "upgrade":
        plan = q.inventory(session, **kwargs)
        assert plan["template_sha256"] == q.sha256(deployed)
        q.validate_plan(plan, q.sha256(plan))
    else:
        error = {"new-writer": "Unknown writer", "tracing": "API Gateway stage"}.get(
            scenario, "pinned release"
        )
        with pytest.raises(FleetManagerError, match=error):
            q.inventory(session, **kwargs)
    cfn.create_change_set.assert_not_called()
    lambdas.put_function_concurrency.assert_not_called()


@pytest.mark.parametrize("phase", ["bind", "resume", "repair"])
def test_storage_cutover_reuses_upgrade_source_and_rechecks_stage(template, binding, phase):
    template["Outputs"] = {}
    template["Parameters"]["XRayEnabled"] = {"Type": "String", "Default": "false"}
    api(template)
    settings = {"Stage": "dev", "XRayEnabled": "false"}
    plan = {
        "mode": "core",
        "functions": {"Function": {"freeze": True}},
        "stack_id": PREFIX + "stack/opencdr-dev/id",
    }
    receipt = {"binding": binding}
    stripped = deepcopy(template)
    del stripped["Resources"][DEPLOYMENT]["Properties"]["StageDescription"]
    target = storage_cutover.target_template(template, settings, plan, receipt, phase=phase)
    assert target == storage_cutover.target_template(stripped, settings, plan, receipt, phase=phase)
    assert "StageDescription" in template["Resources"][DEPLOYMENT]["Properties"]
    if phase == "resume":
        assert target == materialize(stripped, settings, binding=binding)
    provider = Namespace(session=Mock(), cfn=Mock())
    stage = wire(provider, "dev")
    storage_cutover._check_stage(provider.session, provider.cfn, plan, target, template, settings)
    stage["tracingEnabled"] = True
    with pytest.raises(FleetManagerError, match="API Gateway stage"):
        storage_cutover._check_stage(
            provider.session, provider.cfn, plan, target, template, settings
        )
