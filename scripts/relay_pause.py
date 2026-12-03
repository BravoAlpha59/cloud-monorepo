"""Pause or resume the ReportRelay and OrderRelay SQS triggers.

While a relay is paused, its notifications wait in the main queue without
using up their tries, so they don't reach the DLQ. Each change is a
CloudFormation change set on the platform stack that reuses the deployed
template and every other parameter value. It refuses to run if the change set
would change anything except the relay triggers.

    uv run python scripts/relay_pause.py status --env dev
    uv run python scripts/relay_pause.py pause  --env prod --relay order          # dry run
    uv run python scripts/relay_pause.py pause  --env prod --relay order --apply
    uv run python scripts/relay_pause.py resume --env prod --relay both  --apply

A dry run creates the change set, shows it and deletes it. It changes nothing.
In prod, the change runs as DeploymentRole. The feed and Data Kiosk relays
aren't covered. See docs/runbooks/dlq-redrive.md.
"""

import argparse
import sys
import time
from datetime import datetime, timezone
from typing import Optional

import boto3

REGION = "us-east-2"
CAPABILITIES = ["CAPABILITY_NAMED_IAM", "CAPABILITY_AUTO_EXPAND"]

# relay -> (stack parameter, event source mapping logical ID, queue name suffix)
RELAYS = {
    "report": (
        "ReportRelayEnabled",
        "ReportRelayFunctionReportReady",
        "sp-api-report-ready",
    ),
    "order": (
        "OrderRelayEnabled",
        "OrderRelayFunctionOrderChange",
        "sp-api-order-change",
    ),
}
WANTED = {"pause": "false", "resume": "true"}
MAPPING_STATE = {"false": "Disabled", "true": "Enabled"}


def selected(relay: str) -> list[str]:
    return list(RELAYS) if relay == "both" else [relay]


def build_parameters(
    stack_parameters: list[str], updates: dict[str, str]
) -> list[dict]:
    """Keep every existing parameter's value except the ones being changed."""
    missing = [key for key in updates if key not in stack_parameters]
    if missing:
        raise SystemExit(
            f"The stack has no {', '.join(missing)} parameter. Deploy the pause setting first."
        )
    return [
        {"ParameterKey": key, "ParameterValue": updates[key]}
        if key in updates
        else {"ParameterKey": key, "UsePreviousValue": True}
        for key in stack_parameters
    ]


def unexpected_changes(changes: list[dict], allowed: set[str]) -> list[str]:
    """Describe every change other than an in-place update of an allowed trigger."""
    problems = []
    for change in changes:
        rc = change.get("ResourceChange", {})
        logical_id = rc.get("LogicalResourceId")
        if (
            rc.get("Action") != "Modify"
            or logical_id not in allowed
            or rc.get("Replacement") not in ("False", None)
        ):
            problems.append(
                f"{rc.get('Action')} {logical_id} ({rc.get('ResourceType')}),"
                f" replacement {rc.get('Replacement')}"
            )
    return problems


def mapping_states(cfn, lam, stack: str, relays: list[str]) -> dict[str, str]:
    states = {}
    for relay in relays:
        uuid = cfn.describe_stack_resource(
            StackName=stack, LogicalResourceId=RELAYS[relay][1]
        )["StackResourceDetail"]["PhysicalResourceId"]
        states[relay] = lam.get_event_source_mapping(UUID=uuid)["State"]
    return states


def queue_counts(sqs, env: str, relay: str) -> str:
    parts = []
    for suffix in ("", "-dlq"):
        name = f"{env}-{RELAYS[relay][2]}{suffix}"
        url = sqs.get_queue_url(QueueName=name)["QueueUrl"]
        attrs = sqs.get_queue_attributes(
            QueueUrl=url,
            AttributeNames=[
                "ApproximateNumberOfMessages",
                "ApproximateNumberOfMessagesNotVisible",
            ],
        )["Attributes"]
        parts.append(
            f"{name}: {attrs['ApproximateNumberOfMessages']} waiting,"
            f" {attrs['ApproximateNumberOfMessagesNotVisible']} in flight"
        )
    return " | ".join(parts)


def show_status(cfn, lam, sqs, env: str, stack: str, relays: list[str]) -> None:
    params = {
        p["ParameterKey"]: p.get("ParameterValue")
        for p in cfn.describe_stacks(StackName=stack)["Stacks"][0].get("Parameters", [])
    }
    states = mapping_states(cfn, lam, stack, relays)
    for relay in relays:
        key = RELAYS[relay][0]
        print(
            f"{relay}: {key}={params.get(key, '(not deployed)')}, trigger {states[relay]}"
        )
        print(f"  {queue_counts(sqs, env, relay)}")


