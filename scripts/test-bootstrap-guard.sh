#!/usr/bin/env bash
# Regression test for the deploy guard, run by scripts/check-repo.sh.
#
# What broke on the first deploy: bootstrap-telnyx.sh refused to ship with
# "telnyx.toml still has REPLACE_ME values" even though every value was filled
# in. The guard was `grep -q REPLACE_ME` over both manifests, and both
# manifests document the placeholders in a COMMENT, so the guard always fired.
#
# The guard now lives in scripts/check-placeholders.sh (value-aware), which is
# what this test exercises. No Telnyx account needed. GUARD_UNDER_TEST can point
# at another implementation to compare behaviour — the old guard fails
# scenarios 1 and 2 below, which is exactly how it was shown to be broken.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GUARD="${GUARD_UNDER_TEST:-$ROOT/scripts/check-placeholders.sh}"
WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
fail=0
bad() { echo "FAIL: $*"; fail=1; }

# A manifest with every value filled in, whose comments mention REPLACE_ME the
# same way the real ones do.
cat > "$WORK/filled.toml" <<'EOF'
# telemetry-ingest — owner of the Device actor type.
#
# `scripts/bootstrap-telnyx.sh` fills in the two REPLACE_ME values. To do it by hand:
#   FLEET_KV id    telnyx-edge storage kv create --name fieldlink

[storage.kv.FLEET_KV]
id = "884381e4-d6e0-4b60-83e6-237c47f4833f"

[env_vars]
INGEST_URL = "https://telemetry-ingest-38c48e0d-a.telnyxcompute.com" # was REPLACE_ME_INGEST_URL
EOF

# A manifest with two real unfilled placeholders.
cat > "$WORK/unfilled.toml" <<'EOF'
[storage.kv.FLEET_KV]
id = "REPLACE_ME_KV_NAMESPACE_ID"

[env_vars]
INGEST_URL = 'REPLACE_ME_INGEST_URL'
EOF

# 1. A fully filled manifest passes, comments and all. (The old guard failed
#    here: `grep -q REPLACE_ME` cannot tell a comment from a value.)
if ! "$GUARD" "$WORK/filled.toml" >/dev/null 2>&1; then
  bad "filled.toml: guard fires on comment-only mentions of REPLACE_ME (the first-deploy bug)"
fi

# 2. Real placeholders are caught, and the report names the file and the tokens.
if out="$("$GUARD" "$WORK/unfilled.toml" 2>&1)"; then
  bad "unfilled.toml: guard did not fire on real placeholder values"
else
  grep -q "unfilled.toml" <<<"$out"              || bad "guard output does not name the file: $out"
  grep -q "REPLACE_ME_KV_NAMESPACE_ID" <<<"$out" || bad "guard output does not name REPLACE_ME_KV_NAMESPACE_ID: $out"
  grep -q "REPLACE_ME_INGEST_URL" <<<"$out"      || bad "guard output does not name REPLACE_ME_INGEST_URL: $out"
fi

# 3. A missing file is a failure, not a silent pass.
"$GUARD" "$WORK/does-not-exist.toml" >/dev/null 2>&1 && bad "missing file: guard passed"

# 4. The repo's real manifests. After a deploy they are filled and pass; on a
#    fresh clone they fail, but only ever on the four documented tokens.
if ! out="$("$GUARD" "$ROOT/edge/ingest/telnyx.toml" "$ROOT/edge/api/telnyx.toml" 2>&1)"; then
  while IFS= read -r tok; do
    [[ -z "$tok" ]] && continue
    case "$tok" in
      REPLACE_ME_KV_NAMESPACE_ID|REPLACE_ME_INGEST_FUNC_ID|REPLACE_ME_API_FUNC_ID|REPLACE_ME_INGEST_URL) ;;
      (*) bad "unexpected placeholder reported in a real manifest: $tok" ;;
    esac
  done <<<"$(grep -oE 'REPLACE_ME[A-Z0-9_]+' <<<"$out" | sort -u)"
fi

[[ $fail -eq 0 ]] && echo "bootstrap guard tests passed"
exit $fail
