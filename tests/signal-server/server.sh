#!/usr/bin/env bash
# Starts and stops a Signal server for tests, see README.md.
set -euo pipefail

usage() {
    echo "usage: $0 up|down|logs"
    echo "  up    start the server and write run/server.json beside this script"
    echo "  down  delete the server and all its accounts"
    echo "  logs  print the state and the latest log lines of every service"
    exit 2
}
[ $# -eq 1 ] || usage

FLATLINE_REPO=https://github.com/mollyim/flatline-platform.git
FLATLINE_COMMIT=4ca737e34011b1b51e73f6d0b871f6ec294a1af9
# The branch device-linking, which switches the linking of devices back on
WHISPER_REPO=https://github.com/kotval/flatline-whisper-service.git
WHISPER_COMMIT=44d2c8fa2132b222f050c068f5170484348897ff
CLUSTER=sigchat-signal-server
IMAGE=sigchat-whisper-service:linking
NODE_IMAGE=kindest/node:v1.34.0@sha256:7416a61b42b1662ca6ca89f02028ac133a309a2a30ba309614e8ec94d976dc5a

here=$(cd "$(dirname "$0")" && pwd)
# Not in target: the build cache of the CI keeps parts of that.
out="$here/run"
mkdir -p "$out"
# Never the kubeconfig of the user: it may point at a real cluster.
export KUBECONFIG="$out/kubeconfig"

for tool in docker kind kubectl helm openssl git python3; do
    command -v "$tool" > /dev/null || { echo "missing: $tool" >&2; exit 2; }
done

certificates() {
    cd "$out"
    openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 3650 -subj "/CN=sigchat test CA" \
        -keyout ca.key -out ca.pem 2> /dev/null
    openssl req -newkey rsa:2048 -nodes -sha256 -subj "/CN=localhost" \
        -keyout tls.key -out tls.csr 2> /dev/null
    printf 'subjectAltName=DNS:localhost,DNS:signal.test\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n' > tls.ext
    openssl x509 -req -sha256 -days 3650 -in tls.csr -CA ca.pem -CAkey ca.key -CAcreateserial \
        -extfile tls.ext -out tls.crt 2> /dev/null
}

# fetch <directory> <repository> <commit> <path>: the path as it is in that commit
fetch() {
    # Always a new one. In a damaged one git would look for a repository further up, find sigchat's
    # and replace its files.
    export GIT_CEILING_DIRECTORIES="$out"
    rm -rf "${out:?}/$1"
    git init -q "$out/$1"
    for wait in 5 15 45 0; do
        if git -C "$out/$1" fetch -q --depth 1 "$2" "$3" \
            && git -C "$out/$1" checkout -q "$3" -- "$4"; then
            return
        fi
        sleep "$wait"
    done
    echo "could not fetch $4 from $2" >&2
    exit 1
}

describe() {
    python3 - "$out" << 'PY'
import json, re, sys
out = sys.argv[1]
settings = open(f"{out}/flatline/charts/flatline/files/whisper-service/dev.yml").read()
def describe(host, name):
  json.dump({
    "service_url": f"https://{host}:18443",
    "storage_url": f"https://{host}:18444",
    "cdn_urls": {"0": f"https://{host}:18445", "3": f"https://{host}:18446"},
    "certificate_authority": open(f"{out}/ca.pem").read(),
    # The public half of the key that signs sender certificates in Flatline's development setup.
    "unidentified_sender_trust_roots": ["BS50DVku0RuHuV5TXgNKHanKFCQ9rHlDtnMR0JREO+cB"],
    "zkgroup_server_public_params": re.search(r"^  serverPublic: (\S+)", settings, re.M)[1],
  }, open(f"{out}/{name}", "w"), indent=2)

describe("localhost", "server.json")
# For the emulated devices of tests/chat, where localhost is the device itself.
describe("signal.test", "server-renode.json")
PY
}

up() {
    if kind get clusters 2> /dev/null | grep -qx "$CLUSTER"; then
        echo "already running; '$0 down' deletes it" >&2
        exit 1
    fi
    fetch flatline "$FLATLINE_REPO" "$FLATLINE_COMMIT" charts
    fetch whisper "$WHISPER_REPO" "$WHISPER_COMMIT" service/src/main/java/org/whispersystems/textsecuregcm
    (certificates)
    describe

    docker build -q -t "$IMAGE" -f "$here/Dockerfile" "$out/whisper/service/src/main/java" > /dev/null &
    build=$!
    kind create cluster --name "$CLUSTER" --image "$NODE_IMAGE" --config "$here/kind.yaml" --wait 120s
    wait "$build"
    kind load docker-image "$IMAGE" --name "$CLUSTER"

    kubectl create secret tls edge-tls --cert "$out/tls.crt" --key "$out/tls.key"
    helm install flatline "$out/flatline/charts/flatline" -f "$here/values.yaml" > /dev/null
    kubectl wait --for=condition=Available deployment --all --timeout=600s
    # nginx looks the services up only once, when it starts
    kubectl apply -f "$here/edge.yaml"
    kubectl rollout status deployment/edge --timeout=120s
    echo "ready: $out/server.json"
}

logs() {
    kubectl get pods -o wide
    kubectl get events --field-selector type=Warning --sort-by=.lastTimestamp | tail -20
    for pod in $(kubectl get pods -o name); do
        echo "== $pod"
        kubectl logs "$pod" --all-containers --tail=400 || true
    done
}

case $1 in
    up) up ;;
    down) kind delete cluster --name "$CLUSTER" ;;
    logs) logs ;;
    *) usage ;;
esac
