#!/usr/bin/env bash
# Deploys one commit of the portal to AWS. Both ways of deploying run this same script,
# so they can't drift apart: GitHub Actions (.github/workflows/deploy.yml) and AWS
# CodeBuild (infra/codebuild/buildspec.yml, DEPLOY.md step 7). Each runs the checks first.
#
# It needs the AWS CLI signed in with the deploy role's permissions, Terraform, Docker
# and jq, and these in the environment:
#
#   AWS_REGION       the portal's region
#   TF_STATE_BUCKET  infra/bootstrap's state bucket (bootstrap output github_variables)
#   IMAGE_TAG        the git commit being deployed
#
# and the portal's settings under their GitHub variable names (HOA_NAME, EMAIL_FROM, ...;
# SETTINGS below lists them). An unset one means infra/app's default. With
# DEPLOY_SETTINGS_PARAMETER set, they're read instead from that SSM parameter, one JSON
# object (CodeBuild; scripts/deploy-settings.sh writes it).
#
# Optional: LOCAL_IMAGE, an image the checks already built, pushed instead of building
# again; DEPLOY_MODE=plan, which only shows what a deploy would change.
#
# The order matters: the tasks function moves to the new code and migrates the database
# before the web function changes, so a failed migration leaves the web pages as they were.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NAME=hoa-portal
SETTINGS="HOA_NAME EMAIL_FROM EMAIL_PROVIDER EMAIL_DOMAIN MANAGEMENT_SUBJECT_PREFIX INBOX_ADDRESS
PLATFORM_EMAIL_FROM PLATFORM_EMAIL_PROVIDER PLATFORM_EMAIL_REPLY_TO PLATFORM_SMTP_USERNAME
SIGNUP_NOTIFY_EMAILS SIGNUPS_PER_DAY TRIAL_DAYS TERMS_VERSION SIGNUP_BY_REQUEST DROPBOX_CONNECT
STRIPE_PLAN_PRICE_ID STRIPE_SETUP_PRICE_ID STRIPE_PLAN_WORDS STRIPE_SETUP_WORDS WEB_DOMAIN
DOCUMENT_BUCKET DOCUMENT_KMS_KEY_ARN BOARD_EMAIL_DOMAIN BOARD_EMAIL_BUCKET CUSTOM_DOMAIN
CUSTOM_DOMAIN_CERTIFICATE_ARN"

step() { printf '\n==> %s\n' "$*"; }
# GitHub shows ::error:: and ::warning:: lines as annotations; elsewhere they read plainly.
error() { if [ "${GITHUB_ACTIONS:-}" = true ]; then echo "::error::$*"; else echo "ERROR: $*"; fi; }
warning() { if [ "${GITHUB_ACTIONS:-}" = true ]; then echo "::warning::$*"; else echo "WARNING: $*"; fi; }
die() { error "$*"; exit 1; }

: "${AWS_REGION:?set AWS_REGION to the portal region}"
: "${TF_STATE_BUCKET:?set TF_STATE_BUCKET to the infra/bootstrap state bucket}"
: "${IMAGE_TAG:?IMAGE_TAG is the git commit being deployed}"
MODE="${DEPLOY_MODE:-deploy}"
case "$MODE" in deploy | plan) ;; *) die "DEPLOY_MODE is deploy or plan, not $MODE." ;; esac
export AWS_REGION AWS_DEFAULT_REGION="$AWS_REGION" TF_IN_AUTOMATION=1

# --- Settings ---------------------------------------------------------------------------
if [ -n "${DEPLOY_SETTINGS_PARAMETER:-}" ]; then
  step "Reading the portal's settings from $DEPLOY_SETTINGS_PARAMETER"
  json="$(aws ssm get-parameter --name "$DEPLOY_SETTINGS_PARAMETER" \
    --query Parameter.Value --output text)"
  jq -e 'type == "object"' <<< "$json" > /dev/null || die "$DEPLOY_SETTINGS_PARAMETER isn't a JSON object."
  unknown="$(jq -r --arg known "$SETTINGS" \
    '($known | split("\\s+"; "")) as $k | keys[] | select(. as $n | $k | index($n) | not)' <<< "$json")"
  [ -z "$unknown" ] || die "unknown settings in $DEPLOY_SETTINGS_PARAMETER: $unknown"
  for setting in $SETTINGS; do
    export "$setting=$(jq -r --arg k "$setting" '.[$k] // "" | tostring' <<< "$json")"
  done
  jq -r 'keys | "Set: " + join(", ")' <<< "$json"
