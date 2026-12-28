#!/usr/bin/env bash
# Two Precursors with sigchat, linked to new accounts on the test server, that write to each other.
# See README.md.
set -euo pipefail

usage() {
    cat <<'TXT'
usage: tests/chat/run.sh build [hosted | renode]
       tests/chat/run.sh hosted | renode [option...]
       tests/chat/run.sh all

  build   builds what the tests need, for both or for one
  hosted  runs the chat with Xous and sigchat as programs of this computer
  renode  runs the same chat with emulated devices, which takes far longer
  all     builds and runs hosted, and only if that passes builds and runs renode

options:
  --hold     when the chat has passed, keep the devices and type on them from here
  --show     hosted: open the windows on your display, not on an invisible one
  --fresh    renode: format the emulated storage again, which takes 5 minutes
  --seed N   renode: the seed of the emulated random numbers (default: a new one)

The test server must be up, see tests/signal-server/README.md. A new server needs a new build.

environment:
  XOUS_CORE_DIR  xous-core checkout (default: ../xous-core)
  RENODE         renode binary (default: renode)
TXT
    exit 2
}

here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
export XOUS_CORE_DIR=${XOUS_CORE_DIR:-$root/../xous-core}
export RENODE=${RENODE:-renode} PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
export XOUS_EXTRA_LOCALES=$root/locales
descriptions=$root/tests/signal-server/run
out=$root/target/chat
features=pddb-real,custom-server,link-uri-uart,verbose-pii
xous=riscv32imac-unknown-xous-elf

build_phones() {
    (cd "$root" && CARGO_PROFILE_DEV_OPT_LEVEL=1 SIGCHAT_SERVER_FILE=$descriptions/server.json \
        cargo build --locked -p xous-signal-worker --features custom-server --example test_phones)
    cp "$root/target/debug/examples/test_phones" "$out/"
}

build_hosted() {
    build_phones
    (cd "$root" && SIGCHAT_SERVER_FILE=$descriptions/server.json \
        cargo build --locked --release -p sigchat --features "$features,hosted")
    cp "$root/target/release/sigchat" "$out/sigchat-hosted"
    # A build for hosted mode empties this file, which one for a device writes and then relies on.
    svd=$XOUS_CORE_DIR/target/SVD_PATH
    [ ! -s "$svd" ] || cp "$svd" "$out/svd-path"
    # xtask can start hosted mode only once at a time. It prints the command it uses, which is taken
    # from there; the address makes that start fail at once.
    (cd "$XOUS_CORE_DIR" && XOUS_LISTEN_ADDR=none cargo xtask run "sigchat:$out/sigchat-hosted" \
        > "$out/hosted-build.log" 2>&1) || true
    [ ! -s "$out/svd-path" ] || cp "$out/svd-path" "$svd"
    python3 - "$out" <<'PY'
import re, sys
out = sys.argv[1]
found = re.search(r"Running `(\S*/xous-kernel .*sigchat-hosted)`", open(f"{out}/hosted-build.log").read())
if not found:
    sys.exit(f"hosted mode did not build, see {out}/hosted-build.log")
open(f"{out}/hosted-command", "w").write(found[1])
PY
    cp "$descriptions/ca.pem" "$out/hosted-built-for.pem"
}

build_renode() {
    build_phones
    (cd "$root" && SIGCHAT_SERVER_FILE=$descriptions/server-renode.json \
        cargo build --locked --release --target "$xous" -p sigchat --features "$features,precursor")
    # Left empty by a hosted build that something else started: has cargo write it again.
    [ -s "$XOUS_CORE_DIR/target/SVD_PATH" ] || touch "$XOUS_CORE_DIR/utralib/build.rs"
    (cd "$XOUS_CORE_DIR" && cargo xtask app-image-xip "sigchat:$root/target/$xous/release/sigchat" \
        --kernel-feature big-heap --feature pddb/smalldb \
        --git-describe v0.9.21-0-g0000000 --git-rev g0000000)
    # Moved away: no device can use this image, so it must not lie where the flash scripts look.
    mv "$XOUS_CORE_DIR/target/$xous/release/xous.img" "$out/"
    cp "$XOUS_CORE_DIR/target/$xous/release/loader.bin" "$out/"
    cp "$descriptions/ca.pem" "$out/renode-built-for.pem"
}

run() {
    cmp -s "$descriptions/ca.pem" "$out/$1-built-for.pem" \
        || { echo "not built for this server; run $0 build $1" >&2; exit 2; }
    # Nothing that the test starts outlives it.
    isolated=(unshare --user --pid --fork --kill-child --mount-proc --map-root-user)
    [ "$1" = hosted ] || command -v "$RENODE" > /dev/null \
        || { echo "missing: $RENODE, see BUILDING.md" >&2; exit 2; }
    mkdir -p "$out/run"
    exec 9> "$out/lock"
    flock -n 9 || { echo "another chat test is running" >&2; exit 2; }
    rm -f "$out"/run/*.sock
    # The devices have networks of their own, for which no root is needed, and reach the test server
    # through this.
    python3 "$here/chat.py" relay "$out/run" 9>&- &
    relay=$!
    [ "$1" = hosted ] || isolated+=(--net)
    result=0
    "${isolated[@]}" python3 "$here/chat.py" "$1" "$out" "${@:2}" <&0 9>&- &
    # In the background, so that a signal to this script ends the devices at once.
    trap 'kill $relay $! 2> /dev/null' EXIT
    trap 'exit 130' INT TERM HUP
    wait $! || result=$?
    kill $relay
    trap - EXIT INT TERM HUP
    exec 9>&-
    return $result
}

[ $# -ge 1 ] || usage
[ -f "$descriptions/server-renode.json" ] || { echo "run tests/signal-server/server.sh up first" >&2; exit 2; }
mkdir -p "$out"
case "$*" in
    build) build_hosted; build_renode ;;
    'build hosted') build_hosted ;;
    'build renode') build_renode ;;
    all) build_hosted; run hosted; build_renode; run renode ;;
    hosted* | renode*) run "$@" ;;
    *) usage ;;
esac
