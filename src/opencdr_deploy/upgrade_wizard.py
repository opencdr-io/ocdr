"""Guarded in-place upgrades. Keep native plans and receipts for every interrupted step."""

import os
import shlex
import sys
import uuid
from argparse import Namespace
from dataclasses import replace
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError

from . import (
    artifacts,
    core_console_observer,
    deployment_template,
    detection_activation,
    existing_stage,
    guided_backfill,
    installation_commands,
    installation_uninstall,
    ownership_contract,
    stackset_deploy,
    stackset_upgrade,
    uninstall_stackset,
)
from . import guided_install as guide
from . import guided_wizard as ui
from .core_api import CoreAPI
from .fleet_api import FleetAPI, FleetManagerError, aws_client, verify_account
from .guided_install import require
from .sso_access import open_session
from .terminal_ui import clean

KINDS = {
    "core": "Standalone Core",
    "fleet": "Fleet Manager",
    "stackset": "Fleet-managed Core · one complete StackSet",
}
SESSION_ID = r"[a-f0-9]{32}"


def configure(commands):
    parser = commands.add_parser(
        "upgrade",
        help="Upgrade an existing Core, Fleet Manager or Core StackSet",
        description=(
            "Review and upgrade one existing installation in a terminal. "
            "Start with a one-account StackSet. Verify the result in the Control Plane "
            "before using its upgrade ID with --pilot for a larger group."
        ),
        epilog=(
            "Run ocdr list to see local names. For a local source checkout, "
            "see ocdr installations upgrade --help."
        ),
    )
    parser.add_argument("kind", nargs="?", choices=KINDS, help="Choose interactively if omitted")
    parser.add_argument(
        "--name", help="Installation name from ocdr list. A member selects its whole StackSet."
    )
    parser.add_argument("--directory", type=Path, help="Reviewed release directory")
    parser.add_argument("--sha256", help="SHA-256 of its release manifest")
    parser.add_argument(
        "--member-profile",
        action="append",
        metavar="ACCOUNT=PROFILE",
        help="AWS profile for a StackSet member. Repeat per account.",
    )
    parser.add_argument(
        "--infrastructure-upgrade",
        type=Path,
        metavar="FILE",
        help="Reviewed infrastructure changes for this exact Core StackSet",
    )
    parser.add_argument("--pilot", metavar="ID", help="Completed single-account StackSet upgrade")
    parser.add_argument(
        "--resume",
        metavar="ID",
        help="Continue a saved upgrade. An approved operation may write to AWS.",
    )
    core_console_observer.add_upgrade_arguments(parser)


def _confirm(question, action):
    if not ui.decide(question, action, cancel="Pause upgrade"):
        raise EOFError


def _select(args, registry, kind):
    from .cli import read_registry

    selections = {}
    for row in installation_commands._visible(registry, read_registry(registry)):
        if not row.stack_id or row.part != ("fleet" if kind == "fleet" else "core"):
            continue
        if kind == "stackset":
            if row.source == "stackset":
                selections.setdefault(row.path, []).append(row)
        elif (
            row.source in {"guided", "registry"}
            and row.profile
            and (not args.name or row.name == args.name)
            and "/StackSet-" not in row.stack_id
        ):
            selections.setdefault(row.stack_id, [row])
    options = {}
    for key, rows in selections.items():
        if args.name and not any(r.name == args.name for r in rows):
            continue
        row = rows[0]
        members = ", ".join(r.account_id for r in rows)
        options[key] = clean(f"{row.name} · {members} · {row.region} · {row.stage}")
    require(
        options,
        "No matching installation with a recorded physical stack. "
        "Check ocdr list and the original installation receipts.",
    )
    if args.name:
        require(
            len(options) == 1, "That name matches multiple installations. Choose interactively."
        )
        choice = next(iter(options))
    else:
        choice = ui.choose("Which installation do you want to upgrade?", options)
    rows = selections[choice]
    for row in rows:
        require(
            not installation_uninstall.pending(registry, row)
            and not installation_uninstall._file(registry, row, "done.json").exists(),
            "This installation has a pending or completed removal. Check its original receipt.",
        )
    return rows


