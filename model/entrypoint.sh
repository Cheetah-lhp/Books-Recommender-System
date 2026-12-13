#!/bin/sh
set -eu

cd /app
MODEL_RUN_ID="${MODEL_RUN_ID:-retrain-v2}"
case "$MODEL_RUN_ID" in
  retrain-v2) python scripts/setup_model_bundle.py ;;
  remote-demo) python scripts/setup_demo.py ;;
  *) echo "Unsupported MODEL_RUN_ID: $MODEL_RUN_ID" >&2; exit 1 ;;
esac
exec books-recommender serve --run-id "$MODEL_RUN_ID" --host 0.0.0.0 --port 8001
