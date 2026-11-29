#!/usr/bin/env bash
# Runs infra/bootstrap's Terraform from a fresh shell (DEPLOY.md, steps 1, 5, 6, 9 and 11).
#
#   ./scripts/bootstrap.sh plan  [name=value ...]   show what would change
#   ./scripts/bootstrap.sh apply [name=value ...]   show it, ask, then change it
#   ./scripts/bootstrap.sh output [NAME]            print an output (one output: raw)
#   ./scripts/bootstrap.sh destroy                  remove everything bootstrap made
#
# Made for AWS CloudShell, where nothing from an earlier session can be counted on. Each
# run gets Terraform if it's missing, runs `terraform init` with its plugins in /tmp
# (the CloudShell home folder holds only 1 GB), looks up the repository's OIDC subject on
# GitHub, and remembers every setting in infra/bootstrap/settings.auto.tfvars.json, next
# to terraform.tfstate. So a later step passes only what it adds (for example
# grafana_account_id=...), and a setting given once is never dropped by accident.
# `name=` with no value takes a setting out. None of the settings is secret.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIR="$REPO/infra/bootstrap"
SETTINGS="$DIR/settings.auto.tfvars.json"
WORK="${HOA_TF_WORK:-/tmp/hoa-portal-bootstrap}"
TF_VERSION=1.13.4
# From https://releases.hashicorp.com/terraform/1.13.4/terraform_1.13.4_SHA256SUMS
TF_SHA256_amd64=98aa516201e948306698efd9954ab4cc0d1227c2578ba56245898b5f679e590b
TF_SHA256_arm64=a17bde150a4d6c9e7ece063ab634c07723b8242e078f3ae9017486277d6690c4
SETTABLE="region github_repo github_subject_prefix email_domain create_github_oidc_provider grafana_account_id grafana_external_id web_domain document_storage board_email_domain"

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nError: %s\n' "$*" >&2; exit 1; }

usage() { sed -n '2,8p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 2; }
command="${1:-}"
[ $# -gt 0 ] && shift
case "$command" in plan | apply | output | destroy) ;; *) usage ;; esac

command -v aws > /dev/null || die "the AWS CLI isn't installed. Run this in AWS CloudShell."
command -v python3 > /dev/null || die "python3 is needed (CloudShell has it)."
mkdir -p "$WORK"

# --- Terraform --------------------------------------------------------------------------

tf_ok() {
  "$1" version -json 2> /dev/null | python3 -c '
import json, sys
v = tuple(int(x) for x in json.load(sys.stdin)["terraform_version"].split("-")[0].split("."))
sys.exit(v < (1, 10))'
}

TF=""
if command -v terraform > /dev/null && tf_ok terraform; then
  TF=terraform
elif [ -x "$WORK/bin/terraform" ] && tf_ok "$WORK/bin/terraform"; then
  TF="$WORK/bin/terraform"
else
  case "$(uname -m)" in
    x86_64) arch=amd64 sum=$TF_SHA256_amd64 ;;
    aarch64 | arm64) arch=arm64 sum=$TF_SHA256_arm64 ;;
    *) die "install Terraform 1.10 or newer, then run this again." ;;
  esac
  [ "$(uname -s)" = Linux ] || die "install Terraform 1.10 or newer, then run this again."
  say "Downloading Terraform $TF_VERSION to $WORK/bin (kept until the session ends)"
  zip="$WORK/terraform_${TF_VERSION}_linux_$arch.zip"
  curl -fsSL -o "$zip" \
    "https://releases.hashicorp.com/terraform/$TF_VERSION/terraform_${TF_VERSION}_linux_$arch.zip"
  echo "$sum  $zip" | sha256sum -c --quiet - || die "the Terraform download didn't match its checksum."
  python3 -c 'import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extract("terraform", sys.argv[2])' \
    "$zip" "$WORK/bin"
  chmod +x "$WORK/bin/terraform"
  rm -f "$zip"
  TF="$WORK/bin/terraform"
fi

# Plugins (the AWS provider is several hundred MB) go to /tmp, not the home folder.
export TF_DATA_DIR="$WORK/terraform"
export TF_IN_AUTOMATION=1
cd "$DIR"

say "Checking the AWS sign-in"
account="$(aws sts get-caller-identity --query Account --output text)" \
  || die "the AWS CLI isn't signed in. Open AWS CloudShell from the console and run this there."
echo "AWS account $account"

say "Preparing Terraform"
"$TF" init -input=false > "$WORK/init.log" 2>&1 || { cat "$WORK/init.log"; die "terraform init failed (above)."; }

has_state() { [ -s terraform.tfstate ] && [ -n "$("$TF" state list 2> /dev/null)" ]; }

