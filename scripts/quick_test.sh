#!/usr/bin/env bash
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
"${DIR}/bin/sttctl" PING --config "${DIR}/config.yaml"
"${DIR}/bin/sttctl" STATUS --config "${DIR}/config.yaml"
