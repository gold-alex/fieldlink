#!/usr/bin/env bash
# Regression test for bootstrap-telnyx.sh on an account that is not the author's,
# run by scripts/check-repo.sh. No Telnyx account needed: `telnyx-edge` and `npm`
# are stand-ins on PATH that keep their state in a temporary directory.
#
# What was wrong: both telnyx.toml files are committed holding the author's KV
# namespace id, func_ids and ingest URL. The script reused any value that was not
# a REPLACE_ME placeholder and wrote new ones by substituting placeholder text
# that was no longer in the files, so on anybody else's account it created
# nothing and shipped manifests pointing at ids that account does not own.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPT="${BOOTSTRAP_UNDER_TEST:-$ROOT/scripts/bootstrap-telnyx.sh}"
WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
fail=0
bad() { echo "FAIL: $*"; fail=1; }

mkdir -p "$WORK/bin"
cat > "$WORK/bin/telnyx-edge" <<'STUB'
#!/usr/bin/env bash
# A stand-in for the CLI: just enough of each command the bootstrap script calls.
S="$STUB_STATE"; touch "$S/kv" "$S/funcs" "$S/secrets" "$S/calls"
echo "$*" | sed -E 's/(secrets add [A-Z0-9_]+) .*/\1 <value>/' >> "$S/calls"
uuid() { python3 -c 'import uuid; print(uuid.uuid4())'; }
case "$1 ${2:-} ${3:-}" in
  "--version "*)        echo "telnyx-edge stub" ;;
  "auth status "*)      echo "authenticated" ;;
  "storage kv list")    [[ -f "$S/fail-lists" ]] && { echo "error: listing failed"; exit 1; }
                        echo "KV ID   NAME   STATUS"; cat "$S/kv"; echo "Page 1 of 1" ;;
  "storage kv create")  id="$(uuid)"; echo "$id   fieldlink   provision_ok" >> "$S/kv"; echo "created $id" ;;
  "secrets list "*)     cat "$S/secrets" ;;
  "secrets add "*)      echo "$3" >> "$S/secrets" ;;
  "list  ")             [[ -f "$S/fail-lists" ]] && { echo "error: listing failed"; exit 1; }
                        echo "FUNC ID   FUNCTION NAME   STATUS   INVOKE URL"; cat "$S/funcs"; echo "Page 1 of 1" ;;
  "new-func "*)         name="${3#--name=}"; id="$(uuid)"; mkdir -p "$name"
                        printf '[edge_compute]\nfunc_id = "%s"\n' "$id" > "$name/telnyx.toml"
                        # No URL until the first ship, which is the harder case for the script.
                        echo "$id   $name   created" >> "$S/funcs" ;;
  "bindings get "*)     [[ -f "$S/binding" ]] ;;
  "bindings create "*)  touch "$S/binding" ;;
  "ship --from-dir "*)  toml="$3/telnyx.toml"
                        id="$(sed -nE 's/^func_id[[:space:]]*=[[:space:]]*"([^"]*)".*/\1/p' "$toml")"
                        grep -q "^$id " "$S/funcs" || { echo "error: function $id not found in this account"; exit 1; }
                        kv="$(sed -nE 's/^id[[:space:]]*=[[:space:]]*"([^"]*)".*/\1/p' "$toml")"
                        grep -q "^$kv " "$S/kv" || { echo "error: KV namespace $kv not found in this account"; exit 1; }
                        name="$(awk -v i="$id" '$1 == i { print $2 }' "$S/funcs")"
                        grep -v "^$id " "$S/funcs" > "$S/funcs.new"
                        echo "$id   $name   deploy_ok   https://$name-${id:0:8}.example.test" >> "$S/funcs.new"
                        mv "$S/funcs.new" "$S/funcs"
                        { echo "ship $name"; grep -E '^(id|func_id|INGEST_URL)[[:space:]]*=' "$toml"; } >> "$S/shipped" ;;
  *)                    echo "stub: unexpected command: $*" >&2; exit 2 ;;
esac
STUB
printf '#!/usr/bin/env bash\nexit 0\n' > "$WORK/bin/npm"
chmod +x "$WORK/bin/telnyx-edge" "$WORK/bin/npm"

AUTHOR_KV="$(sed -nE 's/^id[[:space:]]*=[[:space:]]*"([^"]*)".*/\1/p' "$ROOT/edge/ingest/telnyx.toml")"
AUTHOR_INGEST="$(sed -nE 's/^func_id[[:space:]]*=[[:space:]]*"([^"]*)".*/\1/p' "$ROOT/edge/ingest/telnyx.toml")"
AUTHOR_API="$(sed -nE 's/^func_id[[:space:]]*=[[:space:]]*"([^"]*)".*/\1/p' "$ROOT/edge/api/telnyx.toml")"
AUTHOR_URL="$(sed -nE 's/^INGEST_URL[[:space:]]*=[[:space:]]*"([^"]*)".*/\1/p' "$ROOT/edge/api/telnyx.toml")"
[[ -n "$AUTHOR_KV" && -n "$AUTHOR_INGEST" && -n "$AUTHOR_API" && -n "$AUTHOR_URL" ]] || bad "could not read the committed manifests"

# A copy of the parts of the repository the script touches, with the script under test in it.
new_repo() { # new_repo <dir>
  mkdir -p "$1/scripts" "$1/edge/ingest" "$1/edge/api" "$1/edge/node_modules" "$1/state"
  cp "$SCRIPT" "$1/scripts/bootstrap-telnyx.sh"
  cp "$ROOT/scripts/check-placeholders.sh" "$1/scripts/"
  cp "$ROOT/edge/ingest/telnyx.toml" "$1/edge/ingest/"
  cp "$ROOT/edge/api/telnyx.toml" "$1/edge/api/"
}
run() { # run <dir> [args]  -> output in <dir>/out, exit status returned
  local dir="$1"; shift
  ( cd "$dir" && env -u INGEST_URL -u FLEET_API_URL -u KV_NAMESPACE_ID -u INGEST_FUNC_ID -u API_FUNC_ID \
      PATH="$WORK/bin:$PATH" STUB_STATE="$dir/state" scripts/bootstrap-telnyx.sh "$@" > "$dir/out" 2>&1 )
}
val() { sed -nE "s/^$2[[:space:]]*=[[:space:]]*\"([^\"]*)\".*/\1/p" "$1"; }

# --- 1. somebody else's account: nothing in it, manifests hold the author's ids ---
A="$WORK/fresh"; new_repo "$A"
run "$A" || { bad "1: the script failed on an empty account"; sed 's/^/    /' "$A/out"; }
kv="$(awk 'NR==1 { print $1 }' "$A/state/kv" 2>/dev/null)"
ingest="$(awk '$2 == "telemetry-ingest" { print $1 }' "$A/state/funcs" 2>/dev/null)"
api="$(awk '$2 == "fleet-api" { print $1 }' "$A/state/funcs" 2>/dev/null)"
url="$(awk '$2 == "telemetry-ingest" { print $4 }' "$A/state/funcs" 2>/dev/null)"
[[ -n "$kv" && -n "$ingest" && -n "$api" ]] || bad "1: the namespace and both functions should have been created in the account"
[[ "$(val "$A/edge/ingest/telnyx.toml" id)" == "$kv" ]] || bad "1: ingest manifest should hold the new namespace id"
[[ "$(val "$A/edge/api/telnyx.toml" id)" == "$kv" ]] || bad "1: api manifest should hold the new namespace id"
[[ "$(val "$A/edge/ingest/telnyx.toml" func_id)" == "$ingest" ]] || bad "1: ingest manifest should hold the new func_id"
[[ "$(val "$A/edge/api/telnyx.toml" func_id)" == "$api" ]] || bad "1: api manifest should hold the new func_id"
[[ -n "$url" && "$(val "$A/edge/api/telnyx.toml" INGEST_URL)" == "$url" ]] || bad "1: api manifest should hold this account's ingest URL"
if grep -qF -e "$AUTHOR_KV" -e "$AUTHOR_INGEST" -e "$AUTHOR_API" -e "$AUTHOR_URL" "$A/edge/ingest/telnyx.toml" "$A/edge/api/telnyx.toml" "$A/state/shipped" 2>/dev/null; then
  bad "1: an id or URL of the author's deployment is still in a manifest, or was shipped"
fi
[[ "$(grep -c '^ship ' "$A/state/shipped" 2>/dev/null)" == 2 ]] || bad "1: both functions should have shipped"
grep -q "INGEST_URL = \"$url\"\|INGEST_URL  = \"$url\"" "$A/state/shipped" 2>/dev/null || bad "1: fleet-api should have shipped with this account's ingest URL"
grep -q "^INGEST_URL=$url$" "$A/.env" 2>/dev/null || bad "1: .env should hold this account's ingest URL"

# --- 2. run it again on the same account: nothing new is created ---
before="$(cat "$A/edge/ingest/telnyx.toml" "$A/edge/api/telnyx.toml")"
run "$A" || { bad "2: the second run failed"; sed 's/^/    /' "$A/out"; }
[[ "$(cat "$A/edge/ingest/telnyx.toml" "$A/edge/api/telnyx.toml")" == "$before" ]] || bad "2: a second run changed the manifests"
[[ "$(wc -l < "$A/state/kv" | tr -d ' ')" == 1 ]] || bad "2: a second run created another namespace"
[[ "$(wc -l < "$A/state/funcs" | tr -d ' ')" == 2 ]] || bad "2: a second run registered another function"
[[ "$(grep -c '^secrets add' "$A/state/calls")" == 2 ]] || bad "2: a second run replaced a secret"

# --- 3. the author's account: it owns every id in the manifests, so nothing changes ---
B="$WORK/owner"; new_repo "$B"
echo "$AUTHOR_KV   fieldlink   provision_ok" > "$B/state/kv"
{ echo "$AUTHOR_INGEST   telemetry-ingest   deploy_ok   $AUTHOR_URL"
  echo "$AUTHOR_API   fleet-api   deploy_ok   https://fleet-api.example.test"; } > "$B/state/funcs"
run "$B" || { bad "3: the script failed on the owner's account"; sed 's/^/    /' "$B/out"; }
cmp -s "$B/edge/ingest/telnyx.toml" "$ROOT/edge/ingest/telnyx.toml" || bad "3: the owner's ingest manifest was changed"
cmp -s "$B/edge/api/telnyx.toml" "$ROOT/edge/api/telnyx.toml" || bad "3: the owner's api manifest was changed"
grep -qE '^(storage kv create|new-func)' "$B/state/calls" && bad "3: something was created in an account that already had everything"

# --- 4. a listing that fails is not read as an empty account ---
C="$WORK/listfail"; new_repo "$C"
echo "$AUTHOR_KV   fieldlink   provision_ok" > "$C/state/kv"; touch "$C/state/fail-lists"
run "$C" && bad "4: the script should stop when it cannot list what the account owns"
cmp -s "$C/edge/ingest/telnyx.toml" "$ROOT/edge/ingest/telnyx.toml" || bad "4: a manifest was changed after a failed listing"
grep -qE '^(storage kv create|new-func|ship)' "$C/state/calls" && bad "4: something was created or shipped after a failed listing"

[[ $fail -eq 0 ]] && echo "bootstrap account test: ok"
exit $fail
