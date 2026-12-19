#!/usr/bin/env bash
# Build dist/datahub_autopilot-<version>.zip for manual installs (README, Quick start, step 3).
set -euo pipefail
cd "$(dirname "$0")/.."

version=$(python3 -c "import json; print(json.load(open('custom_components/datahub_autopilot/manifest.json'))['version'])")
mkdir -p dist
rm -f "dist/datahub_autopilot-${version}.zip"
(cd custom_components && zip -qr "../dist/datahub_autopilot-${version}.zip" datahub_autopilot -x '*/__pycache__/*')
echo "built dist/datahub_autopilot-${version}.zip"
