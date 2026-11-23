#!/usr/bin/env bash
# Creates the portal's first administrator (DEPLOY.md, step 8).
#
#   ./scripts/create-admin.sh you@example.com
#
# Made for AWS CloudShell, but works anywhere with the AWS CLI signed in to the account.
# It runs `create-admin` through scripts/portal.sh, which reads DATABASE_URL from the
# deployed secret and sets up its own Python environment the first time, then asks for the
# new administrator's password. Safe to run again: it says so if the account already exists.
set -euo pipefail

email="${1:-}"
if [ -z "$email" ]; then
  # Read from the terminal, not stdin, so a pasted command can't answer it by accident.
  read -rp "Email address for the administrator: " email < /dev/tty
fi
case "$email" in *@*.*) ;; *) printf '\nError: "%s" doesn'"'"'t look like an email address.\n' "$email" >&2; exit 1 ;; esac

echo "Choose a password of at least 12 characters. It isn't shown as you type."
"$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/portal.sh" create-admin "$email"

echo
echo "Done. Sign in at the portal's address with $email and that password."
