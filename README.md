# OpenCreator Remote (printer plugin)

An optional plugin that lets you watch and control your OpenCreator (Klipper) printer from anywhere, in the style of Bambu Handy. It talks to **your own** self-hosted [OpenCreator Remote hub](https://github.com/zanchovi/opencreator-remote-hub), never to a service run by someone else.

**The plugin does nothing until you pair it.** A fresh install writes `enabled: false` and opens no connection.

## What it does

- Publishes printer status (state, progress, temperatures, fans, queue, free space) and print events to the hub over MQTT.
- Accepts commands from the hub dashboard: pause, resume, cancel, start a print, list files, manage the job queue, set heater targets, emergency stop.
- Downloads gcode files you upload in the dashboard (pre-signed URL on Cloudflare R2, S3 or the hub's local storage), checks them, and stores them in the `remote/` folder of your gcodes root. They can be stored, queued or printed.

## What it does not do

- No camera streaming and no file browsing outside `gcodes`.
- No arbitrary gcode unless you turn on `allow_gcode`.
- It opens **no listening ports**. It only makes outbound connections: https to the hub and the storage URL, MQTT to the broker (WSS on port 443 by default). It reaches Moonraker only at `OC_MOONRAKER_URL` (loopback by default).

## Install

You need a running hub first: see the hub's `docs/SELF-HOSTING.md`. Then, on the printer:

```sh
oc-plugin install https://github.com/zanchovi/opencreator-remote.git
```

Installing from GitHub needs `git` on the printer (`opkg install git`). Without it, copy a release's files to the printer and run `oc-plugin install /path/to/opencreator-remote`. A folder install can't use `oc-plugin update`; to update it, stop the agent (`oc-plugin stop remote`), replace the files in `/usr/data/opencreator/plugins/remote` and start it again. Don't `oc-plugin remove` it to update: removing it unpairs the printer.

The install hook writes `remote.conf` into the Klipper config directory (`/usr/data/opencreator/klipper/config` unless `OC_CONFIG_DIR` says otherwise) with `enabled: false`, and never overwrites an existing file. It also links the CLI to `/opt/bin/oc-remote` when that directory exists. The agent starts with the printer but stays idle and opens no connection until you pair it. Update with the usual `oc-plugin` update flow; your `remote.conf` and credentials are kept.

## Pair

The printer shows a code and you type it into your hub, so only someone who can see the printer (its screen or its web UI) can pair it. No SSH is needed.

### From Mainsail or Fluidd

1. Open `remote.conf` in the Mainsail or Fluidd config editor and set:

   ```ini
   enabled: true
   hub_url: https://hub.example.com
   ```

   Save it. An idle agent checks the file every few seconds, so the code appears within seconds (no restart is needed).
2. A dialog **OpenCreator Remote** opens in Mainsail/Fluidd with a code like `ABCD-2345` and the hub address to enter it at. The printer screen shows `Pair: ABCD-2345`.
3. In the hub dashboard, open **Add printer**, pick the workspace, type the code, check the printer name, model, source IP and time, and click **Add**.
4. Within a few seconds the dialog shows `Added to <workspace>` and the screen shows `Remote: paired`. The printer is live; there is nothing else to confirm.

A code lives for 10 minutes. When it expires the printer shows a new one, and keeps doing so until it is paired or you set `enabled: false` (which also closes the dialog). If you closed the dialog, `oc-remote status` (or the agent log) shows the current code. A code can be used once; the hub shows the printer's name, model and source IP when you enter it, so you can check that it is your printer.

### From the command line

Over SSH, the same thing in one command:

```sh
oc-remote pair https://hub.example.com
```

It sets `hub_url` and `enabled: true` in `remote.conf`, restarts the agent, and prints the code the printer is showing:

```
Pairing code: ABCD-2345 — enter it at https://hub.example.com/printers/add
```

It then waits (up to 15 minutes; Ctrl-C stops waiting, the printer keeps showing its code) and prints `Paired. This printer is now in <workspace>.` Exit status: 0 paired, 1 error, 2 timed out or interrupted. Without a URL, `oc-remote pair` uses the `hub_url` already in `remote.conf`. `--allow-http` allows a plain `http://` hub on a trusted network only, and also sets `allow_insecure_http: true`.

Check from the printer at any time:

```sh
oc-remote status          # enabled, hub_url, device_id (or the pairing code while pairing), CA bundle in use
oc-remote status --check  # also asks the hub for a token: are the credentials accepted, clock offset
```

If the hub later rejects the printer (you removed it in the dashboard), the agent logs `unpaired or revoked`, deletes its credentials and, while `enabled` is still `true`, shows a new pairing code. Pairing again always creates a new printer in the hub; it is never the old one coming back.

## Configuration

`remote.conf` lives in the Klipper config directory (editable in Mainsail or Fluidd). INI, section `[remote]`. The agent reloads it when the file changes. Credentials are kept separately in the plugin data directory (`credentials.json`, mode 0600), never in `remote.conf`.

| Key | Default | Meaning |
|-----|---------|---------|
| `enabled` | `false` | Turns the agent on. `oc-remote pair` sets it to `true`. |
| `hub_url` | empty | Hub base URL. Set by `oc-remote pair`; set by hand for a third-party hub. |
| `mqtt_url` | empty | Overrides the broker URL the hub returns. |
| `ca_file` | empty | CA bundle for https and MQTT TLS. Empty uses `/opt/etc/ssl/certs/ca-certificates.crt` (or `/etc/ssl/certs/ca-certificates.crt`) if present, else the bundle shipped with the plugin. |
| `allow_gcode` | `false` | Allow the dashboard `gcode` command. Off by default. |
| `allow_remote_print` | `true` | Allow remote commands to start prints (`print.start`, `queue.start`, download action `print`). |
| `allow_remote_download` | `true` | Allow `job.download`. |
| `allow_insecure_http` | `false` | Also allow plain `mqtt://`, `ws://` and `http://` to the broker and hub. Trusted networks only. |
| `download_allow_hosts` | empty | Comma list of hosts the agent may download from even if they resolve to private addresses. |
| `max_download_mb` | `512` | Largest accepted download. |
| `max_remote_storage_mb` | `2048` | Size cap for the `remote/` folder; the oldest files not queued or printing are deleted to make room. |
| `max_extruder_temp` | `300` | Highest extruder target, in degrees C, for remote commands and scanned gcode. |
| `max_bed_temp` | `120` | Same for `heater_bed`. |
| `max_chamber_temp` | `70` | Same for `heater_generic *`. |
| `remote_heat_timeout_min` | `30` | A heater turned on remotely while idle is switched off after this many minutes. |
| `door_sensor` | empty | Klipper object that reports the door, for example `gcode_button door`. Empty means no door check. |
| `blocked_gcode` | empty | Extra gcode commands to reject in downloaded files (comma list). |

## Safety

Every command is treated as untrusted, whoever sent it. The local policy below applies regardless of what the hub says. It is best-effort protection against a stolen token or a compromised hub; it is not a defence against a malicious owner.

- **Gcode scan.** Every downloaded file (every `Metadata/*.gcode` inside a `.3mf`) is streamed through a scan before it reaches the printer. A violation deletes the file and reports `unsafe_gcode` with the first offending line. Rejected:
  - `RUN_SHELL_COMMAND`, `SAVE_CONFIG`, `FIRMWARE_RESTART`, `RESTART`, `SET_KINEMATIC_POSITION`, `SAVE_VARIABLE`, `SET_GCODE_VARIABLE`, `OC_UPDATE`, anything in `blocked_gcode`, and any macro from your Klipper config that reaches `RUN_SHELL_COMMAND`, directly or through other macros;
  - `M104`/`M109`, `M140`/`M190`, `M141`/`M191` and `SET_HEATER_TEMPERATURE` above the heater limits, or for an unknown heater;
  - lines longer than 4096 bytes.
- **Heater limits.** `temp.set` only accepts `extruder*`, `heater_bed` and `heater_generic *`, with a finite target between 0 and the matching `max_*_temp`.
- **Door sensor.** With `door_sensor` set, starting a print, starting the queue, a download with action `print`, and heating all fail with "door open" while the door is open.
- **Remote heat timeout.** See `remote_heat_timeout_min`. It does not fire if a print started in the meantime.
- **Gcode command off by default.** `allow_gcode` is `false`. When enabled, the same scan applies to it (1000 characters at most).
- **Download destination policy.** The agent resolves the host once and connects to that address. It refuses loopback, private (RFC 1918), link-local, CGNAT, unique-local, multicast and unspecified addresses, except the host of `hub_url` and `download_allow_hosts`. It follows no redirects, requires `https://` (unless `allow_insecure_http`), verifies the certificate against the CA bundle, caps the byte count at the announced size, checks the SHA-256, and allows one download at a time. File names are reduced to `[A-Za-z0-9._ -]` with the extension `.gcode`, `.gco`, `.g` or `.3mf`.
- **Stale and duplicate commands** (older than 300 seconds on the hub's clock, or a repeated id) are rejected. Emergency stop is always allowed.
- **No listening ports.** See above.

## Turn it off

Any one of these:

- Set `enabled: false` in `remote.conf`. The agent stops within about 30 seconds.
- `oc-plugin disable remote` (and `oc-plugin enable remote` to bring it back).
- `oc-remote unpair`: tells the hub to revoke this printer, deletes the local credentials, and sets `enabled: false`. If the hub is unreachable it warns you; remove the printer in the dashboard as well.
- `oc-plugin remove remote` uninstalls the plugin.

You can also remove the printer in the dashboard. The hub then rejects its credentials; the agent logs `unpaired or revoked` and, if `enabled` is still `true`, starts showing a new pairing code. Set `enabled: false` as well if you do not want that.

## Logs

```sh
oc-plugin logs remote agent
```

## Troubleshooting

**Commands fail with `stale`.** The printer's clock and the hub's clock differ by more than 300 seconds. Check `oc-remote status --check`: it prints `clock offset`. Fix the printer's time (NTP). The agent measures commands against the hub's clock using the offset it learns from the hub, so a small drift is tolerated, but a clock that is hours off or not yet synced after boot is not.

**TLS errors in the log** (`TLS error connecting to ...`). Three usual causes:
- The clock is not synced yet (typical right after boot; certificates look "not yet valid" or expired). The agent backs off from 5 seconds up to 5 minutes and retries by itself. Fix the printer's time if it never recovers.
- The hub uses a private CA. Put the CA certificate in a PEM file and set `ca_file: /path/to/ca.pem`. Certificate and hostname checks cannot be turned off.
- The system bundle is missing or outdated. `oc-remote status` shows the bundle in use as `ca_bundle`. Leave `ca_file` empty to use the bundle shipped with the plugin.

**No code appears.** Check that `remote.conf` has `enabled: true` and a `hub_url` that starts with `https://`, then run `oc-remote status` and `oc-plugin logs remote agent`. A plain `http://` hub needs `allow_insecure_http: true` (or `oc-remote pair --allow-http`). `oc-remote pair` gives up after 60 seconds if the agent shows no code; the log says why (usually a TLS or network error, see below).

**The code is rejected, or the hub says it is wrong or expired.** Wrong, used and expired codes all give the same error on purpose. Codes change every 10 minutes: type the one the printer is showing now, which may differ from the one you read a few minutes ago. A code has 8 characters from letters and digits without 0, 1, I, L, O (`ABCD-2345`; the dash is optional). The hub limits code entry per user, so wait a minute after many wrong tries.

**The printer is added but never comes online.** The pairing worked but the MQTT connection fails. Run `oc-remote status --check` to confirm the hub accepts the credentials, then look at the agent log for TLS or connection errors. The broker must be reachable at the `mqtt_url` the hub returns (by default `wss://<hub>/mqtt` on port 443). If your network blocks that, set `mqtt_url` yourself.

**`unpaired or revoked`.** The hub rejected the credentials: the printer was removed in the hub (by you, a workspace owner or hub staff), or you changed to a different hub. This is not an error you need to fix. The agent deletes its credentials and, while `enabled: true`, shows a new pairing code; enter it under *Add printer* to add the printer again. To stop for good, run `oc-remote unpair` or set `enabled: false`.

## Using another server

The agent does not need the reference hub. It needs a server that implements the **[agent]** HTTP endpoints, which are `POST /api/v1/devices/claims`, `POST /api/v1/devices/claims/<id>/poll`, `POST /api/v1/devices/token` and `DELETE /api/v1/devices/self`, plus an MQTT broker that accepts the token as the MQTT password (a JWT) and takes its topic ACL from the token's claims. Set `hub_url` (and optionally `mqtt_url`) in `remote.conf`. The contract is in the hub repository's `docs/PROTOCOL.md`: pairing (section 1.3), tokens (1.2 and 1.4), topics and messages (2 to 5), agent configuration (7) and broker behaviour (8).

Security: see [SECURITY.md](SECURITY.md) for supported versions and how to report a vulnerability.

## License

GNU General Public License v3.0 (GPL-3.0). See [LICENSE](LICENSE). The plugin bundles paho-mqtt (EPL-2.0 / EDL-1.0) and certifi's CA bundle (MPL-2.0); they keep their own licences, in `ocremote/vendor/licenses/`.
