#!/usr/bin/env bash
# The checks a change must pass before it is deployed. GitHub Actions (ci.yml) and
# AWS CodeBuild (infra/codebuild/buildspec.yml) both run these, so the two can't drift.
#
#   ./scripts/checks.sh lint        ruff, and the code is formatted
#   ./scripts/checks.sh tests       pytest (TEST_DATABASE_URL picks Postgres, else SQLite)
#   ./scripts/checks.sh migrations  every migration applies and reverses on DATABASE_URL,
#                                   an empty Postgres database (its schema is wiped first)
#   ./scripts/checks.sh infra       Terraform is formatted and valid
#   ./scripts/checks.sh image       the Lambda image builds as hoa-portal:ci and loads
set -euo pipefail
cd "$(dirname "$0")/.."

lint() { ruff check . && ruff format --check .; }

tests() { pytest -q; }

migrations() {
  : "${DATABASE_URL:?set DATABASE_URL to an empty Postgres database}"
  psql "${DATABASE_URL/+psycopg/}" -c "drop schema public cascade; create schema public;"
  alembic upgrade head && alembic check && alembic downgrade base
}

infra() {
  terraform fmt -check -diff -recursive infra
  for dir in infra/bootstrap infra/app; do
    terraform -chdir=$dir init -backend=false -input=false
    terraform -chdir=$dir validate
  done
}

image() {
  docker build -f Dockerfile.lambda --platform linux/amd64 --provenance=false -t hoa-portal:ci .
  docker run --rm --entrypoint python hoa-portal:ci -c "import app.lambda_handler, mangum, app.main; print('ok')"
  # Lambda's disk is read-only: the app must load from the compiled files in the
  # image, without compiling anything. Prints how long loading the app takes.
  docker run --rm --read-only --entrypoint python hoa-portal:ci -c "
import sys, time
t = time.perf_counter()
import app.main
print(f'app loaded in {time.perf_counter() - t:.2f}s')
stale = [m.__name__ for m in list(sys.modules.values())
         if (getattr(m, '__file__', '') or '').endswith('.py')
         and m.__name__.startswith('app') and m.__spec__.cached
         and not __import__('os').path.exists(m.__spec__.cached)]
assert not stale, f'not compiled: {stale}'
"
}

case "${1:-}" in
  lint | tests | migrations | infra | image) "$1" ;;
  *)
    echo "usage: $0 lint|tests|migrations|infra|image" >&2
    exit 2
    ;;
esac
