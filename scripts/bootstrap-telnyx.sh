#!/usr/bin/env bash
# One-time setup of the FieldLink backend on Telnyx Edge Compute.
#
#   scripts/bootstrap-telnyx.sh           create what is missing, then deploy
#   scripts/bootstrap-telnyx.sh --ship    deploy only (after a code change)
#
# What it does, in order. Every step is skipped if it has already been done,
# so the script is safe to re-run after a failure:
#
#   1. checks telnyx-edge is installed and authenticated
#   2. creates the KV namespace `fieldlink`
#   3. creates two secrets: DEVICE_MASTER_KEY_K1 and FLEET_ADMIN_TOKEN
#   4. registers the two functions (telemetry-ingest, fleet-api) to get their func_ids
#   5. creates the organisation's Telnyx API binding (for SIM status / actions)
#   6. writes those ids into edge/ingest/telnyx.toml and edge/api/telnyx.toml
#   7. ships telemetry-ingest (owner of the Device actor), then fleet-api
#   8. writes INGEST_URL, FLEET_API_URL and FLEET_ADMIN_TOKEN to .env (git-ignored)
#
# The ids it writes into the telnyx.toml files are identifiers, not credentials,
# and are meant to be committed. The two secret values are never written to a
# tracked file: the admin token goes to .env, the master key only to Telnyx.
#
# If a CLI command's output cannot be parsed (the CLI changes between
# releases), the script stops and says which value to set by hand:
#   KV_NAMESPACE_ID=... INGEST_FUNC_ID=... API_FUNC_ID=... INGEST_URL=... FLEET_API_URL=... scripts/bootstrap-telnyx.sh

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INGEST_TOML="$ROOT/edge/ingest/telnyx.toml"
API_TOML="$ROOT/edge/api/telnyx.toml"
ENV_FILE="$ROOT/.env"
UUID_RE='[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
SHIP_ONLY=0
[[ "${1:-}" == "--ship" ]] && SHIP_ONLY=1

say()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
note() { printf '    %s\n' "$*"; }
die()  { printf '\nbootstrap: %s\n' "$*" >&2; exit 1; }

toml_value() { # toml_value <file> <key>  -> the quoted value of the first `key = "..."` line
  # First match only, without `| head` (a closed pipe would trip pipefail).
  sed -nE "/^[[:space:]]*$2[[:space:]]*=[[:space:]]*\"([^\"]*)\".*/{s//\1/p;q;}" "$1"
}
toml_set() { # toml_set <file> <placeholder> <value>
  local tmp; tmp="$(mktemp)"
  sed "s|$2|$3|g" "$1" > "$tmp" && cat "$tmp" > "$1" && rm -f "$tmp"
}
env_set() { # env_set KEY value  -> create or replace KEY in .env
  touch "$ENV_FILE"; chmod 600 "$ENV_FILE"
  local tmp; tmp="$(mktemp)"
  grep -v "^$1=" "$ENV_FILE" > "$tmp" || true
  printf '%s=%s\n' "$1" "$2" >> "$tmp"
  cat "$tmp" > "$ENV_FILE"; rm -f "$tmp"
}
env_get() { [[ -f "$ENV_FILE" ]] && sed -nE "/^$1=(.*)$/{s//\1/p;q;}" "$ENV_FILE" || true; }
invoke_url() { # invoke_url <func_id> -> the function's INVOKE URL as `telnyx-edge list` prints it
  local rows; rows="$(telnyx-edge list 2>/dev/null || true)"
  grep -m 1 -F "$1" <<<"$rows" | grep -oE -m 1 'https://[^[:space:]]+' || true
}

