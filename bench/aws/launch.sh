#!/bin/bash
# Start one self-terminating instance per setup in $ENGINES on $TIER; each uploads its results.jsonl to S3.
# Run ./upload.sh first. Watch with ./watch.sh; results land in s3://$BUCKET/$PREFIX/bench/results/.
set -euo pipefail
cd "$(dirname "$0")"; source "${1:-config.sh}"
SPOT_ARGS=()
[ "${SPOT:-0}" = 1 ] && SPOT_ARGS=(--instance-market-options 'MarketType=spot,SpotOptions={SpotInstanceType=one-time,InstanceInterruptionBehavior=terminate}')
: > .last-instance
for E in $ENGINES; do   # one self-terminating instance per setup, all in parallel
  UD=$(mktemp)
  sed -e "s|__BUCKET__|$BUCKET|; s|__PREFIX__|$PREFIX|; s|__TIER__|$TIER|; s|__MEM__|$MEM|; s|__CPUS__|$CPUS|; s|__ENGINE__|$E|; s|__ENGINE_CAP__|$ENGINE_CAP|; s|__MAX_MINUTES__|$MAX_MINUTES|; s|__ENGINE_ENV__|$ENGINE_ENV|" userdata.sh > "$UD"
  ID=$(aws ec2 run-instances "${SPOT_ARGS[@]+"${SPOT_ARGS[@]}"}" \
    --image-id resolve:ssm:/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64 \
    --instance-type "$INSTANCE_TYPE" \
    --iam-instance-profile Name="$ROLE" \
    --instance-initiated-shutdown-behavior terminate \
    --metadata-options HttpTokens=required \
    --block-device-mappings "DeviceName=/dev/xvda,Ebs={VolumeSize=$VOLUME_GB,VolumeType=gp3,Iops=6000,Throughput=500,DeleteOnTermination=true}" \
    --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=db-bench-$TIER-$E},{Key=project,Value=db-bench}]" \
                         'ResourceType=volume,Tags=[{Key=project,Value=db-bench}]' \
    --user-data "file://$UD" --query 'Instances[0].InstanceId' --output text)
  rm -f "$UD"
  echo "$ID $E" >> .last-instance
  echo "launched $ID ($INSTANCE_TYPE, tier $TIER, $E)"
done
echo "follow with ./watch.sh; merge results with ./pull.sh"
