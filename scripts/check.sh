#!/usr/bin/env bash
# Run Clearbuy's checks before saying a task is done (M1-10).
#
# The same checks as CI (.github/workflows/ci.yml), in CI's order:
#   The checks job:
#     1. uv lock --check
#     2. uv sync --locked
#     3. Ruff format (check only)
#     4. Ruff check
#     5. mypy
#     6. M2-37's orjson review date and import guard, then export
#        the locked dependencies and pip-audit them (4 IDs ignored)
#     7. gitleaks over the whole history (the same image and digest as CI)
#   The arm-image job:
#     8. The identity key pair (CI makes a fresh one; here only if missing)
#     9. The tests through Docker Compose (the tests service, M1-17)
#    10. docker compose down, always
#
# Differences on the laptop, on purpose: the image is built for the laptop's
# own processor, so CI's ARM build and ARM check are left out; the tests get
# APP_ENV=local from compose.yaml (CI adds -e APP_ENV=ci); the laptop's own
# .env (with its role passwords) is used instead of CI's random ones.
#
# CI keeps its own steps. A change to this script or to ci.yml changes both
# in the same pull request (AGENTS.md).

set -euo pipefail

cd "$(dirname "$0")/.."

audit_file="$(mktemp)"

finish() {
  status=$?
  docker compose down || true
  rm -f "$audit_file"
  if [ "$status" -eq 0 ]; then
    echo "ALL CHECKS PASSED"
  else
    echo "CHECKS FAILED"
  fi
  exit "$status"
}
trap finish EXIT

uv lock --check
uv sync --locked
uv run --frozen ruff format --check .
uv run --frozen ruff check .
uv run --frozen mypy
# M2-37 (#29): no fixed orjson release; review date, CF-113 item 136
REVIEW_BY=2027-01-02
today="${TODAY:-$(date +%F)}"  # TODAY lets a test pretend another day
if [[ "$today" > "$REVIEW_BY" ]]; then
  echo "The orjson ignore (M2-37) is past its review date $REVIEW_BY:" >&2
  echo "bring it to the main thread." >&2
  exit 1
fi
# M2-37: our own code must never import orjson, CF-113 item 137
orjson_import='^\s*(from\s+orjson\b|import\s+.*\borjson\b)'
if grep -rnE "$orjson_import" src/procure_pay/; then
  echo "src/procure_pay imports orjson: not allowed (M2-37)" >&2
  exit 1
fi
uv export --frozen --format requirements-txt --no-emit-project \
  -o "$audit_file"
# Exactly four IDs, CF-113 item 135; never add another here.
# orjson 3.13.0 has no fixed release (M2-37).
orjson_ignores=(
  --ignore-vuln PYSEC-2026-4403  # M2-37, review 2027-01-02
  --ignore-vuln PYSEC-2026-4404  # M2-37, review 2027-01-02
  --ignore-vuln PYSEC-2026-4405  # M2-37, review 2027-01-02
  --ignore-vuln PYSEC-2026-4406  # M2-37, review 2027-01-02
)
uv run --frozen pip-audit --disable-pip -r "$audit_file" \
  "${orjson_ignores[@]}"
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/repo" \
  ghcr.io/gitleaks/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f \
  git --redact --verbose /repo
# The identity key pair (CF-113 item 126): made only when missing, so a routine
# check never replaces the laptop's keys.
key_dir="$HOME/.config/clearbuy"
if [ ! -e "$key_dir/identity-private.pem" ]; then
  mkdir -p "$key_dir" && chmod 700 "$key_dir"
  (umask 077; openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 \
    -out "$key_dir/identity-private.pem")
fi
if [ ! -e "$key_dir/identity-public.pem" ]; then
  openssl pkey -in "$key_dir/identity-private.pem" -pubout \
    -out "$key_dir/identity-public.pem"
fi
docker compose run --build --rm -e COVERAGE_FILE=/tmp/.coverage tests pytest