def _profiles(rows, supplied):
    entries = list(supplied or [])
    explicit = stackset_upgrade.parse_profiles(entries)
    require(
        set(explicit) <= {row.account_id for row in rows},
        "A member profile is outside the selected StackSet.",
    )
    for row in rows:
        if row.account_id not in explicit:
            profile = row.profile or ui.ask(f"AWS profile for account {row.account_id}")
            entries.append(f"{row.account_id}={profile}")
    return stackset_upgrade.parse_profiles(entries)


def _stackset_plan(args, rows, ctx):
    row = replace(rows[0], profile=ctx["profiles"][rows[0].account_id])
    native, original, receipt, _ = uninstall_stackset.local_review(
        row, *installation_uninstall._source(row)
    )
    scope = original["scope"] | {"stack_set_arn": receipt["stack_set_arn"]}
    require(
        set(scope["target_account_id"]) == set(ctx["stacks"]),
        "The full original StackSet is required. Check missing member receipts before upgrading.",
    )
    ctx["admin"] = native.profile
    inputs = Namespace(
        **scope,
        profile=native.profile,
        directory=ctx["directory"],
        sha256=ctx["sha256"],
        infrastructure_upgrade=args.infrastructure_upgrade,
    )
    plan = stackset_deploy.plan(inputs, member_profiles=ctx["profiles"])
    require(
        plan["operation"] == "update"
        and plan["scope"] == scope
        and plan["artifact"]["manifest_sha256"] == ctx["sha256"]
        and {a: member["stack_id"] for a, member in plan["member_barrier"]["members"].items()}
        == ctx["stacks"]
        and ("infrastructure_upgrade" in plan["artifact"]) == bool(args.infrastructure_upgrade),
        "The proposed change does not match the selected StackSet, member stacks or release.",
    )
    return plan


def _directory(root, token):
    require(guide.matches(SESSION_ID, token), "Use the upgrade ID printed by ocdr upgrade.")
    path = root / token
    for directory in (root, path):
        require(
            directory.is_dir()
            and not directory.is_symlink()
            and directory.stat().st_uid == os.geteuid()
            and not directory.stat().st_mode & 0o077,
            "Use the original private upgrade directory.",
        )
    return path


def _read(path, pin=None):
    return guide.read_pinned_json(path, pin, private=True)[0]


def _new(args, registry, root):
    kind = args.kind or ui.choose("What do you want to upgrade?", KINDS)
    require(
        not (args.pilot or args.member_profile or args.infrastructure_upgrade)
        or kind == "stackset",
        "Use StackSet options only with ocdr upgrade stackset.",
    )
    observer = core_console_observer.upgrade_reference(args)
    require(not observer or kind == "core", "Select a standalone Core to preserve its observer.")
    require(
        (args.directory is None) == (args.sha256 is None),
        "Supply --directory and --sha256 together.",
    )
    rows = _select(args, registry, kind)
    row = rows[0]
    if kind == "stackset":
        if len(rows) > 1:
            ui.print_wrapped(f"Updating this StackSet affects all {len(rows)} member accounts.")
            if not args.pilot and not args.name:
                args.pilot = ui.ask("Completed single-account pilot ID · Enter to pause")
                if not args.pilot:
                    raise EOFError
        if args.pilot:
            _directory(root, args.pilot)
        require(
            len(rows) == 1 or args.pilot,
            "Upgrade one single-account StackSet first. After verification, use --pilot ID.",
        )
    directory, sha = (
        (args.directory, args.sha256)
        if args.directory
        else ui.release(row.part, stackset=kind == "stackset")
    )
    manifest, _ = artifacts.load_release(directory, sha)
    require(
        manifest["product"] == guide.PRODUCTS[row.part], "This package is for a different product."
    )
    ctx = {
        "kind": kind,
        "region": row.region,
        "stage": row.stage,
        "directory": str(Path(directory).resolve()),
        "sha256": sha,
        "version": manifest["version"],
        "profiles": _profiles(rows, args.member_profile)
        if kind == "stackset"
        else {row.account_id: row.profile},
        "stacks": {r.account_id: r.stack_id for r in rows},
        "pilot": args.pilot,
        "observer": observer,
    }
    plan = _stackset_plan(args, rows, ctx) if kind == "stackset" else None
    if plan:
        ctx["plan_sha256"] = artifacts.sha256(guide.encode(plan))
    root.mkdir(mode=0o700, exist_ok=True)
    require(
        not root.is_symlink()
        and root.is_dir()
        and root.stat().st_uid == os.geteuid()
        and not root.stat().st_mode & 0o077,
        "Use a private upgrades directory.",
    )
    path = root / uuid.uuid4().hex
    path.mkdir(mode=0o700)
    _directory(root, path.name)
    if plan:
        guide.private_write(path / "plan.json", plan)
    guide.private_write(path / "upgrade.json", ctx)
    return path


