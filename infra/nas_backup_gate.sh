#!/usr/bin/env bash
# Свежие копии SIM и Evolution сразу на NAS. Выполняется на сервере перед выкладкой, до любых изменений.
# Локальной замены нет: если NAS недоступен или копия не подтверждена, выкладка останавливается.
set -euo pipefail
READY=${NAS_READY:-/usr/local/bin/vera-nas-backup-ready}
RUNNER=${NAS_RUNNER:-/usr/local/bin/vera-direct-nas-backup}
ROOT=${NAS_ROOT:-/mnt/vera-nas-backup/contabo-direct}

fail() { echo "NAS backup gate: $*" >&2; exit 1; }

for project in sim evolution; do
  "$READY" </dev/null || fail "NAS is not ready before $project"
  result=$("$RUNNER" "$project" </dev/null) || fail "$project backup failed"
  # Ровно одна строка COMPLETE: пропуск (SKIP) свежей копией не считается.
  [[ "$result" =~ ^COMPLETE\ project=$project\ path=($ROOT/$project/contabo-[0-9]{8}T[0-9]{6}Z-[A-Za-z0-9]{6})\ size=([1-9][0-9]*)\ sha256=([0-9a-f]{64})$ ]] \
    || fail "$project returned no fresh receipt"
  path=${BASH_REMATCH[1]} digest=${BASH_REMATCH[3]}
  "$READY" </dev/null || fail "NAS disappeared after $project"
  grep -Fxq "project=$project" "$path/COMPLETE" && grep -Fxq "sha256=$digest" "$path/COMPLETE" \
    || fail "$project receipt does not match COMPLETE"
  grep -Fxq "$digest  $project.dump" "$path/SHA256SUMS" || fail "$project checksum is not recorded"
  if [ "$project" = sim ]; then
    grep -Fxq 'archive_status=verified' "$path/COMPLETE" || fail "sim settings archive is not verified"
  fi
  echo "$result"
done