fi
# The GitHub variable FOO is Terraform's foo; unset is "", which infra/app reads as its default.
for setting in $SETTINGS; do
  export "TF_VAR_$(tr '[:upper:]' '[:lower:]' <<< "$setting")=${!setting:-}"
done
export TF_VAR_image_tag="$IMAGE_TAG"

account="$(aws sts get-caller-identity --query Account --output text)"
registry="$account.dkr.ecr.$AWS_REGION.amazonaws.com"
image="$registry/$NAME:$IMAGE_TAG"

# --- Image ------------------------------------------------------------------------------
if [ "$MODE" = deploy ]; then
  step "Build and push the image"
  # Tags are immutable and builds aren't byte-for-byte reproducible, so a re-run for the
  # same commit reuses the image it pushed the first time.
  if aws ecr describe-images --repository-name "$NAME" \
    --image-ids imageTag="$IMAGE_TAG" > /dev/null 2>&1; then
    echo "The image for $IMAGE_TAG is already in ECR."
  else
    aws ecr get-login-password | docker login --username AWS --password-stdin "$registry"
    if [ -n "${LOCAL_IMAGE:-}" ]; then
      docker tag "$LOCAL_IMAGE" "$image"
    else
      # --provenance=false: Lambda only accepts single-platform image manifests.
      docker build -f "$REPO/Dockerfile.lambda" --platform linux/amd64 --provenance=false \
        -t "$image" "$REPO"
    fi
    docker push "$image"
  fi
fi

step "Find the secret's current version"
# Passed to the functions as SECRET_VERSION, so a new secret value (DEPLOY.md, step 4)
# changes their configuration and Lambda starts fresh instances that read it. Reads only
# the secret's metadata, never its value.
TF_VAR_secret_version="$(aws secretsmanager describe-secret --secret-id "$NAME/production" \
  | jq -r '(.VersionIdsToStages // {}) | to_entries[]
           | select(.value | index("AWSCURRENT")) | .key')"
export TF_VAR_secret_version

step "Find the web address's certificate"
# The ISSUED certificate infra/bootstrap made for the domain (DEPLOY.md, step 9), for
# WEB_DOMAIN or for CUSTOM_DOMAIN's zone. Only its ARN, from the listing.
zone="$TF_VAR_web_domain"
if [ -z "$zone" ] && [ -n "$TF_VAR_custom_domain" ] && [ -z "$TF_VAR_custom_domain_certificate_arn" ]; then
  zone="${TF_VAR_custom_domain#*.}"
fi
if [ -n "$zone" ]; then
  [[ "$zone" =~ ^[a-z0-9.-]+$ ]] || die "$zone isn't a domain in lower case."
  arn="$(aws acm list-certificates --certificate-statuses ISSUED \
    --query "CertificateSummaryList[?DomainName=='$zone'].CertificateArn | [0]" --output text)"
  if [ -z "$arn" ] || [ "$arn" = "None" ]; then
    die "No ISSUED certificate for $zone in $AWS_REGION yet. DEPLOY.md, step 9, says how to check it."
  fi
  export TF_VAR_web_certificate_arn="$arn"
  echo "$arn"
else
  echo "None needed."
fi

