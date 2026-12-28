# A Signal server for tests

`server.sh` starts [Flatline](https://github.com/mollyim/flatline-platform),
a prototype of a Signal server that one can host, on your computer. The
test links sigchat's worker to an account on it and exchanges messages.
It needs no phone, no phone number and no contact with Signal.

```sh
tests/signal-server/server.sh up       # about 3 minutes, more the first time
tests/ci/run.sh server                 # builds and runs the test
tests/signal-server/server.sh down     # deletes the server and its accounts
```

You need Docker with about 4 GB of memory free, and `kind`, `helm`,
`kubectl`, `openssl` and `python3`. The server listens only on
`localhost`, ports 18443 to 18446. `server.sh logs` shows what its
services printed.

## What the test covers

`crates/xous-signal-worker/tests/custom_server.rs` registers two accounts,
Alice and Bob, whose phones are played by presage. Bob approves sigchat
as a linked device, Alice sends a message that sigchat must receive, and
sigchat sends five that Alice must receive.

It does not cover the screen, the PDDB (the store is in memory), groups,
attachments, or the Precursor. The server's code is Signal's of October
2025, so a pass does not show that sigchat works with the servers Signal
runs today.

## How it fits together

- sigchat is built with the feature `custom-server`, described in
  [ARCHITECTURE.md](../../docs/ARCHITECTURE.md#servers-that-are-not-signals).
  `server.sh up` writes the description to
  `run/server.json` beside it, with a certificate made on the spot.
- Flatline runs in Kubernetes, so `kind` starts a small cluster inside
  Docker. Your own Kubernetes configuration is not touched.
- `values.yaml` turns off calls and the parts not needed. `edge.yaml`
  adds nginx, which ends TLS.
- Flatline has the linking of devices switched off. `Dockerfile` builds
  its main service with one class from the branch `device-linking` of
  [kotval/flatline-whisper-service](https://github.com/kotval/flatline-whisper-service),
  where it is on again.
  It also raises the time after which the server drops a silent
  connection, for the slow devices of [the chat test](../chat/README.md).
- Flatline's commit and its own images are pinned by hash. The images
  that its chart brings along, such as redis, are pinned by version.

Any phone number works. The verification code is its last six digits.
Do not use this server for real messages: its private keys are public.
