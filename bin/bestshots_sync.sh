#!/bin/bash
# Every 60 s: share claims both ways with a second Mac and bring its finished chunks here.
# Stops when all chunks exist here.
# Usage (from the BestShots data folder): bestshots_sync.sh REMOTE_HOST:REMOTE_DIR TOTAL_PHOTOS
set -u
REMOTE="$1"; TOTAL=$(( ($2 + 4095) / 4096 ))
while true; do
  rsync -a --ignore-existing --include='claim-*' --include='chunk-*.npz' --exclude='*' "$REMOTE/emb/" emb/
  rsync -a --ignore-existing --include='claim-*' --exclude='*' emb/ "$REMOTE/emb/"
  n=$(ls emb/chunk-*.npz 2>/dev/null | wc -l)
  echo "$(date +%H:%M:%S) chunks $n/$TOTAL"
  [ "$n" -ge "$TOTAL" ] && break
  sleep 60
done