def _stack(ctx, account):
    session = open_session(profile_name=ctx["profiles"][account], region_name=ctx["region"])
    verify_account(session, account)
    cfn = aws_client(session, "cloudformation")
    arn = ctx["stacks"][account]
    stacks = cfn.describe_stacks(StackName=arn)["Stacks"]
    require(len(stacks) == 1 and stacks[0]["StackId"] == arn, "The physical stack changed.")
    return session, cfn, stacks[0]


def _api(ctx, account, session, stack):
    region, stage = ctx["region"], ctx["stage"]
    if ctx["kind"] == "fleet":
        outputs = {item["OutputKey"]: item["OutputValue"] for item in stack["Outputs"]}
        return FleetAPI(
            {
                "api_url": outputs["FleetManagerApiUrl"],
                "security_account_id": account,
                "region": region,
                "stage": stage,
                "access": "administrator",
            },
            session,
        )
    return CoreAPI(
        {
            "url": guide.core_endpoint(stack, ctx),
            "access": "administrator",
            "deployment": {"account_id": account, "home_region": region, "stage": stage},
        },
        session,
    )


def _native(path, ctx):
    return Namespace(
        plan=path / "plan.json",
        plan_sha256=ctx["plan_sha256"],
        directory=ctx["directory"],
        profile=ctx["admin"],
    )


def _verified(result):
    require(
        result["state"] == "succeeded" and result.get("deployment_verified") is True,
        f"AWS reports {clean(result['state'])}. Check the original operation before continuing.",
    )


def _pilot(root, ctx, recipe):
    path = _directory(root, ctx["pilot"])
    pilot = _read(path / "upgrade.json")
    require(
        pilot["kind"] == "stackset"
        and len(pilot["stacks"]) == 1
        and set(pilot["stacks"]).isdisjoint(ctx["stacks"])
        and pilot["sha256"] == ctx["sha256"]
        and pilot["region"] == ctx["region"]
        and pilot["stage"] == ctx["stage"]
        and pilot["admin"] == ctx["admin"]
        and (path / "verified.json").is_file()
        and _read(path / "verified.json")["release_sha256"] == ctx["sha256"],
        "Choose a completed pilot for this release, stage, Region and administrator.",
    )
    native = _native(path, pilot)
    original = stackset_deploy.read_plan(native.plan, native.plan_sha256)
    previous = original["artifact"].get("infrastructure_upgrade")
    require(
        bool(previous) == bool(recipe)
        and bool((previous or {}).get("bindings")) == bool((recipe or {}).get("bindings")),
        "Choose a pilot with the same upgrade type and response capability.",
    )
    _verified(stackset_deploy.observe(native))
    _health(path, pilot)


