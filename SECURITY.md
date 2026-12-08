# Security policy

## Supported versions

Security fixes go into the latest 0.1.x release. Older versions are not patched; please upgrade.

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub private vulnerability reporting: open the repository's **Security** tab, choose **Report a vulnerability**, or go directly to <https://github.com/zanchovi/opencreator-remote/security/advisories/new>.

Please do not open a public issue or pull request for a suspected vulnerability.

A useful report includes:

- the plugin version (`oc-remote` reports it) and your Klipper/Moonraker setup;
- what you found and its impact (for example: a G-code the scan lets through, a way around the heater limits or door gate, an SSRF or file-write escape in the downloader, credential exposure);
- steps or a proof of concept to reproduce it;
- any suggested fix.

This project is maintained by a volunteer. I aim to acknowledge a report within 7 days (best effort), keep you updated as I investigate, and credit you in the advisory if you want that.

## Scope

In scope:

- the plugin (the `ocremote` agent and its scripts);
- its reference configuration (`remote.conf.example`, `opencreator-plugin.json`).

Out of scope here, and best reported to the projects that own them: Klipper, Moonraker, OpenCreator, EMQX, and the vendored third-party libraries (paho-mqtt, certifi). For the hub, its deployment configs and the protocol, see <https://github.com/zanchovi/opencreator-remote-hub>.

## Security model

The plugin is opt-in and opens no listening ports; it only makes outbound connections (HTTPS to the hub, MQTT over WSS). It treats every command as untrusted whoever sent it, and applies freshness, dedupe and rate limits, heater limits, a door gate, a remote-heat timeout, and an SSRF-safe downloader.

Two things to know:

- **The agent runs as root on the printer.** A bug in it is a serious bug. Only enable it on printers you are willing to expose to your hub and its members.
- **The G-code scan is best-effort.** It blocks known-dangerous commands, macros that reach `RUN_SHELL_COMMAND` and out-of-range heater targets, but it is not a sandbox and does not defend against a malicious workspace owner.

The protocol and the hub's rules are in the hub repository's [docs/PROTOCOL.md](https://github.com/zanchovi/opencreator-remote-hub/blob/main/docs/PROTOCOL.md), and the plugin's local policy is in the "Safety" section of the [README](README.md).
