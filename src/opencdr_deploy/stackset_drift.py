"""Prove a guarded upgrade's latest operation when scans follow deployment."""

from datetime import datetime

from . import stackset_deploy as deploy

_HISTORY = "Cannot verify the reviewed StackSet deployment and subsequent drift checks"


def baseline(current, template, parameters, tags, operations, stacks):
    return deploy.digest(
        {
            "stack_set": current["StackSetARN"],
            "template": deploy.digest(template),
            "parameters": parameters,
            "tags": tags,
            "operations": operations,
            "stacks": stacks,
        }
    )


def _interval(row):
    start, end = row.get("CreationTimestamp"), row.get("EndTimestamp")
    deploy.require(
        all(isinstance(t, datetime) and t.utcoffset() is not None for t in (start, end))
        and start < end,
        _HISTORY,
    )
    return start, end


def _verify_operation(cfn, request, summary, action, stack_id, region, parents):
    args = {**request, "OperationId": summary["OperationId"]}
    detail = cfn.describe_stack_set_operation(**args).get("StackSetOperation")
    deploy.require(
        isinstance(detail, dict)
        and detail.get("StackSetId") == stack_id
        and detail.get("OperationId") == summary["OperationId"]
        and detail.get("Action") == summary["Action"] == action
        and detail.get("Status") == summary["Status"] == "SUCCEEDED"
        and _interval(detail) == _interval(summary)
        and all(
            isinstance(r.get("StatusDetails", {}), dict)
            and r.get("StatusDetails", {}).get("FailedStackInstancesCount", 0) == 0
            for r in (summary, detail)
        ),
        _HISTORY,
    )
    results = deploy.pages(
        cfn.list_stack_set_operation_results, "Summaries", **args, MaxResults=100
    )
    seen = set()
    for row in results:
        account = row.get("Account") if isinstance(row, dict) else None
        deploy.require(
            isinstance(account, str)
            and account in parents
            and account not in seen
            and row.get("Region") == region
            and row.get("OrganizationalUnitId", parents[account]) == parents[account]
            and row.get("Status") == "SUCCEEDED",
            _HISTORY,
        )
        seen.add(account)
    deploy.require(seen == parents.keys(), _HISTORY)


def latest(cfn, scope, current, tags, parents, *, expected=None):
    """Independently re-read the full history. Only scans may follow the tag."""
    request = deploy.client_request(scope, current["StackSetARN"])
    history = deploy.pages(cfn.list_stack_set_operations, "Summaries", **request, MaxResults=100)
    previous = tags["opencdr:last-plan"]
    operations = {}
    for row in history:
        key = row.get("OperationId") if isinstance(row, dict) else None
        deploy.require(
            deploy.matches(r"[A-Za-z0-9][A-Za-z0-9-]{0,127}", key)
            and key not in operations
            and row.get("Status") in deploy.TERMINAL
            and row.get("StackSetId", current["StackSetId"]) == current["StackSetId"]
            and row.get("Action") in ("CREATE", "UPDATE", "DELETE", "DETECT_DRIFT"),
            _HISTORY,
        )
        operations[key] = row["Status"]
    deploy.require(
        deploy.matches(r"[a-f0-9]{32}", previous)
        and operations.get(previous) == "SUCCEEDED"
        and (expected is None or operations == expected)
        and parents
        and set(parents) == set(scope["target_account_id"]),
        _HISTORY,
    )
    if len(history) == 1:
        return previous, operations
    # AWS paginates summaries. Use timestamps, not their position on a page.
    # Reject ambiguous ordering or overlaps across the deployment boundary.
    ordered = sorted(history, key=_interval)
    end = None
    for row in ordered:
        start, finish = _interval(row)
        deploy.require(end is None or end < start, _HISTORY)
        end = finish
    index = next(i for i, row in enumerate(ordered) if row["OperationId"] == previous)
    action = "CREATE" if previous == tags["opencdr:created-by-plan"] else "UPDATE"
    for row in ordered[index:]:
        _verify_operation(
            cfn, request, row, action, current["StackSetId"], scope["region"], parents
        )
        action = "DETECT_DRIFT"
    return ordered[-1]["OperationId"], operations