def _health(path, ctx):
    for account in ctx["stacks"]:
        session, _, stack = _stack(ctx, account)
        require(stack["StackStatus"] == "UPDATE_COMPLETE", "The updated stack is not stable.")
        _api(ctx, account, session, stack).verify()
        ui.print_wrapped(f"{account} · API identity verified", color="32")
        if ctx["kind"] != "fleet":
            document = _read(path / f"activate-{account}.json")
            require(
                document["release_sha256"] == ctx["sha256"]
                and document["snapshot"]["stack_id"] == stack["StackId"],
                "No matching activation for this Core.",
            )
            args = _target(ctx, account)
            release, member = detection_activation.activation_context(
                args, session, document, document.get("stackset")
            )
            snapshot, head = detection_activation.observe(
                session,
                document["stack"],
                "activate",
                document["snapshot"]["backfill"]["id"],
                release,
                stackset=member,
                observer_connection=core_console_observer.read_upgrade_reference(ctx["observer"]),
            )
            result = detection_activation._apply_observed_activation(
                session,
                document,
                detection_activation.digest(document),
                snapshot,
                head,
                stackset=member,
                allow_write=False,
            )
            require(result["applied"] is True, "Core activation is not verified.")
            ui.print_wrapped(
                "Core runtime, retained scan and active detection feed verified.", color="32"
            )


def _target(ctx, account):
    observer = ctx["observer"] or {}
    return Namespace(
        account_id=account,
        region=ctx["region"],
        profile=ctx["profiles"][account],
        stage=ctx["stage"],
        stackset_admin_profile=ctx.get("admin"),
        core_console_bootstrap=observer.get("path"),
        core_console_bootstrap_sha256=observer.get("sha256"),
    )


def _activation(path, ctx, account, session, action, job=None):
    output = path / f"{action}-{account}.json"
    args = _target(ctx, account)
    args.action = action
    args.stack = ctx["stacks"][account] if ctx["kind"] == "stackset" else "opencdr-" + ctx["stage"]
    args.expected_stack_id = ctx["stacks"][account]
    args.output = output
    args.reason = f"ocdr upgrade {path.name} · {action}"
    args.backfill_id = job
    args.directory = ctx["directory"] if job else None
    args.release_sha256 = ctx["sha256"] if job else None
    if not job:
        args.core_console_bootstrap = args.core_console_bootstrap_sha256 = None
    if ctx["kind"] == "stackset":
        args.stackset_plan = path / "plan.json"
        args.stackset_plan_sha256 = ctx["plan_sha256"]
        args.stackset_receipt = path / "receipt.json"
        args.stackset_receipt_sha256 = _receipt_pin(path)
    if not output.exists():
        detection_activation.plan(args, session)
    document = _read(output)
    require(
        document["stack"] == args.stack
        and document["snapshot"]["stack_id"] == args.expected_stack_id
        and document["action"] == action
        and document["release_sha256"] == args.release_sha256
        and document["snapshot"].get("backfill", {}).get("id") == job
        and document.get("core_console_observer") == core_console_observer.upgrade_reference(args)
        and (
            ctx["kind"] != "stackset"
            or document["stackset"]["deployment_plan_sha256"] == ctx["plan_sha256"]
        ),
        "The saved activation does not match this operation.",
    )
    args.plan, args.sha256 = output, detection_activation.digest(document)
    result = detection_activation.apply(args, session)
    require(result["applied"] is True, "Core did not confirm the detection feed change.")


def _receipt_pin(path):
    return guide.read_pinned_json(path / "receipt.json", private=True)[1]


