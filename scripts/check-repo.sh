#!/usr/bin/env bash
# Repository hygiene, run in CI: nothing secret is tracked, and the files a
# reviewer is promised exist.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
fail=0
bad() { echo "FAIL: $*"; fail=1; }

# 1. No environment files or device state in git.
tracked="$(git ls-files)"
grep -Eq '(^|/)\.env($|\.)' <<<"$(grep -v '\.env\.example$' <<<"$tracked" || true)" && bad ".env file is tracked"
grep -Eq '\.db(-wal|-shm)?$' <<<"$tracked" && bad "a device state database is tracked"

# 2. Nothing that looks like a live credential. The shared test vectors and the
#    local dev server's fixed development values are the only exceptions.
scan="$(grep -v -e '^schema/vectors/' -e '^edge/local/dev-server.ts$' -e '^scripts/check-repo.sh$' <<<"$tracked" || true)"
if [[ -n "$scan" ]]; then
  hits="$(xargs grep -nE \
    -e 'KEY[0-9A-Za-z]{20,}_[0-9A-Za-z]{10,}' \
    -e 'DEVICE_SECRET[[:space:]]*=[[:space:]]*["'"'"']?[0-9a-f]{64}' \
    -e 'FLEET_ADMIN_TOKEN[[:space:]]*=[[:space:]]*["'"'"']?[0-9a-f]{32,}' \
    -e 'DEVICE_MASTER_KEY_[A-Z0-9]+[[:space:]]*=[[:space:]]*["'"'"']?[0-9a-f]{32,}' \
    <<<"$scan" 2>/dev/null || true)"
  [[ -n "$hits" ]] && { echo "$hits"; bad "something that looks like a credential is tracked"; }
fi

# 3. Deliverables exist.
for f in README.md BENCHMARK.md LICENSE .env.example opencode.json tui.json docs/DEMO.md schema/telemetry.v1.schema.json \
         edge/package-lock.json edge/ingest/telnyx.toml edge/api/telnyx.toml bench/plan.json; do
  [[ -f "$f" ]] || bad "missing $f"
done

# 4. Dependencies are pinned exactly.
if grep -nE '"[~^]|"\*"|"latest"' edge/package.json edge/ingest/package.json edge/api/package.json; then
  bad "a package.json dependency is not pinned to an exact version"
fi

# 5. The deploy script's placeholder guard still works (regression test for the
#    first deploy, where a `grep REPLACE_ME` guard matched the manifests' own
#    comment lines and could never pass).
if ! out="$(scripts/test-bootstrap-guard.sh 2>&1)"; then
  echo "$out"
  bad "scripts/test-bootstrap-guard.sh failed"
fi
#    And the script sets up an account that is not the author's (the manifests are
#    committed holding the author's ids), against a stand-in CLI.
if ! out="$(scripts/test-bootstrap-account.sh 2>&1)"; then
  echo "$out"
  bad "scripts/test-bootstrap-account.sh failed"
fi

# 6. Not a failure, but nothing should be published with these still in place.
todo="$(grep -c 'TODO(author)' README.md BENCHMARK.md docs/*.md | grep -v ':0$' || true)"
if [[ -n "$todo" ]]; then
  echo "note: sections still waiting on the author (TODO(author) markers per file):"
  sed 's/^/  /' <<<"$todo"
fi

[[ $fail -eq 0 ]] && echo "repository checks passed"
exit $fail
