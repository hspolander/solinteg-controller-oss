#!/usr/bin/env bash
# Root-owned, read-only wrapper for routine telemetry health checks. Installed at
# /usr/local/bin/solinteg-telemetry-ro (see deploy/solinteg-telemetry-ro.sudoers) so your own
# login user can run passwordless `sudo solinteg-telemetry-ro ...` for routine health checks
# without a general NOPASSWD sudo grant. Runs as root for `logs` and `armed`; `sql` and
# `heartbeat` drop to the solinteg user first (see the comments there). `armed` stays root on
# purpose: a planted symlink at the env path can only surface a line starting
# SOLINTEG_CONTROL_ARMED=.
#
# Every subcommand is a fixed, validated shape — no arbitrary SQL, no arbitrary journalctl
# unit/args — because the sudoers rule that invokes this only restricts WHICH PROGRAM runs
# passwordlessly, not its arguments (see the .sudoers file's comment). This script is what
# actually keeps the passwordless surface to "read-only telemetry checks".
set -euo pipefail

DB=/opt/solinteg/telemetry.db
HEARTBEAT=/opt/solinteg/dispatch-heartbeat.json
ENV_FILE=/opt/solinteg/solinteg.env
# The backup pair was added 2026-09-04. Their journals turned out to be the only way to see why
# an offsite sync was failing (a Backblaze storage cap), and without them the diagnosis needed a
# password prompt every time — for the one pair of units whose entire job is silent overnight
# work, so nobody is watching them live. `systemctl show` needs no privileges and reveals the
# exit status, but not the error.
#
# Deliberately still absent: solinteg-telemetry and solinteg-boot-notify — low-signal, add them
# if they ever matter to you. Keeping this list to units you actually read is the point.
ALLOWED_UNITS="solinteg-dispatch solinteg-poller solinteg-weather solinteg-web solinteg-watchdog solinteg-healthcheck solinteg-heartbeat-ping solinteg-oracle solinteg-backup solinteg-backup-offsite"

usage() {
  echo "usage: $(basename "$0") sql <SELECT ...>" >&2
  echo "       $(basename "$0") logs <unit> <since>   (since like '-30 days')" >&2
  echo "       $(basename "$0") heartbeat" >&2
  echo "       $(basename "$0") armed" >&2
  exit 2
}

[ $# -ge 1 ] || usage

case "$1" in
  sql)
    [ $# -eq 2 ] || usage
    query=$2
    # Strip one harmless trailing terminator (";" plus surrounding whitespace) before checking
    # for a second, chained statement — a bare trailing ";" is normal SQL, not an attack.
    query=$(printf '%s' "$query" | sed -e 's/[[:space:]]*;[[:space:]]*$//')
    # Single read-only statement only. Reject anything that could write, attach another file,
    # load an extension (arbitrary code as root), or chain a second statement. `-readonly` below
    # is what actually stops writes; the keyword list is for ATTACH (read any other database as
    # root) and load_extension (code as root). Keywords are matched as WHOLE TOKENS (since
    # 2026-10-22; before that a substring match refused aliases like n_drops and columns like
    # created_at): SQL can only invoke them as tokens, and comments, quotes and case all leave a
    # non-word character or nothing on each side, so the token match still catches them.
    # `pragma_` stays blocked as a prefix so the pragma table-valued functions do too.
    #
    # 2026-11-11: the sqlite3 CLI (not the library) ships file functions, and until then this
    # wrapper ran them as root: readfile() could read any file and writefile() could write one
    # (e.g. a sudoers file), so the "read-only" wrapper was passwordless root. Three layers now:
    #   1. the banned tokens below include readfile, writefile, edit, fts3_tokenizer, fsdir,
    #      zipfile and sqlar_*;
    #   2. `-safe` (sqlite >= 3.37) refuses readfile/writefile/edit/load_extension/zipfile/
    #      fts3_tokenizer and ATTACH. It does NOT block fsdir(), whose `data` column returns file
    #      contents (checked against sqlite 3.45.1), which is why layer 1 must name fsdir;
    #   3. the query runs as solinteg via runuser, not as root, so a future bypass reaches only
    #      what the services can already read.
    lower=$(printf '%s' "$query" | tr '[:upper:]' '[:lower:]')
    banned='(^|[^a-z0-9_])(pragma|attach|detach|load_extension|vacuum|insert|update|delete|drop|alter|create|readfile|writefile|edit|fts3_tokenizer|fsdir|zipfile)([^a-z0-9_]|$)'
    if [[ "$query" == *";"* ]] || [[ "$lower" == .* ]] || [[ "$lower" =~ $banned ]] || \
       [[ "$lower" =~ (^|[^a-z0-9_])(pragma_|sqlar_) ]]; then
      echo "rejected: only a single read-only SELECT statement is allowed" >&2
      exit 1
    fi
    if [[ ! "$lower" =~ ^[[:space:]]*(select|with)([^a-z0-9_]|$) ]]; then
      echo "rejected: query must start with SELECT or WITH" >&2
      exit 1
    fi
    exec runuser -u solinteg -- sqlite3 -safe -readonly -header -column "$DB" "$query"
    ;;
  logs)
    [ $# -eq 3 ] || usage
    unit=$2
    since=$3
    match=0
    for u in $ALLOWED_UNITS; do [ "$unit" = "$u" ] && match=1 && break; done
    [ "$match" -eq 1 ] || { echo "rejected: unit '$unit' not in the solinteg-* allowlist" >&2; exit 1; }
    if [[ ! "$since" =~ ^-[0-9]+\ (minute|minutes|hour|hours|day|days)$ ]]; then
      echo "rejected: since must look like '-30 days'" >&2
      exit 1
    fi
    exec journalctl -u "$unit" --since "$since" --no-pager
    ;;
  heartbeat)
    [ $# -eq 1 ] || usage
    # As solinteg, not root: /opt/solinteg is solinteg-owned, so the heartbeat path can be
    # swapped for a symlink to /etc/shadow, and a root `cat` made this a passwordless read of
    # any file on the box.
    exec runuser -u solinteg -- cat "$HEARTBEAT"
    ;;
  armed)
    [ $# -eq 1 ] || usage
    # Runs as root, so an empty result means the line is genuinely absent, not a permission
    # failure masquerading as "unset" (a plain non-root read of this 600-permissioned file
    # silently returns empty either way).
    grep -h '^SOLINTEG_CONTROL_ARMED=' "$ENV_FILE" || echo 'SOLINTEG_CONTROL_ARMED=<unset>'
    ;;
  *)
    usage
    ;;
esac