def _rollout(path, ctx):
    native = _native(path, ctx)
    plan = stackset_deploy.read_plan(native.plan, native.plan_sha256)
    require(
        plan["operation"] == "update"
        and plan["scope"]["stage"] == ctx["stage"]
        and plan["scope"]["region"] == ctx["region"]
        and plan["artifact"]["manifest_sha256"] == ctx["sha256"]
        and set(ctx["profiles"]) == set(ctx["stacks"])
        and (len(ctx["stacks"]) == 1 or ctx["pilot"])
        and {a: v["stack_id"] for a, v in plan["member_barrier"]["members"].items()}
        == ctx["stacks"],
        "The reviewed StackSet members, release or environment changed.",
    )
    ui.print_wrapped("StackSet · " + clean(plan["scope"]["stack_set_name"]))
    ui.print_wrapped("Operation · " + plan["plan_id"])
    ui.print_wrapped("Reviewed plan · " + clean(native.plan))
    ui.print_wrapped("StackSet administrator · " + clean(native.profile))
    ui.print_wrapped("Plan SHA-256 · " + native.plan_sha256)
    if (path / "approved.json").exists() and not (path / "receipt.json").exists():
        ui.print_wrapped("After submission, check AWS without applying changes with")
        ui.print_wrapped(
            shlex.join(
                [
                    "ocdr",
                    "stacksets",
                    "observe",
                    "--profile",
                    native.profile,
                    "--plan",
                    str(native.plan),
                    "--plan-sha256",
                    native.plan_sha256,
                ]
            ),
            color="36",
        )
    recipe = plan["artifact"].get("infrastructure_upgrade")
    if recipe:
        ui.print_wrapped("Infrastructure changes · " + recipe["schema"], color="33")
        ui.print_wrapped("Current release SHA-256 · " + recipe["from_release"])
        if not recipe["bindings"]:
            ui.print_wrapped("Manual responses · off")
        else:
            ui.print_wrapped("Manual response permissions", color="33")
            for account, grant in sorted(recipe["bindings"].items()):
                ui.print_wrapped(clean(f"{account} · {grant['agent_id']}"))
                ui.print_wrapped(clean(f"IAM user · {grant['user_arn']}"))
                policy = "required" if grant["require_peer"] else "not required"
                ui.print_wrapped("Peer approval · " + policy)
    if not (path / "submitted.json").exists():
        approved = path / "approved.json"
        if not approved.exists():
            if ctx["pilot"]:
                _pilot(path.parent, ctx, recipe)
                check = (
                    "manual execution and rollback in the Control Plane"
                    if recipe and recipe["bindings"]
                    else "Core reporting in the Control Plane"
                )
                _confirm(
                    f"Did you verify {check} for pilot {ctx['pilot']}?",
                    "Verified · continue to review",
                )
            ui.print_wrapped(
                "AWS will pause detection reads, wait for workers and update "
                "every member in this StackSet."
            )
            ui.print_wrapped(
                "Resume within 24 hours of planning to submit the update. After AWS finishes, "
                "scan retained events and reopen detection reads."
            )
            _confirm("Apply this upgrade?", "Upgrade the entire reviewed StackSet")
            guide.private_write(approved, {"sha256": native.plan_sha256})
        require(
            _read(approved)["sha256"] == native.plan_sha256, "Use the originally approved plan."
        )
        result = stackset_deploy.apply(native, member_profiles=ctx["profiles"])
        if result["state"] == "paused-waiting-drain":
            ui.print_wrapped("Reads paused. Resume after " + result["resume_not_before"] + ".")
            return False
        require(result["state"] == "submitted", "Check the original AWS operation.")
        guide.private_write(path / "submitted.json", result)
    receipt = stackset_deploy.observe(native)
    for member in receipt["targets"]:
        ui.print_wrapped(f"{member['account_id']} · {clean(member['state'])}")
    if receipt["state"] in {"running", "queued", "stopping"}:
        ui.print_wrapped("The StackSet operation is still running. Resume to check again.")
        return False
    _verified(receipt)
    if not (path / "receipt.json").exists():
        guide.private_write(path / "receipt.json", receipt)
    return True


