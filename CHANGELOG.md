# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.1] - 2026-12-07

### Added

- A `not_sliced` error for 3MF files that contain no G-code.
- CI for the repository.
- Dependabot for dependency updates.

### Fixed

- Downloads failing on hosts without IPv6.

## [0.1.0] - 2026-12-07

First release.

### Added

- Opt-in OpenCreator plugin that opens no listening ports.
- Printer-shown pairing codes, usable from Mainsail and Fluidd.
- MQTT over WSS to the hub.
- Commands with freshness checks, deduplication and rate limits.
- 3MF handling.
- Door gate: starting prints and heating fail while the door is open.
- Remote-heat timeout.

### Security

- G-code safety scan (blocked commands, macros that reach the shell, heater limits).
- SSRF-safe downloader with SHA-256 verification.

[Unreleased]: https://github.com/zanchovi/opencreator-remote/releases/tag/v0.1.1
[0.1.1]: https://github.com/zanchovi/opencreator-remote/releases/tag/v0.1.1
[0.1.0]: https://github.com/zanchovi/opencreator-remote/releases/tag/v0.1.0
