"""Offline upgrade journeys. The native Core fixtures use synthetic CloudFormation and DynamoDB."""

import base64
import json
from argparse import Namespace
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from test_detection_activation import (
    MEMBER_ACCOUNT,
    MEMBER_ARN,
    SET_ARN,
    SET_ID,
    head,
    prepare,
    prepare_stackset,
    stackset_error,
)
from test_detection_activation import stackset_system as stackset_system
from test_detection_activation import system as system
from test_fleet_release_upgrade import upgrade as upgrade
from test_release_changes import plan as plan
from test_stackset_guarded_upgrade import build_release, configure_provider

from opencdr_deploy import cli
from opencdr_deploy import upgrade_wizard as wizard
from opencdr_deploy.fleet_api import FleetManagerError
from opencdr_deploy.installation_inventory import Installation


def parse(*values):
    return cli.build_parser().parse_args(["upgrade", *values])


def installed(path):
    return Installation(
        "core",
        "pilot",
        MEMBER_ACCOUNT,
        "us-east-1",
        "dev",
        "staging",
        "stackset",
        "activation recorded",
        path,
        MEMBER_ARN,
    )


def test_upgrade_entrypoints(monkeypatch, tmp_path, capsys):
    with pytest.raises(SystemExit) as help_:
        cli.main(["upgrade", "--help"])
    assert help_.value.code == 0
    assert "--resume" in capsys.readouterr().out
    handler = Mock(return_value=0)
    monkeypatch.setattr(wizard, "run", handler)
    for kind in wizard.KINDS:
        assert cli.main(["--registry", str(tmp_path / "registry"), "upgrade", kind]) == 0
        args, path = handler.call_args.args
        assert args.kind == kind and path == tmp_path / "registry"


def test_profile_scope_and_full_stackset_selection(tmp_path, monkeypatch):
    pilot = installed(tmp_path / "region.json")
    second = replace(pilot, name="second", account_id="999999999999", stack_id="second")
    monkeypatch.setattr(wizard.installation_commands, "_visible", lambda *_: [pilot, second])
    args = parse("stackset", "--name", "second")
    registry = tmp_path / "deployments.json"
    assert wizard._select(args, registry, "stackset") == [pilot, second]
    with pytest.raises(FleetManagerError, match="single-account"):
        wizard._new(args, registry, tmp_path)
    with pytest.raises(FleetManagerError, match="outside"):
        wizard._profiles([pilot], ["999999999999=test"])
    with pytest.raises(FleetManagerError, match="exactly one"):
        wizard._profiles([pilot], [MEMBER_ACCOUNT + "=a", MEMBER_ACCOUNT + "=b"])
    with pytest.raises(FleetManagerError, match="No matching"):
        wizard._select(args, registry, "core")


