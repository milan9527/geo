#!/usr/bin/env python3
"""Create or update EventBridge Scheduler plans for GEO crawler agents."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone

import boto3
from botocore.exceptions import ClientError


REGION = "us-east-1"
GROUP_NAME = "geo-intelligence-crawlers"
RUNTIME_ARN = (
    "arn:aws:bedrock-agentcore:us-east-1:632930644527:"
    "runtime/geo_intelligence_agent-hyVRs073Db"
)
ROLE_ARN = "arn:aws:iam::632930644527:role/geo-intelligence-scheduler-role"
DLQ_ARN = "arn:aws:sqs:us-east-1:632930644527:geo-intelligence-scheduler-dlq"
TARGET_ARN = (
    "arn:aws:lambda:us-east-1:632930644527:"
    "function:geo-intelligence-scheduler-bridge"
)

DAILY_SLOTS = {
    "research-coder": 0,
    "render-scout": 4,
    "market-signal": 8,
    "evidence-verifier": 12,
    "cloud-release-watch": 16,
    "commerce-feed-miner": 20,
}
SCHEDULES = [
    (f"geo-{slug}", slug, f"cron(10 {hour} * * ? *)", "ENABLED")
    for slug, hour in DAILY_SLOTS.items()
]


def target(crawler_slug: str, marker: str = "eventbridge") -> dict:
    api_input = {
        "crawlerSlug": crawler_slug,
        "scheduledTime": marker,
        "allowPayment": False,
    }
    return {
        "Arn": TARGET_ARN,
        "RoleArn": ROLE_ARN,
        "Input": json.dumps(api_input, separators=(",", ":")),
        "DeadLetterConfig": {"Arn": DLQ_ARN},
        "RetryPolicy": {
            "MaximumEventAgeInSeconds": 300,
            "MaximumRetryAttempts": 2,
        },
    }


def upsert_schedule(
    scheduler,
    *,
    name: str,
    crawler_slug: str,
    expression: str,
    state: str,
    description: str,
    action_after_completion: str = "NONE",
) -> None:
    request = {
        "Name": name,
        "GroupName": GROUP_NAME,
        "Description": description,
        "ScheduleExpression": expression,
        "ScheduleExpressionTimezone": "UTC",
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "Target": target(crawler_slug, name),
        "State": state,
        "ActionAfterCompletion": action_after_completion,
    }
    try:
        scheduler.get_schedule(Name=name, GroupName=GROUP_NAME)
    except scheduler.exceptions.ResourceNotFoundException:
        scheduler.create_schedule(**request)
        operation = "created"
    else:
        scheduler.update_schedule(**request)
        operation = "updated"
    print(f"{operation}: {name} {expression} {state}")


def provision_recurring(scheduler) -> None:
    for name, slug, expression, state in SCHEDULES:
        upsert_schedule(
            scheduler,
            name=name,
            crawler_slug=slug,
            expression=expression,
            state=state,
            description=f"Aperture GEO crawler schedule for {slug}",
        )


def schedule_update_arguments(current):
    keys = (
        "Name", "GroupName", "ScheduleExpression", "ScheduleExpressionTimezone", "Target",
        "FlexibleTimeWindow", "State", "Description", "StartDate", "EndDate", "KmsKeyArn",
        "ActionAfterCompletion",
    )
    return {key: current[key] for key in keys if key in current}


def spread_existing_daily(scheduler, connection, *, start_date=None):
    """Change only timing and synchronize the schedule shown in the admin console."""
    plans = []
    for name, slug, expression, _ in SCHEDULES:
        old = schedule_update_arguments(scheduler.get_schedule(Name=name, GroupName=GROUP_NAME))
        if old.get("ScheduleExpressionTimezone", "UTC") != "UTC":
            raise ValueError(f"Expected UTC for {name}")
        new = {**old, "ScheduleExpression": expression}
        if start_date and (not old.get("StartDate") or old["StartDate"] < start_date):
            if old.get("EndDate") and old["EndDate"] <= start_date:
                raise ValueError(f"{name} ends before the requested cutover")
            new["StartDate"] = start_date
        plans.append((slug, old, new))
    changed = []
    try:
        with connection() as conn:
            for slug, old, new in plans:
                row = conn.execute(
                    "UPDATE crawler_agents SET schedule=%s WHERE slug=%s RETURNING id",
                    (f"10 {DAILY_SLOTS[slug]} * * *", slug),
                ).fetchone()
                if not row:
                    raise ValueError(f"Missing crawler: {slug}")
                if new != old:
                    scheduler.update_schedule(**new)
                    changed.append(old)
    except Exception:
        for old in reversed(changed):
            try:
                scheduler.update_schedule(**old)
            except ClientError as error:
                print(f"Could not restore {old['Name']}: {error.response['Error']['Code']}")
        raise
    for slug, _, new in plans:
        print(f"{slug}: {new['ScheduleExpression']} UTC ({new['State']})")


def provision_preflight(scheduler) -> None:
    run_at = datetime.now(timezone.utc) + timedelta(minutes=1)
    expression = f"at({run_at.strftime('%Y-%m-%dT%H:%M:%S')})"
    upsert_schedule(
        scheduler,
        name="geo-eventbridge-preflight",
        crawler_slug="research-coder",
        expression=expression,
        state="ENABLED",
        description="One-time EventBridge to AgentCore integration test",
        action_after_completion="DELETE",
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--preflight",
        action="store_true",
        help="Create a one-time test one minute in the future instead of recurring schedules.",
    )
    mode.add_argument("--spread-daily", action="store_true",
                      help="Redistribute the six existing schedules and sync their admin display.")
    parser.add_argument("--start-tomorrow", action="store_true",
                        help="Begin the redistributed schedules at the next UTC day.")
    args = parser.parse_args()
    if args.start_tomorrow and not args.spread_daily:
        parser.error("--start-tomorrow requires --spread-daily")
    scheduler = boto3.client("scheduler", region_name=REGION)
    if args.preflight:
        provision_preflight(scheduler)
    elif args.spread_daily:
        from backend.database import USE_AURORA_DATA_API, connection
        if not USE_AURORA_DATA_API:
            parser.error("--spread-daily requires the configured Aurora environment")
        tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        spread_existing_daily(scheduler, connection, start_date=tomorrow if args.start_tomorrow else None)
    else:
        provision_recurring(scheduler)


if __name__ == "__main__":
    main()
