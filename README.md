# SolarGuard AI — Local Software Foundation (2026-12-27)

**Status: SOFTWARE PROTOTYPE / SYNTHETIC; not hardware-connected or safety certified.**

Independent software workstream for the three-panel SolarGuard project. Existing canonical `00_Project_Master/INTERFACE_CONTRACT.md`, firmware, ML baseline, and `06_IoT_Dashboard/index.html` CSV viewer remain unchanged.

Architecture: local Python REST gateway -> SQLite event registry -> responsive browser dashboard; seeded simulator publishes the same JSON envelope future devices will use. Prefer one central authoritative state backend over separate robot/panel dashboards. Keep internet independence. Fixed-camera classification, calibrated energy recovery, motion/charging interlocks, and hardware deployment remain pending.

The software feature branch contains the runnable source. Begin with the backend, then independently develop web and mobile clients against its shared REST API. See [client development and local Codex setup](docs/CLIENT_DEVELOPMENT.md).

Software decisions: Python standard library (easy Windows setup), SQLite persistence (no separate DB service), vanilla JS responsive PWA (avoids unnecessary build tooling), REST v0.1 first (MQTT bridge later without payload rewrites), and device/data-origin separation.

Security: prototype binds only localhost, requires distinct operator/device bearer tokens, and denies all motion and charging commands. Do **not** expose to public networks or connect motors using this prototype. Simulated state never authorizes real activity.

Read `software/docs/HANDOVER.md` and `software/protocol/README.md` for integration scope, caveats and tests. The original project's 29 C++ and five Python baseline tests remain historical evidence, not rerun results.
