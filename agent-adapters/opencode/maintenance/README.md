# Dedicated OpenCode gateway: Linux reference

This is a restricted, opt-in deployment for **OpenCode 2.4.4**. It does not repair or adopt an existing OpenCode process, provide a general terminal/coding service, or authorize any production upgrade. No macOS equivalence is asserted. Existing gateway checks in Studiolo remain fail-closed.

## Boundary

A trusted supervisor supplies two **already connected anonymous socketpairs** to the broker: one for operator control, one persistent HTTP/1.1 text-model transport. The broker binds the *only* public TCP socket on host 127.0.0.1 before moving into a new Linux network namespace. It starts the approved, SHA-256-pinned OpenCode executable on a distinct private loopback with no external interfaces/routes and no inherited hosts' sockets. Use a dedicated OS login/private machine or VM so nobody untrusted can inspect or modify the process, profile, executable, filesystem or namespace. The privileged host/operator is trusted; loopback alone is not the boundary.

The broker accepts explicit Basic authentication with the user name "opencode" and a private operator-created client key. It never forwards that key; the fresh upstream process has a separate generated key. The deployment has one fresh private workspace and one fixed text-only model, not an attachment/file/tool-enabled OpenCode service. It is deliberately incompatible with general OpenCode web/TUI pairing, shell/PTY, plugins/MCP, synthetic messages, automation, and old compatibility endpoints. These APIs are not proxied at all, including while open. The initial profile has no packages, sessions, credentials, automation or host projects to adopt. Keep the generated config protected and do not install software/plugins into this location.

## Supervisor contract

Run broker.py serve with an **empty** owner-only 0700 absolute state directory, a trusted real 2.4.4 binary path and its externally verified lowercase SHA-256, a private absolute 0600 client key file (32–128 ASCII URL-safe characters), the model's plain ID, and the two pre-connected FD numbers passed through pass_fds by a trusted same-UID supervisor. Optional --port selects the host loopback port; 0 chooses an ephemeral port. The model peer is a fixed HTTP/1.1 Chat Completions transport which must not issue redirects or close between responses. Only POST /v1/chat/completions for that one model, with tools forbidden, is sent to the peer. The supervisor, not this broker/Node, owns any upstream provider credentials or external transport.

The control peer takes newline JSON: {"command":"status"} or {"command":"hold","nonce":"..."} / {"command":"release","nonce":"..."}, with exact 32 lowercase hex characters and one bounded request per line. It is not an HTTP/MCP route. New instances start held; acquire a nonce and release it only after fresh idle evidence. Each later hold atomically denies new writes first. "idle" requires exact stored user receipt IDs through terminal projected messages, no pending broker writes or model calls, an empty real upstream active-session map and unchanged live isolation/profile. Existing reads and already-admitted work continue during the hold. Each receipt and outcome is persisted without prompt text in a private journal; the broker refuses further prompts before dropping retained receipt identity. Controller, upstream, model stream, journal or other evidence loss keeps admission closed. There is no auto-resume/reconnect/reset of an old state directory.

To opt in a Node later, a supervisor would need to configure its OpenCode adapter to the authenticated broker endpoint and allow only the broker's dedicated workspace, with service identity and permission checks appropriate to that host. Do not use the proof responses or private state files as standing production approval. This prototype contains no Studiolo upgrade-controller integration or production installation instructions.

## Rehearsal

Supply a previously verified, owner-accessible Linux OpenCode 2.4.4 binary, not a wrapper that loads existing profiles. On Linux with nested user/network namespaces enabled, run from the repository root:

    unshare -Urn python3 -B agent-adapters/opencode/maintenance/rehearsal.py /absolute/path/to/opencode APPROVED_SHA256 --fault provider

Repeat with model, journal and control for the other fail-closed cases. Each test creates two disposable isolated namespaces and a synthetic model; it asserts denial at the raw port, alternative routes and missing auth, timed receipts under the hold, verified reopening only for the same nonce, and permanent admission denial after the chosen fault. No user daemon, real model credential, external network, native macOS controller or existing config is used.
