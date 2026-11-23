#!/usr/bin/env bash
# Lets the portal add files to its Dropbox folder (DEPLOY.md, step 13).
#
#   ./scripts/dropbox-allow-adding.sh
#
# Made for AWS CloudShell, but works anywhere with the AWS CLI signed in to the account.
# It reads the Dropbox app's key and secret from the deployed secret, has you approve the
# app's new permission in Dropbox, and stores the new refresh token in the secret with
# DROPBOX_CAN_ADD turned on. The token is never shown. Run the Deploy workflow afterwards.
set -euo pipefail

# HOA_REGION, not AWS_REGION: CloudShell sets AWS_REGION to whichever region its tab is in.
REGION="${HOA_REGION:-us-east-1}"
SECRET_ID="${SECRET_ID:-hoa-portal/production}"

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nError: %s\n' "$*" >&2; exit 1; }

command -v aws > /dev/null || die "the AWS CLI isn't installed. Run this in AWS CloudShell."
command -v python3 > /dev/null || die "python3 is needed (CloudShell has it)."

say "Checking the AWS sign-in"
aws sts get-caller-identity --query Arn --output text \
  || die "the AWS CLI isn't signed in. Open AWS CloudShell from the console and run this there."

umask 077
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

say "Reading the portal's secret ($SECRET_ID in $REGION)"
aws secretsmanager get-secret-value --region "$REGION" --secret-id "$SECRET_ID" \
  --query SecretString --output text > "$work/secret.json"
key="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get("DROPBOX_APP_KEY", ""))' "$work/secret.json")"
[ -n "$key" ] || die "the secret has no DROPBOX_APP_KEY. Set Dropbox up first (DEPLOY.md, step 4)."

cat << TEXT

1. In the Dropbox App Console (https://www.dropbox.com/developers/apps), open the
   portal's app, then its Permissions tab. Tick files.content.write and press Submit.
2. Open this link, signed in to the Dropbox account that holds the HOA folder (the one
   that connected the portal before), and press Allow:

   https://www.dropbox.com/oauth2/authorize?client_id=$key&response_type=code&token_access_type=offline

TEXT
# Read from the terminal, not stdin, so a pasted command can't answer it by accident.
read -rsp "3. Paste the access code Dropbox shows you (it isn't shown): " code < /dev/tty
echo
[ -n "$code" ] || die "no code was pasted; nothing was changed."

# The app secret and the code go to Dropbox from Python, not on a command line.
CODE="$code" python3 - "$work/secret.json" "$work/new.json" << 'PY'
import base64, json, os, sys, urllib.error, urllib.parse, urllib.request

src, dst = sys.argv[1:]
secret = json.load(open(src))
auth = base64.b64encode(f"{secret['DROPBOX_APP_KEY']}:{secret['DROPBOX_APP_SECRET']}".encode())
req = urllib.request.Request(
    "https://api.dropboxapi.com/oauth2/token",
    data=urllib.parse.urlencode({"grant_type": "authorization_code", "code": os.environ["CODE"]}).encode(),
    headers={"Authorization": "Basic " + auth.decode()},
)
try:
    body = json.load(urllib.request.urlopen(req, timeout=30))
except urllib.error.HTTPError as exc:
    sys.exit(f"\nError: Dropbox refused the code ({exc.code}). Run this again for a new one; nothing was changed.")
scope = body.get("scope")  # Dropbox lists what the token may do; None: it didn't say
if scope is not None and "files.content.write" not in scope.split():
    sys.exit(
        "\nError: the app still can't add files: tick files.content.write on its Permissions\n"
        "tab, press Submit, and run this again. Nothing was changed."
    )
secret["DROPBOX_REFRESH_TOKEN"] = body["refresh_token"]
secret["DROPBOX_CAN_ADD"] = "true"
with open(dst, "w") as f:
    json.dump(secret, f, indent=2)
PY

say "Storing the new token in the secret"
aws secretsmanager put-secret-value --region "$REGION" --secret-id "$SECRET_ID" \
  --secret-string "file://$work/new.json" --query VersionId --output text > /dev/null

echo
echo "Done. Run the Deploy workflow from the Actions tab, so the portal reads the new secret."
echo "Then the Documents page shows Add documents to board, management and admin members."
