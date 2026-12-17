#!/usr/bin/env bash
# Run a SonarQube analysis of a repository with the dockerised scanner.
#
# Usage: tools/sonar_scan.sh [repo-dir]   (default: this repository)
#
# The repository needs a sonar-project.properties. SONAR_TOKEN is read from the environment or from this
# repository's .env, and is passed to the scanner through the environment, never on a command line.
# SONAR_HOST_URL is the server as the scanner container reaches it; SONAR_NETWORK (optional) is the docker
# network to run the scanner on, e.g. the one the SonarQube container is on. Both come from the environment or .env.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
repo="$(cd "${1:-$here}" && pwd)"

env_value() {
    if [[ -f "$here/.env" ]]; then
        grep -m 1 "^$1=" "$here/.env" | cut -d= -f2- | tr -d '"'"'"'\r' || true
    fi
}
SONAR_TOKEN="${SONAR_TOKEN:-$(env_value SONAR_TOKEN)}"
SONAR_HOST_URL="${SONAR_HOST_URL:-$(env_value SONAR_HOST_URL)}"
SONAR_NETWORK="${SONAR_NETWORK:-$(env_value SONAR_NETWORK)}"
if [[ -z "$SONAR_HOST_URL" ]]; then
    echo "SONAR_HOST_URL is not set (environment or $here/.env)" >&2
    exit 1
fi
if [[ -z "${SONAR_TOKEN:-}" ]]; then
    echo "SONAR_TOKEN is not set (environment or $here/.env)" >&2
    exit 1
fi
export SONAR_TOKEN

if [[ ! -f "$repo/sonar-project.properties" ]]; then
    echo "No sonar-project.properties in $repo" >&2
    exit 1
fi

network=()
[[ -n "$SONAR_NETWORK" ]] && network=(--network "$SONAR_NETWORK")
exec docker run --rm \
    "${network[@]}" \
    --user "$(id -u):$(id -g)" \
    -e SONAR_TOKEN \
    -e SONAR_HOST_URL="$SONAR_HOST_URL" \
    -e SONAR_USER_HOME=/tmp/sonar-home \
    -v "$repo:$repo" \
    -w "$repo" \
    sonarsource/sonar-scanner-cli:latest \
    -Dsonar.projectBaseDir="$repo" \
    -Dsonar.working.directory=/tmp/scannerwork \
    -Dsonar.qualitygate.wait=true
