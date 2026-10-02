#!/usr/bin/env bash
# Run a Python command inside the Docker sandbox (see lib.sh for the guarantees).
#
# Usage: docker-sandbox/run-python.sh [python-args...]
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

sandbox_check_docker
image="$(sandbox_image)"
sandbox_run "$image" --interactive --tty -- python "$@"