# --- One deploy at a time ---------------------------------------------------------------
# GitHub Actions runs one at a time by itself (the workflow's concurrency group). In
# CodeBuild, a build waits here for any earlier build of the same project still running,
# so two quick merges deploy in order and never migrate at the same time.
if [ -n "${CODEBUILD_BUILD_ID:-}" ]; then
  project="${CODEBUILD_BUILD_ID%%:*}"
  mine="$(aws codebuild batch-get-builds --ids "$CODEBUILD_BUILD_ID" --query 'builds[0].buildNumber' --output text)"
  for _ in $(seq 180); do # 60 minutes, the longest a build may run
    ids="$(aws codebuild list-builds-for-project --project-name "$project" --sort-order DESCENDING \
      --query 'ids[0:20]' --output text | tr '\t' ' ')"
    # shellcheck disable=SC2086 # the ids are one word each
    earlier="$(aws codebuild batch-get-builds --ids $ids --output json | jq --argjson mine "$mine" \
      '[.builds[] | select(.buildStatus == "IN_PROGRESS" and .buildNumber < $mine)] | length')"
    [ "$earlier" = 0 ] && break
    echo "Waiting for an earlier deploy to finish."
    sleep 20
  done
  [ "$earlier" = 0 ] || die "an earlier deploy is still running after an hour."
fi

# --- Terraform ----------------------------------------------------------------------------
cd "$REPO/infra/app"
terraform init -input=false -backend-config="bucket=$TF_STATE_BUCKET" -backend-config="region=$AWS_REGION"

if [ "$MODE" = plan ]; then
  step "What a deploy of $IMAGE_TAG would change (nothing is changed)"
  terraform plan -input=false
  exit 0
fi

step "Update the tasks function"
# Only the function that runs migrations (and the policy that lets it read the secret), so
# the web function keeps the previous code until they've run.
terraform apply -input=false -auto-approve \
  -target=aws_lambda_function.tasks -target=aws_iam_role_policy.lambda

step "Migrate the database"
# On a first deploy the tasks function's policy is seconds old, and IAM can take a little
# while to apply it. Reading the secret is the first thing the function does, before it
# touches the database, so retrying on that one refusal is safe. AWS_MAX_ATTEMPTS=1: a
# timed-out invoke must not start a second migration.
for attempt in 1 2 3 4 5 6; do
  AWS_MAX_ATTEMPTS=1 aws lambda invoke --function-name "$NAME-tasks" --cli-binary-format raw-in-base64-out \
    --cli-read-timeout 900 --cli-connect-timeout 30 \
    --payload '{"task": "migrate"}' --log-type Tail result.json > invoke.json
  if grep -q 'AccessDeniedException.*GetSecretValue' result.json && [ "$attempt" -lt 6 ]; then
    echo "The function can't read the secret yet (IAM is still applying its policy); retrying in 10s."
    sleep 10
    continue
  fi
  break
done
cat result.json
echo
if jq -e '.FunctionError' invoke.json > /dev/null; then
  jq -r '.LogResult' invoke.json | base64 -d
  rm -f result.json invoke.json
  die "the migration failed (above). The web pages are still on the previous code."
fi
if grep -q 'newer than this code' result.json; then
  warning "The database is at a newer migration than this code, so no migration ran. Fine for a rollback; if this change adds a migration, see DEPLOY.md, Rolling back."
fi
rm -f result.json invoke.json

step "Apply infrastructure"
terraform apply -input=false -auto-approve

step "Check the site answers"
api="$(terraform output -raw api_endpoint)"
url="$(terraform output -raw url)"
ok() { for _ in $(seq "$2"); do curl -fsS "$1/healthz" && return 0; sleep 10; done; return 1; }
ok "$api" 5 || die "the portal doesn't answer at $api/healthz."
echo
if [ "$url" != "$api" ] && ! ok "$url" 18; then
  # A new web address (DEPLOY.md, step 9) can take a few minutes to reach DNS.
  warning "The portal answers at $api but not yet at $url. Check again in a few minutes; DEPLOY.md, step 9, says what to look at."
fi
echo
echo "Deployed $IMAGE_TAG to $url"
if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  echo "Deployed $IMAGE_TAG to $url" >> "$GITHUB_STEP_SUMMARY"
fi
