#!/usr/bin/env bash
# Creates the portal's first administrator (DEPLOY.md, step 8).
#
#   ./scripts/create-admin.sh you@example.com
#
# Made for AWS CloudShell, but works anywhere with the AWS CLI signed in to the account.
# It reads DATABASE_URL from the deployed secret, so nothing needs pasting, sets up its own
# Python 3.12+ environment in ~/.hoa-portal-venv the first time, and then asks for the new
# administrator's password. Safe to run again: it says so if the account already exists.
set -euo pipefail

# HOA_REGION, not AWS_REGION: CloudShell sets AWS_REGION to whichever region its tab is in.
REGION="${HOA_REGION:-us-east-1}"
SECRET_ID="${SECRET_ID:-hoa-portal/production}"
VENV="${HOA_VENV:-$HOME/.hoa-portal-venv}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\nError: %s\n' "$*" >&2; exit 1; }

email="${1:-}"
if [ -z "$email" ]; then
  # Read from the terminal, not stdin, so a pasted command can't answer it by accident.
  read -rp "Email address for the administrator: " email < /dev/tty
fi
case "$email" in *@*.*) ;; *) die "\"$email\" doesn't look like an email address." ;; esac

command -v aws > /dev/null || die "the AWS CLI isn't installed. Run this in AWS CloudShell."

say "Checking the AWS sign-in"
aws sts get-caller-identity --query Arn --output text \
  || die "the AWS CLI isn't signed in. Open AWS CloudShell from the console and run this there."

say "Finding Python 3.12 or newer"
python=""
for candidate in python3.13 python3.12 python3; do
  if command -v "$candidate" > /dev/null \
    && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2> /dev/null; then
    python="$candidate"
    break
  fi
done
if [ -z "$python" ]; then
  command -v dnf > /dev/null || die "Python 3.12 or newer is needed. Install it, then run this again."
  say "Installing Python 3.12 (CloudShell keeps it only until the session ends)"
  sudo dnf install -y -q python3.12 python3.12-pip
  python=python3.12
fi
"$python" --version

if [ ! -x "$VENV/bin/python" ] || ! "$VENV/bin/python" -c 'import sys; sys.exit(sys.version_info < (3, 12))'; then
  say "Creating a Python environment in $VENV"
  rm -rf "$VENV"
  "$python" -m venv "$VENV"
fi

say "Installing the portal's code and libraries (a minute or two the first time)"
"$VENV/bin/python" -m pip install --quiet --upgrade pip
# PYTHONWARNINGS hides setuptools' notice about editable installs; errors still show.
PYTHONWARNINGS=ignore "$VENV/bin/python" -m pip install --quiet -e "$REPO" \
  || die "installing the portal's libraries failed; the lines above say why."

say "Reading the database address from Secrets Manager ($SECRET_ID in $REGION)"
DATABASE_URL="$(
  aws secretsmanager get-secret-value --region "$REGION" --secret-id "$SECRET_ID" \
    --query SecretString --output text \
    | "$VENV/bin/python" -c 'import json, sys; print(json.load(sys.stdin).get("DATABASE_URL", ""))'
)" || die "couldn't read the secret. Check step 4 stored it in $REGION."
[ -n "$DATABASE_URL" ] || die "the secret has no DATABASE_URL. Add it as in DEPLOY.md, step 4."
export DATABASE_URL

say "Creating the administrator $email"
echo "Choose a password of at least 12 characters. It isn't shown as you type."
cd "$REPO"
"$VENV/bin/python" -m app.cli create-admin "$email" < /dev/tty

echo
echo "Done. Sign in at the portal's address with $email and that password."
