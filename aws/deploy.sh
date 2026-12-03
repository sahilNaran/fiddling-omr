#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Deploys the sheet reader to AWS Lambda, checks it, re-arms it, or takes it down.
# The same script serves the deploy workflow and a person at a terminal.
#
#   aws/deploy.sh NAME REGION           build the arm64 image, push it, deploy it by digest
#   aws/deploy.sh NAME REGION smoke     check the live service end to end
#   aws/deploy.sh NAME REGION rearm     undo a tripped breaker (never done on its own)
#   aws/deploy.sh NAME REGION destroy   remove the reader, its files, and its images
#
# Production is NAME fiddling-reader, REGION eu-west-2. Needs the AWS CLI, Docker with
# buildx (deploy only), python3 (smoke only), and AWS credentials. OMR_TOKEN carries the
# bearer token: required on the first deploy, kept from the last one if unset after that.
# Every template parameter takes its default on each deploy; READER_PARAMETERS overrides
# some for that deploy only, as space-separated Key=Value pairs.
set -euo pipefail

if [ $# -lt 2 ]; then
  sed -n '4,15p' "$0" >&2
  exit 2
fi
name=$1
region=$2
action=${3:-deploy}
here=$(cd "$(dirname "$0")" && pwd)
service=$(dirname "$here")
export AWS_REGION=$region AWS_DEFAULT_REGION=$region AWS_PAGER=""

case $name in
  fiddling-reader|fiddling-reader-*) ;;
  *) echo "The name must start with fiddling-reader." >&2; exit 2 ;;
esac

account=$(aws sts get-caller-identity --query Account --output text)
# Public workflow logs mustn't show the account id.
if [ "${GITHUB_ACTIONS:-}" = true ]; then
  echo "::add-mask::$account"
fi

output() {
  aws cloudformation describe-stacks --stack-name "$name" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}

tripped() {
  # Prints the functions whose reserved concurrency is 0.
  for fn in "$name-api" "$name-worker"; do
    limit=$(aws lambda get-function-concurrency --function-name "$fn" \
      --query ReservedConcurrentExecutions --output text 2>/dev/null || true)
    if [ "$limit" = 0 ]; then
      echo "$fn"
    fi
  done
}

warn_if_tripped() {
  stopped=$(tripped)
  if [ -n "$stopped" ]; then
    echo "The breaker has tripped: $(echo "$stopped" | tr '\n' ' ')can't run." >&2
    echo "Find out why first (the alarms and logs say), then run: $0 $name $region rearm" >&2
    return 1
  fi
}

deploy() {
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' EXIT

  echo "Registry stack $name-registry"
  aws cloudformation deploy --stack-name "$name-registry" \
    --template-file "$here/registry.yaml" \
    --parameter-overrides "Name=$name" \
    --tags project=fiddling --no-fail-on-empty-changeset >/dev/null

  registry="$account.dkr.ecr.$region.amazonaws.com"
  repository="$registry/$name"
  tag="$(date -u +%Y%m%d%H%M%S)-$(git -C "$service" rev-parse --short HEAD 2>/dev/null || echo local)"
  aws ecr get-login-password | docker login --username AWS --password-stdin "$registry" >/dev/null

  echo "Building and pushing the arm64 image ($tag)"
  # Lambda refuses the attestation manifests buildx adds by default.
  docker buildx build --platform linux/arm64 --provenance=false --sbom=false \
    --tag "$repository:$tag" --metadata-file "$tmp/build.json" --push --quiet "$service" >/dev/null
  digest=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["containerimage.digest"])' "$tmp/build.json")
  docker image rm "$repository:$tag" >/dev/null 2>&1 || true

  # Parameters go through a private file, so the token is never on a command line.
  boundary=""
  if aws iam get-policy --policy-arn "arn:aws:iam::$account:policy/fiddling-reader-boundary" >/dev/null 2>&1; then
    boundary="arn:aws:iam::$account:policy/fiddling-reader-boundary"
  fi
  # Every parameter is set on every deploy, from the template's defaults unless
  # READER_PARAMETERS names it, so the template stays the record of what's live.
  READER_DIGEST="$repository@$digest" READER_BOUNDARY="$boundary" python3 - "$tmp/parameters.json" "$here/reader.yaml" <<'PY'