def _direct(path, ctx, manifest, template):
    (account,) = ctx["stacks"]
    session, cfn, stack = _stack(ctx, account)
    args = _target(ctx, account)
    arn = ctx["stacks"][account]
    name = manifest["product"] + "-" + ctx["stage"]
    require(stack["StackName"] == name, "The live stack name does not match this installation.")
    args.artifact_bucket = next(
        (p["ParameterValue"] for p in stack["Parameters"] if p["ParameterKey"] == "ArtifactBucket"),
        None,
    )
    require(args.artifact_bucket, "The existing artifact bucket could not be verified.")
    args.directory, args.sha256 = ctx["directory"], ctx["sha256"]
    args.principal_arn = args.legacy_api = None
    request = "opencdr-" + path.name
    review_path = path / "change.json"
    if not review_path.exists():
        require(
            stack["StackStatus"]
            in {"CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE"},
            "The stack needs recovery or is still changing.",
        )
        existing = {p["ParameterKey"]: p.get("ParameterValue") for p in stack["Parameters"]}
        key = f"opencdr-releases/{manifest['product']}/{ctx['version']}/{ctx['sha256']}/runtime.zip"
        require(existing.get("ArtifactKey") != key, "This stack already uses that release.")
        previous = detection_activation.template_body(cfn, StackName=arn)
        ownership_contract.require_compatible(previous, template)
        artifacts._require_upgrade_protection(previous, template)
        if ctx["kind"] == "core":
            settings = artifacts._upgrade_settings(stack, previous, template)
            if settings is not None:
                existing_stage.preserve(session, cfn, stack, previous, template, settings)
            if stack["StackStatus"] == "UPDATE_ROLLBACK_COMPLETE":
                detection_activation.require_paused(session, arn, previous)
            if core_console_observer.has_observer(previous):
                core_console_observer.verify_upgrade_target(
                    session,
                    cfn,
                    stack,
                    previous,
                    {"account_id": account, "region": ctx["region"], "stage": ctx["stage"]},
                    core_console_observer.upgrade_input(args),
                )
            else:
                require(not ctx["observer"], "This Core has no workspace observer to preserve.")
        ui.print_wrapped(
            "This uploads release files to your existing bucket and prepares an AWS change set."
        )
        if ctx["kind"] == "core":
            ui.print_wrapped(
                "Detection reads will pause until you finish the upgrade and retained-event scan.",
                color="33",
            )
        _confirm("Prepare the upgrade for review?", "Prepare AWS changes")
        if ctx["kind"] == "core" and stack["StackStatus"] != "UPDATE_ROLLBACK_COMPLETE":
            _activation(path, ctx, account, session, "pause")
        change = artifacts.prepare_change(args, session=session, change_set_name=request)
        review = {
            key: change[key]
            for key in ("change_set_arn", "deployment_template_sha256", "release_sha256")
        }
        guide.private_write(review_path, review)
    review = _read(review_path)
    args.change_set_arn = review["change_set_arn"]
    change = cfn.describe_change_set(ChangeSetName=args.change_set_arn)
    require(
        change["StackId"] == arn
        and change["ChangeSetName"] == request
        and change["ChangeSetId"] == args.change_set_arn
        and review["release_sha256"] == ctx["sha256"],
        "The AWS change set does not match the original upgrade.",
    )
    ui.print_wrapped("AWS change set · " + request)
    if not (path / "execute.json").exists():
        require(change["ExecutionStatus"] == "AVAILABLE", "Check the original change set in AWS.")
        proposed = detection_activation.template_body(cfn, ChangeSetName=args.change_set_arn)
        require(
            deployment_template.digest(proposed) == review["deployment_template_sha256"],
            "The proposed AWS template differs from the reviewed deployment.",
        )
        changes = artifacts._change_pages(cfn, args.change_set_arn, change)
        for item in changes:
            resource = item["ResourceChange"]
            action, logical = resource["Action"], resource["LogicalResourceId"]
            replace_status = resource.get("Replacement", "False")
            ui.print_wrapped(clean(f"{action} · {logical} · replacement {replace_status}"))
            if resource["ResourceType"] in {
                "AWS::DynamoDB::Table",
                "AWS::S3::Bucket",
                "AWS::SecretsManager::Secret",
                "AWS::KMS::Key",
            }:
                require(
                    action != "Remove" and replace_status == "False",
                    "Protected storage could be lost. Review the migration separately.",
                )
        _confirm("Apply this exact change set?", "Upgrade " + name)
        guide.private_write(path / "execute.json", review)
        artifacts.execute_change(args, session=session, request_token=request)
        ui.print_wrapped("Update submitted. Resume to check the result.")
        return False
    require(_read(path / "execute.json") == review, "Use the original execution record.")
    if change["ExecutionStatus"] in {"EXECUTE_IN_PROGRESS", "AVAILABLE"} or stack[
        "StackStatus"
    ].endswith("_IN_PROGRESS"):
        ui.print_wrapped(
            "Execution is pending or unconfirmed. Check the original change set in "
            "CloudFormation. No second request was sent."
        )
        return False
    require(
        change["ExecutionStatus"] == "EXECUTE_COMPLETE"
        and stack["StackStatus"] == "UPDATE_COMPLETE"
        and stack.get("ChangeSetId") == args.change_set_arn
        and deployment_template.digest(detection_activation.template_body(cfn, StackName=arn))
        == review["deployment_template_sha256"],
        "AWS did not confirm the exact deployment. Inspect the original stack events.",
    )
    return True


