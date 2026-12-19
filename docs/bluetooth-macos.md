# Bluetooth on macOS: recovery

Notes from using a vLinker MS over Bluetooth Classic (SPP). Other ELM327
adapters may behave differently.

## The failure

The adapter looks paired and connected, but opening the serial port hangs, or
it opens and nothing answers. Cranking the engine is a common trigger: the
voltage drop browns out the adapter and macOS keeps a dead channel.

**Trust only `ATZ` returning bytes.** The `/dev/cu.*` node,
`blueutil --is-connected` and the "Connected" label can all be wrong. A link
that drops about 2 seconds after `blueutil --connect` with no serial port open
is normal.

## Recovery, in order

1. Turn off Bluetooth on any phone or tablet paired with the adapter; it may be
   holding the only channel.
2. Get the engine to a stable idle, and don't crank again before you finish.
3. Set your adapter's address and port (`blueutil --paired` lists addresses):

   ```bash
   export VLINKER_MAC=aa-bb-cc-dd-ee-ff
   export VLINKER_PORT=/dev/cu.vLinkerMS00000
   ```

4. Run `uv run scripts/re_pair.py`. It probes the link and re-pairs if needed,
   then leaves the bridge running.
5. If that fails, run `scripts/reset_vlinker.sh`, press the adapter's side
   button, and pair in System Settings. `blueutil --pair` fails on this adapter
   with error `0x1f`.
6. If a fresh pairing still won't hold, reboot the Mac. Restarting
   `bluetoothd` or toggling Bluetooth was not enough in testing.

Both scripts need [`blueutil`](https://github.com/toy/blueutil)
(`brew install blueutil`) and Bluetooth permission for your terminal app.

## LED on the vLinker MS

Fast blinking means pairing mode or no link. Slow blinking or solid means
paired.
