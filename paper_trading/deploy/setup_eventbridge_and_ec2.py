"""Setup AWS EventBridge Scheduler to start EC2 at 08:30 IST (45 mins before 09:15 open) Mon-Fri.

Note: Requires an AWS IAM profile/user with `scheduler:CreateSchedule`, `iam:PassRole`, and `ec2:StartInstances`/`StopInstances`.
Shutdown is handled safely from inside EC2 right after EOD email + next-day precalc finish (`--auto-shutdown`),
with an optional EventBridge failsafe stop at 16:15 IST.
"""

from __future__ import annotations

import argparse
import json
import boto3


def main() -> None:
    p = argparse.ArgumentParser(description="Create EventBridge Schedules for EC2 BOF Paper Trading")
    p.add_argument("--instance-id", required=True, help="Target EC2 Instance ID (e.g. i-0123456789abcdef0)")
    p.add_argument("--role-arn", required=True, help="IAM Role ARN for EventBridge Scheduler to call ec2:StartInstances/StopInstances")
    p.add_argument("--region", default="ap-south-1")
    p.add_argument("--start-cron", default="cron(30 8 ? * MON-FRI *)", help="08:30 IST Mon-Fri (45 mins before 09:15)")
    p.add_argument("--failsafe-stop-cron", default="cron(15 16 ? * MON-FRI *)", help="16:15 IST Mon-Fri safety stop")
    args = p.parse_args()

    sch = boto3.client("scheduler", region_name=args.region)
    specs = [
        ("bof-paper-ec2-start-0830ist", args.start_cron, "arn:aws:scheduler:::aws-sdk:ec2:startInstances"),
        ("bof-paper-ec2-stop-failsafe-1615ist", args.failsafe_stop_cron, "arn:aws:scheduler:::aws-sdk:ec2:stopInstances"),
    ]
    for name, expr, target_arn in specs:
        payload = {
            "Name": name,
            "ScheduleExpression": expr,
            "ScheduleExpressionTimezone": "Asia/Kolkata",
            "FlexibleTimeWindow": {"Mode": "OFF"},
            "Target": {
                "Arn": target_arn,
                "RoleArn": args.role_arn,
                "Input": json.dumps({"InstanceIds": [args.instance_id]}),
            },
            "State": "ENABLED",
        }
        try:
            sch.update_schedule(**payload)
            print(f"Updated schedule: {name} ({expr} IST)")
        except sch.exceptions.ResourceNotFoundException:
            sch.create_schedule(**payload)
            print(f"Created schedule: {name} ({expr} IST)")


if __name__ == "__main__":
    main()
