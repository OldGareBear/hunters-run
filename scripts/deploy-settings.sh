#!/usr/bin/env bash
# The portal's settings for deploys from AWS CodeBuild (DEPLOY.md, step 7), kept in one
# SSM parameter: the same names and values as the GitHub variables in step 5.
#
#   ./scripts/deploy-settings.sh show                    print them
#   ./scripts/deploy-settings.sh set NAME=value ...      change some (NAME= removes one)
#   ./scripts/deploy-settings.sh copy-from-live          fill them in from the portal as
#                                                        it's deployed now
#   ./scripts/deploy-settings.sh deploy-with [github|codebuild]
#                                                        which way merges deploy (shows
#                                                        it, or switches it)
#
# Made for AWS CloudShell. None of these is secret; secrets stay in Secrets Manager.
# A change takes effect at the next deploy.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NAME=hoa-portal
PARAMETER="/$NAME/deploy-settings"
BOOTSTRAP_SETTINGS="$REPO/infra/bootstrap/settings.auto.tfvars.json"

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nError: %s\n' "$*" >&2; exit 1; }
usage() { sed -n '2,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 2; }

command="${1:-}"
[ $# -gt 0 ] && shift
case "$command" in show | set | copy-from-live | deploy-with) ;; *) usage ;; esac
command -v aws > /dev/null || die "the AWS CLI isn't installed. Run this in AWS CloudShell."
command -v python3 > /dev/null || die "python3 is needed (CloudShell has it)."

# The portal's region, not CloudShell's: HOA_REGION, else the one bootstrap remembers.
REGION="${HOA_REGION:-}"
if [ -z "$REGION" ] && [ -f "$BOOTSTRAP_SETTINGS" ]; then
  REGION="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get("region", ""))' "$BOOTSTRAP_SETTINGS")"
fi
REGION="${REGION:-us-east-1}"
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION"

# The names scripts/deploy.sh reads, so a typo is caught here and not at the next deploy.
KNOWN="$(sed -n '/^SETTINGS="/,/"$/p' "$REPO/scripts/deploy.sh" | tr -d '"' | sed 's/^SETTINGS=//' | tr -s ' \n' ' ')"

current() {
  aws ssm get-parameter --name "$PARAMETER" --query Parameter.Value --output text 2> /dev/null \
    || die "there's no $PARAMETER in $REGION yet. Run DEPLOY.md, step 7's first command."
}

store() { # store JSON: shows what changes, then writes it
  local old
  old="$(current)"
  python3 - "$old" "$1" << 'EOF'
import json, sys
old, new = (json.loads(a) for a in sys.argv[1:])
changes = [(k, old.get(k), new.get(k)) for k in sorted(old.keys() | new.keys()) if old.get(k) != new.get(k)]
for k, a, b in changes:
    print(f"  {k}: {a!r} -> {b!r}" if a is not None and b is not None
          else f"  {k}: added, {b!r}" if a is None else f"  {k}: removed (was {a!r})")
if not changes:
    print("  nothing changes")
EOF
  aws ssm put-parameter --name "$PARAMETER" --type String --overwrite --value "$1" > /dev/null
  echo "Saved in $PARAMETER ($REGION). The next deploy uses them."
}

