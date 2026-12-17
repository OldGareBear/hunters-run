#!/usr/bin/env bash
# Puts the Terraform release the portal is tested with into DIR, checked against its
# published checksum, unless DIR already has it. Used by scripts/bootstrap.sh (CloudShell)
# and by the CodeBuild deploy (infra/codebuild/buildspec.yml), so both run the same one.
#
#   ./scripts/get-terraform.sh DIR
set -euo pipefail

TF_VERSION=1.13.4
# From https://releases.hashicorp.com/terraform/1.13.4/terraform_1.13.4_SHA256SUMS
TF_SHA256_amd64=98aa516201e948306698efd9954ab4cc0d1227c2578ba56245898b5f679e590b
TF_SHA256_arm64=a17bde150a4d6c9e7ece063ab634c07723b8242e078f3ae9017486277d6690c4

die() { printf '\nError: %s\n' "$*" >&2; exit 1; }

dir="${1:?Usage: $0 DIR}"
if [ -x "$dir/terraform" ] && "$dir/terraform" version | head -n1 | grep -qx "Terraform v$TF_VERSION"; then
  exit 0
fi
case "$(uname -m)" in
  x86_64) arch=amd64 sum=$TF_SHA256_amd64 ;;
  aarch64 | arm64) arch=arm64 sum=$TF_SHA256_arm64 ;;
  *) die "install Terraform 1.10 or newer, then run this again." ;;
esac
[ "$(uname -s)" = Linux ] || die "install Terraform 1.10 or newer, then run this again."
command -v python3 > /dev/null || die "python3 is needed to unpack Terraform."

echo "Downloading Terraform $TF_VERSION to $dir"
mkdir -p "$dir"
zip="$(mktemp -d)/terraform.zip"
curl -fsSL -o "$zip" \
  "https://releases.hashicorp.com/terraform/$TF_VERSION/terraform_${TF_VERSION}_linux_$arch.zip"
echo "$sum  $zip" | sha256sum -c --quiet - || die "the Terraform download didn't match its checksum."
python3 -c 'import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extract("terraform", sys.argv[2])' \
  "$zip" "$dir"
chmod +x "$dir/terraform"
rm -rf "$(dirname "$zip")"
