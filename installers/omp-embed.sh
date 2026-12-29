#!/bin/bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

IMAGE="ghcr.io/huggingface/text-embeddings-inference:cpu-1.9"
MODEL="BAAI/bge-base-en-v1.5"
NAME="omp-embed"
PORT="${OMP_EMBED_PORT:-8087}"
ENDPOINT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/omp-embed"
ENDPOINT_FILE="${ENDPOINT_DIR}/endpoint"

command -v docker >/dev/null || { echo "omp-embed: docker is required (installers/docker.sh)" >&2; exit 1; }

docker pull "$IMAGE" >/dev/null

EMBED_CPUS="${OMP_EMBED_CPUS:-16}"
current_image="$(docker inspect --format '{{.Config.Image}}' "$NAME" 2>/dev/null || true)"
if [ "$current_image" = "$IMAGE" ]; then
    docker update --cpus "$EMBED_CPUS" "$NAME" >/dev/null
    docker start "$NAME" >/dev/null
else
    [ -n "$current_image" ] && docker rm -f "$NAME" >/dev/null
    docker run -d --name "$NAME" --restart unless-stopped --cpus "$EMBED_CPUS" \
        -p "127.0.0.1:${PORT}:80" \
        -v omp-embed-hf:/data \
        "$IMAGE" --model-id "$MODEL" --auto-truncate --max-client-batch-size 256 --payload-limit 8000000 >/dev/null
fi

for _ in $(seq 1 120); do
    if curl -fsS -m 2 "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
        break
    fi
    sleep 1
done
curl -fsS -m 2 "http://127.0.0.1:${PORT}/health" >/dev/null || {
    echo "omp-embed: server did not become healthy; docker logs ${NAME}" >&2
    exit 1
}

mkdir -p "$ENDPOINT_DIR"
printf 'http://127.0.0.1:%s/v1\n' "$PORT" > "$ENDPOINT_FILE"
echo "omp-embed: ${MODEL} serving at $(cat "$ENDPOINT_FILE") (endpoint file ${ENDPOINT_FILE}); new omp sessions use it via shims/omp."