case "$command" in
  deploy-with)
    ROUTE="/$NAME/deploy-with"
    aws ssm get-parameter --name "$ROUTE" > /dev/null 2>&1 \
      || die "there's no $ROUTE in $REGION yet. Run DEPLOY.md, step 7's first command."
    if [ $# -gt 0 ]; then
      case "$1" in github | codebuild) ;; *) die "deploy-with takes github or codebuild." ;; esac
      aws ssm put-parameter --name "$ROUTE" --type String --overwrite --value "$1" > /dev/null
    fi
    now="$(aws ssm get-parameter --name "$ROUTE" --query Parameter.Value --output text)"
    if [ "$now" = codebuild ]; then
      echo "Merges to main deploy through AWS CodeBuild. GitHub Actions skips its deploy."
    else
      echo "Merges to main deploy through GitHub Actions. CodeBuild skips the builds pushes start."
    fi
    echo "Starting a deploy by hand works either way: the Deploy workflow on GitHub, or Start build in CodeBuild."
    ;;

  show)
    current | python3 -c 'import json, sys; print(json.dumps(json.load(sys.stdin), indent=2, sort_keys=True))'
    ;;

  set)
    [ $# -gt 0 ] || die "give at least one NAME=value."
    old="$(current)"
    new="$(python3 - "$old" "$KNOWN" "$@" << 'EOF'
import json, sys
data, known = json.loads(sys.argv[1]), sys.argv[2].split()
for arg in sys.argv[3:]:
    name, sep, value = arg.partition("=")
    if not sep:
        sys.exit(f'"{arg}" isn\'t NAME=value.')
    if name not in known:
        sys.exit(f'unknown setting "{name}". Settings: {" ".join(known)}')
    if value == "":
        data.pop(name, None)
    else:
        data[name] = value
print(json.dumps(data, sort_keys=True))
EOF
)" || exit 1
    say "Changes"
    store "$new"
    ;;

  copy-from-live)
    # Reads the settings back from what the last deploy made: the web function's
    # configuration (names as in infra/app/main.tf) and its custom domain. Only
    # configuration, never the secret's value.
    say "Reading the deployed web function in $REGION"
    config="$(aws lambda get-function-configuration --function-name "$NAME-web" --output json)" \
      || die "couldn't read $NAME-web in $REGION. Set HOA_REGION if the portal is elsewhere."
    custom="$(python3 -c '
import json, sys, urllib.parse
env = json.load(sys.stdin).get("Environment", {}).get("Variables", {})
host = urllib.parse.urlparse(env.get("BASE_URL", "")).hostname or ""
print("" if ".execute-api." in host else host)' <<< "$config")"
    domain_cert=""
    if [ -n "$custom" ]; then
      domain_cert="$(aws apigatewayv2 get-domain-name --domain-name "$custom" \
        --query 'DomainNameConfigurations[0].CertificateArn' --output text)"
    fi
    zone_cert=""
    web="$(python3 -c 'import json, sys; print(json.load(sys.stdin).get("Environment", {}).get("Variables", {}).get("WEB_DOMAIN", ""))' <<< "$config")"
    zone="${web:-${custom#*.}}"
    if [ -n "$custom" ] && [ -n "$zone" ]; then
      zone_cert="$(aws acm list-certificates --certificate-statuses ISSUED \
        --query "CertificateSummaryList[?DomainName=='$zone'].CertificateArn | [0]" --output text)"
    fi
    email_domain=""
    if [ -f "$BOOTSTRAP_SETTINGS" ]; then
      email_domain="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get("email_domain", ""))' "$BOOTSTRAP_SETTINGS")"
    fi
    new="$(CONFIG="$config" python3 - "$KNOWN" "$custom" "$domain_cert" "$zone_cert" "$email_domain" << 'EOF'
import json, os, sys
known, custom, domain_cert, zone_cert, email_domain = sys.argv[1].split(), *sys.argv[2:]
env = json.loads(os.environ["CONFIG"]).get("Environment", {}).get("Variables", {})
# Same name on the function, except these (infra/app/main.tf, env_all).
renamed = {"DOCUMENT_BUCKET": "S3_BUCKET", "DOCUMENT_KMS_KEY_ARN": "S3_KMS_KEY_ID"}
data = {}
for name in known:
    value = env.get(renamed.get(name, name), "")
    if value:
        data[name] = value
if custom:
    data["CUSTOM_DOMAIN"] = custom
    # Found by the deploy itself when the domain is in Route 53 with bootstrap's certificate.
    if domain_cert and domain_cert != "None" and domain_cert != zone_cert:
        data["CUSTOM_DOMAIN_CERTIFICATE_ARN"] = domain_cert
if email_domain:
    data["EMAIL_DOMAIN"] = email_domain
print(json.dumps(data, sort_keys=True))
EOF
)"
    say "Settings found (compare them with GitHub's variables, step 5, if you can)"
    python3 -c 'import json, sys; print(json.dumps(json.load(sys.stdin), indent=2, sort_keys=True))' <<< "$new"
    echo
    read -rp "Save these as the settings CodeBuild deploys with? Type yes: " answer < /dev/tty
    [ "$answer" = yes ] || die "nothing was changed."
    say "Changes"
    store "$new"
    ;;
esac
