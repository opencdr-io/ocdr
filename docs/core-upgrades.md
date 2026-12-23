# Upgrade an existing installation

Run `ocdr list`, then `ocdr upgrade` in a terminal. Keep the original installation
records, AWS profiles and release directory, including `release.json` and `runtime.zip`.

| Command | What changes |
| --- | --- |
| `ocdr upgrade core` | One standalone Core. |
| `ocdr upgrade fleet` | Fleet Manager. Upgrade Cores separately. |
| `ocdr upgrade stackset` | **Every member of one Core StackSet**, even if you name one Core. |

For a standalone Core with a workspace observer, supply the original private
`--core-console-bootstrap FILE` and `--core-console-bootstrap-sha256 SHA256`.
`ocdr installations upgrade` manages a local source checkout.

## Start with one account

Choose a **single-account StackSet**. The wizard cannot split a larger one.
Sign in to the original administrator and member profiles. Keep automatic
deployment and managed execution disabled. Use the reviewed SHA-256 of `release.json`.

For the [manual response migration](#manual-response-migration), prepare a private
input file. Omit `--infrastructure-upgrade` for runtime-only updates.

```sh
ocdr upgrade stackset --name "$PILOT_NAME" \
  --directory "$RELEASE_DIR" --sha256 "$RELEASE_SHA256" \
  --member-profile "$MEMBER_ACCOUNT=$MEMBER_PROFILE" \
  --infrastructure-upgrade ./pilot.json
```

**Before approving**, check the stack, release, permissions and peer policy in
the saved plan. Each cross-account StackSets execution role needs `s3:GetObject`
on the exact `artifact.runtime_key`. Preserve bucket protections.
See [member permissions](stacksets-implementation-guidelines.md#member-account-roles).

### Pause and resume

StackSet upgrades pause detection reads. Budget **at least 16 minutes** after
all members pause, then **another 16 minutes** after the last Core deployment
change, plus AWS rollout and scan time. Resume at the printed times.

```sh
ocdr upgrade --resume "$UPGRADE_ID"
```

**Resume can write to AWS.** Keep the same registry and its private
`upgrades/<id>/` folder with the original plan and receipts. Submit within
24 hours of planning. For uncertain submissions, use the printed read-only
`ocdr stacksets observe` command first. Ask the StackSet administrator to
reconcile expired or unresolved operations before starting another.

After deployment, scan retained events and reactivate each Core when prompted.
The wizard checks API identity, deployed runtime, completed scan and active feed.

### Verify the pilot in the Control Plane

1. In **Fleet → Deployments**, check the exact account, stage, current Core
   version and reporting. Inspect Core health for failed or missing functions.
2. If enabling responses, confirm the dedicated Fleet response route and
   Incident Responder access. The observer connection stays read-only.
3. Use a fresh **CreateAccessKey** detection for a disposable IAM user with a
   dedicated test key. In **Responses**, review the newly created key, satisfy
   any peer review, and execute **Disable access key**. Confirm a verified
   result and check that AWS shows the key as inactive.
4. Use **Rollback** on that same verified action. Check the key is active again
   and review the recorded actor and result. Remove the temporary test key
   and test access after verification.

Stop on any mismatch. For the next StackSet, use its own name, member profiles
and migration file. Add `--pilot "$PILOT_UPGRADE_ID"` and confirm your Control
Plane checks. Match the pilot’s release, stage, Region, administrator profile
and response mode. Repeat `--member-profile` for every member.

## Manual response migration

This optional StackSet migration accepts a guarded Core 1.3.1 baseline and a
compatible 1.4.0 template, including supported staging builds. It preserves
deployment parameters and storage. Existing automated response and rollback
must be in dry-run mode. Use a regular private JSON file under 64 KB.
Replace the placeholders with values from your reviewed deployment and grants.

```json
{
  "schema": "opencdr.core-upgrade/manual-response-v1",
  "stack_set_arn": "<existing StackSet ARN>",
  "from_release": "<current opencdr:release-sha256 tag>",
  "to_release": "<target release.json SHA-256>",
  "bindings": {
    "<member account>": {
      "agent_id": "core-<member account>-<region>-<stage>",
      "workspace_id": "<64 lowercase hex characters>",
      "role_arn": "arn:aws:iam::<fleet account>:role/ocdr-fleet-response-<role ID>",
      "principal": "aws:<fleet account>:<distinct principal ID>",
      "require_peer": true,
      "user_arn": "arn:aws:iam::<member account>:user/<test user>"
    }
  }
}
```

Use `"bindings": {}` for health with manual responses off. Otherwise provide
one entry per target, all for the same workspace and separate Fleet account.
Use distinct AWS role IDs (`AROA` plus 17 uppercase letters or digits) for each
role and principal. Each grant allows listing and changing access key status
for **one IAM user** in its member account. Use a dedicated test user with no workload keys.
Set `require_peer` to the approved policy. Never include secrets or connection JSON.

## Plan without the wizard

Use the original scope and repeat the OU, account, profile and principal flags
as needed. This example uses a delegated administrator. Choose a fresh output file.

```sh
umask 077
ocdr stacksets upgrade-plan "$RELEASE_DIR" --sha256 "$RELEASE_SHA256" \
  --profile "$ADMIN_PROFILE" --account-id "$ADMIN_ACCOUNT" --call-as delegated-admin \
  --organization-id "$ORG_ID" --management-account-id "$MANAGEMENT_ACCOUNT" \
  --region "$AWS_REGION" --stage "$STAGE" \
  --stack-set-name "$STACK_SET_NAME" --stack-set-arn "$STACK_SET_ARN" \
  --organizational-unit-id "$OU_ID" --target-account-id "$MEMBER_ACCOUNT" \
  --artifact-bucket "$BUCKET" --artifact-bucket-owner "$BUCKET_OWNER" \
  --principal-arn "$FLEET_CORE_ROLE_ARN" --member-profile "$MEMBER_ACCOUNT=$MEMBER_PROFILE" \
  --infrastructure-upgrade ./pilot.json > pilot-plan.json
```

This creates a review only. Record the SHA-256 of the exact output file.
The low-level workflow leaves pilot verification to the operator. Follow
[apply, observe, backfill and activation](stacksets-deployments.md#upgrade-activated-core-members)
using the original plan, profiles and receipt throughout.
