# Two devices that chat

`run.sh` runs two Precursors with the whole of Xous and sigchat, and does
what two people would do: it opens sigchat, links each to a new account,
accepts a message request and sends messages both ways. It presses keys
and reads the log. What it waits for at the end of a message is the line
with which the other sigchat draws it on its screen.

The server is the [test server](../signal-server/README.md) on your
computer. No phone, phone number or Signal account is needed.

```sh
tests/signal-server/server.sh up   # the server; its README says what it needs
tests/chat/run.sh all              # hosted mode, and only if that passes, Renode
tests/signal-server/server.sh down
```

The same chat runs on two kinds of device:

| | What runs | Time of a run | What only it shows |
|---|---|---|---|
| `run.sh hosted` | Xous and sigchat as programs of this computer | about 1 minute | |
| `run.sh renode` | the image, in an emulator | about 25 minutes | the device's processor, memory limits, storage, network code and Wi-Fi chip |

Run `hosted` for every change, and `renode` when it passes. Each needs
`run.sh build hosted` or `run.sh build renode` before, and again after a
change of the source or a new `server.sh up`, whose certificate is built
into sigchat. `all` does that by itself.

With `--hold` the devices stay when the chat has passed, and you can type
on them from the terminal. `hosted --show` opens the two windows on your
desktop. Neither kind needs root.

Hosted mode needs what [BUILDING.md](../../BUILDING.md) lists for it,
and `Xvfb` for the invisible screen. Renode has to be installed as
described there, with `renode` on the `PATH`.

## How it fits together

- `chat.py` has the chat, `device.py` the steps on a device. `hosted.py`
  and `emulated.py` start the two kinds, press their keys and tell their
  time.
- sigchat cannot register an account; it is a linked device.
  `xous-signal-worker/examples/test_phones.rs` plays the phones: it
  registers Alice and Bob and approves the link address, which sigchat
  writes to the log because of the feature `link-uri-uart`. It uses
  presage, as sigchat does, so a fault in presage can escape this test.
- The logs are in `target/chat/run/`; `<name>-console.log` is the one to
  read.

For Renode:

- Both devices are in one emulation, attached through the emulated Wi-Fi
  chip to one switch and a TAP interface, in a network namespace of
  their own. `gateway.py` is all that they can reach there. It gives them
  their addresses, resolves `signal.test` and the time server, tells the
  time, and passes connections on to the test server.
  `run/network.pcap` holds their packets.
- The first run formats the storage of both devices, which takes about
  five minutes, and keeps a copy of their flash memory. Later runs begin
  with that copy, before any account is linked. `--fresh` makes it again.
- For each step two times are printed: this computer's and the devices',
  which live at a quarter of real time or less.

## Where the emulated device differs from a real one

- The processor runs at a third of the real speed, so that the clocks of
  the devices do not fall too far behind the server's. The server's limit
  for silent connections is raised to ten minutes for the same reason
  (`tests/signal-server/Dockerfile`), so the test does not show how
  sigchat connects again after it.
- The emulated Wi-Fi loses frames of full size and the devices do not
  answer ARP. `gateway.py` works around both.
- `emulated.py` loads the processor's AES instruction with two calls
  changed, because Renode logs a warning for each use of the old ones.

Both builds are for this test only. They write messages, names and the
link address to the log and connect to nothing but the test server. The
image is kept in `target/chat/`, away from where the flash scripts look.
