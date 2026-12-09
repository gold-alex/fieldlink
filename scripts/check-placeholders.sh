#!/usr/bin/env bash
# check-placeholders.sh <telnyx.toml>...
#
# The ship-guard behind scripts/bootstrap-telnyx.sh. Exit 1 and list every
# manifest value that is still an unfilled placeholder, one per line as
#   <file>:<line number>:<line content>
# so the caller (and a human) can see exactly which file and which token.
#
# A placeholder is a quoted VALUE that starts with REPLACE_ME:
#   id = "REPLACE_ME_KV_NAMESPACE_ID"
# The same word in a comment is documentation, not a placeholder: both shipped
# manifests mention the tokens in their header comments ("bootstrap-telnyx.sh
# fills in the ... REPLACE_ME values"), and the first version of this guard was
# a bare `grep -q REPLACE_ME` that could therefore never pass.
set -uo pipefail
status=0
for f in "$@"; do
  if [[ ! -f "$f" ]]; then
    printf '%s: file not found\n' "$f"
    status=1
    continue
  fi
  # Anchored on a TOML key assignment, so `id = "REPLACE_ME_..."` matches and
  # `# ... REPLACE_ME ...` does not (a comment line has no key before its `=`).
  hits="$(grep -nE '^[[:space:]]*[A-Za-z_][A-Za-z0-9_]*[[:space:]]*=[[:space:]]*["'"'"']REPLACE_ME[A-Z0-9_]*["'"'"']' "$f" || true)"
  [[ -z "$hits" ]] && continue
  while IFS= read -r line; do
    printf '%s:%s\n' "$f" "$line"
  done <<<"$hits"
  status=1
done
exit "$status"
