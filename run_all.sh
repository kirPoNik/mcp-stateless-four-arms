#!/usr/bin/env bash
# Run every deterministic experiment and capture output into results/.
# No dependencies, no network, no API key.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p results
for e in exp1_routing_cost exp2_cache exp3_instance_independence \
         exp4_header_trust exp5_cachescope_leak exp6_requeststate \
         exp7_metadata_integrity; do
  echo "=============================================================="
  echo "  $e"
  echo "=============================================================="
  python3 -m "experiments.$e" 2>&1 | tee "results/${e%%_*}.txt"
  echo
done
echo "All deterministic experiments complete. Output in results/."