# --- 1. prerequisites --------------------------------------------------------
say "Checking prerequisites"
command -v telnyx-edge >/dev/null || die "telnyx-edge is not installed. See https://developers.telnyx.com/docs/edge-compute"
command -v node >/dev/null || die "node is not installed (needed to bundle the functions)"
command -v openssl >/dev/null || die "openssl is not installed (needed to generate secrets)"
note "$(telnyx-edge --version 2>&1 | sed -n '1p')"
if telnyx-edge auth status 2>&1 | grep -qi "not authenticated"; then
  die "not authenticated. Run: telnyx-edge auth login   (or: telnyx-edge auth api-key set <key>)"
fi
[[ -d "$ROOT/edge/node_modules" ]] || (cd "$ROOT/edge" && npm ci)

if [[ $SHIP_ONLY -eq 0 ]]; then
  # --- 2. KV namespace -------------------------------------------------------
  say "KV namespace"
  KV_ID="${KV_NAMESPACE_ID:-}"
  current="$(toml_value "$INGEST_TOML" id)"
  [[ -z "$KV_ID" && "$current" != REPLACE_ME* ]] && KV_ID="$current"
  if [[ -z "$KV_ID" ]]; then
    out="$(telnyx-edge storage kv create --name fieldlink 2>&1)" || {
      # Most likely it exists from an earlier run: look it up.
      out="$(telnyx-edge storage kv list 2>&1 | grep -i 'fieldlink' || true)"
    }
    KV_ID="$(grep -Eo -m 1 "$UUID_RE" <<<"$out" | sed -n '1p' || true)"
    [[ -n "$KV_ID" ]] || die "could not read the namespace id. Run 'telnyx-edge storage kv list' and re-run with KV_NAMESPACE_ID=<id>"
    note "created or found namespace 'fieldlink'"
  fi
  note "id $KV_ID"

  # --- 3. secrets --------------------------------------------------------------
  say "Secrets"
  existing="$(telnyx-edge secrets list 2>&1 || true)"
  if grep -q "DEVICE_MASTER_KEY_K1" <<<"$existing"; then
    note "DEVICE_MASTER_KEY_K1 already set (left untouched: replacing it would invalidate every device secret)"
  else
    telnyx-edge secrets add DEVICE_MASTER_KEY_K1 "$(openssl rand -hex 32)" >/dev/null
    note "DEVICE_MASTER_KEY_K1 created (the value exists only on Telnyx; device secrets are derived from it)"
  fi
  ADMIN_TOKEN="$(env_get FLEET_ADMIN_TOKEN)"
  if grep -q "FLEET_ADMIN_TOKEN" <<<"$existing" && [[ -n "$ADMIN_TOKEN" ]]; then
    note "FLEET_ADMIN_TOKEN already set and present in .env"
  else
    ADMIN_TOKEN="$(openssl rand -hex 24)"
    telnyx-edge secrets add FLEET_ADMIN_TOKEN "$ADMIN_TOKEN" >/dev/null
    env_set FLEET_ADMIN_TOKEN "$ADMIN_TOKEN"
    note "FLEET_ADMIN_TOKEN created and saved to .env"
  fi

  # --- 4. register functions -----------------------------------------------------
  register() { # register <name> <toml> <placeholder> <override>
    local name="$1" toml="$2" placeholder="$3" id="${4:-}"
    local current; current="$(toml_value "$toml" func_id)"
    [[ -z "$id" && "$current" != REPLACE_ME* ]] && id="$current"
    if [[ -z "$id" ]]; then
      # new-func scaffolds into ./<name>; do that in a scratch directory and keep only the id.
      local scratch; scratch="$(mktemp -d)"
      (cd "$scratch" && telnyx-edge new-func --actor --name="$name" >/dev/null 2>"$scratch/err") \
        || die "new-func failed for $name: $(cat "$scratch/err")"
      id="$(toml_value "$scratch/$name/telnyx.toml" func_id)"
      rm -rf "$scratch"
      [[ "$id" =~ ^$UUID_RE$ ]] || die "could not read func_id for $name. Run 'telnyx-edge list' and re-run with the id set (see header)"
      note "$name registered"
    fi
    toml_set "$toml" "$placeholder" "$id"
    note "$name func_id $id"
    REGISTERED_ID="$id"
  }
  say "Functions"
  register telemetry-ingest "$INGEST_TOML" REPLACE_ME_INGEST_FUNC_ID "${INGEST_FUNC_ID:-}"; INGEST_ID="$REGISTERED_ID"
  register fleet-api "$API_TOML" REPLACE_ME_API_FUNC_ID "${API_FUNC_ID:-}"

  # --- 5. Telnyx API binding -----------------------------------------------------
  say "Telnyx API binding (lets fleet-api read SIM status and data usage)"
  if telnyx-edge bindings get >/dev/null 2>&1; then
    note "binding already exists"
  else
    telnyx-edge bindings create >/dev/null && note "binding created"
  fi

  # --- 6. write ids into the manifests ---------------------------------------------
  say "Writing ids into telnyx.toml"
  INGEST_URL="${INGEST_URL:-$(invoke_url "$INGEST_ID")}"
  [[ -n "$INGEST_URL" ]] || die "could not read the telemetry-ingest invoke URL from 'telnyx-edge list'. Re-run with INGEST_URL=<url> (see header)"
  toml_set "$INGEST_TOML" REPLACE_ME_KV_NAMESPACE_ID "$KV_ID"
  toml_set "$API_TOML" REPLACE_ME_KV_NAMESPACE_ID "$KV_ID"
  toml_set "$API_TOML" REPLACE_ME_INGEST_URL "$INGEST_URL"
  note "edge/ingest/telnyx.toml and edge/api/telnyx.toml updated (commit them)"
