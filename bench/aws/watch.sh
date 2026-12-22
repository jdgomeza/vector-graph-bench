#!/bin/bash
# State of every launched instance and the last lines of each benchmark log in S3.
cd "$(dirname "$0")"; source "${1:-config.sh}"; N=${2:-4}
if [ -s .last-instance ]; then
  aws ec2 describe-instances --instance-ids $(awk '{print $1}' .last-instance) \
    --query 'Reservations[].Instances[].[InstanceId,Tags[?Key==`Name`]|[0].Value,State.Name,LaunchTime]' --output text
fi
for LOG in $(aws s3 ls "s3://$BUCKET/$PREFIX/bench/logs/" 2>/dev/null | awk '{print $4}' | grep "bench-$TIER-" | sort | tail -10); do
  echo "--- $LOG"
  aws s3 cp "s3://$BUCKET/$PREFIX/bench/logs/$LOG" - | grep -E '^=== |"step"' | tail -$N | cut -c1-220
done