if [ "$command" = output ]; then
  has_state || die "there's no terraform.tfstate in $DIR. Run this from the clone where step 1 was done."
  [ $# -gt 0 ] || exec "$TF" output
  "$TF" output -raw "$1" 2> /dev/null || exec "$TF" output "$1" # -raw takes strings only
fi

# --- Settings -----------------------------------------------------------------------------

setting() {
  python3 - "$SETTINGS" "$1" << 'EOF'
import json, os, sys
path, name = sys.argv[1:]
data = json.load(open(path)) if os.path.exists(path) else {}
value = data.get(name, "")
print(str(value).lower() if isinstance(value, bool) else value)
EOF
}

save() { # save NAME VALUE; an empty VALUE removes NAME
  python3 - "$SETTINGS" "$1" "$2" << 'EOF'
import json, os, sys
path, name, value = sys.argv[1:]
data = json.load(open(path)) if os.path.exists(path) else {}
if value == "":
    data.pop(name, None)
elif name == "create_github_oidc_provider":
    data[name] = value.lower() in ("true", "1", "yes")
else:
    data[name] = value
with open(path, "w") as f:
    json.dump(data, f, indent=2, sort_keys=True)
    f.write("\n")
EOF
}

if [ "$command" != destroy ]; then
  for arg in "$@"; do # check them all before saving any
    case "$arg" in *=*) ;; *) die "\"$arg\" isn't name=value. Settings: $SETTABLE" ;; esac
    name="${arg%%=*}"
    case " $SETTABLE " in *" $name "*) ;; *) die "unknown setting \"$name\". Settings: $SETTABLE" ;; esac
  done
  for arg in "$@"; do save "${arg%%=*}" "${arg#*=}"; done
elif [ $# -gt 0 ]; then
  die "destroy takes no settings; it uses the ones remembered in $SETTINGS."
fi

if [ -z "$(setting region)" ]; then save region "${HOA_REGION:-us-east-1}"; fi

repo="$(setting github_repo)"
if [ -z "$repo" ]; then
  url="$(git -C "$REPO" remote get-url origin 2> /dev/null || true)"
  repo="$(printf '%s' "$url" | sed -nE 's#^(https://|git@)github\.com[:/]([^/]+/[^/]+)/?$#\2#p' | sed 's/\.git$//')"
  [ -n "$repo" ] || die "couldn't tell the GitHub repository from this clone. Add github_repo=OWNER/REPO."
  save github_repo "$repo"
fi

# The repository may use GitHub's immutable OIDC subject (owner and repository ids in the
# token). Look it up every time, so the deploy role always trusts the right subject.
sub="$(curl -fsS --max-time 20 "https://api.github.com/repos/$repo/actions/oidc/customization/sub" 2> /dev/null || true)"
prefix="$(printf '%s' "$sub" | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except ValueError:
    print("?"); sys.exit()
print(d.get("sub_claim_prefix", "") if d.get("use_immutable_subject") else "")' 2> /dev/null || echo "?")"
if [ "$prefix" = "?" ]; then
  if [ -n "$(setting github_subject_prefix)" ]; then
    echo "Couldn't read the repository's OIDC subject from GitHub; using the remembered one."
  else
    echo "Couldn't read the repository's OIDC subject from GitHub. If DEPLOY.md, step 1, shows"
    echo "it uses the immutable subject, add github_subject_prefix=... (its sub_claim_prefix)."
  fi
else
  save github_subject_prefix "$prefix"
fi

if [ -z "$(setting create_github_oidc_provider)" ]; then
  if has_state; then
    if "$TF" state list | grep -qx 'aws_iam_openid_connect_provider.github\[0\]'; then made=true; else made=false; fi
  elif aws iam list-open-id-connect-providers --output text | grep -q token.actions.githubusercontent.com; then
    made=false # another project already added GitHub's provider to this account
  else
    made=true
  fi
  save create_github_oidc_provider "$made"
fi

if ! has_state && aws s3api head-bucket --bucket "hoa-portal-tfstate-$account" > /dev/null 2>&1; then
  die "this AWS account is already set up, but $DIR has no terraform.tfstate.
Run this from the clone where step 1 was first done, or put that terraform.tfstate here."
fi

say "Settings (remembered in infra/bootstrap/settings.auto.tfvars.json)"
cat "$SETTINGS"

# --- Plan, then apply only on a typed yes -------------------------------------------------

plan="$WORK/bootstrap.plan"
flags=(-input=false -out="$plan")
[ "$command" = destroy ] && flags+=(-destroy)
say "Planning"
"$TF" plan "${flags[@]}"

"$TF" show -json "$plan" > "$WORK/plan.json"
summary="$(python3 - "$WORK/plan.json" << 'EOF'
import json, sys
plan = json.load(open(sys.argv[1]))
add = change = remove = 0
risky = []
for rc in plan.get("resource_changes", []):
    actions = rc["change"]["actions"]
    if actions in (["no-op"], ["read"]):
        continue
    add += "create" in actions
    change += actions == ["update"]
    remove += "delete" in actions
    if "delete" in actions or actions == ["update"]:
        risky.append(f"  {rc['address']}: {' and '.join(actions)}")
print(f"{add} {change} {remove}")
print("\n".join(risky))
EOF
)"
read -r add change remove <<< "$(head -n1 <<< "$summary")"
risky="$(tail -n +2 <<< "$summary")"

if [ "$add$change$remove" = 000 ]; then
  echo
  echo "Nothing to change."
  exit 0
fi
if [ "$command" != destroy ] && [ -n "$risky" ]; then
  echo
  echo "WARNING: this changes or removes something that already exists:"
  echo "$risky"
  echo "If you didn't mean that, a setting is probably missing. Type no, then add it, for"
  echo "example: ./scripts/bootstrap.sh plan grafana_account_id=... grafana_external_id=..."
fi
if [ "$command" = plan ]; then
  echo
  echo "That's a plan only. To make these changes, run: ./scripts/bootstrap.sh apply"
  exit 0
fi
echo
# Read from the terminal, not stdin, so a pasted command can't answer it by accident.
read -rp "Make these changes ($add to add, $change to change, $remove to remove)? Type yes: " answer < /dev/tty
[ "$answer" = yes ] || die "nothing was changed."
"$TF" apply -input=false "$plan"
rm -f "$plan"
