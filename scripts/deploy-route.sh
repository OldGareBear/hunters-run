#!/usr/bin/env bash
# Prints which way a merge to main is deployed right now: "github" (GitHub Actions) or
# "codebuild" (AWS CodeBuild). Both read it before deploying, so exactly one of them
# deploys each merge. The switch is one SSM parameter, set with
# ./scripts/deploy-settings.sh deploy-with github|codebuild (DEPLOY.md, step 7).
#
# No parameter means "github": CodeBuild was never set up (infra/bootstrap, codebuild=on).
# So does a deploy role that may not read it yet: bootstrap hasn't been applied since this
# switch was added, so CodeBuild can't have been set up either.
set -euo pipefail

: "${AWS_REGION:?set AWS_REGION to the portal region}"
PARAMETER="/hoa-portal/deploy-with"
err="$(mktemp)"
trap 'rm -f "$err"' EXIT

status=0
route="$(aws ssm get-parameter --region "$AWS_REGION" --name "$PARAMETER" --query Parameter.Value --output text 2> "$err")" || status=$?
if [ "$status" -ne 0 ]; then
  if grep -qE "ParameterNotFound|AccessDenied" "$err"; then
    echo github
    exit 0
  fi
  cat "$err" >&2
  exit 1
fi
case "$route" in
  github | codebuild) echo "$route" ;;
  *)
    echo "$PARAMETER is $route, not github or codebuild." >&2
    exit 1
    ;;
esac