fi

say "Checking the manifests for unfilled placeholders"
if unfilled="$("$ROOT/scripts/check-placeholders.sh" "$INGEST_TOML" "$API_TOML")"; then
  note "none"
else
  die "telnyx.toml still has unfilled placeholder values; run without --ship first:
$(sed 's/^/    /' <<<"$unfilled")"
fi

# --- 7. deploy -------------------------------------------------------------------
say "Checking the bundles before shipping"
(cd "$ROOT/edge" && npm run -s bundle)

say "Shipping telemetry-ingest (owns the Device actor)"
telnyx-edge ship --from-dir "$ROOT/edge/ingest" --yes
say "Shipping fleet-api"
telnyx-edge ship --from-dir "$ROOT/edge/api" --yes

# --- 8. local environment ---------------------------------------------------------
# The hosts are read from the CLI, not derived from a template: the INVOKE URL
# column of `telnyx-edge list` is the platform's own statement of the host.
INGEST_ID="$(toml_value "$INGEST_TOML" func_id)"
API_ID="$(toml_value "$API_TOML" func_id)"
INGEST_URL="${INGEST_URL:-$(invoke_url "$INGEST_ID")}"
FLEET_API_URL="${FLEET_API_URL:-$(invoke_url "$API_ID")}"
[[ -n "$INGEST_URL" ]]    || die "could not read the telemetry-ingest invoke URL from 'telnyx-edge list'. Re-run with INGEST_URL=<url> (see header)"
[[ -n "$FLEET_API_URL" ]] || die "could not read the fleet-api invoke URL from 'telnyx-edge list'. Re-run with FLEET_API_URL=<url> (see header)"
env_set INGEST_URL "$INGEST_URL"
env_set FLEET_API_URL "$FLEET_API_URL"

say "Done"
note "ingest      $INGEST_URL/v1/telemetry"
note "dashboard   $FLEET_API_URL/   (paste FLEET_ADMIN_TOKEN from .env)"
note ""
note "Check it:   curl -s $INGEST_URL/health"
note "Next:       ./fieldlink provision <device-id> --sim <sim_card_id> >> .env"
note "            ./fieldlink doctor && ./fieldlink run --require-cellular"
note ""
note "If the URLs above do not answer, 'telnyx-edge list' prints the exact hosts."
