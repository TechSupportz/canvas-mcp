# Canvas MCP — agent notes

A loopback HTTP proxy (`mcp_tool_filter.py`) sits in front of `canvas mcp stream` and
exposes only the tools named in `allowed-tools.txt`. Everything else in the repo installs,
runs, or verifies that proxy.

## Invariants

Two independent layers keep this least-privilege. Keep both:

1. The origin starts with `--readonly` (`mcp_tool_filter.py`, `origin_command`).
2. The proxy serves only allowlisted tools — filtered out of `tools/list`, rejected on
   `tools/call` with JSON-RPC `-32601`.

Widening either one is a security change: say so explicitly and ask before doing it.

The proxy is a **transparent pass-through** for everything except those two methods.
Session headers (`Mcp-Session-Id`), SSE streams, chunked bodies, and batch requests all
have to survive unchanged — a batch containing one disallowed `tools/call` is denied
whole, which is deliberate. When editing the proxy, check both response shapes: Canvas
answers `tools/list` as JSON *or* as `text/event-stream`, and `filter_tools_body` handles
each separately.

One exception to pass-through: the proxy serves `canvas_files_fetch` itself (only while
it is allowlisted). It runs `canvas files get` and `canvas files download` into a private
temp dir and returns the bytes as MCP content — PDFs and documents as an embedded `blob`
resource, images as `image` content — because `canvas_files_download` only writes onto
this machine's disk. It cannot be batched, and file IDs must be numeric.
`VERIFY_FETCH_FILE_ID=<id> ./verify-local.sh` adds a check for it.

With two or more Canvas CLI instances configured, the proxy also rewrites the `tools/list`
descriptions to name them, because the CLI's schema doesn't. Instances are read once from
`canvas config list` at startup, so restart the service after adding or removing one.
`canvas_files_fetch` accepts only those names as `instance`.

`learningx.py` adds read-only `canvas_learningx_*` tools for schools whose course content
lives in the Xinics LearningX add-on. They are served only if allowlisted *and*
`CANVAS_MCP_LEARNINGX_INSTANCE` names a configured instance. LearningX has no read-only
mode, so the module itself is the guard: after the launch it sends only GETs, only to the
school's own domain, and never launches an attendance tab, reports progress or posts view
counts. Its API is undocumented; keep launch URLs and tokens out of logs and errors.

The listener binds `127.0.0.1` only. The public edge is a Cloudflare Access application
configured by hand in the dashboard; nothing in this repo provisions it, so a change here
cannot be assumed to reach production.

## Secrets

No Canvas token lives in this repo, the unit template, or the rendered unit. Canvas
credentials stay in the Canvas CLI's own config, read only by the origin process. Keep it
that way: no token in a file, a log line, a commit, or a test fixture.

`verify-local.sh` makes a real `canvas_users_me` call. It deliberately discards the
profile body — do not make it print the response.

## Editing rules

`canvas-mcp.service` is generated and untracked. Edit `canvas-mcp.service.in` and re-run
`./install-user-service.sh`; `--render` prints the unit without installing it. Changes to
the template only take effect after a reinstall.

After touching `allowed-tools.txt`, `mcp_tool_filter.py`, or the unit template:

```bash
systemctl --user restart canvas-mcp.service
python3 -m unittest test_mcp_tool_filter.py
./verify-local.sh
```

`verify-local.sh` is the completion bar for a runtime change: every check prints `PASS`,
including the tool count matching the allowlist exactly and the port being loopback-only.
It needs `curl`, `jq`, and `rg`.

`verify-remote-oauth.sh <url>` checks the Cloudflare Access edge instead — it asserts a
`401` and valid OAuth discovery, and never logs in. Run it only when asked; it touches the
public hostname.