def _scan_step(path, ctx, account, session, stack, mutate):
    if ctx["kind"] == "stackset":
        args = _native(path, ctx)
        args.receipt = path / "receipt.json"
        args.receipt_sha256 = _receipt_pin(path)
        args.target_account_id = account
        args.member_profile = ctx["profiles"][account]
        args.apply = mutate
        return stackset_upgrade.backfill(args)
    review, pin = guide.read_pinned_json(path / "change.json", private=True)
    manifest, _ = artifacts.load_release(ctx["directory"], ctx["sha256"])
    return guided_backfill.guided_backfill_step(
        _api(ctx, account, session, stack),
        stack_arn=stack["StackId"],
        plan_sha256=pin,
        template_sha256=review["deployment_template_sha256"],
        runtime_sha256=manifest["files"]["runtime.zip"],
        allow_mutation=mutate,
    )


def _restore(path, ctx, account):
    session, _, stack = _stack(ctx, account)
    ui.heading("Restore detection reads · " + account)
    if not (path / f"activate-{account}.json").exists():
        scan = _scan_step(path, ctx, account, session, stack, False)
        if scan["state"] == "waiting":
            ui.print_wrapped("Workers are draining. Resume after " + scan["earliest_start"] + ".")
            return False
        if not scan.get("retained_scan_verified"):
            _confirm(
                "Scan retained events for this Core? AWS usage may incur charges.",
                "Run up to 100 batches",
            )
            for step in range(1, 101):
                ui.print_wrapped(f"Checking retained events · batch {step}")
                scan = _scan_step(path, ctx, account, session, stack, True)
                if scan.get("retained_scan_verified") or scan["state"] in {
                    "waiting",
                    "unconfirmed",
                }:
                    break
        if scan["state"] != "completed" or scan.get("retained_scan_verified") is not True:
            ui.print_wrapped(f"Scan · {clean(scan['state'])}. Resume to check the same job.")
            return False
        _confirm("The retained scan finished. Restore detection reads?", "Activate this Core")
        _activation(path, ctx, account, session, "activate", scan["job_id"])
    else:
        _activation(
            path,
            ctx,
            account,
            session,
            "activate",
            _read(path / f"activate-{account}.json")["snapshot"]["backfill"]["id"],
        )
    return True


