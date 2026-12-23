"""A successful scan can supersede a StackSet operation ID, never a deployment."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_detection_activation import (
    CREATE_OPERATION,
    MEMBER_ACCOUNT,
    SET_ARN,
    SET_ID,
    head,
    prepare_stackset,
    write_document,
)
from test_detection_activation import stackset_system as stackset_system
from test_detection_activation import system as system
from test_stackset_guarded_upgrade import build_release, configure_provider

from opencdr_deploy import detection_activation as activation
from opencdr_deploy import stackset_deploy as deploy
from opencdr_deploy import stackset_upgrade as upgrade
from opencdr_deploy.fleet_api import FleetManagerError


@pytest.fixture
def scans(stackset_system, monkeypatch, tmp_path):
    env = stackset_system
    activation_plan, _ = prepare_stackset(env)
    assert activation.apply(activation_plan, env.session)["applied"]
    writes = configure_provider(env, monkeypatch)
    release, sha, _ = build_release(env, tmp_path / "release")
    args = SimpleNamespace(
        **(env.reviewed["scope"] | {"stack_set_arn": SET_ARN}),
        profile=env.args.stackset_admin_profile,
        directory=release,
        sha256=sha,
    )
    profiles = {MEMBER_ACCOUNT: env.args.profile}
    cfn = env.admin_cfn
    now = datetime(2025, 1, 1, tzinfo=UTC)
    history = {}
    for i, key in enumerate((CREATE_OPERATION, "scan-a", "scan-b")):
        history[key] = {
            "OperationId": key,
            "Action": "CREATE" if not i else "DETECT_DRIFT",
            "Status": "SUCCEEDED",
            "CreationTimestamp": now + timedelta(hours=i),
            "EndTimestamp": now + timedelta(hours=i, minutes=1),
        }
    details = {key: row | {"StackSetId": SET_ID} for key, row in history.items()}
    results = {
        key: deepcopy(cfn.list_stack_set_operation_results.return_value["Summaries"])
        for key in history
    }

    # Verify chronology independently of page order.
    def summaries(NextToken=None, **kwargs):
        assert kwargs["StackSetName"] == SET_ID
        if NextToken:
            return {"Summaries": [history["scan-a"], history[CREATE_OPERATION]]}
        return {"Summaries": [history["scan-b"]], "NextToken": "older"}

    cfn.list_stack_set_operations.side_effect = summaries
    cfn.describe_stack_set_operation.side_effect = lambda OperationId, **_: {
        "StackSetOperation": details[OperationId]
    }
    cfn.list_stack_set_operation_results.side_effect = lambda OperationId, **_: {
        "Summaries": results[OperationId]
    }
    env.instance["LastOperationId"] = "scan-b"
    return SimpleNamespace(
        env=env,
        args=args,
        profiles=profiles,
        writes=writes,
        history=history,
        details=details,
        results=results,
        plan=lambda: deploy.plan(args, env.admin, member_profiles=profiles),
    )


def test_guarded_review_and_pause_after_two_scans(scans, tmp_path):
    review = scans.plan()
    assert review["member_barrier"]["members"].keys() == scans.profiles.keys()
    args = scans.args
    args.plan = tmp_path / "upgrade.json"
    args.plan_sha256 = write_document(args.plan, review)
    assert deploy.apply(args, scans.env.admin, member_profiles=scans.profiles)["state"] == (
        "paused-waiting-drain"
    )
    assert head(scans.env)["activation_revision"] == 2
    assert not scans.writes
    scans.env.admin_cfn.update_stack_set.assert_not_called()


@pytest.mark.parametrize(
    "invalid",
    [
        "mutation",
        "unknown",
        "failed",
        "partial",
        "other-stack",
        "other-operation",
        "status",
        "wrong-creation",
        "missing-time",
        "overlap",
        "time-change",
        "duplicate",
        "missing-target",
        "extra-target",
        "wrong-region",
        "failed-target",
        "failed-scan",
        "stale-member",
        "detail-only",
        "failed-member",
        "override",
    ],
)
def test_guarded_review_rejects_unproven_history(scans, invalid):
    history, details, results = scans.history, scans.details, scans.results
    instance = scans.env.instance
    if invalid == "mutation":
        history["scan-a"]["Action"] = details["scan-a"]["Action"] = "UPDATE"
    elif invalid == "unknown":
        history["scan-a"]["Action"] = "UNKNOWN"
    elif invalid == "failed":
        history["scan-a"]["Status"] = details["scan-a"]["Status"] = "FAILED"
    elif invalid == "partial":
        details["scan-a"]["StatusDetails"] = {"FailedStackInstancesCount": 1}
    elif invalid == "other-stack":
        details[CREATE_OPERATION]["StackSetId"] = "other"
    elif invalid == "other-operation":
        details["scan-b"]["OperationId"] = "scan-a"
    elif invalid == "status":
        details[CREATE_OPERATION]["Status"] = "FAILED"
    elif invalid == "wrong-creation":
        history[CREATE_OPERATION]["Action"] = details[CREATE_OPERATION]["Action"] = "UPDATE"
    elif invalid == "missing-time":
        del history[CREATE_OPERATION]["EndTimestamp"]
    elif invalid == "overlap":
        history["scan-a"]["CreationTimestamp"] = history[CREATE_OPERATION]["EndTimestamp"]
        details["scan-a"]["CreationTimestamp"] = history["scan-a"]["CreationTimestamp"]
    elif invalid == "time-change":
        details["scan-a"]["EndTimestamp"] += timedelta(seconds=1)
    elif invalid == "duplicate":
        history["scan-a"]["OperationId"] = "scan-b"
    elif invalid == "missing-target":
        results[CREATE_OPERATION].clear()
    elif invalid == "extra-target":
        results[CREATE_OPERATION].append(results[CREATE_OPERATION][0].copy())
    elif invalid == "wrong-region":
        results[CREATE_OPERATION][0]["Region"] = "other"
    elif invalid == "failed-target":
        results[CREATE_OPERATION][0]["Status"] = "FAILED"
    elif invalid == "failed-scan":
        results["scan-b"][0]["Status"] = "RUNNING"
    elif invalid == "stale-member":
        instance["LastOperationId"] = "scan-a"
    elif invalid == "detail-only":
        scans.env.admin_cfn.describe_stack_instance.return_value = {
            "StackInstance": instance | {"LastOperationId": CREATE_OPERATION}
        }
    elif invalid == "failed-member":
        instance["StackInstanceStatus"] = {"DetailedStatus": "FAILED"}
    else:
        instance["ParameterOverrides"] = [{"ParameterKey": "other", "ParameterValue": "value"}]
    with pytest.raises(FleetManagerError):
        scans.plan()
    assert head(scans.env)["activation_revision"] == 1
    assert not scans.writes


def test_members_recheck_scan_evidence_before_pause(scans):
    review = scans.plan()
    scans.results["scan-a"].clear()
    current = scans.env.admin_cfn.describe_stack_set.return_value["StackSet"]
    with pytest.raises(FleetManagerError, match="drift checks"):
        upgrade._members(review, scans.args.profile, scans.env.admin, current, scans.profiles)
    assert head(scans.env)["activation_revision"] == 1


def test_members_reject_stale_history_even_if_the_old_member_id_matches(scans):
    review = scans.plan()
    cfn = scans.env.admin_cfn
    current = cfn.describe_stack_set.return_value["StackSet"]
    cfn.list_stack_set_operations.side_effect = None
    cfn.list_stack_set_operations.return_value = {"Summaries": [scans.history[CREATE_OPERATION]]}
    scans.env.instance["LastOperationId"] = CREATE_OPERATION
    with pytest.raises(FleetManagerError, match="changed after"):
        upgrade._members(review, scans.args.profile, scans.env.admin, current, scans.profiles)
    assert head(scans.env)["activation_revision"] == 1