import json, os, re, sys
values, name, inside = {}, None, False
for line in open(sys.argv[2]):
    if line.startswith("Parameters:"):
        inside = True
    elif inside and re.match(r"^\S", line):
        break
    elif inside and (m := re.match(r"^  (\w+):\s*$", line)):
        name = m.group(1)
    elif inside and name and (m := re.match(r"^    Default:\s*(.*?)\s*$", line)):
        values[name] = m.group(1).strip('"')
for pair in os.environ.get("READER_PARAMETERS", "").split():
    key, _, value = pair.partition("=")
    values[key] = value
values["ImageUri"] = os.environ["READER_DIGEST"]
values["PermissionsBoundary"] = os.environ["READER_BOUNDARY"]
pairs = [f"{k}={v}" for k, v in values.items()]
if os.environ.get("OMR_TOKEN"):
    pairs.append(f"Token={os.environ['OMR_TOKEN']}")
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(pairs, f)
PY
  if [ -z "${OMR_TOKEN:-}" ] && ! aws cloudformation describe-stacks --stack-name "$name" >/dev/null 2>&1; then
    echo "Set OMR_TOKEN for the first deploy." >&2
    exit 1
  fi

  echo "Reader stack $name"
  aws cloudformation deploy --stack-name "$name" \
    --template-file "$here/reader.yaml" \
    --parameter-overrides "file://$tmp/parameters.json" \
    --capabilities CAPABILITY_NAMED_IAM \
    --tags project=fiddling --no-fail-on-empty-changeset >/dev/null
  echo "Deployed $tag"
  echo "Function URL: $(output FunctionUrl)"
  warn_if_tripped || true
}

smoke() {
  warn_if_tripped
  OMR_URL=$(output FunctionUrl) python3 "$here/smoke.py" "$here/smoke-page.jpg"
}

rearm() {
  for fn in "$name-api" "$name-worker"; do
    aws lambda delete-function-concurrency --function-name "$fn"
  done
  # So a fresh flood trips it again.
  daily=$(aws cloudwatch describe-alarms --alarm-names "$name-api-daily" \
    --query 'MetricAlarms[0].StateValue' --output text 2>/dev/null || true)
  for alarm in "$name-api-flood" "$name-api-daily" "$name-worker-flood"; do
    aws cloudwatch set-alarm-state --alarm-name "$alarm" --state-value OK \
      --state-reason "Re-armed by deploy.sh" >/dev/null
  done
  echo "Re-armed: both functions can run again."
  if [ "$daily" = ALARM ]; then
    echo "The daily cap had tripped. It counts a whole day, so it trips again until that" >&2
    echo "day's requests have passed out of its count: check before relying on this." >&2
  fi
}

destroy() {
  if aws cloudformation describe-stacks --stack-name "$name" >/dev/null 2>&1; then
    bucket=$(output Bucket)
    if [ -n "$bucket" ] && [ "$bucket" != None ]; then
      aws s3 rm "s3://$bucket" --recursive --quiet || true
    fi
    aws cloudformation delete-stack --stack-name "$name"
    aws cloudformation wait stack-delete-complete --stack-name "$name"
    echo "Removed $name"
  fi
  if aws cloudformation describe-stacks --stack-name "$name-registry" >/dev/null 2>&1; then
    aws cloudformation delete-stack --stack-name "$name-registry"
    aws cloudformation wait stack-delete-complete --stack-name "$name-registry"
    echo "Removed $name-registry"
  fi
}

case $action in
  deploy) deploy ;;
  smoke) smoke ;;
  rearm) rearm ;;
  destroy) destroy ;;
  *) echo "Unknown action $action: use deploy, smoke, rearm, or destroy." >&2; exit 2 ;;
esac