def wait_for_mappings(
    cfn, lam, stack: str, relays: list[str], value: str
) -> dict[str, str]:
    """Wait up to 5 minutes for every trigger to settle in the wanted state."""
    want = MAPPING_STATE[value]
    states = {}
    for _ in range(30):
        states = mapping_states(cfn, lam, stack, relays)
        if all(state == want for state in states.values()):
            break
        time.sleep(10)
    return states


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("action", choices=("status", "pause", "resume"))
    parser.add_argument("--env", required=True, choices=("dev", "prod"))
    parser.add_argument("--relay", default="both", choices=("report", "order", "both"))
    parser.add_argument("--profile", help="defaults to sincerelyhers-<env>")
    parser.add_argument("--apply", action="store_true", help="execute the change set")
    args = parser.parse_args(argv)

    session = boto3.Session(
        profile_name=args.profile or f"sincerelyhers-{args.env}", region_name=REGION
    )
    cfn, lam, sqs = (
        session.client("cloudformation"),
        session.client("lambda"),
        session.client("sqs"),
    )
    stack = f"sincerelyhers-amazon-{args.env}"
    relays = selected(args.relay)

    if args.action == "status":
        show_status(cfn, lam, sqs, args.env, stack, relays)
        return 0

    value = WANTED[args.action]
    stack_info = cfn.describe_stacks(StackName=stack)["Stacks"][0]
    if (
        not stack_info["StackStatus"].endswith("_COMPLETE")
        or "ROLLBACK" in stack_info["StackStatus"]
    ):
        raise SystemExit(f"{stack} is {stack_info['StackStatus']}; not changing it.")
    current = {
        p["ParameterKey"]: p.get("ParameterValue")
        for p in stack_info.get("Parameters", [])
    }
    updates = {
        RELAYS[r][0]: value for r in relays if current.get(RELAYS[r][0]) != value
    }
    parameters = build_parameters(list(current), {RELAYS[r][0]: value for r in relays})
    if not updates:
        print(f"Nothing to change: {', '.join(relays)} already {args.action}d.")
        show_status(cfn, lam, sqs, args.env, stack, relays)
        return 0

    name = f"relay-{args.action}-{args.relay}-{datetime.now(timezone.utc):%Y%m%d%H%M%S}"
    request = dict(
        StackName=stack,
        ChangeSetName=name,
        UsePreviousTemplate=True,
        Parameters=parameters,
        Capabilities=CAPABILITIES,
        Description=f"scripts/relay_pause.py {args.action} {args.relay}",
    )
    if args.env == "prod":
        account = session.client("sts").get_caller_identity()["Account"]
        request["RoleARN"] = f"arn:aws:iam::{account}:role/DeploymentRole"
    cfn.create_change_set(**request)
    try:
        cfn.get_waiter("change_set_create_complete").wait(
            StackName=stack,
            ChangeSetName=name,
            WaiterConfig={"Delay": 5, "MaxAttempts": 60},
        )
    except Exception:
        pass
    change_set = cfn.describe_change_set(StackName=stack, ChangeSetName=name)
    changes = change_set.get("Changes", [])
    print(
        f"Change set {name}: {change_set['Status']} {change_set.get('StatusReason') or ''}".rstrip()
    )
    for change in changes:
        rc = change["ResourceChange"]
        print(
            f"  {rc['Action']} {rc['LogicalResourceId']} ({rc['ResourceType']}), replacement {rc.get('Replacement')}"
        )

    allowed = {RELAYS[r][1] for r in relays}
    problems = unexpected_changes(changes, allowed)
    if change_set["Status"] != "CREATE_COMPLETE" or problems or not changes:
        cfn.delete_change_set(StackName=stack, ChangeSetName=name)
        for problem in problems:
            print(f"UNEXPECTED: {problem}")
        print("STOPPED: the change set was deleted and nothing was changed.")
        return 2
    if not args.apply:
        cfn.delete_change_set(StackName=stack, ChangeSetName=name)
        print(
            "DRY RUN: the change set was deleted and nothing was changed. Add --apply to run it."
        )
        return 0

    cfn.execute_change_set(StackName=stack, ChangeSetName=name)
    print("Executing...")
    cfn.get_waiter("stack_update_complete").wait(
        StackName=stack, WaiterConfig={"Delay": 10, "MaxAttempts": 90}
    )
    states = wait_for_mappings(cfn, lam, stack, relays, value)
    print(f"Stack updated. Triggers: {states}")
    show_status(cfn, lam, sqs, args.env, stack, relays)
    if any(state != MAPPING_STATE[value] for state in states.values()):
        print(
            f"WARNING: not every trigger is {MAPPING_STATE[value]} yet. Run status again."
        )
        return 1
    if args.action == "pause":
        print("Paused. Wait until nothing is in flight before stopping Odoo.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
