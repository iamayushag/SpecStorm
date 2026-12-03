#!/bin/sh
# RESTgym provides: API (API slug), HOST, PORT, TIME_BUDGET (minutes).
# The specification is mounted at /specifications/${API}-openapi.json.
# SpecStorm runs until RESTgym stops the container; if it ever exits,
# it is restarted so that the container never terminates early.
while true; do
  python3 /tool/specstorm.py
  echo "SpecStorm exited with code $?, restarting in 1s" >&2
  sleep 1
done
