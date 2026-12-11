#!/bin/sh
set -eu
while true; do
  code=/app/app.py
  if [ -f /data/release/current.py ]; then code=/data/release/current.py; fi
  set +e
  python "$code"
  rc=$?
  set -e
  [ "$rc" -eq 75 ] || exit "$rc"
done