def test_resume_cannot_select_another_release_or_path(tmp_path, monkeypatch):
    monkeypatch.setattr(wizard.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(wizard.sys.stdout, "isatty", lambda: True)
    with pytest.raises(FleetManagerError, match="alone"):
        wizard.run(parse("core", "--resume", "a" * 32), tmp_path / "registry")
    with pytest.raises(FleetManagerError, match="upgrade ID"):
        wizard._directory(tmp_path, "../untrusted")
    with pytest.raises(FleetManagerError, match="StackSet options"):
        wizard._new(parse("fleet", "--infrastructure-upgrade", "unexpected"), tmp_path, tmp_path)


@pytest.mark.parametrize("bindings", [False, True])
def test_infrastructure_grants_visible_before_approval(tmp_path, monkeypatch, capsys, bindings):
    grants = (
        {
            MEMBER_ACCOUNT: {
                "agent_id": "core-synthetic",
                "user_arn": "arn:aws:iam::111111111111:user/example",
                "require_peer": False,
                "workspace_id": "never-display-this",
            }
        }
        if bindings
        else {}
    )
    plan = {
        "plan_id": "example",
        "scope": {"stack_set_name": "test"},
        "artifact": {
            "infrastructure_upgrade": {
                "schema": "manual-response-v1",
                "from_release": "a" * 64,
                "bindings": grants,
            }
        },
    }
    plan.update(
        operation="update", member_barrier={"members": {MEMBER_ACCOUNT: {"stack_id": MEMBER_ARN}}}
    )
    plan["scope"].update(stage="prod", region="us-east-1")
    plan["artifact"]["manifest_sha256"] = "a" * 64
    apply = Mock()
    monkeypatch.setattr(wizard.stackset_deploy, "read_plan", lambda *_: plan)
    monkeypatch.setattr(wizard.stackset_deploy, "apply", apply)
    monkeypatch.setattr(wizard.ui, "decide", lambda *_, **kw: False)
    ctx = {"plan_sha256": "b" * 64, "directory": "release", "admin": "admin", "pilot": None}
    ctx.update(
        stage="prod",
        region="us-east-1",
        profiles={MEMBER_ACCOUNT: "dev"},
        stacks={MEMBER_ACCOUNT: MEMBER_ARN},
        sha256="a" * 64,
    )
    with pytest.raises(EOFError):
        wizard._rollout(tmp_path, ctx)
    apply.assert_not_called()
    assert not (tmp_path / "approved.json").exists()
    text = capsys.readouterr().out
    if bindings:
        assert "core-synthetic" in text and "user/example" in text
        assert "Peer approval · not required" in text and "never-display-this" not in text
    else:
        assert "Manual responses · off" in text


def test_mismatched_pilot_cannot_unlock_wider_rollout(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    path = tmp_path / ("c" * 32)
    path.mkdir(mode=0o700)
    old = {
        "kind": "stackset",
        "region": "us-east-1",
        "stage": "test",
        "admin": "admin",
        "directory": "release",
        "sha256": "a" * 64,
        "plan_sha256": "c" * 64,
        "stacks": {MEMBER_ACCOUNT: MEMBER_ARN},
    }
    wizard.guide.private_write(path / "upgrade.json", old)
    wizard.guide.private_write(path / "verified.json", {"release_sha256": old["sha256"]})
    new = old | {"pilot": path.name, "stacks": {"222222222222": "test"}}
    with pytest.raises(FleetManagerError, match="completed"):
        wizard._pilot(tmp_path, new | {"sha256": "b" * 64}, None)
    with pytest.raises(FleetManagerError, match="completed"):
        wizard._pilot(tmp_path, new | {"stacks": old["stacks"]}, None)
    monkeypatch.setattr(wizard.stackset_deploy, "read_plan", lambda *_: {"artifact": {}})
    with pytest.raises(FleetManagerError, match="capability"):
        wizard._pilot(tmp_path, new, {"bindings": {"account": {}}})


@pytest.mark.usefixtures("system")
def test_upgrade_one_account_from_review_through_verified_activation(
    stackset_system, monkeypatch, tmp_path, capsys
):
    env = stackset_system
    activation = wizard.detection_activation
    deploy = wizard.stackset_deploy
    initial, _ = prepare_stackset(env)
    assert activation.apply(initial, env.session)["applied"]
    writes = configure_provider(env, monkeypatch)
    release, pin, runtime = build_release(env, tmp_path / "next")
    monkeypatch.setattr(wizard.artifacts, "load_release", deploy.load_release)
    monkeypatch.setattr(wizard.installation_commands, "_visible", lambda *_: [installed(tmp_path)])
    monkeypatch.setattr(wizard.installation_uninstall, "_source", lambda *_: ())
    monkeypatch.setattr(
        wizard.uninstall_stackset,
        "local_review",
        lambda *_: (
            Namespace(profile=env.args.stackset_admin_profile),
            env.reviewed,
            {"stack_set_arn": SET_ARN},
            "pin",
        ),
    )
    decision = Mock(return_value=False)
    monkeypatch.setattr(wizard.ui, "decide", decision)
    args = parse("stackset", "--name", "pilot", "--directory", str(release), "--sha256", pin)
    registry = tmp_path / "registry"
    path = wizard._new(args, registry, tmp_path / "upgrades")
    assert wizard._directory(tmp_path / "upgrades", path.name) == path
    assert (path / "plan.json").stat().st_mode & 0o777 == 0o600
    with pytest.raises(EOFError):
        wizard._continue(path)
    assert head(env)["activation_revision"] == 1 and not writes
    decision.return_value = True
    assert not wizard._continue(path)
    assert not wizard._continue(path)
    assert head(env)["activation_revision"] == 2 and not writes
    assert decision.call_count == 2
    env.admin_cfn.update_stack_set.assert_not_called()

    monkeypatch.setattr(activation, "DRAIN_SECONDS", 0)
    original = wizard.stackset_upgrade.read_claim

    def drained(*values):
        claim = original(*values)
        return replace(claim, aws_now=claim.aws_now + 1)

    monkeypatch.setattr(wizard.stackset_upgrade, "read_claim", drained)
    plan = wizard._read(path / "plan.json")
    current = env.admin_cfn.describe_stack_set.return_value["StackSet"]
    previous = env.admin_cfn.describe_stack_set_operation.return_value["StackSetOperation"]
    artifact, template, _, _ = deploy.source_template(release, pin, plan["scope"])
    operation = {
        "Action": "UPDATE",
        "OperationId": plan["plan_id"],
        "StackSetId": SET_ID,
        "Status": "RUNNING",
    }

    def update(**kwargs):
        assert kwargs["DeploymentTargets"]["Accounts"] == [MEMBER_ACCOUNT]
        current.update(
            TemplateBody=json.dumps(template), Parameters=kwargs["Parameters"], Tags=kwargs["Tags"]
        )
        env.admin_cfn.describe_stack_set_operation.return_value = {"StackSetOperation": operation}
        env.admin_cfn.list_stack_set_operations.return_value = {"Summaries": [previous, operation]}
        return {"OperationId": plan["plan_id"]}

    env.admin_cfn.update_stack_set.side_effect = update
    assert not wizard._continue(path)
    assert not (path / "verified.json").exists()
    operation["Status"] = "SUCCEEDED"
    env.instance["LastOperationId"] = plan["plan_id"]
    env.stack.update(
        StackStatus="UPDATE_COMPLETE",
        Parameters=deploy.parameters_from(template, artifact),
        LastUpdatedTime=datetime(2026, 1, 2, tzinfo=UTC),
    )
    env.cfn.get_template.return_value = {"TemplateBody": template}
    env.config["CodeSha256"] = base64.b64encode(bytes.fromhex(runtime)).decode()
    env.config["Environment"]["Variables"]["DETECTION_RUNTIME_ID"] = runtime
    env.config["RevisionId"] = "upgraded-runtime"
    env.ddb.put_item(
        TableName="feed",
        Item=activation.encode(env.job | {"created_at": "2026-01-02T02:00:00+00:00"}),
    )
    monkeypatch.setattr(
        wizard.stackset_upgrade,
        "backfill",
        Mock(
            side_effect=[
                {"state": "waiting", "earliest_start": "later"},
                {"state": "ready-to-start"},
                {"state": "completed", "retained_scan_verified": True, "job_id": "history"},
            ]
        ),
    )
    api = Mock()
    monkeypatch.setattr(wizard, "_api", lambda *_: api)
    assert not wizard._continue(path)
    assert not (path / "verified.json").exists()
    assert wizard._continue(path)
    assert wizard._continue(path)
    assert api.verify.call_count == 2
    assert head(env)["activation_revision"] == 3
    assert head(env)["activation"]["runtime_sha256"] == runtime
    assert (path / "verified.json").is_file()
    env.admin_cfn.update_stack_set.assert_called_once()
    assert "Upgrade verified" in capsys.readouterr().out


@pytest.mark.usefixtures("plan")
def test_fleet_preserves_workspace_and_does_not_replay_uncertain_execution(
    upgrade,
    tmp_path,
    monkeypatch,
):
    args, session, cfn, s3, _, _, stack = upgrade
    s3.get_object.side_effect = stackset_error("NoSuchKey")
    ctx = {
        "kind": "fleet",
        "region": args.region,
        "stage": args.stage,
        "directory": str(args.directory),
        "sha256": args.sha256,
        "version": "0.3.0",
        "profiles": {args.account_id: args.profile},
        "stacks": {args.account_id: stack["StackId"]},
        "pilot": None,
        "observer": None,
    }
    path = tmp_path / ("a" * 32)
    path.mkdir()
    wizard.guide.private_write(path / "upgrade.json", ctx)
    stack["Parameters"].append(
        {"ParameterKey": "ArtifactBucket", "ParameterValue": args.artifact_bucket}
    )
    stack["Outputs"] = [
        {
            "OutputKey": "FleetManagerApiUrl",
            "OutputValue": "https://abcdef1234.execute-api.us-east-1.amazonaws.com/prod",
        }
    ]
    monkeypatch.setattr(wizard, "open_session", lambda **_: session)
    monkeypatch.setattr(wizard.ui, "decide", lambda *_, **kw: True)
    verify = Mock()
    monkeypatch.setattr(wizard.FleetAPI, "verify", verify)
    cfn.create_change_set.return_value = {"Id": args.change_set_arn}
    change = cfn.describe_change_set.return_value
    change.update(ChangeSetName="opencdr-" + path.name, ChangeSetId=args.change_set_arn)

    def template(**_):
        url = cfn.create_change_set.call_args.kwargs["TemplateURL"]
        body = next(
            call.kwargs["Body"]
            for call in s3.put_object.call_args_list
            if url.endswith(call.kwargs["Key"])
        )
        return {"TemplateBody": json.loads(body)}

    previous = cfn.get_template.side_effect

    def lookup(**kw):
        if "ChangeSetName" in kw or stack.get("ChangeSetId"):
            return template()
        return previous(**kw)

    cfn.get_template.side_effect = lookup
    cfn.execute_change_set.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        wizard._continue(path)
    assert not wizard._continue(path)
    cfn.execute_change_set.assert_called_once()
    passed = {p["ParameterKey"]: p for p in cfn.create_change_set.call_args.kwargs["Parameters"]}
    for key in ("PlatformExternalId", "PlatformBootstrapRoleArn"):
        assert passed[key] == {"ParameterKey": key, "UsePreviousValue": True}
    verify.assert_not_called()
    change["ExecutionStatus"] = "EXECUTE_COMPLETE"
    stack["ChangeSetId"] = args.change_set_arn
    assert wizard._continue(path)
    verify.assert_called_once()
    stack["ChangeSetId"] = "superseded"
    with pytest.raises(FleetManagerError, match="changed since"):
        wizard._continue(path)
    cfn.execute_change_set.assert_called_once()


def test_rollback_recovery_never_resumes_a_different_stack(tmp_path, monkeypatch):
    ctx = {
        "kind": "core",
        "stacks": {MEMBER_ACCOUNT: MEMBER_ARN},
        "profiles": {MEMBER_ACCOUNT: "member"},
        "region": "us-east-1",
        "stage": "prod",
        "sha256": "a" * 64,
        "directory": "release",
        "version": "1.4.0",
        "observer": None,
    }
    session = Mock()
    monkeypatch.setattr(wizard, "open_session", lambda **_: session)
    monkeypatch.setattr(wizard, "verify_account", lambda *_: None)
    cfn = session.client.return_value
    cfn.describe_stacks.return_value = {"Stacks": [{"StackId": "replaced"}]}
    with pytest.raises(FleetManagerError, match="physical stack"):
        wizard._direct(tmp_path, ctx, {"product": "opencdr"}, {})
    cfn.create_change_set.assert_not_called()


def test_unconfirmed_retained_scan_cannot_activate(tmp_path, monkeypatch):
    scan = Mock(side_effect=[{"state": "ready-to-start"}, {"state": "unconfirmed"}])
    activate = Mock()
    monkeypatch.setattr(wizard, "_stack", lambda *_: (None, None, None))
    monkeypatch.setattr(wizard, "_scan_step", scan)
    monkeypatch.setattr(wizard, "_activation", activate)
    monkeypatch.setattr(wizard.ui, "decide", lambda *_, **kw: True)
    assert not wizard._restore(tmp_path, {}, MEMBER_ACCOUNT)
    assert scan.call_count == 2
    activate.assert_not_called()


def test_standalone_pause_and_verified_reactivation_use_same_physical_core(
    system, tmp_path, monkeypatch
):
    env = system
    account = env.args.account_id
    ctx = {
        "kind": "core",
        "region": env.args.region,
        "stage": "dev",
        "profiles": {account: "dev"},
        "stacks": {account: env.stack["StackId"]},
        "observer": None,
        "directory": str(env.args.directory),
        "sha256": env.args.release_sha256,
    }
    activation = wizard.detection_activation
    initial, _ = prepare(env)
    assert activation.apply(initial, env.session)["applied"]
    wizard._activation(tmp_path, ctx, account, env.session, "pause")
    assert "activation" not in head(env)
    wizard._activation(tmp_path, ctx, account, env.session, "activate", "history")
    assert head(env)["activation_revision"] == 3
    monkeypatch.setattr(wizard, "open_session", lambda **_: env.session)
    monkeypatch.setattr(wizard, "_api", lambda *_: Mock())
    wizard._health(tmp_path, ctx)
    assert head(env)["activation_revision"] == 3
    env.config["LastUpdateStatus"] = "Failed"
    with pytest.raises(FleetManagerError, match="not settled"):
        wizard._health(tmp_path, ctx)
