#!/bin/bash
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_DIR"

# The downloaded spec is only an input to the generator; never leave it behind
# on either the success or the failure path.
trap 'rm -f "$PROJECT_DIR/openapi.json"' EXIT

API_PORT="${API_PORT:-5494}"
API_URL="http://127.0.0.1:${API_PORT}/openapi.json"

echo "Fetching OpenAPI spec from $API_URL..."
if ! curl -sf --max-time 30 -o openapi.json "$API_URL"; then
    echo "Error: Failed to fetch OpenAPI spec. Is the backend running on port $API_PORT?"
    echo "Start it with: uv run ikimo web --port $API_PORT"
    exit 1
fi

echo "Generating TypeScript client..."

# Check prerequisites before deleting the existing generated client: a
# missing docker used to leave the checkout with no API client at all.
if ! command -v docker &> /dev/null; then
    echo "Error: docker is not installed"
    exit 1
fi

echo "Generating into staging directory..."
rm -rf src/lib/api.staging

$DOCKER_CMD run --rm \
    -v "$PROJECT_DIR:/local" \
    --network host \
    openapitools/openapi-generator-cli:v7.17.0 generate \
    -i /local/openapi.json \
    -g typescript-fetch \
    -o /local/src/lib/api.staging \
    --additional-properties=supportsES6=true,npmVersion=10.9.0,typescriptThreePlus=true

# Only swap in the new client after generation succeeded, so a failed run
# never leaves the checkout without src/lib/api.
rm -rf src/lib/api
mv src/lib/api.staging src/lib/api
DOCKER_CMD="docker"
if ! docker info &> /dev/null; then
    if ! command -v sudo &> /dev/null; then
        echo "Error: Cannot access docker and sudo is not installed."
        exit 1
    fi
    if sudo docker info &> /dev/null; then
        DOCKER_CMD="sudo docker"
        echo "Note: Using sudo for docker"
    else
        echo "Error: Cannot access docker. Make sure docker is running and you have permissions."
        exit 1
    fi
fi

$DOCKER_CMD run --rm \
    -v "$PROJECT_DIR:/local" \
    --network host \
    openapitools/openapi-generator-cli:v7.17.0 generate \
    -i /local/openapi.json \
    -g typescript-fetch \
    -o /local/src/lib/api \
    --additional-properties=supportsES6=true,npmVersion=10.9.0,typescriptThreePlus=true

# Fix ownership if docker created files as root
if [ -n "$(find src/lib/api -user root 2>/dev/null)" ]; then
    echo "Fixing file ownership..."
    sudo chown -R "$(whoami)" src/lib/api
fi

echo "Formatting generated code..."
bunx biome check --write src/lib/api

echo "Done! API client generated successfully."