def _continue(path):
    ctx = _read(path / "upgrade.json")
    manifest, template = artifacts.load_release(ctx["directory"], ctx["sha256"])
    part = "fleet" if ctx["kind"] == "fleet" else "core"
    require(
        manifest["product"] == guide.PRODUCTS[part] and manifest["version"] == ctx["version"],
        "Use the originally reviewed release.",
    )
    ui.heading(f"{KINDS[ctx['kind']]} · {ctx['version']}")
    ui.print_wrapped(f"Region · {ctx['region']}    Stage · {ctx['stage']}")
    for account in ctx["stacks"]:
        ui.print_wrapped(clean(f"AWS account · {account}    Profile · {ctx['profiles'][account]}"))
    ui.print_wrapped("Release SHA-256 · " + ctx["sha256"])
    complete = path / "verified.json"
    if complete.exists():
        require(
            _read(complete)["release_sha256"] == ctx["sha256"],
            "The saved receipt does not match the approved release.",
        )
        if ctx["kind"] == "stackset":
            _verified(stackset_deploy.observe(_native(path, ctx)))
        else:
            _, cfn, stack = _stack(ctx, next(iter(ctx["stacks"])))
            proof = _read(path / "change.json")
            require(
                stack.get("ChangeSetId") == proof["change_set_arn"]
                and deployment_template.digest(
                    detection_activation.template_body(cfn, StackName=stack["StackId"])
                )
                == proof["deployment_template_sha256"],
                "This stack has changed since verification.",
            )
    else:
        if ctx["kind"] == "stackset":
            if not _rollout(path, ctx):
                return False
        elif not _direct(path, ctx, manifest, template):
            return False
        if part == "core":
            for account in ctx["stacks"]:
                if not _restore(path, ctx, account):
                    return False
    _health(path, ctx)
    if not complete.exists():
        guide.private_write(complete, {"release_sha256": ctx["sha256"]})
    ui.print_wrapped("Upgrade verified · " + path.name, color="32")
    if part == "core":
        ui.print_wrapped(
            "In the Control Plane, check Core reporting. If manual responses are enabled, "
            "test execution and rollback separately with a dedicated test key."
        )
        if ctx["kind"] == "stackset" and len(ctx["stacks"]) == 1:
            ui.print_wrapped(
                "After verification, select the next StackSet with --pilot " + path.name + "."
            )
    return True


def run(args, registry):
    require(
        sys.stdin.isatty() and sys.stdout.isatty(),
        "Run ocdr upgrade in a terminal to review AWS changes.",
    )
    require(not args.deployment, "Choose the installation with ocdr upgrade --name.")
    root = registry.parent / "upgrades"
    path = None
    ui.heading("Upgrade an existing installation")
    try:
        if args.resume is not None:
            require(
                not any(
                    v is not None
                    for k, v in vars(args).items()
                    if k not in {"command", "registry", "deployment", "resume"}
                ),
                "Use --resume ID alone to keep the original accounts and release.",
            )
            path = _directory(root, args.resume)
        else:
            path = _new(args, registry, root)
        ui.print_wrapped("Upgrade ID · " + path.name)
        if _continue(path):
            return 0
    except (ui.Back, EOFError, KeyboardInterrupt):
        ui.print_wrapped("Upgrade paused.")
    except (
        ClientError,
        BotoCoreError,
        KeyError,
        ValueError,
        TypeError,
        AttributeError,
        OSError,
    ) as error:
        raise FleetManagerError(
            "Cannot confirm the upgrade state. Check the original files, "
            "AWS sign-in and CloudFormation events."
        ) from error
    finally:
        if path is not None and not (path / "verified.json").exists():
            from .cli import DEFAULT_REGISTRY

            ui.print_wrapped("Continue this upgrade with")
            prefix = ["ocdr"]
            if registry != Path(DEFAULT_REGISTRY).expanduser().resolve():
                prefix.extend(["--registry", str(registry)])
            print(clean(shlex.join([*prefix, "upgrade", "--resume", path.name])))
    return 1
