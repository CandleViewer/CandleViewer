# 23 — Client WebSocket Protocol

Status: **Baseline, approved for build planning.** Date 2026-09-14. Owner: basiltt. Architect-owned document.
Scope guard: **web app only** (React + custom WebGL chart engine + Electron shell); owner/admin screens live **inside** the web app behind RBAC; **no Android**; **Bybit USDT linear perpetuals only** in v1. The protocol is nonetheless deliberately client-agnostic (arch P1) so a mobile client can be added later without server rework.
Upstream: `00-planning-brief.md`, `docs/research/24-owner-decisions.md`, `20-architecture.md`, `21-database-schema.md`, `22-api-openapi.yaml`.
Downstream: `24-internal-schemas.md`, `26-chart-engine-design.md`, `03-testing-strategy.md` (contract tests), `06-performance-and-load-standard.md`.

---

## 0. Table of contents

1. [Scope, goals and non-goals](#1-scope-goals-and-non-goals)
2. [Endpoint, versioning and negotiation](#2-endpoint-versioning-and-negotiation)
3. [Framing: envelope, encodings and the binary format](#3-framing-envelope-encodings-and-the-binary-format)
4. [Connection lifecycle and the authentication handshake](#4-connection-lifecycle-and-the-authentication-handshake)
5. [Subscribe / unsubscribe](#5-subscribe--unsubscribe)
6. [Topic catalogue](#6-topic-catalogue)
7. [Snapshot + delta semantics, sequencing and resync](#7-snapshot--delta-semantics-sequencing-and-resync)
8. [Throttling, coalescing and backpressure](#8-throttling-coalescing-and-backpressure)
9. [Heartbeats, timeouts, reconnection and RBAC revocation](#9-heartbeats-timeouts-reconnection-and-rbac-revocation)
10. [Error frames and the error-code catalogue](#10-error-frames-and-the-error-code-catalogue)
11. [Replay sessions over the same socket](#11-replay-sessions-over-the-same-socket)
12. [Worked example sessions](#12-worked-example-sessions)
13. [JSON Schemas — control frames](#13-json-schemas--control-frames)
14. [JSON Schemas — public data payloads](#14-json-schemas--public-data-payloads)
15. [JSON Schemas — private data payloads](#15-json-schemas--private-data-payloads)
16. [Conformance, limits and test matrix](#16-conformance-limits-and-test-matrix)
    - [16.5 Validation tooling and the CI contract gate](#165-validation-tooling-and-the-ci-contract-gate)
    - [16.6 Open items tracked into implementation](#166-open-items-tracked-into-implementation)

---

## 1. Scope, goals and non-goals

This document specifies the **client-facing** WebSocket protocol between the CandleViewer web app (browser or Electron shell) and the CandleViewer backend. It is _not_ the Bybit protocol; the backend's upstream Bybit connections are an internal concern described in `20-architecture.md` §5–§7.

### 1.1 Binding goals

| #   | Goal                                                                  | How the protocol meets it                                                                                                               |
| --- | --------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| G1  | One socket carries everything the app needs after the REST bootstrap. | Multiplexed topics on a single connection; no per-widget sockets.                                                                       |
| G2  | The chart engine can upload frames to the GPU with minimal CPU work.  | Binary payload encoding with fixed-layout typed arrays for the hot topics (§3.4).                                                       |
| G3  | Correctness under loss is deterministic, not best-effort.             | Snapshot+delta with per-stream sequence numbers and an explicit resync protocol (§7), never a checksum (Bybit has none, digest 06 §19). |
| G4  | A slow or backgrounded client can never grow server memory.           | Coalescing queues with fixed depth and forced re-snapshot (§8), never unbounded buffering (arch P6).                                    |
| G5  | Authorisation is server-authoritative and revocable mid-connection.   | Per-subscribe permission checks plus live revocation frames (§9.5) (arch P8).                                                           |
| G6  | Live and replay are the same code path on both sides.                 | `replay_session_id` on subscribe routes the same topics from the replay clock (§11) (arch P2).                                          |
| G7  | Heuristic values are never presented as facts.                        | `estimated: true` on every heuristic payload (arch P10).                                                                                |

### 1.2 Non-goals

- **Order entry over WS.** Orders, amendments, cancels and kill-switch go over REST (`22-api-openapi.yaml`). Rationale: order entry needs idempotency keys, RFC 9457 error bodies, per-request RBAC and audit correlation, all of which REST already gives us; and the demo environment forbids WS order entry upstream anyway (digest 06 §11). The WS carries order _state_ (the `orders` topic), which is the source of truth for fills.
- **Bulk history.** Windows of bars, footprint, profiles and metrics come from REST. The WS only carries the live tail plus the initial snapshot needed to attach to it.
- **File transfer / exports.** Handled by REST jobs (`/admin/jobs/{jobId}`).
- **Cross-client presence or chat.** Out of scope for v1.

---

## 2. Endpoint, versioning and negotiation

### 2.1 Endpoint

```
wss://<host>/api/v1/ws
```

The endpoint is on the REST backend's origin: the page's own origin in a browser, and the origin the shell provides on the desktop (ADR-0038). Same Tailscale-only exposure and same TLS termination as REST. Plain `ws://` is accepted only on loopback: for local development and for the packaged desktop shell's host-local backend (SR-049).

**As built (#3907).** The gateway serves this path, the external URL the web client opens, and the same route without the server base, `/ws`, which the in-process test rigs and the chaos rig use (the conformance harness serves both). Both are one route of one gateway: the router is included twice (`include_ws_router`), so both run the same handshake, Origin check, limits and audit, and a refusal record names the contract-relative path `/ws` for either. Any other WebSocket path is refused before `accept`. The alias assumes the app is served without an ASGI `root_path`; if the external `/api/v1` mapping for REST (#3519) mounts the app under one, the alias is revisited there.

### 2.2 Subprotocol negotiation

The client lists the subprotocols it can speak in `Sec-WebSocket-Protocol`, and the server picks by its own order (below):

```
Sec-WebSocket-Protocol: cv.v1.msgpack, cv.v1.json
```

| Subprotocol     | Meaning                                                                                                                                |
| --------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| `cv.v1.msgpack` | Envelope encoded as MessagePack; binary payloads permitted (§3.4). **Preferred.**                                                      |
| `cv.v1.json`    | Envelope encoded as UTF-8 JSON text frames; binary payloads are base64-encoded inside the envelope. Debugging and third-party clients. |

The server echoes exactly one. A client offering no recognised subprotocol is closed with `1002` before the handshake completes.

**As built (#2486).** The gateway refuses such an upgrade before `accept`. A real server therefore answers it with HTTP `403` and no WebSocket close code; only an in-process test client reports `1002`.

**As built (#2483).** Both are served, in the server's order: `cv.v1.msgpack` whenever the client offers it, wherever it sits in the offer, else `cv.v1.json`. On `cv.v1.msgpack` every frame, both ways, is one binary WebSocket message holding one MessagePack map; on `cv.v1.json` every frame is one text message. A client frame of the other kind (text on `cv.v1.msgpack`, binary on `cv.v1.json`) is `frame_malformed` (§3.6).

**Decision — why MessagePack and not a bespoke binary envelope.** The envelope must stay human-inspectable in DevTools, must tolerate additive schema evolution, and must decode fast in the browser. MessagePack gives all three with a mature, small (~8 kB) decoder, and lets us carry raw `bin` fields with **zero-copy** access to their `ArrayBuffer` — so the _hot_ payloads (book deltas, bars, footprint cells, heatmap columns) get a hand-rolled fixed-layout binary format (§3.4) _inside_ a self-describing envelope. A fully bespoke envelope was rejected: it would save ~20 bytes per frame while costing every debugging session and every schema change. JSON-only was rejected: measured decode cost of a 200-level book delta is ~4× MessagePack and produces GC garbage on every frame, which the 100 ms heatmap cadence cannot afford.

### 2.3 Protocol version

`cv.v1` is the wire contract described here. Rules:

- **Additive changes** (new topic, new optional field, new error code) do **not** bump the version. Clients MUST ignore unknown fields and unknown topic names.
- **Breaking changes** (field removal, semantic change, envelope layout change) introduce `cv.v2`, served in parallel for at least one release.
- The server states its build label in the `welcome` frame (`protocol`, `server_version`), and the exact build (`git_sha`) only after authentication, in `auth_ok` (§4.3; E09-X02 F-8). §13.3 still declares `welcome.git_sha`, optional, but no `welcome` carries it. A client whose `min_server_version` expectation is unmet SHOULD warn but MAY continue.

The version is negotiated by the subprotocol (`cv.v1.*`, §2.2) and carried by `protocol: "cv.v1"` in `hello` and `welcome` (§4.2); a breaking change is `cv.v2`, served in parallel (C-6.3). The envelope has no `v` member, because one would repeat the subprotocol on every frame, and none is added.

**Open enums.** The server-to-client enumerations `snapMeta.reason` (§7.4), `bye.reason` (§4.4, §13.6), `revoked.reason` (§9.5), `system.kind` (§15.9, §16.5) and the `kind` of a `rules` frame's `events` (§15.6) are open: a new value is additive, and a client keeps an unknown one as a tag. Every other server-to-client enumeration is closed, and so is the set of frame types `t` (§3.1): a new frame type is breaking, because a client treats an unknown `t` as a decode failure.

**Freeze (E17-T07, #572, 2026-10-20).** `cv.v1` is frozen. `packages/protocol/wire-contract.v1.golden.json`, generated from the implementation by `tools/contracts/wire_contract.py` and never edited by hand, pins:

- the 24-byte binary header and every body kind's layout, field by field: offsets, sizes, the reserved bytes and the header flag names included, and that a heatmap frame carries one column (its header's `record_count` is 1);
- the envelope: its frame types, its members and their types, the members each frame type requires, and the member types a frame type adds (`s` is an integer on every `d`);
- every control frame of §13.1 to §13.6: its required members, the JSON type of each member and whether it admits others;
- the pinned server-to-client enumerations of §13 (two of them open), the close codes with the reasons that map to them and each reason's `reconnect`, the error codes with their scope, `retryable` and close code, the six advertised limits (each as a floor or a ceiling, at the shipped defaults), the topic names with the name of each payload schema, and the subprotocols;
- the bounds that were set before the freeze: `from_seq` (an integer of 0 or more), the list options `metrics`, `status`, `rule_ids` and `symbols`, `ctl.metrics` and `sub_id` (§13.5, §13.6).

The limits and the bounds are compared by direction. Four limits are floors (`max_subscriptions`, `max_topics_per_request`, `max_inbound_frame_bytes`, `max_symbols_per_connection`): a later release may raise one, and lowering one is breaking. Two are ceilings (`max_outbound_frame_bytes`, `min_throttle_ms`): a later release may lower one, and raising one is breaking. A bound on a request (what the server accepts) may widen, which is additive, and may not narrow; a promise about what the server sends (`sub_id`'s length, the type of `s`) may narrow, which is additive, and may not widen.

It does not pin: the other ranges, lengths, item bounds and enumerations of the request options (§13.5, §13.6) and of `hello` and `resync` (`hello.capabilities`, `hello.encodings`, `hello.shell`, `resync.reason`); the enumerations of `common` other than `snapMeta.reason`, `snapMeta.source` and the error codes (`environment`, which `auth_ok.allowed_environments` uses, `side`, `barType` and `depth`); the code list in `bye.code`'s schema (the gateway's own close-code set is pinned); the members of `snapMeta`; the `e` and `sp` clauses of the envelope schema (a binary `p` is a string; a span id needs an integer `s`); the members of the §14 and §15 payload schemas (only the name of each topic's schema is pinned); or the wording of any text. A change to one of those is judged against C-6.3 and `packages/protocol/README.md` in review, and no gate fails on it.

`make contracts` and the `contract` job fail on a change to anything the golden pins, and the message names this section. An additive change (above) passes. The golden itself changes in two ways, each shown as a diff in review: `wire_contract.py --extend` records an additive change and refuses any other, and a breaking change adds `wire-contract.v2.golden.json` beside it, with `cv.v2` served in parallel (C-6.3). A deleted or damaged golden is restored from git; `--write` only creates the first golden and refuses to overwrite one. A bound, enumeration or limit that the tool declares and the golden lacks is damage, and any other member removed from the golden by hand reads as a promise never made and shows as a deleted line in the golden's diff. This document is the source of truth: `runtime_spec_parity` compares the running gateway's `welcome.limits`, the limits of §16.2, the error and close-code catalogues, the binary layout, the `CV_WS_*` defaults and the topic catalogue with it, and the code moves to match. Paragraphs headed "As built" are normative and frozen with their section.

### 2.4 Relationship to REST

| Need                                                       | Surface                                                 |
| ---------------------------------------------------------- | ------------------------------------------------------- |
| Authenticate, obtain access token                          | REST `/auth/login`, `/auth/mfa/verify`, `/auth/refresh` |
| Bootstrap history (bars, footprint, profiles, metrics)     | REST `/market/*`                                        |
| Attach to the live tail                                    | **WS** subscribe → snapshot → deltas                    |
| Place/amend/cancel orders, kill-switch                     | REST `/orders`, `/trade-groups`, `/trading/kill-switch` |
| Observe order/position/execution/wallet state              | **WS** private topics                                   |
| Configuration CRUD                                         | REST                                                    |
| Config change notifications (flags, settings, rules armed) | **WS** `system`, `rules`                                |

### 2.5 Origin check on the upgrade (SR-042, SR-183)

The server checks the upgrade request's `Origin` header against the app-origin allow-list before anything else in §2–§4 runs: before subprotocol negotiation (§2.2), before `accept`, and before any frame, auth (§4.3) or store access. The allow-list is the one REST uses, `CV_ALLOWED_ORIGINS` (SR-042). Each entry must be a serialised origin (`scheme://host[:port]`: lowercase, ASCII host, no path, no default port), and a bad entry fails startup. When the list is empty, every upgrade is refused. An `Origin` matches an entry when it is equal to it once a trailing `/` is dropped. Header names are matched case-insensitively.

| Upgrade request                                                                  | Result                         |
| -------------------------------------------------------------------------------- | ------------------------------ |
| Exactly one `Origin`, in the allow-list, whatever `Sec-Fetch-Site` says          | Continues to §2.2              |
| No `Origin` header                                                               | Refused (`origin_missing`)     |
| More than one `Origin` header                                                    | Refused (`origin_not_allowed`) |
| `Origin: null` (a sandboxed frame, or a `file:` or `data:` page), even if listed | Refused (`origin_null`)        |
| `Origin` not in the allow-list, with `Sec-Fetch-Site: cross-site` or `same-site` | Refused (`cross_site`)         |
| `Origin` not in the allow-list, any other `Sec-Fetch-Site`                       | Refused (`origin_not_allowed`) |

- **The allow-list decides.** A listed origin is admitted even on a `cross-site` or `same-site` fetch, so a listed app origin on another site works: the packaged Electron shell's `app://` origin, or a dev page on another port. A foreign page cannot make a browser send a listed `Origin`, so `Sec-Fetch-Site` adds nothing on top of the list. It only labels the refusal of an unlisted origin: `cross_site` is the cross-site WebSocket hijacking signature, while `origin_not_allowed` on a same-origin fetch usually means the list is missing an app origin.
- **Refusal.** The server closes with `4403` (reason `origin_forbidden`) before `accept`, the same way an off-mesh source is refused. The ASGI server answers the upgrade request with HTTP `403 Forbidden` and the socket never opens. There is no `bye` (S11 applies once a socket is open), and the close code never reaches the client. A browser only sees a failed connection (close event `1006`), so it backs off as for any other failure (§9.2). Every retry is refused the same way.
- **No exemption for non-browser clients.** REST accepts a request without `Origin` because the SR-041 token still binds it. The WS upgrade has no second control before `accept`, so here a missing `Origin` is refused. The difference is deliberate (SR-042). The endpoint is on the REST backend's origin (§2.1), and every supported client is a browser engine, which always sends `Origin` on the upgrade. Any other client MUST send an `Origin` that is already listed for the app: the debugging and third-party clients of §2.2, a future mobile client (the client-agnostic scope note at the top of this document), and the planned k6 WS fan-out load test (C-13.9). Never add a tool-only entry, because `CV_ALLOWED_ORIGINS` also widens the REST CSRF allow-list and, with the `desktop.backend_connection` flag on, the REST CORS allow-list, which lets the listed origin read credentialed responses (ADR-0038). A client that cannot send a listed origin needs its own ticketed, token-authenticated path, not an exemption.
- **Electron.** Without a dev server the shell loads the UI from `app://candleviewer` (#3410), a listable origin, not from `file://`, whose pages send `null`, which is always refused. Before the shell can open `/ws`, `app://candleviewer` must be in the list and the page must know the backend's address. ADR-0038 (#3519) defines both: operators list the origin in `CV_ALLOWED_ORIGINS`, and the shell gives the page the backend's origin, which serves this endpoint (§2.1). That wiring lands in ADR-0038's later slices and is still open (`apps/desktop/README.md`).
- **Defence in depth.** Authentication is still the first-frame bearer token (§4.3), which a cross-site page cannot read. This check stops a cross-site page from opening a socket at all (cross-site WebSocket hijacking).
- **Observability.** Each refusal increments `cv_ws_closes_total{reason="origin_forbidden"}`, which the `WsOriginRefusalsHigh` alert reads (runbook in `07-release-and-prr.md`). It also logs one `ws upgrade refused` warning with the bounded cause and the source address MeshOnly admitted, never a header value. That address is the TCP peer, or the right-most `X-Forwarded-For` hop when the peer is the configured trusted proxy (`CV_MESH_TRUSTED_PROXY_HEADER` and `CV_MESH_TRUSTED_PROXY_ADDRESS`); uvicorn never rewrites it (#2275). At most 10 such lines are logged per cause per minute; the next refusal logs one `ws upgrade refusals suppressed` line, and the rest of that minute is only counted. Each refusal is also audited (C-2.9, #2269): one `auth.ws_origin_refused` record, written before the close, with `actor_ip` (that address), `reason` (the bounded check above), `object_kind` `ws_upgrade`, outcome `failure` and severity `warning`, and never a header value. The writes are bounded as the REST CSRF refusals are (C-2.18): at most 20 records per source address per minute, and at most 64 refusal audits in flight, a cap shared with the REST refusal audits. Past either bound the upgrade is still refused and counted, but no record is written. The close waits at most 2 s for the record: a slow write is left to finish (and drained at shutdown), a failed one is logged, and neither admits the upgrade.

---

## 3. Framing: envelope, encodings and the binary format

### 3.1 The envelope

Every frame in both directions is a single map with this shape. Field order is irrelevant; short keys are used deliberately to keep per-frame overhead near 30 bytes.

```jsonc
{
  "t": "d", // type   — see table below
  "id": "c-0007", // correlation id (client→server requests and their replies)
  "ch": "trades.BTCUSDT", // channel/topic (data, snapshot, delta, topic-scoped errors)
  "s": 1048577, // sequence number, per (connection, stream) (§3.3)
  "ts": 1789132262104, // server send time, epoch milliseconds UTC
  "e": "b", // payload encoding: "j" = inline structured, "b" = binary blob
  "p": {}, // payload (map) or binary blob (bytes)
}
```

| `t`                 | Name                  | Direction | Purpose                                                                          |
| ------------------- | --------------------- | --------- | -------------------------------------------------------------------------------- |
| `hello`             | hello                 | C→S       | First frame; declares client identity and capabilities.                          |
| `welcome`           | welcome               | S→C       | Server capabilities, limits, negotiated encoding, heartbeat policy.              |
| `auth`              | auth                  | C→S       | Presents the bearer access token.                                                |
| `auth_ok`           | auth accepted         | S→C       | Identity, permissions, account scope, environments.                              |
| `sub`               | subscribe             | C→S       | Subscribe to one or more topics.                                                 |
| `sub_ok`            | subscribe result      | S→C       | Per-topic accept/reject.                                                         |
| `unsub`             | unsubscribe           | C→S       | Unsubscribe from topics.                                                         |
| `unsub_ok`          | unsubscribe result    | S→C       | Confirmation.                                                                    |
| `snap`              | snapshot              | S→C       | Full state for a topic; resets the sequence baseline.                            |
| `d`                 | delta                 | S→C       | Incremental update; requires an unbroken sequence.                               |
| `resync`            | resync request        | C→S       | Client asks for a fresh snapshot on a stream (§3.3).                             |
| `revoked`           | subscription revoked  | S→C       | Server ended a subscription (permission/scope/kill), or narrowed it (§9.5).      |
| `permission_change` | authorisation changed | S→C       | Live re-resolved identity, permissions and scope; precedes any `revoked` (§9.5). |
| `ping`              | ping                  | both      | Liveness probe.                                                                  |
| `pong`              | pong                  | both      | Liveness reply, echoes `id`.                                                     |
| `err`               | error                 | S→C       | Request-scoped or topic-scoped error.                                            |
| `ctl`               | control               | C→S       | Runtime tuning of an existing subscription (throttle, depth, filters).           |
| `ctl_ok`            | control result        | S→C       | Confirmation of `ctl`.                                                           |
| `bye`               | goodbye               | S→C       | Server is closing the connection; carries the reason before the close frame.     |

**The correlation `id` (#2572).** `id` is a string of at most 64 characters (§13.1). The server echoes a request's `id` on its replies only when it is one. Any other `id` (not a string, or longer than 64 characters) is dropped before the frame is handled, so no reply carries it. The frame is otherwise handled as sent, and its reply has no `id` to correlate it by. This holds for every client frame, `hello` and `auth` included.

**The span id `sp` (E17-T06, #571).** `sp` is a synthetic span id. It names the fan-out span the server times for a frame (`cv_ws_fanout_seconds`: the hub's turn to the socket), and is not an OpenTelemetry id (ADR-0014 §5). It is 16 lowercase hex characters, the W3C Trace Context `span-id` form (8 random bytes, never all zeros). It lets one frame be followed from the gateway to the client's paint (`06-performance-and-load-standard.md` §7.2, budgets #3 and #6): the server can log the frame's fan-out under it, and a client that keeps performance marks can tag them with it. A server data frame (`snap` or `d`) carries one when it is sampled and latency telemetry is on; no other frame does.

- **Sampled.** Only a subset of data frames is sampled: at most one frame in `N` of a subscription, where `N` is a server constant (today 32: the frames whose fan-out is timed). In a chunked `snap`, only the chunk that carries `s` can be sampled (§3.6). Control frames and `system` frames never are. With latency telemetry off (`CV_TELEMETRY_ENABLED=false`), no frame carries `sp`.
- **Fresh.** Each `sp` is drawn for one frame on one connection from a cryptographically secure generator (8 bytes, e.g. `secrets.token_hex(8)`), fresh for every frame: never a counter or a seeded PRNG. It is never reused, never shared between connections and never derived from an order, account, user, session or request identifier. It names the frame and nothing else.
- **Inert.** It has no protocol meaning. A client MUST NOT change how it sequences, applies, acknowledges or resyncs a frame because `sp` is present or absent (tagging its own performance marks with it is allowed), and MUST NOT send it in any frame. The server ignores an `sp` on a client frame: it never reads, echoes or logs it. It is a string under both `cv.v1.json` and `cv.v1.msgpack` (24 bytes of JSON text, 20 of MessagePack), and it lives on the envelope, never in a CVWB body (§3.4).
- **Room.** Every frame the server sizes against the 4 MiB cap (§3.6) is sized with at least 24 bytes set aside for `sp`, so the sizing never depends on whether a frame ends up sampled, and no frame, `sp` included, exceeds the cap.
- **Additive.** It changes no version (§2.3): a client that does not know `sp` ignores it.

### 3.2 Encoding field `e`

| Value | Meaning                                                                                                                                                                                           |
| ----- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `j`   | `p` is a structured map, encoded natively by the negotiated envelope codec (MessagePack map or JSON object).                                                                                      |
| `b`   | `p` is an opaque byte string in the fixed-layout binary format of §3.4. Under `cv.v1.json` it is a base64 string and `"e":"b64"` is used instead, so a JSON client can never mistake it for text. |

Control frames (`hello`, `welcome`, `auth`, `sub`, `err`, …) are **always** `e: "j"`. Only data frames may be binary, and only on the topics listed in §3.4. One exception runs the other way: on a binary `bars` subscription the server sends a frame structured (`e: "j"`) when kind 4 cannot carry it, by the single trigger defined in §3.4 (body_kind 4, structured fallback), and a client MUST accept either encoding.

### 3.3 Why sequence numbers live on the envelope

`s` is scoped to `(connection, stream)`, a stream being a `ch` and, on replay, its `rs` (§11), and increments by exactly 1 per frame delivered on that stream, starting at the `s` of the `snap` that opened it. It is **not** the exchange's `u`/`seq` — those are carried inside book payloads as `xu`/`xseq` for diagnostics. Keeping our own counter means:

- gap detection is uniform across every topic, including derived ones Bybit has no sequence for (footprint, metrics, heatmap);
- coalescing (§8) is visible to the client — a coalesced delta still consumes exactly one sequence number, so "no gap" always means "no loss of _state_", even when it means loss of _intermediate frames_.

### 3.4 Binary payload format (`e: "b"`)

Used on the hot topics: `book.*`, `trades.*`, `bars.*`, `footprint.*`, `heatmap.*`. Everything else is structured.

All integers are **little-endian**. Prices and sizes are transported as **scaled 64-bit integers**, using the per-symbol `price_scale` and `qty_scale` announced in the topic's snapshot (`bars` frames carry their own, see body_kind 4) — this avoids both float rounding and decimal-string parsing in the render path.

**Common header (24 bytes)**

| Offset | Size | Type  | Field            | Notes                                                                           |
| ------ | ---- | ----- | ---------------- | ------------------------------------------------------------------------------- |
| 0      | 4    | `u32` | `magic`          | `0x43565742` (`"CVWB"`). Rejects accidental mis-routing.                        |
| 4      | 1    | `u8`  | `format_version` | `1`; `2` for body_kind 4 (bars, #2014) and 5 (footprint, #2529).                |
| 5      | 1    | `u8`  | `body_kind`      | 1=book_snapshot, 2=book_delta, 3=trades, 4=bars, 5=footprint, 6=heatmap_column. |
| 6      | 1    | `u8`  | `flags`          | bit0 `estimated`, bit1 `coalesced`, bit2 `replay`, bit3 `partial`.              |
| 7      | 1    | `u8`  | `price_scale`    | Decimal exponent: real = int / 10^price_scale.                                  |
| 8      | 1    | `u8`  | `qty_scale`      | Same for sizes.                                                                 |
| 9      | 3    | —     | `reserved`       | Zero.                                                                           |
| 12     | 4    | `u32` | `record_count`   | Number of records in the body.                                                  |
| 16     | 8    | `u64` | `ts_base_ms`     | Epoch-ms base; per-record times are `u32` offsets from this.                    |

**body_kind 1/2 — book snapshot / delta.** `record_count` records of 17 bytes:

| Size | Type  | Field                                          |
| ---- | ----- | ---------------------------------------------- |
| 1    | `u8`  | `side` (0 = bid, 1 = ask)                      |
| 8    | `i64` | `price` (scaled)                               |
| 8    | `u64` | `size` (scaled; **0 means delete this level**) |

Snapshots carry every level within the subscribed depth (a `book` snapshot: capped at the engine tier, §7.7), bid side descending then ask side ascending. Deltas carry only changed levels. After the records, a snapshot appends a 16-byte trailer: `u64 xu` (Bybit update id), `u64 xseq` (Bybit cross-sequence).

**body_kind 3 — trades.** `record_count` records of 22 bytes:

| Size | Type  | Field                                                                                                        |
| ---- | ----- | ------------------------------------------------------------------------------------------------------------ |
| 4    | `u32` | `ts_offset_ms` from `ts_base_ms`                                                                             |
| 8    | `i64` | `price` (scaled)                                                                                             |
| 8    | `u64` | `size` (scaled)                                                                                              |
| 1    | `u8`  | `side` (0 = buy/taker-lift, 1 = sell/taker-hit) — Bybit gives the aggressor side directly                    |
| 1    | `u8`  | `flags` (bit0 block trade, bit1 liquidation-origin, bit2 cluster-aggregated, bit3 big trade; bits 4–7 are 0) |

**Kind 3 on `trades.{symbol}` (E22-T02, #654).** The 22-byte record is unchanged and the header keeps `format_version = 1`. bit3 is the print's `is_big_trade` (§14.2): the big-trade engine's flag, which a client reads and never recomputes. bits 4–7 are 0, and a decoder ignores them. A record has no slot for `cluster_size`, `dropped`, `coalesced_count` or `big_trade_threshold`, so a `trades` window leaves structured (`e: "j"`, the §14.2 payload) when it holds a cluster of more than one print or when its `dropped` is above 0 (§8.6, "Body kinds"). It also leaves structured when the symbol's effective big-trade threshold changed since the subscription's last frame, or when its over-flagging cap state changed (`cap_active` set or cleared, or a new `flagged_fraction`, `suggested_value` or `threshold_abs` while capped; §6.1, E22-S02 #715), since a record has no slot for either: binary only when it can say everything. A binary client keeps the threshold and the cap state from `sub_ok.effective` (§6.1) and from the latest structured frame. bit2 stays defined, and a decoder honours it, but by this rule no kind-3 record the server sends sets it: a cluster always arrives structured, with its `cluster_size`. A merged window that leaves as kind 3 sets header bit1 (`coalesced`) and, like a `book` window, carries no count (§8.2). A client MUST accept either encoding on any binary `trades` subscription, frame by frame; `s` stays contiguous across both and `sub_ok.effective.encoding` stays `binary`.

**body_kind 4 — bars.** Requires header `format_version = 2` (#2014); a `format_version = 1` bars body (69-byte records without identity) is no longer sent. `record_count` records of 85 bytes, little-endian like every field here: `u64 generation`, `u64 index` (the §8.2 bar key), `u32 ts_offset_ms`, `i64 o,h,l,c`, `u64 v`, `u64 turnover`, `u32 trades`, `i64 delta`, `u8 flags` (bit0 `confirm`, bit1 `gap_before`, bit2 `partial`, bit3 `tape_gap`, the binary twins of the §14.3 item's flags; bits 4–7 are reserved, 0 on send and ignored on receive, so a later flag is additive). Bits 1–3 were unassigned and always sent as zero before 24 §19.81 (#5396): the server set bit0 only, so a decoder that reads bit0 alone keeps working and reads the three flags as `false`, and the record needs no `format_version` bump: its stride and every field are unchanged. `o`, `h`, `l`, `c` are scaled by `price_scale`; `v`, `turnover` and `delta` by `qty_scale`, as both reference decoders read them. **Scales are per frame** (unlike the other kinds, §7.2): every kind-4 frame carries its own `price_scale` and `qty_scale` in its header, and a client MUST decode each frame with its own header's scales, never with those of the snapshot or of an earlier frame. The server picks each frame's scales, never coarser than the instrument's, so that they hold every bar of the frame exactly: a snapshot can need finer ones than the instrument's (bars recorded before a tick-size change), and a delta takes the scales its own bars need. Every scaled field except `turnover` is exact at its frame's scales; `turnover` (price × qty) is rounded half-even to `qty_scale` in kind 4, and the structured form carries it as an exact decimal string (§14.3). `delta` is 0 unless the subscription set `include_delta`, which the frame's `meta.include_delta` echoes (§6.1). The version is bumped rather than the fields appended because records have a fixed stride: a v1 decoder reading 69-byte records from an 85-byte body would misread every record after the first without noticing.

**body_kind 4 — structured fallback.** Kind 4 carries every field exactly except `turnover`, which it always rounds (above). The fallback trigger is defined here, once. A bars frame cannot be sent as kind 4 when (1) its values do not fit kind 4: a scaled value, `turnover` included, is outside its 64-bit field's range at the frame's scales, or the scales that hold every price and size exactly (`delta` counts only with `include_delta`) do not fit the header's `u8` scale fields (`ts_offset_ms` aside: a bar beyond its span starts a new frame, §3.6); (2) a `d` carries an amended close (`amended: true`, §8.2): kind 4 has no amended bit and gains none, and a snapshot item cannot carry `amended` (an update flag, 24 §3.2), so this arm applies to `d` frames only; or (3) the symbol's instrument scales, the floor of the frame's scales, are unavailable to the server. On a binary subscription the server then sends that `d` frame, or the whole snapshot, structured (`e: "j"`, the §14.3 payload); it never rounds or clamps the value and never closes the connection for it. A snapshot never mixes encodings: if any of its bars cannot be sent as kind 4, the whole snapshot is sent structured. A client MUST accept either encoding on any binary `bars` subscription, frame by frame, and MUST apply an amended close by the §8.2 rule. Sequence numbers stay contiguous across both (§3.3), and `sub_ok.effective.encoding` stays `binary`.

A structured frame carries the full §14.3 item, so on a binary subscription a fallback frame also carries what kind 4 has no slot for: `close_t_ms` (non-time bars), `min_delta` and `max_delta` (with `include_delta`), and an exact `turnover`. On a binary subscription a client MUST ignore `close_t_ms`, `min_delta` and `max_delta` wherever they appear and treat them as absent, so a bar's shape never depends on the frame's encoding (it would otherwise hold values that a later kind-4 replacement of the bar has overtaken). `turnover` is a value, not a shape: a bar's replacement carries it rounded (kind 4) or exact (structured), and the client stores what the latest frame carried.

If an emission cannot be built even structured (a value no valid bar has: not finite, or too large to write), the server does not send it and counts it (`bar_emit_sink_errors_total`). It takes no sequence number, so no gap shows, and §7.1's guarantee 3 does not hold for it: this is the sanctioned loss named there. The bars publisher refuses such an emission before any frame exists, so the §10.1 encode-failure path (a `backpressure` re-snapshot of a droppable topic) never sees it; that path covers a frame that was built and then failed in the connection's encoder or emit. It is not the only sanctioned loss: the emit path also skips the WS sink for an emission when the sink times out or raises (counted in the same metric, 24 §3.5), with the same effect. A lost forming update is superseded by the bar's next update; a lost `close` is not, and leaves the bar at `confirm: false` on the client while later indexes stream, until the series' next snapshot (a resync, §7.5, or any §7.4 trigger). That snapshot repairs the series, not necessarily the bar that caused the loss: a bar that cannot be built even structured cannot be put in a snapshot either, and that subscription then stays `snapshot_pending` (§7.7). A valid bar cannot cause the first case, so each occurrence is a counted server fault (a residual in the E12 threat model, BR-13).

**body_kind 5 — footprint.** Requires header `format_version = 2` (#2529); a `format_version = 1` footprint body (8-byte group prefixes without identity) is no longer sent. `record_count` per-bar groups, each opening with a 28-byte prefix, little-endian like every field here: `u64 generation`, `u64 index` (the §8.2 bar key), `u32 ts_offset_ms`, `u32 cell_count`, `u8 flags`, then 3 reserved zero bytes; then `cell_count` × 33 bytes: `i64 price`, `u64 bid_volume`, `u64 ask_volume`, `u32 trades`, `u8 flags` (bit0 buy-imbalance, bit1 sell-imbalance, bit2 in-stack, bit3 POC). The group `flags` byte works like kind 4's: bit0 `confirm` (1 = the bar is closed, 0 = still forming), the binary twin of §14.4 `confirm`; bits 1–7 are reserved, 0 on send and ignored on receive, so a later flag is additive. The version is bumped rather than the fields appended because the group prefix has a fixed stride: a v1 decoder reading 8-byte prefixes from a body with 28-byte prefixes would take `generation` for `ts_offset_ms` and `cell_count` and misread every group without noticing. v2 replaces v1 with no deprecation entry and no dual-serve release (C-6.3) because no footprint frame was ever produced (the footprint snapshot source is still pending in `ws_wiring.PENDING_ADAPTERS`, #2197), as with the precedents #2019, #2380 and #2400. Body kinds 1–3 and 6 stay at `format_version = 1`.

**body_kind 6 — heatmap column.** One time-bucket column: `u32 ts_offset_ms`, `i64 price_min`, `i64 price_step`, `u32 row_count`, then `row_count` × 16 bytes: `u64 bid_size`, `u64 ask_size`. The renderer uploads this straight into a texture row. The header's `record_count` counts the one column, so it is 1; any other value is `frame_malformed` (#415). `row_count` is at most the grid's `rows` (24 §6.1, §16.2; not a subscription option): the producer never emits more, and the structured `bids` and `asks` of §14.5 hold at most that many entries too (E21-T02, #605). Both decoders, the server's and the client's, refuse a `row_count` above that bound and a `price_step` of zero or less as `frame_malformed`, before any read or allocation sized from the wire, and the server's encoder refuses to write either (E21-X02, #652). Kind 6 has no field for a column's `samples` or its off-window totals and its format does not change (BQ-8): the header's `estimated` flag (bit0) is all it carries of them, so a heatmap window with a column that is not complete in §14.5's sense (a `samples` below its bucket's native count, or a non-zero off-window total) leaves structured (§14.5, §8.6), as a trades window with a cluster does (kind 3, above).

**Reserved record bytes.** Bars (85 B) and footprint cells (33 B) records end in 4 reserved zero bytes after `flags` (the listed fields total 81 B / 29 B), and each footprint group prefix (28 B) ends in 3 after its `flags` (25 B listed); the encoder writes zeros and decoders ignore them. So do the header's `reserved` bytes and its `flags` bits 4–7: 0 on send, ignored on receive (#415). The byte layout of every kind is declared once in `packages/protocol/cvwb-layout.json` (E17-T02). Naming one of these bytes later, or a header flag bit, changes the layout that the wire-contract golden pins, so it is a `cv.v2` change (§2.3); a later bit of a record's `flags` byte that this section calls reserved is additive, as above.

**Client obligations.** A client MUST validate `magic` and `format_version` (and MUST reject, as `frame_malformed`, a `(body_kind, format_version)` pair it does not know — e.g. a v1 decoder receiving v2 bars; the code is `frame_malformed` on the wire and decoders MAY surface the more specific diagnostic `unsupported_format_version` locally, which maps to `frame_malformed` in §10), and MUST treat a body whose length disagrees with `record_count` as a protocol error (`frame_malformed`, §10) and resync. For fixed-stride bodies (body_kind 4, bars) the rule is exact: body length MUST equal `24 + record_count × record_size`; both a short body and trailing bytes are `frame_malformed`. Forward compatibility is carried by `format_version`, not by trailing bytes. Variable-layout body kinds continue to ignore trailing bytes after the last declared record.

### 3.5 Compression

`permessage-deflate` is negotiated at the WebSocket layer and is **enabled for `cv.v1.json`, disabled for `cv.v1.msgpack`**. Reason: the binary payloads are already dense and near-incompressible; deflating them burns CPU on both ends for <5 % gain and adds latency jitter at the 10–20 ms book cadence. JSON frames compress ~6× and are not on the latency-critical path.

**As built (#2483).** The extension is agreed in the upgrade, before the gateway accepts a subprotocol, so the server makes the §2.2 choice there first, from the same offer. When it will be `cv.v1.msgpack`, the server agrees to no extension, whatever the client offers; a `cv.v1.json` upgrade gets `permessage-deflate` when the client offers it. The transport's message cap (256 KiB plus 4 KiB) applies to the inflated message.

### 3.6 Frame size limits

| Limit                                 | Value                   | Enforcement                                                                                                                                                                                                                                                                                                                                                                   |
| ------------------------------------- | ----------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Max inbound frame (client→server)     | 256 KiB                 | Exceeding closes with `1009`; `pong`: §8.5.                                                                                                                                                                                                                                                                                                                                   |
| Max inbound frame before `auth_ok`    | 8 KiB                   | Until the first `auth_ok`, `hello` included: the frame's encoded bytes are checked before any scan or decode; exceeding closes with `bye frame_too_big` and `1009`. With each enum list naming every member once, the largest conforming frame then is an `auth` with a 4 096-character ASCII `access_token` (about 4.2 KiB), so 8 KiB is headroom, not a format limit.       |
| Max inbound JSON nesting depth        | 32                      | As-built (SR-184): checked after JSON decode; deeper or malformed frames, and any binary frame, are a `frame_malformed` protocol violation (3 strikes -> `4400`), never `1011`. The deepest client frame in `ws-schema.json` (`sub`/`ctl`: envelope -> topic entry -> `options` -> list) nests at most 6 levels counting the envelope, so 32 is headroom, not a format limit. |
| Max inbound JSON containers           | 1 024                   | As-built (SR-184): `[` plus `{` characters, counted before the depth scan and the decode (strings are not skipped, so it can only over-count); more is a `frame_malformed` protocol violation (3 strikes -> `4400`), never scanned or decoded. The widest client frame (a 50-topic `sub`, every option list full) has about 400, so 1 024 is headroom, not a format limit.    |
| Max inbound MessagePack containers    | 1 024                   | Either encoding, an orchestrator contract decision of 2026-10-29 (#4924): the JSON cap above also holds for a MessagePack frame, its containers counted by the decoder as each completes. More is a `frame_malformed` protocol violation (3 strikes -> `4400`), never `1011`.                                                                                                 |
| Max inbound JSON values               | 16 384                  | Over-counted on the text before decode, an orchestrator contract decision of 2026-10-29 (#4924): one plus its `[`, `{`, `,` and `:` characters (strings are not skipped). More is a `frame_malformed` protocol violation (3 strikes -> `4400`), never decoded. It is SR-185's MessagePack value bound, one number for both encodings.                                         |
| Inbound frame weight                  | 32 KiB, 4 096, 512      | An orchestrator contract decision of 2026-10-29 (#4924): a frame takes 1 + ⌊bytes / 32 KiB⌋ + ⌊values / 4 096⌋ tokens of the inbound rate (§8.5) before decode, a MessagePack frame + ⌊containers / 512⌋. JSON's values are the over-count below; MessagePack's are bounded by 2 × its size, its containers by its size, the excess given back after decode.                  |
| Max outbound frame (server→client)    | 4 MiB                   | Server splits snapshots into `partial` chunks (header flag bit3), and a `bars` `d` into several `d` frames, rather than exceeding it.                                                                                                                                                                                                                                         |
| Max topics per `sub` frame            | 50                      | Longer frame refused whole with `too_many_topics` (`field: topics`) before any entry is read, §5.2.                                                                                                                                                                                                                                                                           |
| Max topics per `unsub` frame          | 50                      | Longer frame refused whole with `invalid_options` (`field: topics`), §5.3.                                                                                                                                                                                                                                                                                                    |
| Max subscriptions per connection      | 200                     | New subscribes rejected with `subscription_limit`.                                                                                                                                                                                                                                                                                                                            |
| Max deep `book.*` subs per connection | `ws.max_deep_book_subs` | Default in §16.2 (the one owner of the number); further (symbol, depth ≥200) `book` subscribes rejected with `subscription_limit` (§6.1).                                                                                                                                                                                                                                     |
| Max `bars.*` subs per connection      | 16                      | Further `bars.*` subscribes rejected with `subscription_limit` (SR-E12-07, §6.1).                                                                                                                                                                                                                                                                                             |
| Max connections per user              | 8                       | Oldest idle connection is closed with `bye` when exceeded.                                                                                                                                                                                                                                                                                                                    |

**Fragmented client messages (#2176).** A client message may take at most 64 frames (its first frame and the continuation frames after it), and the server layer charges each of them 64 B against its 260 KiB limit (§4.4); past either, it closes the connection with `1009`, with no `bye` first, and counts the close in `cv_ws_closes_total{reason="frame_too_big"}`.

Snapshot chunking: a `snap` larger than 4 MiB is sent as N frames sharing one `id`, each binary frame with `partial` set, the last one clearing it. All chunks consume **one** sequence number in total, assigned to the final chunk; intermediate chunks carry `s: null`. The frames of one set share that `id`; a single-frame `snap` has none. `partial` is a CVWB header bit, so a structured chunk has none: in either encoding the signals are the shared `id` and `s: null` on every chunk but the last. A client assembles and applies the set as §7.2 says (a `generation_swap` replacement included). A snapshot is all binary or all structured (§3.4), never a mix. A set is left incomplete only when the server drops the subscription's queued frames after the head was sent (§8.4: the ladder, or a control frame that supersedes them; §10.1: a chunk that cannot be encoded, or whose emission raises), and the client then replaces it as §7.2 says. The server never starts a ladder check between the chunks of one snapshot it is queuing, so a check never drops the head of a set and leaves its tail queued.

Bars chunking: a `bars` frame, in either encoding, stays within the 4 MiB outbound limit, and a kind-4 frame also splits by the time-span rule below. A kind-4 snapshot sends its frames as chunks (1 000 six-hour bars take 6 kind-4 frames), a structured snapshot is chunked by size only, and a delta sends its frames as several `d` frames, each with its own `s`, in order.

Time span of a binary bars or footprint frame: per-bar times are `u32` offsets from the header's `ts_base_ms` (§3.4), so one frame spans at most 2³²−1 ms (about 49.7 days). Bars (body_kind 4) and footprint (body_kind 5) share one rule: a new frame starts when a bar's open time is more than 2³²−1 ms after the frame's `ts_base_ms` or earlier than it (offsets are unsigned), whatever the frame's size, and inside a snapshot those frames are `partial` chunks as above, each with its own `ts_base_ms` (200 daily footprint bars span about 1.7 × 10¹⁰ ms). Clients key bars by `(generation, index)` (§8.2), never by frame or chunk.

Heatmap chunking (E21-T02, #605): a kind-6 frame carries one column (§3.4), so a `heatmap` snapshot is a set of `partial` chunks, one column each, as above, and a merged window of a binary `heatmap` subscription (§8.2) sends its columns as consecutive `d` frames, one per column, oldest bucket first, each with its own `s`, never one frame carrying several columns. The frames of a window are flagged and counted as a bars window's are (§8.6, "Body kinds"). A structured `heatmap` frame keeps §14.5's `columns` array.

**MessagePack client frames (as built, SR-185; #2509, #2483).** The size cap (8 KiB until `auth_ok`, 256 KiB after) is checked first, as for JSON. msgpack's C unpacker then decodes the frame under these bounds: nesting 32 (as for JSON), at most 128 entries in an array and 32 in a map, and at most 16 384 values in the frame, 72 until `auth_ok` (each container, array element, map key and map value counts one; the widest conforming `hello` has 36). A frame past any of them is a `frame_malformed` protocol violation (3 strikes -> `4400`), never `1011`. So are an ext type (a timestamp included), a binary string, a map key that is not a string, NaN or an infinity, invalid UTF-8, truncated input, trailing bytes and a text frame. A map's repeated key keeps its last value, as in JSON, but each container is checked as it completes, so one these bounds refuse is refused even when a repeated key later replaces it (#4924). On `cv.v1.json`, likewise, a binary frame is `frame_malformed` and is never read as JSON. The bounds cover every list and object the server acts on: the longest list is a `rules` sub's 100 `rule_ids`, the widest object an `opts`. Past them, the JSON path answers per topic or per option, or ignores the part, where this one refuses the frame: an option list longer than 128, an `opts` or envelope wider than 32 keys, and a `hello` or `auth` array longer than 128, or, before `auth_ok`, any frame past 72 values. A `sub` or `unsub` naming more than 50 topics is refused whole on both paths, with no strike: a `sub` with `too_many_topics` (§5.2), an `unsub` with `invalid_options` (§5.3), both naming `field: topics`; past 128 topics this decoder refuses the frame first, as `frame_malformed`, and so does the JSON path a frame past the value bound (§3.6, #4924).

---

## 4. Connection lifecycle and the authentication handshake

### 4.1 State machine

```mermaid
stateDiagram-v2
    [*] --> Connecting
    Connecting --> Negotiated: WS open, subprotocol agreed
    Negotiated --> HelloSent: client sends hello
    HelloSent --> AwaitingAuth: server sends welcome
    AwaitingAuth --> Authenticated: auth accepted (auth_ok)
    AwaitingAuth --> Closing: auth_timeout (10s) / auth_failed (3 attempts) / client_rate_limited (connect rate, after a valid auth)
    Authenticated --> Subscribed: sub accepted, snap delivered
    Subscribed --> Subscribed: deltas, ping/pong, ctl
    Subscribed --> Resyncing: gap detected or resync sent
    Resyncing --> Subscribed: fresh snap received
    Authenticated --> Reauthenticating: token near expiry -> new auth frame
    Reauthenticating --> Authenticated: auth_ok (subscriptions preserved)
    Subscribed --> Closing: bye / close / heartbeat timeout
    Closing --> [*]
```

**Key property:** re-authentication happens **in place**. When the access token is about to expire the client refreshes it over REST and sends a new `auth` frame on the _same_ socket; subscriptions, sequence numbers and book state are all preserved. There is no reconnect-on-token-refresh, which would otherwise force a full re-snapshot every 10 minutes.

### 4.2 `hello` → `welcome`

The client sends `hello` immediately on open. The server replies `welcome` with the limits the client must respect. A client that sends anything other than `hello` first is closed with `1002`.

```jsonc
// C→S
{
  "t": "hello",
  "id": "c-0001",
  "p": {
    "client": "candleviewer-web",
    "client_version": "1.0.0",
    "shell": "electron", // "electron" | "browser"
    "protocol": "cv.v1",
    "encodings": ["binary", "structured"],
    "capabilities": [
      "binary_book",
      "binary_bars",
      "binary_footprint",
      "binary_heatmap",
      "coalescing",
      "replay",
    ],
    "locale": "en-GB",
    "clock_ms": 1789132261980,
  },
}
```

```jsonc
// S→C
{
  "t": "welcome",
  "id": "c-0001",
  "ts": 1789132262002,
  "p": {
    "protocol": "cv.v1",
    "encoding": "msgpack",
    "server_version": "1.0.0",
    "connection_id": "ws_0193f2bc1d40",
    "server_time_ms": 1789132262002,
    "clock_skew_ms": 22,
    "auth_required": true,
    "auth_timeout_ms": 10000,
    "heartbeat": { "interval_ms": 15000, "timeout_ms": 45000 },
    "limits": {
      "max_subscriptions": 200,
      "max_topics_per_request": 50,
      "max_inbound_frame_bytes": 262144,
      "max_outbound_frame_bytes": 4194304,
      "min_throttle_ms": 50,
      "max_symbols_per_connection": 40,
    },
    "features": { "replay": true, "binary_payloads": true, "coalescing": true },
  },
}
```

**`welcome.limits` (normative).** Every value below is what a `welcome` advertises and what the gateway enforces; `runtime_spec_parity` (§16.5) compares them with the running gateway. `max_inbound_frame_bytes` is the cap in force, which `CV_WS_MAX_INBOUND_FRAME_BYTES` may lower (§4.3). The wire-contract golden pins these six as the shipped defaults (§2.3). `max_subscriptions`, `max_topics_per_request`, `max_inbound_frame_bytes` and `max_symbols_per_connection` are floors: a later release may raise them and may not lower them. `max_outbound_frame_bytes` and `min_throttle_ms` are ceilings: a later release may lower them and may not raise them. A deployment that lowers the inbound cap applies a policy of its own, announced to its clients, and the contract does not change with it.

| Key                          | Value     | Unit                                             | Enforced as                                                                 |
| ---------------------------- | --------- | ------------------------------------------------ | --------------------------------------------------------------------------- |
| `max_subscriptions`          | 200       | subscriptions per connection                     | `sub_ok` result `subscription_limit` (§5.2)                                 |
| `max_topics_per_request`     | 50        | topics in one `sub` or `unsub` frame             | `too_many_topics` on a `sub`, `invalid_options` on an `unsub` (§5.2, §5.3)  |
| `max_inbound_frame_bytes`    | 262 144   | bytes (8 192 until `auth_ok`)                    | `bye frame_too_big` and `1009` (§3.6)                                       |
| `max_outbound_frame_bytes`   | 4 194 304 | bytes                                            | snapshots chunked, bars `d` split (§3.6)                                    |
| `min_throttle_ms`            | 50        | milliseconds (0 only for `orders`, `executions`) | a lower request is raised to it, and `effective.throttle_ms` says so (§5.1) |
| `max_symbols_per_connection` | 40        | distinct symbols per connection                  | `sub_ok` result `subscription_limit` (§5.2)                                 |

`limits.max_inbound_frame_bytes` applies once `auth_ok` is sent. Until then a frame may be at most 8 KiB, and a MessagePack frame at most 72 values (§3.6).

`clock_skew_ms` = server time minus the client's `clock_ms`. The UI surfaces a warning above ±2 000 ms because a skewed client mis-renders "bar closes in N seconds" countdowns. A `clock_ms` that is not a §13 `epochMs` (an integer from 0 to 2^53 - 1) is ignored as if absent, so the `welcome` then has no `clock_skew_ms`; a `ping`'s `client_ms` likewise, and its `pong` then has no `rtt_hint_ms` (§9.1, #415).

`features.coalescing` reports whether this server coalesces (§8.2). It is always `true`: the §8 mechanisms are the one outbound path. (It mirrored `CV_WS_BACKPRESSURE_ENABLED` until #2409 removed that flag on 2026-10-30; §8.4 Rollout.) The schema is unchanged: §13.3 already types every `features` value as a boolean.

### 4.3 `auth` → `auth_ok`

```jsonc
// C→S
{
  "t": "auth",
  "id": "c-0002",
  "p": {
    "access_token": "<JWT — example placeholder>",
    "environments": ["live", "demo"],
  },
}
```

```jsonc
// S→C
{
  "t": "auth_ok",
  "id": "c-0002",
  "ts": 1789132262110,
  "p": {
    "user_id": "9f1c2b4e-0a1d-4f2b-9e3a-11c0ffee0001",
    "username": "basiltt",
    "roles": ["owner"],
    "permissions": [
      "marketdata:read",
      "orders:read",
      "orders:write",
      "positions:write",
      "audit:read",
    ],
    "account_scope": [],
    "allowed_environments": ["live", "demo"],
    "session_id": "5e1a0c33-2b44-4f10-9a22-77aa11bb22cc",
    "token_expires_at_ms": 1789132862110,
    "kill_switch": { "engaged": false, "scope": "global" },
    "git_sha": "a91f0c3",
  },
}
```

Rules:

- The token is **never** sent in the URL query string (it would land in proxy logs and browser history). Header auth is impossible for browser WebSockets, so the first-frame `auth` pattern is used.
- Until `auth_ok`, the only accepted frames are `auth` and `ping`; a `pong` (the reply to a server `ping`) is dropped without a reply and counts toward the inbound rate (§8.5). Anything else → `err` with `not_authenticated` and the connection closes after 3 such frames.
- `auth_timeout_ms` (10 s) without a successful `auth` → `bye` with `auth_timeout`, close code `4401`.
- Three failed `auth` attempts → `bye` with `auth_failed`, close `4401`, and a `warning` audit entry.
- An `auth` or re-`auth` whose session is enrolment-only (its user must enrol TOTP first; `22-api-openapi.yaml`, "Enrolment-only session") is refused at once and the socket closes: `bye` with reason `mfa_enrollment_required`, close `4403`. It does not count as a failed `auth`. The client completes enrolment over REST and connects again with the full session's token. The refusal is audited as `auth.mfa_enrollment_required` with the socket's source address, within the same per-user budget as the REST `403`. A session past its 15 minutes or not minted as one (its expiry lies further ahead, or it proved a second factor its user no longer has), or one that cannot be checked, fails the `auth` as an expired token does (`err auth_failed`). One whose user was disabled or deleted after the session service read the session, a race with the disable, is closed as a late registration is (#3413, below): `bye` with reason `user_disabled`, close `4403`, counted in `cv_ws_revoked_total{reason="user_disabled"}` and logged with the session and the user; it is not a failed `auth`.
- An `auth` or re-`auth` whose session holds a view-as context that the server ended (`22-api-openapi.yaml`, "View-as session") is refused the same way: `bye` with reason `view_as_expired`, close `4403`, and it does not count as a failed `auth`. The client clears the context over REST (`DELETE /auth/session/view-as`) and connects again (§9.6).
- `token_expires_at_ms` tells the client when to re-`auth`. The client SHOULD refresh at `expires_at - 60 s`. If the token expires without re-auth, the server sends `bye` (`token_expired`, `4401`) and closes — subscriptions are not silently continued on an expired identity.

**As built (E17-S01, #2132; wired by #377).** These details are binding:

- `account_scope` lists the grants that currently permit access (a view grant that is not frozen) for a Manager or Viewer; for an Owner it is `[]`, meaning **all** accounts (the example above is an Owner). The same rule applies to the `permission_change` frame (§9.5).
- Failed `auth` attempts 1 and 2 each get `err` `auth_failed` and the socket stays open. The 3rd closes with `bye auth_failed` + `4401`. A `warning` audit entry (`auth.login_failed`, `reason: ws_auth_failed`, never the token) is written. It carries the source address (`actor_ip`, the `source_ip` of `ws auth failed`) and E04's `request_id`, so failures aggregate per source before any identity is known, and the close waits at most 2 s for it (SR-187, #2174).
- A failed `auth` also logs `ws auth failed` (`warning`; E17-T06, #571) with `connection_id`, `reason` (the `cv_ws_auth_failures_total` set), `attempt`, `reauth` and `source_ip`, and the upgrade's `request_id`. It never carries the token, the exception text or a traceback.
- A failed re-`auth` keeps the prior identity until its token expires. A re-`auth` that resolves to a different user is refused. Two independent checks refuse it, each on its own (#415): the gateway's check of the token's user and the connection's own check of the permission snapshot's user (`ConnectionAuthz.apply_snapshot`); whichever fires, it is the same failed `auth`, counted as `user_mismatch`: `err auth_failed`, and on the 3rd `bye auth_failed` + `4401` with its `auth.login_failed` row. A first `auth` is refused the same way when the permission snapshot it reads, or its SR-189 re-read, names another user than the token's; the socket is not left registered.
- Each call an `auth` or re-`auth` makes is bounded (#2155): the session service's token check, the principal read, on a first `auth` its SR-189 re-read, and the session's two view-as reads (§9.6) get 6 s apiece (`AUTH_CALL_TIMEOUT_S`). A call still pending at its bound is a server fault, not a failed `auth`: the socket closes with `bye internal_error` + `1011`, a re-`auth`'s too (ending the prior identity), as for an authenticator that reports no expiry (below). It is no strike, writes no `auth.login_failed` row and is not counted in `cv_ws_auth_failures_total`; the registrations the `auth` made (the revocation hub's, the registry's) are dropped as a failure's are, and it logs `ws auth call timed out` (`warning`) with the call's name. A call that fails within its bound, with its own `TimeoutError` included, is a failed `auth` as before. 6 s is longer than the principal store's own 5 s bound, so a slow store still yields its deny-all principal first, and shorter than the default 10 s auth window.
- `token_expires_at_ms` is the presented token's real expiry: the first instant the session service refuses it on time grounds (`issued_at` + the ADR-0020 access-token TTL, capped by the session's absolute expiry). There is no gateway-side default, and a re-`auth` takes the new token's expiry. The gateway checks the expiry before every frame it dequeues or sends and, so that a send in progress does not hold the close back, on a timer the connection owns, armed at the expiry and re-armed by a re-`auth` (#3100). Both read its monotonic and its wall clock, whichever reaches it first; the timer reads the wall clock again at least once a second. At the expiry it drops everything still queued, and the next frame is the `bye`: `token_expired` + `4401`, or the `bye` of a close already under way. A token that is already expired when its `auth` is processed is refused like any failed `auth`. An authenticator that reports no timezone-aware expiry is a server fault: `bye internal_error` + `1011`, and nothing is served (#2259).
- A revocation published to the `RevocationHub` closes the sockets already authenticated with that session the same way: queued frames are dropped and the next frame is the `bye`. Every session revocation is published, from the session service after the row update (#2272): logout, a revoked session, sign-out everywhere, refresh-token reuse, the failed-unlock limit, the owner TOTP reset and a role change (every live session of the user, SR-013, #2101) all end with `bye session_revoked` + `4401`. Absolute expiry is published too, when `refresh` or `require_active` observes it, but a socket normally ends first with `token_expired` at its token deadline (above). That publish matters only for a socket still registered on the session. A refresh-token rotation is not a revocation, and neither is the rotation of a successful step-up (SR-013, #2101): the socket stays open for its in-place re-`auth` with the new session's token (§4.1), and nothing is published. An `auth` or re-`auth` that is in flight when its session is revoked gets no `auth_ok` (#2739). The socket ends the same way, with the `bye` and close code the hub sends for that reason (`4403` for `user_disabled`). It registers with the hub for the presented session as soon as the session service accepts the token, so a revocation published after that closes it. One published after the session service read the session as live, but before the socket registered, is read from the hub's memory of revoked sessions. Each is kept for one access-token lifetime; past 4 096 sessions the oldest is forgotten first, which reopens this window for that session only. A re-`auth` drops the old session's registration only once it is accepted, so a revocation of either session while it is in flight closes the socket. A first `auth` refused this way is an unauthenticated close and writes no `ws.connection.closed` row (below). The registry keeps a like memory of a disabled user, for one access-token lifetime and at most 1 024 users (the oldest is forgotten first, which reopens this window for that user only): a socket that registers after the per-user close on a token issued at or before the disable gets `bye` `user_disabled` + `4403`, never `auth_ok`, even on a session no revocation names, such as one a refresh rotated (#3413, §9.5). Still open: a socket on a session rotated out over REST that has not re-`auth`ed yet is not closed by a revocation of the successor session, except a role change's, which publishes every member of each revoked session's rotation family (#2101). It ends at its own token's expiry, and a re-`auth` with the revoked successor's token is refused like any failed `auth`. The idle lock intentionally does not end the socket (E09-S03).
- Three malformed or unexpected frames after `hello` close with `bye bad_client` + `4400`.
- The heartbeat-timeout `bye` (`heartbeat_timeout`) uses `1001`. It is queued at the heartbeat deadline, 45 s after the last inbound frame, by the timer that queues the token-expiry close (#3100).
- More than 8 connections per user: the oldest idle one is closed with `too_many_connections` (`4429`).
- Both subprotocols are served, `cv.v1.msgpack` first (§2.2, #2483). Its client frames are decoded under the SR-185 bounds (§3.6), and its data frames carry CVWB payloads raw, as `e: "b"` (§3.2).
- New connections per user are rate limited (#2558): at most `CV_WS_MAX_AUTHS_PER_USER_PER_MIN` (20 by default, 1 to 20) sockets may complete their first successful `auth` in any sliding 60 s window. A failed `auth` (it has its own 3 strikes) and an in-place re-`auth` do not count; only a new socket's first successful `auth` does. The socket that would exceed the limit gets `bye` `client_rate_limited` with `retry_after_ms` (the time until the oldest counted `auth` leaves the window, at least 1 000) and `reconnect: true`, then close `4429`, **instead of** `auth_ok`. It never becomes authenticated, so it writes no `ws.connection.closed` row, which is the point: a valid token cannot open and close sockets in a tight loop and add one audit row per close. Every refusal is counted in `cv_ws_connect_rate_limited_total` (and in `cv_ws_closes_total{reason="client_rate_limited"}`, a series the inbound frame limiter's `4429` shares). The warning that names the user and the peer address is capped: it is logged for a user's first refusal in a window. The count is per user, kept in memory per process, and forgotten once a user's window is empty.
- Sockets that have not authenticated yet are capped per process (#2155): a socket counts from `accept` to its first `auth_ok`, and at most 64 count at a time (`MAX_UNAUTHENTICATED_SOCKETS`: 8 users with 8 sockets each, all reconnecting at once). A re-`auth` never counts, and a socket that ends any other way (a close by either side, a fault, a cancellation) stops counting then. Past the cap a new socket is accepted and at once gets `bye server_shedding_load` with `retry_after_ms` 10 000 (the auth timeout, the longest a counted socket may still wait for `auth_ok`) and `reconnect: true`, then close `1013`, before any frame is read. It is never counted and writes no audit row, as it has no identity. The `bye` and the close get the 2 s close flush deadline (§4.4). Each refusal is counted in `cv_ws_closes_total{reason="server_shedding_load"}`, which is never capped. Its `ws socket shed` warning, with the cap and the peer address, is capped as §2.5's is: at most 10 a minute, then one `ws socket sheds suppressed` line, and the rest of that minute is only counted.
- `welcome.server_version` comes from settings (`CV_VERSION`): 1 to 32 printable ASCII characters with no space at either end (§13.3), the label the client keeps; `hello.client_version` has the same 32-character bound (§13.2). A `CV_VERSION` outside the §13.3 bound refuses startup. `auth_ok.git_sha` comes from `CV_GIT_SHA`. No `welcome` carries `git_sha`, so the exact build is not sent before authentication (E09-X02 F-8); §13.3 keeps the optional member declared, and cv.v1 still admits it. `auth_ok.kill_switch` reflects the live kill-switch state at the time of the `auth`.
- Settings (`CV_WS_*`): `CV_WS_AUTH_TIMEOUT_S` (10), `CV_WS_MAX_INBOUND_FRAME_BYTES` (262 144), `CV_WS_MAX_CONNECTIONS_PER_USER` (8), `CV_WS_MAX_AUTHS_PER_USER_PER_MIN` (20), `CV_WS_SHUTDOWN_GRACE_MS` (5 000), `CV_WS_SHUTDOWN_EXPECTED_DOWNTIME_MS` (20 000), `CV_WS_QUEUE_BYTES` (8 388 608, floor 4 194 304), `CV_WS_QUEUE_FRAMES` (2 000, floor 256) and `CV_WS_CLASSIFY_INTERVAL_MS` (1 000). The defaults are the values in this section, §8.3, §8.4 and §9.4. The §8 mechanisms always run, and `welcome.features.coalescing` is `true` (§4.2); `CV_WS_BACKPRESSURE_ENABLED`, the C-4.13 flag that selected them, was removed by #2409 (2026-10-30). `CV_WS_QUEUE_BYTES` and `CV_WS_QUEUE_FRAMES` may be lowered down to their floors and never below them, and never raised above the values here (a raise needs a security review, E17 threat model §6); so may `CV_WS_MAX_INBOUND_FRAME_BYTES`, `CV_WS_MAX_CONNECTIONS_PER_USER` and `CV_WS_MAX_AUTHS_PER_USER_PER_MIN`, down to 1 024, 1 and 1 (#415); `CV_WS_CLASSIFY_INTERVAL_MS` is held to 500-10 000. The floors, 4 194 304 bytes and 256 frames, are typo guards that refuse, at startup, a byte budget under one maximum outbound frame or a frame budget under the 200 allowed subscriptions (§3.6), either of which would close a connection at its first large frame or its first round of snapshots. At a floor nothing more than one maximum frame is promised to fit.
- `auth_ok` carries `user_id`, `roles`, `permissions`, `account_scope`, `session_id`, `token_expires_at_ms`, `kill_switch` and `git_sha`, on a first `auth` and an in-place re-`auth` alike. It does not carry `username` or `allowed_environments`, which the examples above show and §13.4 marks optional (#2486).
- `auth_ok.kill_switch` carries the same role-filtered view as the `system` topic (§15.9), on a first `auth` and on an in-place re-`auth` alike: the whole object for the Owner; for a Manager or Viewer only `engaged`, `scope`, `engaged_at_ms` and the `exchange_account_ids` its `account_scope` lists. A connection whose principal holds no role gets no `kill_switch` (the field is optional, §13.4).
- When an authenticated connection ends, one `ws.connection.closed` audit row is attempted (#2486):
  - its reason is the close reason: the `bye`'s (`other` if it is not a §13.6 reason); else `internal_error` after a fault; else `shutdown` when the server is shutting down (§9.4) and its host ended the socket (uvicorn's own `1012`, or the cancellation of the handler when uvicorn's graceful timeout expires); else `client_closed`: a close the client sent, a drop that a read or a failed send saw, or its own `1012` while the server runs. While the server is shutting down the label is best effort: a client's own `1012`, and a client that drops unseen just before the host cancels the handler, cannot be told from the host and read `shutdown`; and a send that fails in that window cannot be told from a socket the host has already closed, so a host's `1012` can read `client_closed` (the failed send ends the writer, which stops a reader that is busy, in a re-auth that hangs, before it reads the `1012`). Both labels are `info` rows. uvicorn's own `1012` under `--reload` reads `client_closed`, because `--reload` does not mark the server as shutting down;
  - it is `warning` for `auth_failed`, `slow_consumer` and `internal_error`, and `info` otherwise;
  - a close also carries an `after_state` of at most two bounded fields (E17-T03). `trigger` says what drove the close, from a closed vocabulary of three values: `budget` or `redrop` for a `slow_consumer` close of §8.4 step 3, and `flush_deadline` only for a close that had no step 3 trigger and whose `bye` flush missed its 2 s deadline (§4.4, §8.4). `flush_abandoned: true` is added whenever that deadline expired, whatever the close's reason, and is never written as `false`. So a step 3 close whose flush also expires keeps `budget` or `redrop` and gains `flush_abandoned: true`, and any other close whose flush expires carries `{"trigger": "flush_deadline", "flush_abandoned": true}`. The row's reason stays the `bye`'s, no other field or value is written, and it stays one row, not a second action. The one other `slow_consumer` close carries no step 3 trigger: the registry's eviction of a connection whose `permission_change` or `revoked` send stalled or failed (the 2 s fan-out send timeout, E17 threat model §6), which is also a `slow_consumer` close, carries `trigger` `flush_deadline` and `flush_abandoned: true` when its own flush expires and nothing otherwise;
  - it carries E04's `request_id` and never the token;
  - it is best effort, bounded at 2 s, and a write that has not started is abandoned if the handler is cancelled while waiting for it (E17 threat model WS-R04).

  An unauthenticated close writes no row; its 3rd failed `auth` is already audited.

- Every WS audit row whose write was attempted and is not confirmed written (this close row, `auth.login_failed`, `auth.ws_origin_refused`, `auth.mfa_enrollment_required`, `ws.subscribe.granted`, `ws.subscribe.denied`, `ws.subscription.revoked`, `ws.permission_snapshot.refused` and `ws.rebuild.refused`) counts once in `cv_ws_audit_failures_total{reason}` when its wait ends (SR-186, #2174): `error` (the sink raised: lost), `timeout` (its 2 s bound expired: it may still land), `cancelled` (a cancellation ended the wait) or `abandoned` (a §9.5 change's writer gave up its remaining rows after 3 failed in a row, or a §6.4 removal's rows were dropped unwritten: its audit queue was full, or the writer ended). Two rows differ: a refused upgrade's write runs on when its wait is cancelled, so it counts `error` only if it then fails, and an enrolment-only refusal's (this section, #2295) also when it is still running at shutdown. The `ws.subscribe.denied` record, written before its frame's `sub_ok`, is bounded at 2 s like the rest, so the reply waits at most that long for it. Any increase raises `WsAuditWriteFailed` (a ticket; runbook in `07-release-and-prr.md`).

- Every WS audit row (those listed above and `admin.view_as_refused`, §9.6) carries the upgrade's `request_id`, the id `CorrelationMiddleware` bound for the connection (E04). That binding lasts the socket's own task, so the rows written there read the id from the request context: the close row (`ws.connection.closed`), `auth.login_failed`, `auth.mfa_enrollment_required` and `auth.ws_origin_refused`, whose refused upgrade has no connection authz at all. The `admin.view_as_refused` row of a refused action frame is written there too, in the socket's own task, and passes `authz.request_id` explicitly (#3990). A row that can be written from another task (a permission change's fan-out, a §6.4 removal, a job) does not see the binding, so the rows `ws/permissions.py` writes (`ws.subscribe.granted`, `ws.subscribe.denied`, `ws.subscription.revoked`, `ws.permission_snapshot.refused` and `ws.rebuild.refused`) take the id from the connection's authz, which holds the upgrade's (#3990). The summary `admin.view_as_refused` that the refusal flush job writes for many frames names no request.

- A connection writes at most 20 `ws.subscribe.denied` records (§5.2) in any sliding 60 s window (#3185), the size and window of the CSRF and session-fixation refusal budgets; a record leaves the window once it is a full window old. Past the budget a frame's record is not written and the frame waits for no write: its `sub_ok` is the one it would get within the budget, and the record counts once in `cv_ws_subscribe_denied_unaudited_total`, however many refusals it holds. A record kept back takes no place in the budget, so a connection past it cannot lengthen its own wait. That counter is not a `cv_ws_audit_failures_total` reason and raises no alert: keeping a record back past the budget is flood control (C-2.9 vs C-2.18, as for the CSRF and session-fixation refusals), not a failed write. The `ws subscribe-denied audit over budget` warning names the socket and the user (`connection_id`, `actor_user_id`) with the budget and the window, and is capped: it is logged for a connection's first record kept back in a window. The budget belongs to the connection: `unsub` and `sub` do not reset it, and it ends with the socket. `ws.subscribe.granted` records (§5.2) draw on a budget of their own, of the same size and window: past it a record is counted in `cv_ws_subscribe_granted_unaudited_total`, not written, and the `sub_ok` is unchanged (#415). What is audited (C-2.9): every refusal is answered in its frame's `sub_ok` and counted in `cv_ws_subscribe_total{topic,result}`; of a connection's records, at most 20 in any sliding 60 s are written, each as §5.2 describes; past the budget, each record is counted and not written, and the capped warning names the connection.

- Gateway metrics as built: connections in use are `cv_ws_connections_in_use` (the ticket's `cv_ws_clients`), and `cv_ws_closes_total` is labelled by `reason` alone, because each reason has one close code (#2486).

### 4.4 Close codes

| Code   | Name            | Meaning                                       | Client action                                |
| ------ | --------------- | --------------------------------------------- | -------------------------------------------- |
| `1000` | normal          | Clean shutdown by either side.                | Do not auto-reconnect if user-initiated.     |
| `1001` | going away      | Server restarting or client navigating away.  | Reconnect with backoff.                      |
| `1002` | protocol error  | Malformed handshake or frame sequence.        | Fix client; do not hot-loop reconnect.       |
| `1009` | too big         | Inbound frame exceeded the limit.             | Fix client.                                  |
| `1011` | internal error  | Unhandled server fault.                       | Reconnect with backoff.                      |
| `1012` | service restart | Server exiting without the §9.4 sequence.     | Reconnect with backoff; see §9.4.            |
| `1013` | try again later | Server shedding load.                         | Reconnect after `Retry-After` hint in `bye`. |
| `4401` | unauthenticated | Auth timeout, auth failure, or token expiry.  | Refresh, reconnect; see `bye.reconnect`.     |
| `4403` | forbidden       | Permissions revoked entirely (user disabled). | Return to login (see below); do not retry.   |
| `4429` | rate limited    | Too many frames or reconnects.                | Back off per `bye.retry_after_ms`.           |
| `4400` | bad client      | Repeated protocol violations.                 | Surface a bug report; do not hot-loop.       |

**`bye.reconnect`.** A client MUST honour `bye.reconnect`: when it is `false` the client does not reconnect with this session, and does not refresh its token to retry it. What it does instead is the reason's own, in the rows above and the paragraphs below. `session_revoked` closes `4401` with `reconnect: false` (§4.3), so a revoked session is not refreshed and reconnected; on the other `4401` reasons (`auth_failed`, `auth_timeout`, `not_authenticated`, `token_expired`) `reconnect` is `true`, and the client refreshes its token over REST and reconnects (§9.2).

A refused upgrade (§2.5) also uses `4403`, with reason `origin_forbidden`. It is sent before `accept`, so the client gets HTTP `403` and no `bye`. An `auth` or re-`auth` refused because the session is enrolment-only (§4.3) also closes with `4403`, reason `mfa_enrollment_required`. The client does not return to login: it finishes TOTP enrolment over REST, then connects with the full session's token, and never auto-retries. As built (#2155), `1013` has one cause: a socket shed at the cap on sockets that have not authenticated yet (§4.3).

A view-as switch (§9.6) closes every socket of its session with `4401`, reason `view_as_changed`, and the client reconnects into the new scope as after any `4401` (§9.2). A view-as context that the server ended closes them with `4403`, reason `view_as_expired`, as it does an `auth` or re-`auth` while the context is held. The client does not return to login: it clears the context over REST before it connects again, and never auto-retries.

`bye` is always sent _before_ the close frame (S11, §16.1; the gateway's four exceptions are noted below the example, and the host's own `1012` closes are in §9.4) so the client has a machine-readable reason:

```jsonc
{
  "t": "bye",
  "ts": 1789132999000,
  "p": {
    "code": 1013,
    "reason": "server_shedding_load",
    "message": "Ingest backlog exceeded threshold; shedding non-essential connections.",
    "retry_after_ms": 5000,
    "reconnect": true,
  },
}
```

**Four gateway exceptions.** First (#2486, as built), a frame over the transport limit (`SERVER_WS_MAX_SIZE`, 260 KiB: the 256 KiB cap plus 4 KiB of headroom, #2182) is closed with `1009` by the server layer before the gateway sees it, so no `bye` comes first. A frame between the gateway's cap (§3.6: 256 KiB, or 8 KiB until `auth_ok`) and 260 KiB gets the gateway's `bye frame_too_big`, then `1009`. Second (#2132), the flush deadline: on deadline expiry the flush is abandoned and the transport closes with no `bye`. The deadline is the close flush the gateway already has, `CLOSE_FLUSH_TIMEOUT_S` (2 s, the term §9.4 budgets; there is no second 2 s); at it the writer is cancelled, because a peer that is not reading could not receive a `bye`. The `bye` is always enqueued (on the priority lane) before the 2 s starts: the server abandons an undeliverable flush, never the attempt. The client sees the connection end without a `bye` and reconnects as for any drop (§9.2). An expiry is observable: the close's `ws.connection.closed` audit row carries `flush_abandoned: true` in its `after_state`, next to the `trigger` that §4.3 defines for it (`flush_deadline` only when the close had no step 3 trigger), and `cv_ws_overflow_total{reason="close_flush_deadline"}` counts it (§8.4, "Closing under the budget"). The 2 s starts when the close is queued, after the `bye` is enqueued (§8.4): at it a writer still parked on a send is cancelled, which ends the handler and frees the socket's slot and registrations. Until its first `auth_ok` a socket is bound the same way by `auth_timeout_s` plus the 2 s from `accept`: a writer still parked then is cancelled, after a `slow_consumer` close if no close was under way (#415). Third (#2176), a client message of more than 64 frames, or whose payload with 64 B charged per frame is over the transport limit, is closed with `1009` by the server layer before the gateway sees it, so no `bye` comes first; it is counted in `cv_ws_closes_total{reason="frame_too_big"}` (§3.6). At 64 frames the charge takes the whole 4 KiB of headroom, so a message over the gateway's cap in that many frames gets this close, not the gateway's `bye frame_too_big`. Fourth (#2176), every frame a client sends (data, continuation, ping and pong) takes one token of a per-connection budget of 256, refilled at 64 a second (§16.2); a frame that finds none closes the connection with `4429` in the server layer, so no `bye` comes first, and it is counted in `cv_ws_closes_total{reason="client_rate_limited"}`. A client within §8.5's inbound rate never reaches it. The host's own `1012` closes (§9.4: the development reloader, a forced exit, a failed planned shutdown) are uvicorn's and also come with no `bye`.

---

## 5. Subscribe / unsubscribe

### 5.1 `sub`

```jsonc
{
  "t": "sub",
  "id": "c-0010",
  "p": {
    "topics": [
      { "ch": "book.BTCUSDT.50", "opts": { "throttle_ms": 50, "encoding": "binary" } },
      { "ch": "trades.BTCUSDT", "opts": { "min_size": "0.5", "encoding": "binary" } },
      { "ch": "bars.BTCUSDT.time.1", "opts": { "encoding": "binary", "include_delta": true } },
      {
        "ch": "footprint.BTCUSDT.time.5",
        "opts": { "encoding": "binary", "price_grouping": 1, "imbalance_ratio": 3, "min_stack": 3 },
      },
      {
        "ch": "metrics.BTCUSDT",
        "opts": { "metrics": ["cvd", "tape_acceleration", "adx"], "throttle_ms": 250 },
      },
      {
        "ch": "orders",
        "opts": { "exchange_account_ids": ["a1000000-0000-4000-8000-000000000001"] },
      },
    ],
    "snapshot": true,
    "replay_session_id": null,
  },
}
```

| Field               | Type      | Default | Meaning                                                                                                                                                          |
| ------------------- | --------- | ------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `topics[].ch`       | string    | —       | Topic name (§6).                                                                                                                                                 |
| `topics[].opts`     | map       | `{}`    | Topic-specific options; unknown keys are rejected, never ignored, so typos surface immediately.                                                                  |
| `snapshot`          | bool      | `true`  | When false, the client attaches to deltas only — valid _only_ if it already holds consistent state for that topic from a REST bootstrap and supplies `from_seq`. |
| `replay_session_id` | uuid/null | `null`  | Routes market-data topics from a replay clock (§11).                                                                                                             |

An unknown key in a topic's `opts` refuses that topic alone with `invalid_options` (§5.2). The result's `field` is the key only when it is an option name the server knows, of `sub` (§5.1, §6) or `ctl` (§13.6), and otherwise `opts`, the options object, however long the key is (`params`, which §13.5 lists and no topic takes yet, §6.1, is not one). Its message is fixed, so the result carries no key the server does not know (#3479).

**As built (#2399):** a `topics` entry may also be a bare topic name (`"ticker.BTCUSDT"`), read as `{ "ch": "ticker.BTCUSDT" }`. The §13.5 schema lists only the object form, and clients should send that.

**Universal options** accepted on every topic:

| Option        | Type                       | Default                | Notes                                                                                                                                              |
| ------------- | -------------------------- | ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| `throttle_ms` | int                        | per-topic (§6)         | Minimum interval between frames; floored at `limits.min_throttle_ms` (50).                                                                         |
| `encoding`    | `"binary"`\|`"structured"` | binary where supported | Rejected with `encoding_unsupported` if the topic has no binary form. Under `cv.v1.json`, binary frames are `e: "b64"` (§3.2).                     |
| `coalesce`    | bool                       | `true`                 | Disabling is honoured only while the client keeps up; the server re-enables it under pressure and says so in a `connection_quality` notice (§8.3). |

**As built (#2823).** `encoding_unsupported` is answered only for a topic with no binary form (§6.1), on either subprotocol: there is no `b64` capability to negotiate. The server does not read `hello.capabilities` or `hello.encodings`, so neither changes a reply. A `cv.v1.json` client that asks for `binary`, or leaves `encoding` to default on a topic that has a binary form, gets that topic's binary frames as `e: "b64"` (§3.2). The default is `binary` where the topic has a binary form and `structured` where it has none.

### 5.2 `sub_ok`

Every requested topic gets exactly one result. Partial success is normal — one bad topic never fails the batch. A batched `ticker` whose `symbols` option names a symbol of no known instrument is refused `unsupported_symbol`, exactly as `ticker.{symbol}` is for its own symbol (#4707), so a pending batched `ticker` only ever waits on known symbols (§7.7, W11). A refused topic's `error` carries `retryable` as §10.2 gives it for the code. A topic the rebuild budget refuses (§7.5) gets `ok: false` with `resync_rate_limited` and is not subscribed. The budget is checked after every refusal decided from the entry itself (shape, unknown, options, forbidden, scope, duplicate, the 200 and 40 caps) and before the upstream subscription or `bars` lease is taken, so it also wins over a refusal at that step; no refused topic draws, except one that a §9.5 change, or the socket's end, ends during a later await of its frame (below). As built (#415), at 200 subscriptions a new topic is refused `subscription_limit` before it is read, so one that would also be refused for its name, options or authorisation gets `subscription_limit` there (an entry with an unknown field keeps `invalid_options`: that check comes first); a topic held already still gets `duplicate_subscription`, and `system` stays attached.

**A malformed `sub` is refused whole (#2396, #2399, #2292).** The rule above covers topics, not entries that are not topics. A `sub` whose shape breaks §13.5 in one of the following ways gets one `err` instead of a `sub_ok`, with the code `invalid_options` unless the way names another: nothing is subscribed, and it is not a protocol strike (§4.3). The ways are:

- the payload is not an object, or has a key other than `topics`, `snapshot` and `replay_session_id` (`field`: `p`);
- `topics` is missing or not a non-empty array (`field`: `topics`);
- `topics` has more than 50 entries, the `maxItems` of §13.5 and `welcome`'s `max_topics_per_request`: the code is `too_many_topics` (`field`: `topics`; SR-192). The length is checked before any entry is read, so the check costs the same however long the array is; the reply carries no result per entry, and no audit record is written;
- an entry is neither an object nor a string, or a string that is not a topic name (`field`: `topics[i]`);
- an entry object's `ch` is missing or not a topic name (`field`: `topics[i].ch`).

When more than one applies, the first in this list names the code and the `field`; the last two are checked entry by entry, so the first entry that breaks either names it. A topic name is `common.schema.json#/$defs/topic`, and `field` never echoes what the client sent. Every other §13.5 violation stays per topic: an unknown key in a topic entry, a `snapshot` that is not a boolean or a `replay_session_id` that is not a uuid gives that topic `invalid_options`. So every `sub_ok.results[].ch` is a valid topic name, and a `sub_ok` holds at most 50 results. A well-formed topic the server cannot serve (unknown, unsupported symbol, bad `opts`, denied) still gets its own result. This is an orchestrator contract decision (2026-10-15); the owner may override it.

**Audit (SR-192, #2292).** The refusals in one `sub_ok` that are audited, every `forbidden` and `account_scope_denied` and any refusal of a private-family topic, are one `ws.subscribe.denied` record for the frame, never one per topic (not a topic ended before its reply, below). Each such refusal has an `object_id`, its topic family, and a `reason`, its code; for a `machines` topic they are the full `ch` and, when its entity was refused, the internal reason (§6.4). The record's `object_id` and `reason` are the first refusal's. It names the socket: its session in the `session_id` column, as the close row's; its `connection_id` in `after_state` (#415), since the row's `object_id` is the topic. When the frame has two or more such refusals, `after_state` also holds their `count`, every code among them (`codes`, sorted) and the `[object_id, reason]` pairs of the first 10 in request order (`refusals`). An entry that §6.2 narrowed (it named an account out of scope beside one in scope) is one such refusal, with code `account_scope_denied` and reason `narrowed`; its result stays `ok`, it is listed in the frame's one record (a `WARNING`), and it draws on the denial-record budget below (#415). A topic name the client sent is recorded only for a `machines` topic (§6.4); any other is recorded by its family. A `sub` refused whole writes no record. A connection writes at most 20 of these records in any sliding 60 s window; past that a frame's record is counted instead of written, and its `sub_ok` is unchanged (§4.3, #3185).

**The subscription a result names (#3218).** An accepted result carries its subscription's `sub_id`: an opaque id, valid only on this connection and never reused on it (as built `s_<n>`, and `system` for `system`). A refused result has none. Each result of a replay `sub` (§11) whose `replay_session_id` is a uuid also carries `rs`, that id in lower-case canonical form as its data frames carry it, whether accepted or refused; the `system` result never does. So a client tells a replay result from its live twin's without the request `id`.

```jsonc
{
  "t": "sub_ok",
  "id": "c-0010",
  "ts": 1789132262300,
  "p": {
    "results": [
      {
        "ch": "book.BTCUSDT.50",
        "ok": true,
        "sub_id": "s_01",
        "snapshot_pending": true,
        "effective": { "throttle_ms": 50, "encoding": "binary", "depth": 50 },
      },
      {
        "ch": "trades.BTCUSDT",
        "ok": true,
        "sub_id": "s_02",
        "snapshot_pending": true,
        "effective": {
          "throttle_ms": 100,
          "encoding": "binary",
          "min_size": "0.5",
          "cluster_window_ms": 0,
          "cluster_tolerance_ticks": 0,
          "big_trade_threshold": "250000",
          "big_trade_mode": "notional",
        },
      },
      {
        "ch": "bars.BTCUSDT.time.1",
        "ok": true,
        "sub_id": "s_03",
        "snapshot_pending": true,
        "effective": {
          "throttle_ms": 250,
          "encoding": "binary",
          "include_delta": true,
          "history": 500,
        },
      },
      {
        "ch": "footprint.BTCUSDT.time.5",
        "ok": true,
        "sub_id": "s_04",
        "snapshot_pending": true,
        "effective": { "throttle_ms": 250, "encoding": "binary", "price_grouping": 1 },
      },
      {
        "ch": "metrics.BTCUSDT",
        "ok": true,
        "sub_id": "s_05",
        "snapshot_pending": true,
        "effective": { "throttle_ms": 250, "metrics": ["cvd", "tape_acceleration", "adx"] },
      },
      {
        "ch": "orders",
        "ok": false,
        "error": {
          "code": "account_scope_denied",
          "message": "None of the requested accounts are in scope.",
          "retryable": false,
        },
      },
    ],
  },
}
```

`effective` echoes the options **after** clamping, so a client that asked for `throttle_ms: 5` sees it became 50 and can stop expecting 200 fps.

**Audit of the private subscriptions (SR-186, #2174).** The private-topic subscriptions one `sub` makes (§6.2, and `machines`, §6.4, but no kind that no account or user scopes: `book`, `recording`, `kill_switch`, `live_gate`; #415) are one `ws.subscribe.granted` record for the frame, written once its `sub_ok` is queued: `object_kind` `ws_connection`, `object_id` the connection id that `welcome` gives, and in `after_state` their `count` and, for the first 10 in request order, each `ch` with its granted `exchange_account_ids` (`subscriptions`). A public topic writes none. It is one record however many topics the frame holds, and it is best effort, bounded at 2 s (E17 threat model WS-R04). A connection writes at most 20 of these records in any sliding 60 s, on a budget of its own; past it a record is counted in `cv_ws_subscribe_granted_unaudited_total`, not written (§4.3, #415).

**A topic ended before its reply (as built, #2896).** A topic that a §9.5 change (or the socket's end) ends after the server accepts it and before its `sub_ok` is queued, while its upstream subscription or `bars` lease is taken or during a later await of the frame (another topic's, or the write of the frame's `ws.subscribe.denied` record), is answered refused, after a §9.5 change's `permission_change` and `revoked`. Its code is the one a `sub` of it gets now, `forbidden` or `account_scope_denied` (`forbidden` when nothing refuses it any more); a bar-service refusal in that same step keeps its own code (§6.1). Like any refusal it has no `sub_id`, so a change's `revoked` names a `sub_id` that no `sub_ok` gives. It gets no `snap` and no `ws.subscribe.granted` record, and it is not a `ws.subscribe.denied` refusal: a §9.5 change's `ws.subscription.revoked` row, which names its `sub_id` (§9.5), records it. The socket's end has no change: no `permission_change`, `revoked` or row, and its reply reaches no client. `cv_ws_subscribe_total` counts it under its code (§6.2). Ended while its own upstream subscription or lease is taken, it draws nothing; ended during a later await, it keeps the draw of its start (§7.5). A removal of a `machines` entry (§6.4) ends a topic the same way: the `sub` it ends is refused `forbidden` for an unscoped kind too, although that removal's `revoked` allows a resubscribe, so a client that reads both subscribes again, and its next `sub` is accepted as pending.

### 5.3 `unsub`

```jsonc
{ "t": "unsub", "id": "c-0020", "p": { "topics": ["book.BTCUSDT.50"] } }
{ "t": "unsub_ok", "id": "c-0020", "ts": 1789132999100, "p": { "results": [ { "ch": "book.BTCUSDT.50", "ok": true, "ended": [ { "sub_id": "s_01" } ] } ] } }
```

Unsubscribing from an unknown or already-removed topic is **not** an error (`ok: true`, `noop: true`) — this keeps teardown idempotent during pane close races.

**Live and replay (#3218).** An `unsub` names its streams as a `resync` does (§7.5): each entry's `ch`, with the envelope `rs` of a replay session, which applies to every entry of the frame. An entry ends the subscription of its `ch` in that session, or the live one when there is no `rs`, so an `unsub` without `rs` never ends a replay stream, and a live and a replay stream of one `ch` take two frames. An entry that matches nothing is `ok: true, noop: true`, as above. `unsub` carries no `sub_id` (§16.6 W10). An `rs` that is present and not `null` but is not a uuid refuses the whole frame, after the shape checks below: `err` `invalid_options` (`field`: `rs`), nothing unsubscribed, no strike. An `ok: true` result that ended a subscription lists it in `ended`: one entry, since an entry ends at most one subscription, with its `sub_id` and, for a replay one, its `rs` (§5.2).

**A malformed `unsub` is refused whole (#2572, #2875).** As for `sub` (§5.2), an `unsub` whose shape breaks §13.5 in one of the following ways gets one `err` `invalid_options` instead of an `unsub_ok`: nothing is unsubscribed, and it is not a protocol strike (§4.3). The ways are:

- the payload is not an object, or has a key other than `topics` (`field`: `p`);
- `topics` is missing or not a non-empty array (`field`: `topics`);
- `topics` has more than 50 entries, the `maxItems` of §13.5 and `welcome`'s `max_topics_per_request` (`field`: `topics`). The length is checked before any entry is read, so the check costs the same however long the array is, and the reply carries no result per entry. A `sub` over 50 is refused the same way, with `too_many_topics` (§5.2);
- an entry is not a string, or is a string that is not a topic name (`field`: `topics[i]`).

When more than one applies, the first in this list names the `field`. A topic name is `common.schema.json#/$defs/topic`, and `field` never echoes what the client sent. So every `unsub_ok.results[].ch` is a valid topic name, and an `unsub_ok` holds at most 50 results. A well-formed name that holds no subscription is still `ok: true, noop: true`, as above.

**As built (E17-S02, #2159):** `unsub` of `system` returns `ok: false` and the topic stays attached (§6.2).

### 5.4 `ctl` — retuning a live subscription

Retuning the throttle without tearing down the subscription or re-snapshotting:

```jsonc
{ "t": "ctl", "id": "c-0030", "ch": "book.BTCUSDT.50", "p": { "throttle_ms": 200 } }
{ "t": "ctl_ok", "id": "c-0030", "ch": "book.BTCUSDT.50", "ts": 1789133000000, "p": { "effective": { "throttle_ms": 200 }, "sub_id": "s_01" } }
```

Changing `depth`, `price_grouping`, `time_bucket_ms`, the `metrics` list or the `instances` list **invalidates the current state**, so the server answers `ctl_ok` with `"resnapshot": true` and immediately sends a fresh `snap` that continues the sequence: it takes the next number and carries `meta.previous_seq` (§7.7). Its reason is `reconfigure`, unless a snapshot was already pending for another reason. The client must discard its prior state on seeing that flag.

**As built (#2823).** `ctl` takes the keys of §13.6, and of those only the ones the topic's own options include (§6.1): `throttle_ms`, `coalesce` and `paused` on every topic the client subscribed to, `min_size` on `trades`, `price_grouping` on `footprint`, `heatmap` and `profile`, `depth` and `time_bucket_ms` on `heatmap`, `metrics` on `metrics`, and `instances` on `indicators` (§6.1). `system` is attached to every connection (§6.2), not held as a subscription, so a `ctl` for it gets `not_subscribed`. A change to `depth`, `price_grouping`, `time_bucket_ms`, `metrics` or `instances` re-snapshots when the effective value changes. `throttle_ms`, `coalesce` and `min_size` never do, and a resume does (below). `bar_type` and `param` are not `ctl` keys: on `bars`, `footprint` and `indicators` they are in the topic name, and on `metrics` they are options of `sub` (§6.1), echoed in `effective` and fixed there. A `ctl` that names one of them, or any other key (`encoding`, `from_seq`, `from_ts_ms`, a scope option of §6.2, `depth` on `book`, a typo), gets `err` `invalid_options` and changes nothing. Its `field` is the key when it is an option name the server knows, of `sub` (§5.1, §6) or `ctl` (§13.6), and `p`, the options object, when it is not, however long the key is (`params`, which §13.5 lists and no topic takes yet, §6.1, is not one). A `ctl` key the server does not know is never carried by the `err`, in `field` or in its message (#3370). To change a bar series, `unsub` and `sub` again.

**Pause and resume (#2517).** While `paused: true`, the server emits no `d` for the subscription and consumes no sequence number. The pause holds until a `ctl` sets `paused: false`: a `ctl` that omits `paused` (a hidden window's throttle change, §8.5) leaves it in place, and its `ctl_ok.effective` echoes `paused: true`. A `ctl` that resumes the subscription (`paused: false` after `paused: true`) also answers `"resnapshot": true`, and a `snap` comes before any further `d`, as for an identity change. Otherwise the updates published during the pause would be lost with no gap to show it. Pausing, or resuming a subscription that is not paused, does not re-snapshot.

**The subscription a `ctl` names (#3218).** A `ctl` names its stream as a `resync` does (§7.5): the envelope `ch`, with the envelope `rs` of a replay stream. It retunes the subscription of `ch` in that session, or the live one when there is no `rs`; a `ctl` without `rs` never reaches a replay stream. `ctl` carries no `sub_id`: its payload is §13.6's options (§16.6 W10). After the envelope `ch` check below, an `rs` that is present and not `null` but is not a uuid gets `err` `invalid_options` (`field`: `rs`), then a `ctl` whose stream does not exist gets `not_subscribed`, and only then are the options read; none of these changes anything or is a strike. `ctl_ok` names the subscription it retuned: `p.sub_id`, and the envelope `rs` when it is a replay one (§11).

**As built (E17-S02, #2159):** a `sub` that would take a connection past 40 distinct symbols is refused per topic with `subscription_limit`. More than 50 topics in one `sub` refuses the whole frame with `too_many_topics` (§5.2, #2292).

**The envelope `ch` (#2572).** A `ctl` whose `ch` is present and not `null`, but is not a topic name (`common.schema.json#/$defs/topic`: not a string, or a string of another shape) gets `err` `invalid_options` (`field`: `ch`) and changes nothing. It is not a protocol strike (§4.3). The `err` carries no `ch`, because the envelope `ch` is a topic name (§13.1) and the server never echoes one that is not. A `ctl` with no `ch` (absent or `null`) gets `not_subscribed` without one, as before, unless its `rs` is malformed (`invalid_options`, above). A topic name that holds no subscription gets `not_subscribed` with that name.

**Subscription quota (E21-X02, #652).** A `ctl` that would raise its subscription's weight (§16.2; a `heatmap.*` subscription that is `structured` or whose window cannot hold its depth weighs three times its binary weight) past a quota, through a spec option (`depth`, `price_grouping`, `time_bucket_ms`) or through `throttle_ms`, or would move a `heatmap.*` subscription to a spec past its user's distinct specs or past the user's share of one symbol's specs, gets `err` `subscription_limit` (with its `id` and `ch`) and changes nothing, as a `ctl` past a heatmap spec cap does (§6.1): its options are not applied, no `snap` follows and it draws nothing on the rebuild budget below. The new weight is computed from the options the `ctl` would leave in force and checked against each quota less the subscription's own weight, after the spec caps; the weight the subscription is charged moves in the same step that applies the `ctl`. A `ctl` that neither raises the weight nor moves to a spec its user does not hold is never refused for a quota.

**Rebuild budget (SR-193, #2293).** A `ctl` that would answer `resnapshot: true`, an identity change or a resume, draws on the rebuild budget (§7.5), even while a `snap` is already pending. When the budget refuses it, the `ctl` gets `err` `resync_rate_limited` (with its `id` and `ch`) and changes nothing: its options are not applied, no `snap` follows, and the stream carries on as before, paused or not. A refused request is not a protocol strike (§4.3), draws nothing, and counts only as an inbound frame (§8.5); the client backs off before it retries (§8.5). A `ctl` that does not re-snapshot never draws and is never refused for the budget.

**Why `ctl` exists.** The UI changes throttle constantly: a pane that scrolls out of view drops to 1 000 ms, a maximised DOM goes to 20 ms, a backgrounded Electron window goes to 1 000 ms for everything. Doing that with unsub/sub would re-snapshot a 200-level book every time the user switches tabs.

---

## 6. Topic catalogue

Topic names are dot-separated, lower-case, with symbols in Bybit's native upper-case form: `{family}.{symbol}[.{param}...]`.

**Freshness SLO (`stale`, §7.2; #2487).** The SLO is the ingestion staleness watchdog's per-stream-kind threshold (`25-market-data-trust-contract.md` §3), with no WS-only limit: a `book` topic is behind it once its book has applied no frame for the book threshold (2 s; the verdict `GET /market/orderbook` serves as `stale`), and a `bars` or `indicators` series once its symbol's trade feed, from which the series is built, has had no frame for the trade threshold (10 s). The verdict fails closed: a demanded symbol whose feed has delivered no frame yet is behind it (stored bars served before the tape's first frame are stale), as is every series when no trade feed is attached at all, and the age restarts only on a frame, never on a reconnect (the watchdog's own health timers restart on one, so after an outage the WS verdict reads stale until the first frame while the watchdog's does not yet). The limits measure silence, not a fault: a healthy but quiet symbol (a book that has not changed for 2 s, a perpetual with no print for 10 s) reads stale too, as `GET /market/orderbook` and the watchdog already treat it.

### 6.1 Public market-data topics

| Topic                                    | Options                                                                                                                                                             | Snapshot                                                                        | Default throttle                          | Binary     | Payload schema                                               |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------- | ----------------------------------------- | ---------- | ------------------------------------------------------------ |
| `book.{symbol}.{depth}`                  | `depth` ∈ {1, 50, 200, 500} (in the name; 500 only with `heatmap_depth_500` on), `throttle_ms`                                                                      | Full book to depth (as built: §7.7)                                             | 50 ms (depth 1 → 20 ms; 200/500 → 100 ms) | ✔ kind 1/2 | [`BookSnapshot`](#141-booksnapshot--bookdelta) / `BookDelta` |
| `trades.{symbol}`                        | `min_size`, `cluster_window_ms`, `cluster_tolerance_ticks`                                                                                                          | Last 200 prints                                                                 | 100 ms                                    | ✔ kind 3   | [`TradesBatch`](#142-tradesbatch)                            |
| `bars.{symbol}.{bar_type}.{param}`       | `include_delta` (false), `history` (0–1 000, default 500)                                                                                                           | Last `history` bars, forming bar last                                           | 250 ms                                    | ✔ kind 4   | [`BarsBatch`](#143-barsbatch)                                |
| `footprint.{symbol}.{bar_type}.{param}`  | `price_grouping`, `imbalance_ratio`, `min_stack`, `min_imbalance_volume`, `history` (≤200)                                                                          | Last `history` bars of cells                                                    | 250 ms                                    | ✔ kind 5   | [`FootprintUpdate`](#144-footprintupdate)                    |
| `indicators.{symbol}.{bar_type}.{param}` | `instances` (1–8 indicator instances, required), `history` (0–1 000, default 500)                                                                                   | Last `history` closed-bar points per instance                                   | 250 ms                                    | ✖          | [`IndicatorSeriesBatch`](#1410-indicatorseriesbatch)         |
| `heatmap.{symbol}`                       | `time_bucket_ms` ∈ {100,250,500,1000,5000} (**client-derived, see §6.1.1**; server fallback `500`), `price_grouping`, `depth`, `window_seconds` (≤900, default 900) | Window of columns, capped at the most recent that §16.2's snapshot bound allows | = `time_bucket_ms`                        | ✔ kind 6   | [`HeatmapColumn`](#145-heatmapcolumn)                        |
| `profile.{symbol}.{kind}`                | `kind` ∈ {volume, delta, tpo}, `split`, `session_anchor`, `price_grouping`, `value_area_pct`                                                                        | Current period profile                                                          | 1 000 ms                                  | ✖          | [`ProfileUpdate`](#146-profileupdate)                        |
| `metrics.{symbol}`                       | `metrics` (array of metric codes), `bar_type`, `param`                                                                                                              | Current values                                                                  | 250 ms                                    | ✖          | [`MetricsUpdate`](#147-metricsupdate)                        |
| `ticker.{symbol}`                        | —                                                                                                                                                                   | Current ticker                                                                  | 250 ms                                    | ✖          | [`TickerUpdate`](#148-tickerupdate)                          |
| `ticker`                                 | `symbols` (≤40)                                                                                                                                                     | All requested tickers                                                           | 250 ms                                    | ✖          | `TickerUpdate` (batched)                                     |
| `liquidations.{symbol}`                  | `min_notional_usd`, `cluster_window_ms`                                                                                                                             | Last 100                                                                        | 500 ms                                    | ✖          | [`LiquidationBatch`](#149-liquidationbatch)                  |
| `liquidations`                           | `symbols`, `min_notional_usd`                                                                                                                                       | Last 100 across symbols                                                         | 500 ms                                    | ✖          | `LiquidationBatch`                                           |

**As built (#2823).** The registry keeps one option map per family and, but for `book` (by depth) and `heatmap` (its `time_bucket_ms`), one default throttle per family. So a family's two shapes share both: the batched `ticker` defaults to 250 ms, like `ticker.{symbol}`. §13.5 lists the union of every topic's options without saying which topic takes which, except `indicators`, whose closed `indicatorOptions` is §13.5's own (§6.1). The registry decides, and refuses any other key with `invalid_options` (§5.1). Beyond the options in the table, `ticker.{symbol}` and `liquidations.{symbol}` also accept `symbols`, and the batched `liquidations` also accepts `cluster_window_ms`. On a per-symbol shape `symbols` is checked and echoed in `sub_ok.effective` and counts toward the 40-symbol limit (§16.2), but what is served is the symbol in the name. `params` is in §13.5, yet no topic takes it yet: `metrics` with `params` is `invalid_options` (`field`: `opts`, §5.1). E23-T02 (#658) plans per-metric `params` on `metrics`.

Notes that bite if ignored:

- **`book` depth is in the topic name, not the options**, because changing depth changes the identity of the state. `book.BTCUSDT.50` and `book.BTCUSDT.200` are two independent subscriptions with independent sequences.
- **`book` tiers and the deep-book cap (E21-T01, #604).** The book module keeps one depth tier per symbol (20 §3.2), and a `book.{symbol}.{depth}` subscription of 1, 50 or 200 is served the best `depth` levels per side of it (§7.7). Depth 1 is the top of that tier: no separate `orderbook.1` upstream is subscribed. Depth 500 moves the tier to 500 only while the `heatmap_depth_500` flag is on and the cap below holds: a `book.{symbol}.500` `sub` while `heatmap_depth_500` is off is refused at `sub` with `invalid_topic_format` (depth 500 is not offered), never served at another depth. A `sub` that would take a connection past `ws.max_deep_book_subs` (§16.2) distinct (symbol, depth ≥200) `book` subscriptions, the live one and each replay session's counted apart, is refused per topic with `subscription_limit` before it is pending, never clamped to a shallower depth. Each deep `book` subscription, live or replay, is also charged its weight against §16.2's subscription quota points, per connection and per user (the acting user, §9.6), and refused `subscription_limit` past either before it is pending.
- **`bars` `param` follows the REST convention** of `22-api-openapi.yaml` `/market/bars`: `time` → interval code (`1`,`5`,`60`,`D`…), `tick` → trades per bar, `volume` → base volume, `range` → ticks, `delta` → signed volume, `renko` → ticks or `atr:14`, `pnf` → `box:reversal`, `heikin_ashi` → underlying interval. Dots are illegal in `param`; `atr:14` and `10:3` use a colon for exactly this reason. A `param`, like a `book` depth, has one canonical spelling: a whole number has no sign, blanks or leading zeros (`50`, never `050`), and a colon joins non-empty parts. Any other spelling (`05`, `:::`, `1:`) is `invalid_topic_format` (22 `PaneIntervalCode`: one spelling per value). A `volume` or `delta` `param` below 10 times its symbol's `qty_step` is refused `invalid_topic_format` like any other bound (Refusals, below), and so is a `volume` or `delta` topic while that step is not known (before the instrument catalogue's first snapshot).
- **`footprint` and `bars` for the same `(symbol, bar_type, param)` are separate subscriptions** and each carries its own sequence. They are guaranteed _consistent_ (both derived from the same builder) but not _synchronised_ frame-for-frame; the client joins them by `(generation, index)` (§8.2; footprint bars carry the key, §14.4).
- **Unconfirmed bars.** The last bar in any `bars`/`footprint` frame may have `confirm: false`. A client MUST NOT treat it as closed — this is the flicker bug Bybit's own `confirm` flag exists to prevent. **Forming-bar cadence (#2022; from #2022 PR 2, 24 §3.2).** On a live subscription the server samples a series' forming bar once per `bars` throttle period (250 ms, this table's default) for each series whose forming bar changed since it was last routed, and at no other time: one sample shared by every subscriber of the series, not one per trade. A `throttle_ms` below 250 ms paces frames but brings no fresher forming bar, and the forming bar (`confirm: false`) of a `d` or of a snapshot is the latest sample, so while the series is live it can lag the trades the series has applied by up to one sampling period (250 ms), longer while the series' lane is held up (24 §3.5). During catch-up (replayed trades) no forming bar is sampled, so the forming bar is only as fresh as the first sample after the series joins. Each sample is the whole bar, every field as a close carries it, so the §8.2 last-write-wins rule is unchanged. A bar's open, its close and an amended close are never sampled: each goes into the subscription's next frame, unless the §8.4 ladder drops it (above), and a close carries every trade a sample skipped. A `bars` frame's `coalesced_count` (§8.2) counts the emissions it merged (a sample, or what one trade or clock tick opened, closed or amended), not trades.
- **`bars` snapshot and options (E12-T06, #399).**
  - **What the topic carries.** Only bars built from the recorded tape (row source `tape` or `parquet`), each keyed by `(generation, index)` (§8.2). Kline-backfilled rows have no builder index and no order flow, so they are never sent on WS; REST `/market/bars` and `/market/klines` serve them. A `bars` snapshot therefore carries no `meta.sources`.
  - **Snapshot.** The `history` most recent bars of the series, oldest to newest as REST `/market/bars` orders them (index order within the one generation served), the forming bar (when one exists) last with `confirm: false`. The forming bar counts toward `history`, so `history: 1` is the forming bar, or the last closed bar when none is forming. `history` is 0–1 000 and defaults to 500, the §12.1 chart depth; `history: 0` sends an empty `bars` array (deltas only). A series with no tape yet, or none inside its read (the window, or the row bound below), also gets an empty `bars` array, then deltas as bars form. A `bars` subscribe never returns `no_data_recorded`, neither the refusal nor the §12.6 warning: REST's 422 is about a requested window, which a subscription does not have. A kind-4 snapshot spanning more than 2³²−1 ms (1 000 six-hour bars do) arrives as several `partial` chunks (§3.6), each with its own `ts_base_ms`, and a structured snapshot is chunked by size only; clients key bars by `(generation, index)`, never by chunk. Any change of the series' generation while subscribed, in either direction (a new epoch after a builder cold start, #2662, or an ADR-0033 rebuild swap), is a swap: the server sends a new `snap` with `meta.reason: "generation_swap"` (§7.4), never a `d`. Every later live `snap` is built the same way, from the series as the server holds it, which takes each close before that close's `d` is sent (a store sink that times out or raises leaves that close out of the store, so out of later live snaps until the series is read again (§7.4 `history_repair`): BR-13's snapshot-side miss). So a close that the §8.4 overflow ladder dropped is in the `backpressure` snap (§7.4) when it is among the `history` newest bars, and in no frame otherwise. A client that keeps bars beyond a snapshot's span, or subscribes with `history: 0`, MUST re-read the closed bars it needs over REST `/market/bars` after any `snap`.
  - **Window.** `history` is only an upper bound: the SR-E12-02 window limits each series further, so the read behind a snapshot takes at most what its window holds, however high `history` is (about 800 bars for 12h, 400 for 1d and 57 for 1w; the last 31 d of a non-time kind), and older bars come over REST `/market/bars` (§1.2; `21-database-schema.md` §9.5). A series the server keeps also keeps the bars closed since its read, up to 1 000, so a snapshot of it (a later live `snap`, or the first one a later subscriber gets) can hold more than its window holds. Every read is also bounded by table rows, because the server filters the rows of its kind's whole table, not only the series' (`symbol` has no index; `21-database-schema.md` §9.5), a time kind's too, whose longer intervals' windows reach the 400 d cap (#399): it takes only the bars that opened at or after the open time of the `MAX_TAIL_SCAN_ROWS`-th newest row of that table inside the window (`bars/limits.py`, 500 000 as built), counted over every series of the kind; for a time kind that includes kline rows, which WS never serves, so a kline backfill can make time snapshots shallower. A sparse series' snapshot, of a time kind as of any other, may therefore start later than its window: a series with few bars among those rows gets only those, and one with none among them gets an empty snapshot though older bars exist. That start moves forward as the table fills, so the same series can get a shallower snapshot the next time it is read, and a `history_repair` `snap` (§7.4) can start later than the snapshot it replaces. Older bars come over REST `/market/bars`, which this bound does not touch. A table holding fewer than `MAX_TAIL_SCAN_ROWS` rows inside the window is read from the window start, as before. A snapshot with fewer bars than `history` does not say why (the window, that row bound, fewer bars recorded, or a read that could not complete); a client that needs to tell a series with fewer bars recorded from the other three compares its oldest bar's `t_ms` with `meta.recording_started_at` of a REST `/market/bars` response (an empty snapshot has no oldest bar).
  - **`meta`.** A `bars` snapshot's `meta` carries the series' `spec_hash` and `build_version` (SR-E12-14). `build_version` is the lowest among the bars sent, the forming bar counting as the running build, so a served bar is never traced to newer code than the code that built it. An empty snapshot (`history: 0`, or no tape yet) has no bar to take it from and carries the running `build_version`. On a live subscription the envelope `ts` is the snapshot's generation time (REST's `meta.generated_at`); on a replay subscription `ts` is the recorded time and `wt` is the wall-clock send time (§11). Every `bars` snapshot and delta's `meta.include_delta` echoes the option; a client MUST treat `delta` as absent unless it is `true`, and absent means `false` (§16.1 C13). A `bars` snapshot served while its series' builder is quarantined, or while its symbol's trade feed is behind the §6 freshness SLO, also carries `meta.stale: true` (§7.2); a client reads an absent `stale` as `false`. REST `/market/bars` and `/market/klines` name `spec_hash` and `build_version` the same way and take `build_version` by the same rule (22 `BarsMeta`, #5396). REST does not carry this `stale`: its own `stale_build` says only that a bar served was built below the running version or has no recorded one. A `bars` snapshot also carries `meta.coverage_holes` when a range within its span could not be served: the same key and item shape (`start_us` inclusive, `end_us` exclusive, exchange epoch microseconds) as REST `meta.coverage_holes`, repeated on every chunk of a chunked set (§3.6) as `stale` is, and absent when none is recorded (#5396). The span runs from the oldest bar sent to the live edge, so a snapshot that sends no bar carries none; a closed bar the server did not store is listed until the version lost is stored, and never while the snapshot sends that very version: WS compares the checksum the running writer would store for the bar it sends (source `tape`, the running `build_version`; `rows.tape_row_checksum`) with the one lost, so a row stored from Parquet, or by an older build, with exactly the lost version's values is not listed on WS though REST lists it (the bar sent is then value-identical to the lost version, and `meta.build_version` still names the older build); another version sent, such as the earlier one a restart reads back, is no substitute, and a bar whose lost version is unknown stays listed. The list is sorted and holds at most 12 entries, which keeps the snapshot's `meta` within its 1 024-byte bound; past that the oldest ranges are joined into one, which may cover bars sent (a range is never left out). REST's list holds at most 64. A client never reads a listed range as complete.
  - **`include_delta`.** It defaults to false, unlike REST `/market/bars` (true), so a client that bootstraps over REST passes it explicitly on both. When true, structured items carry `delta`, `min_delta` and `max_delta`; `cvd` is never sent per bar (the client sums `delta`). When false those are omitted and kind-4 records carry `delta = 0`. `trades` is always sent, although REST gates it behind `include_delta`. `include_delta` and `history` are fixed at subscribe, not `ctl` keys: change them with `unsub` and `sub`. `sub_ok.effective` echoes both, defaults included.
  - **Encodings.** A binary `bars` subscription gets kind 4 (§3.4), except where §3.4's one fallback trigger fires. Then that `d` frame, or the whole snapshot, is sent structured (`e: "j"`); a snapshot never mixes encodings. A client MUST accept either encoding on any binary `bars` subscription, frame by frame, and MUST apply an amended close by the §8.2 rule; `s` stays contiguous across both. Kind-4 scales are per frame: decode each frame with its own header's scales, never the snapshot's. A structured frame also carries `close_t_ms`, `min_delta` and `max_delta`, which kind 4 lacks: on a binary subscription a client ignores them wherever they appear (§3.4). An emission neither form can carry is not sent and is counted, and the next snapshot repairs the series, not necessarily that bar (§3.4).
  - **Refusals, per topic in `sub_ok`, never clamped.** More distinct bar series than a spec cap allows (8 per user, 32 per symbol, 512 per server) gets `subscription_limit`. A spec the server cannot build, or a `param` outside the server's bounds for its `bar_type` (SR-E12-03, the same bounds as REST `/market/bars`), gets `invalid_topic_format`; the message may name the bound but never lists spec hashes or other users' series. A refusal because the bar service is shutting down is `internal_error` (retryable), not `invalid_topic_format`. More than 16 `bars.*` subscriptions on one connection, live and replay alike, gets `subscription_limit` (SR-E12-07). Each `bars.*` start draws on the §7.5 rebuild budget like any other, whatever its options: that budget (SR-193) is SR-E12-07's per-connection subscribe rate limit, and a start past it gets `resync_rate_limited`. A `history` outside 0–1 000 or a non-boolean `include_delta` gets `invalid_options` naming the field. The `bars_enabled` setting that once made every `bars.*` topic `unknown_topic` is gone (removed in #399, E12-T06 done): `bars.*` is always served. `footprint.*` keeps §7.7's pending behaviour until its producer (#2197), but its `param` is bounded like `bars.*` (SR-E12-03), and a spec the server cannot build is refused `invalid_topic_format`, wherever a builder could serve it: live with the bar service wired, or replay.
- **`indicators` (E13-T02, #426; ADR-0034).**
  - **What the topic carries.** The values of the `compute: server` indicators of REST `listIndicators`, which the backend kernel computes (`24-internal-schemas.md` §7.4) from the closed bars of the series the name gives, the series `bars.*` names the same way. A `client_worker` indicator is never served here: the chart engine's worker computes it.
  - **Options.** `instances` is required: 1 to 8 entries `{indicator, params}` (§13 `indicatorInstance`). `indicator` is the id of a descriptor whose `compute` is `server`, and `params` holds values for its `params_schema`; an absent param takes its default. `history` (0–1 000, default 500) is the number of points per instance in a snapshot. `indicators.*` takes these from its own closed option set (§13.5 `indicatorOptions`), so any other key, `compute` included (IR-41), is `invalid_options` (§5.1). `sub_ok.effective` echoes both options, each instance with every param written out, defaults included, and its `key`, which is read-only: a `sub` or `ctl` entry carries `indicator` and `params` alone (§13 `indicatorInstance`), so a client sends the echo back without `key`. `instances` is an identity option: a `ctl` that changes it re-snapshots (§5.4) and is checked as a `sub` is (below). `history` is fixed at `sub`.
  - **Identity.** An instance's `key` is its `spec_hash` (24 §7.4): the indicator, every param, the bar series' `spec_hash` and the bar source. Two entries of one request with the same `key` are `invalid_options`. The server computes each `(symbol, key)` once per bar close, however many subscriptions and other consumers read it.
  - **Snapshot and deltas.** A snapshot holds, per instance, the points of the last `history` closed bars of the series' current generation, or of fewer when the server's instance holds fewer (as built, below), oldest first, and `history: 0` sends empty `points` (deltas only). A `d` follows each bar close, with that bar's point for each instance. Only closed bars are served, so no point is forming and none carries `confirm`. A time-bar series is densified before the kernel reads it (24 §3.3); its fillers publish no point, so the points carry the indexes of the series' real bars. An output with no value yet, or none at all (warmup, a zero divisor), is `null`, never 0 and never NaN (the descriptor's `warmup_bars` and `nullable_when`). A snapshot of a series whose builder is quarantined, or whose trade feed is behind the §6 freshness SLO, carries `meta.stale: true`, as its `bars` snapshot does (§7.2).
  - **Amended bars and generations.** A late trade that re-closes a bar (§8.2) re-publishes, in a `d`, each point from that bar forward whose value changed, with `amended: true`; the client replaces stored points by key. A change of the series' generation is a swap, as on `bars.*`: a `snap` with `meta.reason: "generation_swap"` (§7.4), never a `d`, and the client replaces every instance's points. A point's key is `(key, generation, index)` (§8.2): `t_ms` is the bar's open time, which non-time bars can share.
  - **Refusals, per topic in `sub_ok`, never clamped.** No `instances`, an unknown indicator, a `client_worker` one, a param its descriptor lacks or a value outside its bounds is `invalid_options` with `field: "instances"`: the message names the entry's position and, for a known param, its name and bound, never a key the server does not know (IR-24). More server instances than SR-E13-03 allows (8 per user, 32 per symbol, 128 per server; joining an instance that already runs counts against the user's cap only) is `subscription_limit`, naming the cap. A first computation that needs a read the full-recompute executor cannot start now (SR-E13-04: 2 at a time, at most 250 000 bars, refused, never queued) is `internal_error`, which is retryable. The series is held as a live `bars.*` subscription holds it, under the same spec caps and `param` bounds (above). A `ctl` that changes `instances` is refused in the same ways, with an `err`, and changes nothing. Each start draws on the §7.5 rebuild budget like any other.
  - **Live only.** A replay `sub` (§11) of `indicators.*` gets `unknown_topic`, until E26 asks for replay.
  - **As built (E13-T02, #426).** Served by the indicator engine (`orderflow/indicators/engine.py`, 24 §7.4), always on (the `bars_enabled` flag was removed, #399). A `sub` is decided in this order: the checks from the entry itself (§5.2: shape, option types and ranges, `instances` present, permission, duplicate, the 200 and 40 caps, the rebuild budget); `unknown_topic` for a replay; the series as `bars.*` bounds it (`invalid_topic_format`); each instance against the `listIndicators` catalogue (`invalid_options` on `instances`, the message naming the entry's position); the window bound (`internal_error`); the SR-E13-03 caps (`subscription_limit`, naming `user`, `symbol` or `process`) and IR-31's bound on churn: a user holds at most 8 instances and, with those the user released whose 30 s grace has not ended and that no one holds again, runs at most 24 (`subscription_limit`, whose message says the released ones still count until they expire: retryable); all before anything is held. Then the series is held as a live `bars.*` subscription holds it (the store hold and the builder lease, under the same spec caps), the symbol's trades upstream reference is taken (the topic family `indicators`), and the instances are leased; a new instance whose priming needs a full recompute (a stored-bar read, or a fold of the store's bars past the budget for one go, a sparse series' empty slots counting) with both recompute slots busy is `internal_error` there, and everything taken is released. An instance in its first read is not ready: the `snap` waits (`snapshot_pending` stays true) and goes out once it is. A snapshot carries the points the instance holds: one a subscription started with a shorter `history` keeps that depth and the closes since until it re-primes, so a later `sub` asking more of it gets fewer points, or `null` ones inside the warmup of its first fold; and a re-prime that runs with both recompute slots busy keeps only the newest bars a budget of kernel updates reaches (24 §7.4). A `vwap` or `cvd` instance that could not fold its session from the session's start (a non-time series, a failed or incomplete read, a re-prime with no free slot) serves `null` until the next session, never a partial session's value (24 §7.4). A `ctl` of `instances` is checked the same way before anything changes, but for its series: held since the `sub`, the series is not bounded again, so a qty step the catalogue changed since cannot refuse the `ctl`. It swaps the leases and re-snapshots (`reconfigure`); an instance it replaces that no other subscription holds stops at once, with no grace, so a retune leaves nothing in a grace, and counts toward no cap when the `ctl` is checked. The series' instances re-prime, and its subscriptions re-snapshot, on a generation change (`generation_swap`) and on a series store repair (`history_repair`, §7.4); an amended close re-publishes the changed points in one `d`, unless an instance cannot replay it within its bound (a bar older than its checkpoints, or a replay from its checkpoint past 1 008 kernel updates, as on a sparse series) or the series' instances cannot together (past 25 000, their checkpoints counted by size, as with many deeply windowed instances: 24 §7.4), which re-primes the series and re-snapshots it as a repair does (`history_repair`). A run of more than 1 000 empty time slots restarts an instance's kernels at the bar after it, so a new warmup (`null`) follows (24 §7.4); a `vwap` or `cvd` session that begins inside the run is served whole from that bar. `d` frames coalesce per point `(key, generation, index)` (§8.2) and disclose a merge (`coalesced`, `coalesced_count`, §8.6).
- **`trades` (E22-T02, #654; the orchestrator's ruling on BQ1–BQ10, 2026-10-28).**
  - **Options and defaults.** `min_size` is a decimal size floor in base units; absent means no extra filter, and a supplied value must be at least `MIN_SIZE_FLOOR`, per instrument max(`min_order_qty`, the minimum order notional at the reference price) (ruled by the orchestrator 2026-10-28 pending the owner's security pass; the term 'one tick-notional' was undefined) (SR-E22-03, `docs/security/threat-models/E22-big-trades.md`). A value below the floor, negative or not finite is `invalid_options` with `field: "min_size"` (BQ6), where REST says 400 `invalid_min_size` (22). `cluster_window_ms` is 0–2000 on WS and defaults to 0; `cluster_tolerance_ticks` is 0–20 and defaults to 0. The WS ceiling of 2000 ms is the security bound SR-E22-04 (`docs/security/threat-models/E22-big-trades.md`, `orderflow/limits.py` `CLUSTER_WINDOW_MS_MAX_WS`); REST `getTrades` keeps 0–5000 (22). §13.5's `options` is the union of every topic's options, and its `cluster_window_ms` range is the widest, the batched `liquidations` one; the registry applies the `trades` bound.
  - **Refusals, per topic in `sub_ok`, never clamped.** A value outside its range, or of the wrong type, is `invalid_options` with `field` set to the option's name, and the message names the option and its allowed range (for example "cluster_window_ms must be 0 to 2000."). The topic is not subscribed. An unknown option is refused as §5.1 says.
  - **`min_size` drops raw prints.** A print whose own `size` is below `min_size` is never sent: it is removed before clustering and counted in the frame's `dropped`, the prints dropped since the previous frame (§14.2). `dropped` also counts the prints of any item shed when more than an option set's pending bound (`PENDING_MAX`, ten windows of budget #5's 5 000 prints/s) waited for one frame, so even an overflow is never silent. It is a raw floor, never the big-trade threshold. `ctl` may change it (§13.6) and never re-snapshots.
  - **The big-trade flag and threshold.** A print's `is_big_trade` is the big-trade engine's flag (`BigTradeEvent`, 24 §2.10), never recomputed by a client. The threshold is per-symbol engine config with server defaults (mode `notional`, 250 000 USDT; `BigTradeConfig`, 24 §2.10), never a subscription option, so `min_size` and the cluster options never move it. `sub_ok.effective` echoes `min_size` (when set), `cluster_window_ms`, `cluster_tolerance_ticks`, `big_trade_threshold` and `big_trade_mode`, defaults included. `big_trade_threshold` is the engine's current effective threshold as an absolute decimal string (24 §2.10 `effective_threshold_abs`, after the over-flagging cap): base units when `big_trade_mode` is `absolute_size`, USDT when it is `notional` or `percentile`. Before a symbol's tape has opened (no trade stream yet), a `percentile` symbol's echo is provisional: it carries the server's notional default, and the first `snap` carries the engine's threshold. A percentile threshold moves, so every `TradesBatch` also carries the current value (§14.2), and a binary subscription gets it as §3.4 says.
  - **The over-flagging cap, as level state (E22-S02, #715; the orchestrator's BQ-02 ruling, 2026-11-04).** While the engine's over-flagging cap is in force for the symbol (24 §2.10: more than 20 % of the trailing window's prints flagged, so the effective threshold is raised to the trailing p80), every `TradesBatch` carries `cap_active: true` with `flagged_fraction` (the flagged share of the trailing window, a decimal fraction), `suggested_value` (the advisory's suggested value in the configured mode's unit, 24 §2.10 `BigTradeAdvisoryEvent.suggested_value`: the trailing p80 in `absolute_size` and `notional` modes, and the configured percentile, unchanged, in `percentile` mode, where the cap is the remedy) and `threshold_abs` (the engine's threshold before the cap, absolute, as the advisory's `threshold_abs`: the configured value in `absolute_size` and `notional` modes, and the estimated level of the configured percentile in `percentile` mode; it sits beside the effective `big_trade_threshold`). A frame without `cap_active`, or with `cap_active: false`, says the cap is not in force, and then carries none of the other three. `sub_ok.effective` echoes the same four fields, by the same rule, so a late subscriber starts from the current state; a binary subscription gets every change as §3.4 says. The four fields are the engine's state at its latest threshold refresh (24 §2.10: at most one a 5 s print-time slot, or a config change) and change only there, never with the live window between refreshes, so a capped symbol's frames between two refreshes carry the same values and §3.4's trigger fires at most once a refresh. The fields are state, not an event: a client shows the warning from them and never computes the flagged share itself. They are additive (C-6.3): a frame from a server that does not fill them yet reads as uncapped.
  - **Clusters close before they are sent.** With `cluster_window_ms` above 0, prints of one side within `cluster_tolerance_ticks` of each other merge as the engine clusters them (24 §2.10), and a cluster is sent once, when it closes: its prints reach the client up to `cluster_window_ms` (at most 2 s) after the first of them. A clustered item takes the cluster's first print's `id`, `ts_ms` and `price`, the cluster's total `size`, its member count as `cluster_size`, and `is_big_trade` when any member print is flagged (the engine exposes no cluster-level evaluation of the total, only per-print flags: `BigTradeEngine._evaluate`, 24 §2.10). `cluster_window_ms: 0` means no clustering and no added latency: every item has `cluster_size` 1. REST `getTrades` clusters through the same engine code, so the two agree on cluster membership and on the flagged prints (22). That agreement on the same window is bounded: the two can differ in percentile mode, when the over-flagging cap engages, or for a print arriving more than 500 ms late (`LATE_GRACE_US`, the cluster-close grace).
  - **Coalescing.** A merged window appends, never merges (§8.2), and reports `coalesced` and `coalesced_count`, the number of source batches it appended (§8.6, §14.2).
- **`heatmap` (E21-T02, #605).**
  - **Served on the byte budget (G-04).** Heatmap frames are large (§6.1.1), so they are served only under the §8.4 byte budget, which every connection runs on. Until #2409 removed `CV_WS_BACKPRESSURE_ENABLED` (2026-10-30), a server with that flag off, whose bound counted frames and not bytes, refused every `heatmap.*` `sub` with `unknown_topic`; there is no such state now (C-2.18).
  - **Spec caps (G-02).** The producer keeps state per spec: (symbol, `depth`, `price_grouping`, `time_bucket_ms`). `window_seconds` and `throttle_ms` are not part of it, and subscriptions to one spec share its state and count once. The state is a ring bounded by §16.2's heatmap row (older columns come from storage, §6.1.1). At most **4** specs a symbol and **32** a server may be live (§16.2): at §16.2's per-spec figure that is 62.5 MiB a symbol, about a fifth of the 286.1 MiB that budget #8's 300 MB is (`06` §6.2), and 500 MiB a server. A `sub` that would start a spec past either cap is refused per topic with `subscription_limit` before it is pending, never clamped to another spec; the message may name the cap, never another user's specs (HM-I04). A spec is released when its last live subscription ends. Each `heatmap.*` subscription is also charged against §16.2's subscription quotas (G-01: a count and points per connection; a count, points, distinct specs and a share of one symbol's specs per user, the acting user of §9.6; one that is `structured` or whose window cannot hold its depth weighs three times its binary weight), and a new spec against the server's spec points (§16.2), each refused `subscription_limit` before it is pending, naming its limit and remedy and never another user's subscriptions or specs (HM-I04).
  - **Snapshot bound (G-03).** A snapshot holds the most recent columns that fit all of: `window_seconds` of columns, §16.2's column cap, half of the outbound queue's byte budget (`CV_WS_QUEUE_BYTES` / 2) and half of its frame budget (`CV_WS_QUEUE_FRAMES` / 2, a column being one frame, §3.6): what a snapshot gets while its client drains (§8.4). Each column counts its wire bytes in the subscription's encoding: 48 + 16 × `row_count` on the binary wire (§3.4: the frame header, the column prefix and the rows), and an upper bound of its §14.5 JSON, 320 + 48 × `row_count`, on the structured one (a size is at most 23 characters and its separator; the fixed part covers the keys, `t_ms`, the two prices, `samples`, the off-window totals and `complete`). These are frame-body bytes: what the outbound queue holds is the encoded frame (base64 of the binary body inside its envelope), about a third larger, so a snapshot at this bound still sits well within the whole queue budget. A snapshot and the catch-up of the columns that closed while it was built (§7.1) share the bound: the snapshot drops its oldest columns until the pair fits, never its newest. The pair shares both halves, bytes and frames; a structured snapshot drops whole chunks, so it may overshoot by at most one chunk; and when the missed columns alone exceed the bound, the snapshot is not restarted: the rest follow it one `d` at a time, paced like live deltas. This structured bound amends the first text of G-03 (#4917), which counted every column at the binary size and so let a structured snapshot run far past half the byte budget; it only ever sends fewer columns (E21-T02, #4922, under BQ-7: an orchestrator contract decision of 2026-10-29). The producer walks its ring newest first and stops at the first bound, so it never builds a column the frame would drop (HM-D02). At the default budget (8 MiB, 2 000 frames) the bytes bind: 650 columns of 400 rows, 509 of 512. At the floors (4 MiB, 256 frames) the frames do: 128 columns, whatever the rows. Older columns are served by REST `GET /market/heatmap`.
  - **Row bound (G-07a).** `row_count` is at most `rows`, §16.2's row cap (§3.4). A window wider than the row cap in price steps raises the step, as 24 §6.3 says, never the row count.
  - **Merged windows.** One `d` per column (§3.6, §8.2).

#### 6.1.1 `heatmap.time_bucket_ms` — normative default (resolves open item W3)

`time_bucket_ms` has **no fixed default**. Shipping one constant was rejected: 1 000 ms wastes the DOM detail a 4 K pane can show, and 100 ms on a laptop pane produces columns narrower than one device pixel, which the renderer then has to aggregate away (`26-chart-engine-design.md` §3.8) — paying full bandwidth for pixels that are discarded.

The default is therefore **derived, and the derivation is part of the contract**: one heatmap column SHOULD occupy **≥ 2 device pixels** and **≤ 8 device pixels** of horizontal space.

```
ideal_ms   = (window_seconds * 1000) / (pane_css_width_px * devicePixelRatio / 3)
bucket_ms  = smallest allowed value ≥ ideal_ms, from {100, 250, 500, 1000, 5000}
```

The `/3` targets a 3-device-pixel column — the midpoint of the legibility band, leaving headroom for the zoom in both directions before a re-subscribe is needed.

**Resolution ladder** (evaluated top-down; the first rule that applies wins):

| #   | Rule                                                                                                                                                                                                                                       |
| --- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 1   | The user explicitly set `time_bucket_ms` on the pane → use it verbatim, never auto-change it. The pane shows an "auto" affordance to hand control back.                                                                                    |
| 2   | The client computes `bucket_ms` from the formula above and sends it on `sub`. **This is the normal path**; a compliant client always sends the option.                                                                                     |
| 3   | The option is absent from `sub` (non-visual client, headless test, CLI tool) → the server applies **`500`**. This is a transport fallback, not a UX default, and is chosen as the mid-rung that is never catastrophic in either direction. |

**Reference values** at the shipped default `window_seconds: 900`, chart pane occupying ~62 % of viewport width:

| Display                     | Pane CSS px | DPR | Device px | `ideal_ms` | Selected                        |
| --------------------------- | ----------- | --- | --------- | ---------- | ------------------------------- |
| 4 K, 100 % scale (3840)     | 2380        | 1   | 2380      | 1134       | **5000**† → clamped to **1000** |
| 4 K, 150 % scale (2560 CSS) | 1587        | 1.5 | 2380      | 1134       | **1000**                        |
| 2 560 × 1 440               | 1587        | 1   | 1587      | 1701       | **5000**† → clamped to **1000** |
| 1 920 × 1 080               | 1190        | 1   | 1190      | 2269       | **5000**† → clamped to **1000** |
| MacBook 14" (1512 CSS)      | 937         | 2   | 1874      | 1441       | **1000**                        |
| Half-width pane, 1 920      | 595         | 1   | 595       | 4538       | **5000**                        |

† **Ladder clamp.** Because the allowed set is coarse, jumping from 1 000 ms straight to 5 000 ms would sacrifice five-fold detail to save at most ~1.5 device pixels of column width. The client therefore clamps upward selection at **1000 ms** whenever `ideal_ms ≤ 2500`; only a genuinely small pane (`ideal_ms > 2500`) takes the 5 000 ms rung. This clamp is normative and is asserted by unit test `heatmap_bucket_selection`.

**Re-derivation.** On pane resize, DPR change (monitor move), or `window_seconds` change, the client re-derives. If the result differs from the active value it sends `ctl { time_bucket_ms }` **debounced by 400 ms**, and the server answers `ctl_ok` with `resnapshot: true` (§5.4) — bucket size changes the identity of the state, exactly like `depth`.

**Bandwidth consequence** (reference: BTCUSDT, `depth: 200`, `price_grouping: 1`, `window_seconds: 900`, binary kind 6, ~400 populated price rows/column @ 16 B, the row of §3.4: `u64 bid_size`, `u64 ask_size`; E21-T02, #605). A column is 400 × 16 = 6 400 B, 6.25 KiB. The frame header and column prefix (§3.4) add 48 B (0.75 %) and are left out of the figures.

| Bucket   | Columns/s | Steady-state bandwidth | Initial window snapshot                                                                                                            |
| -------- | --------- | ---------------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| 100 ms   | 10        | ~62.5 KiB/s            | 9 000 columns, ~54.9 MiB → **rejected for the initial snapshot; server caps the snapshot window (§16.2) and back-fills on scroll** |
| 250 ms   | 4         | ~25 KiB/s              | 3 600 columns, ~22.0 MiB → snapshot-capped                                                                                         |
| 500 ms   | 2         | ~12.5 KiB/s            | 1 800 columns, ~11.0 MiB                                                                                                           |
| 1 000 ms | 1         | ~6.25 KiB/s            | 900 columns, ~5.5 MiB                                                                                                              |
| 5 000 ms | 0.2       | ~1.25 KiB/s            | 180 columns, ~1.1 MiB                                                                                                              |

The row is 16 B, not the 4 B this section sized it at before E21-T02, so every figure is four times what it was; the column cap alone (§16.2) keeps no snapshot small (at the reference rows, its columns come to ~12.2 MiB), so a heatmap snapshot's bound is G-03's byte-derived rule (§6.1, `heatmap`), not a figure of this table. The §16.3 "full re-snapshot < 700 KiB" budget is the reference workspace's and holds no heatmap.

The §16.2 column cap applies at every bucket size, together with that byte bound: the server sends the most recent columns that fit both in `snap` and serves anything older through REST `GET /market/heatmap` on scroll-back. That response (E21-T03, #606) states the recorded range (`first_available`, `history`), each column's `samples` and `estimated_columns`, the bucket it was built at (`effective_time_bucket_ms`, `clamped`) and the source and effective resolution of each span (`segments`), and pages newest first through `next_cursor`. A column's row cap (§16.2) makes none larger than 8 192 B.

**Design review.** This rule is a spec decision made by the protocol and chart-engine owners, not a guess: the design team owns only the _visual_ band (the 2–8 device-pixel legibility range and the 3 px target) and the "auto" affordance's appearance. Any change to those two numbers changes the formula's `/3` divisor and the clamp threshold, and therefore requires a change to this section plus a re-run of `heatmap_bucket_selection` — it cannot be adjusted silently in CSS or component code. Tracked as design ticket **DES-HEATMAP-01** (Sprint 03), scope limited to confirming the legibility band on the reference 4 K and 1 080 p displays.

### 6.2 Private topics

The account-scoped private topics (below) intersect the requested `exchange_account_ids` with the caller's granted scope and silently narrow (reporting the effective list in `sub_ok.effective`). The reply says no more, but each account id narrowed away counts in `cv_ws_subscribe_narrowed_total`, and the frame's `ws.subscribe.denied` record lists the entry (§5.2, #415). Requesting _only_ out-of-scope accounts is an error (`account_scope_denied`). `machines.{entity}.state` is scoped by the entity it names (§6.4). Each id of `exchange_account_ids`, and of `rules`' `rule_ids`, has the canonical §13 `uuid` spelling: hyphenated 8-4-4-4-12 hexadecimal digits in either letter case, read in lower case. Any other spelling (`urn:uuid:`, braces, no hyphens, a sign, blanks, non-ASCII digits) refuses that topic alone with `invalid_options` (`field`: the option, §5.2).

| Topic          | Options                                              | Snapshot                             | Default throttle       | Payload schema                              |
| -------------- | ---------------------------------------------------- | ------------------------------------ | ---------------------- | ------------------------------------------- |
| `orders`       | `exchange_account_ids`, `symbols`, `open_only`       | All open orders                      | 0 ms (never throttled) | [`OrderUpdate`](#151-orderupdate)           |
| `positions`    | `exchange_account_ids`, `symbols`                    | All open positions                   | 100 ms                 | [`PositionUpdate`](#152-positionupdate)     |
| `executions`   | `exchange_account_ids`, `symbols`                    | Last 100 fills                       | 0 ms (never throttled) | [`ExecutionUpdate`](#153-executionupdate)   |
| `wallet`       | `exchange_account_ids`                               | Current balances + account health    | 500 ms                 | [`WalletUpdate`](#154-walletupdate)         |
| `trade_groups` | `exchange_account_ids`, `status`                     | Active groups                        | 100 ms                 | [`TradeGroupUpdate`](#155-tradegroupupdate) |
| `rules`        | `exchange_account_ids`, `rule_ids`, `include_events` | Armed/simulating rules + state       | 250 ms                 | [`RuleUpdate`](#156-ruleupdate)             |
| `alerts`       | `unacked_only`                                       | Unacked deliveries                   | 250 ms                 | [`AlertUpdate`](#157-alertupdate)           |
| `recorder`     | `symbols`                                            | Current recorder status              | 1 000 ms               | [`RecorderUpdate`](#158-recorderupdate)     |
| `system`       | —                                                    | Current health + flags + kill-switch | 1 000 ms               | [`SystemUpdate`](#159-systemupdate)         |

**`orders` and `executions` are never throttled or coalesced.** Losing an intermediate order state or dropping a fill would corrupt the OMS mirror the UI renders and the journal derives from. If a client cannot keep up with these two topics, the server closes the connection (`4429`) rather than silently degrading them — a slow client must not be able to see a wrong position.

**`system` is auto-subscribed.** Every authenticated connection is subscribed to `system` implicitly at `auth_ok`; it carries kill-switch transitions, feature-flag changes, degraded-data notices, exchange connectivity changes, planned-shutdown warnings and account notices (§15.9). A client may not unsubscribe from it.

**As built (#377).** Kill-switch transitions are pushed on `system` as a `kill_switch` frame (§12.5) before the re-evaluation in §9.5 runs, so the UI can disable order entry on that frame alone. A live public subscription takes one shared upstream lease per `(symbol, family)` on the E08 ingestion streams. The lease is released 30 s after the last consumer leaves. Families with no ingestion stream yet stay `snapshot_pending`.

**As built (#2823).** Of the private topics, `orders`, `positions`, `executions`, `wallet`, `trade_groups` and `rules` are account-scoped, and each needs `exchange_account_ids` on `sub`. Without it the result is `account_scope_denied`, for an Owner and a Manager alike: an absent list is an empty request, so nothing is in scope, and an Owner's all-accounts scope (`account_scope: []`, §4.3) is not read as a default. An explicit empty list is `invalid_options` (`field`: `exchange_account_ids`), although §13.5 sets no `minItems`, so an Owner must not forward its own `account_scope` (`[]`). A client names its accounts from `auth_ok.account_scope` or, as an Owner, from REST `GET /exchange-accounts`. `alerts` is scoped to its user, and `recorder` and `system` are not scoped, so none of the three takes accounts.

**Metrics as built (E17-S02, #2823).** `cv_ws_subscribe_total{topic,result}` counts each topic result of a `sub_ok`: `topic` holds the topic family (`unknown` for a name no family owns) and `result` is `ok` or the §10.2 code (the ticket's `{family,result}`). `cv_ws_client_topics_depth`, a histogram, observes the subscriptions a connection holds after each `sub_ok` and `unsub_ok` (the ticket's `cv_ws_topics_per_client` gauge). `cv_ws_upstream_consumers_in_use{symbol,topic}` is the number of consumers of the shared upstream leases above, per symbol and topic family (the ticket's `cv_ws_upstream_refcount{symbol,family}`): symbols past the first 20 share `symbol="other"`, and a series is removed when it reaches 0. `cv_ws_revoked_total{reason}` is as the ticket names it. `20-architecture.md` §12.1 lists all four.

#### 6.2.1 `alerts` topic

**As built (E40-T04, #1016).** Served once E17-S03 (#411) and E17-T03 (#412) landed. The alerts module owns the adapter (`alerts/ws_topic.py`); the gateway only wires it.

- **Scope (#2521).** `sub` records the principal's user id on the subscription as its owner (never a client value). The snapshot is built for that user alone, and a delta names its owner to the fan-out, which delivers it only to the subscriptions that user owns. A subscription without an owner gets nothing. Permission `alerts:read`, own alerts only (§6.3); an option naming a user is `invalid_options`.
- **Snapshot.** The owner's newest 500 deliveries that are `sent` and unacknowledged, newest first, and the exact `unacked_count` (older ones through `GET /v1/alerts/deliveries`). The rows are read from Postgres beside the subscription, so it is `snapshot_pending` until the read lands (§7.7). It is private: never cached across subscriptions, and `snapshot: false` is always `snapshot_forced` (§7.6). A `desktop` delivery the dispatcher has handed to the shell stays `queued` until the shell reports back, so it is in no snapshot: it reaches only the sessions connected when it was handed over (as a delta, to subscriptions without `unacked_only`). A shell that was closed or reconnecting then never shows it, and the row stays `queued`; a snapshot of queued desktop rows, or an expiry that fails them, is a follow-up.
- **Deltas.** Each change to a delivery (the dispatcher settling it, an ack, an ack-all batch, a desktop report, and the channel-failure notice a failed delivery raises) goes out as one `AlertUpdate` with the changed items, at most 100 a frame, and the owner's `unacked_count` after the change. With `unacked_only: true` a subscription gets only the items that enter or leave the unacked set (`sent`, `acked`); otherwise every change. Deliveries are discrete records, so none is coalesced away: throttle and coalescing reuse the §6.2 defaults (250 ms per connection, no merge rule, §8.2).
- **Integrity.** A change the server could not publish (its rows could not be read, its queue was full, or its publish raised) re-snapshots the affected subscriptions, or every `alerts` subscription when their owners are unknown, with reason `upstream_desync` (§7.4), so a client never silently misses one; so does a snapshot load that a change kept racing for three reads (it serves what it read, then reads again). A load whose read fails is tried three times in all, backed off and jittered; after the third the subscription stays `snapshot_pending` until the owner's next change, the connection's next `sub` or `ctl`, or a resync. The alerts module logs each cause (`alerts_topic_*`), and each re-snapshot counts once per subscription in `cv_ws_resync_total{reason="upstream_desync"}`.
- **Owner status (#3349).** Nothing starts leaving for a user who is not active (disabled, locked, invited or deleted) after the disable. The evaluator skips a due alert of theirs (for up to its 1 s owner cache it can still record a firing, which is never delivered), and the dispatcher, reading the status fresh, settles a delivery queued before the disable `suppressed` with `error` `owner_inactive` (`recipient_deleted` once the user row is gone): final, kept in history and never announced here, so no delta follows. A delivery already past that read can still be sent once, and one whose owner's status cannot be read stays `queued` for the next lease. Once the Owner enables the user again, new firings are delivered and the dropped ones stay `suppressed`. No frame, option or schema changes.
- **Backpressure (§8.4).** The deltas of one 250 ms window leave whole and in order at its close; past the window's frame bound the window is dropped for a `backpressure` snapshot of the owner's current set (step 2), which the topic reads again first when it no longer holds that set, so a window is never sent cut short.

Payload: [`AlertUpdate`](#157-alertupdate); `message` is the delivery `body`, falling back to `title`. Desktop-channel outcomes are reported over REST via `POST /v1/alerts/deliveries/{deliveryId}/desktop-outcome`, not over this socket. Metric: `cv_ws_alerts_subscriptions_in_use`, the live `alerts` subscriptions (the ticket's `cv_ws_alerts_subscribers`; 20-architecture.md §12.1).

#### 6.2.2 `recorder` topic

**Contract (E16-T08, #492).** `recording:read`, scope none (§6.3). The topic carries the status REST `GET /recording/status` serves: one snapshot, computed once a second for every reader. Until the recorder runtime is bound, a `recorder` subscription stays `snapshot_pending` (§7.7), as the order-flow families do until #2197.

- **Role view (R-I2, E16-FR-07).** Every subscriber but the Owner gets the role-restricted view until a position carries its account (E29-T06): `role_restricted: true`, no symbol recorded only for an open position, and no `position_open` as a `reason` or a `refusal`. The server records the view on the subscription at `sub` and on every §9.5 re-evaluation, where a principal that is no longer the Owner gets a `reconfigure` `snap` in the restricted view and one that becomes the Owner keeps the restricted view until it resubscribes; no client value sets it.
- **Snapshot and deltas.** The current status, its `symbols` narrowed to the subscription's `symbols` option when it names any. A requested symbol the recorder does not track is `{symbol, state: "idle"}` in a full frame and is left out of a restricted one, where a missing symbol is unknown (§15.8). A delta is the whole frame, at most one a 1 000 ms window; frames are never merged (§8.2).
- **Integrity.** Private: never cached or shared by the gateway (§7.7), and every `snapshot: false` attach is `snapshot_forced` (§7.6). A frame the server could not publish re-snapshots the topic's subscriptions with reason `upstream_desync` (§7.4).

#### 6.2.3 `orders`, `executions` and `positions` topics

**As built (E29-T13, #4207).** The OMS module owns the adapter (`oms/ws_topics.py`); the gateway only wires it (`ws_wiring.oms_topics`). Permissions and scope are §6.3's: `orders:read`, `executions:read` and `positions:read`, granted accounts, each delta delivered only to a subscription that holds its account. No frame shape changes (§15.1 to §15.3).

- **Source.** The private stream, never the REST acknowledgement, is the source of truth (ADR-0006, 24 §8.12). Each order step is published once its write-ahead write commits (24 §8.2), carrying the order row as it then stands. So every step is a frame of its own, a second partial fill included (S4), and a step that reconciliation writes is published the same way. A fill also publishes its `executions` row, read back for its `id`. Each position row the projection applies is published too, but a stale write's stored row is not.
- **Snapshot.** Each is narrowed to the subscription's accounts (§6.2) and its `symbols`:
  - `orders`: the account's open orders, those in `pending_submit`, `submitted`, `accepted`, `partially_filled`, `pending_cancel`, `pending_amend`, `triggered`, `unknown` or `quarantined` (never `held` or `untracked`).
  - `positions`: the open positions, those of size above 0.
  - `executions`: the newest 100 fills of an order across the subscription's accounts, oldest first. Each account's newest 100 are read, then narrowed to `symbols`, so a `symbols` subscription can get fewer.

  It is read from Postgres beside the subscription, which stays `snapshot_pending` until the read lands, and until the OMS is ready (§7.7). Each account's read is scoped to the process's environment, as every other read surface is (C-2.11): an account that is missing, deleted or of another environment reads as one with no rows, and none of its rows is read. A read that fails is tried three times, backed off; after the third the subscription stays pending until a change of its account or a resync. Private: never cached, and every `snapshot: false` attach is `snapshot_forced` (§7.6).

- **Deltas.**
  - **`orders`:** one item per step, never coalesced or throttled (S4).
    - `change` follows the step's event: `created`, `submitted`, `ack`, `reject`, `fill`, `amend`, `cancel`, `expire` or `reconcile`. A trigger and a local error carry none.
    - An order leaving the open set carries its id in `removed`. An `open_only: true` subscription gets that removal alone (`orders: []`).
    - `trade_group_id` and `algo_kind` are not sent; the order row holds neither. `rejected_reason` is the reject code, never the exchange's text.
  - **`executions`:** one item per fill of an order (§15.3 requires `order_id`), never coalesced or throttled (S4).
  - **`positions`:** one item per applied row, merged as §8.2 says; a flat position is `{"positions": [], "removed": [id]}`. The row cannot tell `native_stop_present`, `margin_mode`, `realised_pnl_session`, `trade_group_id` or `r_multiple`, so none is sent: a stop a Partial-mode order holds is on no position row (24 §8.12).
  - **`updated_at_ms`** is the server's, on one clock that never goes back. A delta's is the time its step committed or its row applied; a snapshot item's is the time its read began. So a delta older than a snapshot reads as older, and §15's rule discards it.
- **Causal order (S5).** An account's frames leave in the order the OMS committed them, a fill's execution before its order's step.
  - **Fills.** A fill's step waits for its execution's row, 2 s at most. Past that, or on a failure, the order's frame goes alone and the account's `executions` subscriptions are re-snapshotted. The account's later steps queue behind it, at most 256 an account. One more drops the queue and re-snapshots the account's three topics.
  - **Positions.** A position waits while a fill of its position (account, symbol, `position_idx`) is unpublished: one the OMS holds before its order's bind (24 §8.12, pairing step 2), or one awaiting its read. It leaves right after that fill's frames, and a later row of the same position replaces it while it waits.
  - **Past the bound.** At 1 s, or when it finds 64 positions of its account already waiting, a position leaves at once. That overtake is counted (`oms_ws_position_overtakes_total`, `20-architecture.md` §12.1). The hold is the shorter bound, so a fill that is committed but slow to read (between 1 s and 2 s) is overtaken by its position, counted; that is by design. A held fill the store refuses never commits, so the position waiting for it is also published at 1 s and counted.
  - **Unseen fills.** A position the exchange pushes before its fill, with that fill not yet held or unpublished, is published as applied: the consumer takes rows in arrival order (24 §8.12). A position that arrives while a held fill is being committed is also published at once, and not counted: from the OMS's release of that fill until its write-ahead write returns, the fill is neither held nor unpublished.
- **Integrity.** A change the server could not publish re-snapshots the affected subscriptions with `upstream_desync` (§7.4), so a client never silently misses one. That covers the causes above, a publish that raised, and a step or position whose frame could not be built: that change is dropped, its account's three topics are re-snapshotted, and the account's later steps still go. It also covers every rebuild of an order from its row (24 §8.2 "An unknown outcome": a write that did not answer in time, or one that met a row which had moved on), as a step whose write committed but whose answer was cut off was never published: once the rebuild completes, with a machine or without one, the order's account's three topics are re-snapshotted, and the missed step is not published item by item. A snapshot read that a change raced is read again, at most three times, then served and re-snapshotted.
- **Backpressure.** `orders` and `executions` ride the priority lane and are never dropped. A client that cannot keep up is closed `slow_consumer` (`4429`, §8.4 step 3), while `positions` follows the §8.4 ladder.

### 6.3 Topic → permission matrix

| Topic family                                                                                     | Required permission | Scope narrowing             |
| ------------------------------------------------------------------------------------------------ | ------------------- | --------------------------- |
| `book`, `trades`, `bars`, `footprint`, `heatmap`, `profile`, `metrics`, `ticker`, `liquidations` | `marketdata:read`   | none                        |
| `indicators` (§6.1)                                                                              | `marketdata:read`   | none                        |
| `orders`, `trade_groups`                                                                         | `orders:read`       | granted accounts            |
| `positions`                                                                                      | `positions:read`    | granted accounts            |
| `executions`                                                                                     | `executions:read`   | granted accounts            |
| `wallet`                                                                                         | `accounts:read`     | granted accounts            |
| `rules`                                                                                          | `rules:read`        | granted accounts, see §15.6 |
| `alerts`                                                                                         | `alerts:read`       | own alerts only             |
| `recorder`                                                                                       | `recording:read`    | none                        |
| `system`                                                                                         | — (implicit)        | by role and grant (§15.9)   |
| `machines.{entity}.state`                                                                        | per kind, §6.4      | per entity, §6.4            |

Permissions are checked **at subscribe time and again on every change to the user's grants** (§9.5). A viewer subscribing to `orders` succeeds (read-only) but any attempt to act comes over REST, where `orders:write` is enforced.

### 6.4 Statechart machine state: `machines.{entity}.state` (E17-T08)

One topic per instance of a catalogue machine (`28-statechart-catalogue.md` B1–B20). It carries the state the machine publishes on state entry (C-2.20). The statechart side feeds it: `CvStateFeedPlugin` (`statechart/plugins/state_feed.py`, E17-T08) publishes from its `on_transition` hook, from the bring-up that the restore path runs once after `start()` (a restored `start()` enters no state), and from its `on_chain_budget_exceeded` hook when `degraded` flips. Its port is implemented over the registry by a composition-root adapter (`machine_state_wiring.py`), so the gateway imports nothing of the statechart package. The registry is single-threaded and lock-free: the order facade (E29-T04) runs on 29 CV-C13's dedicated order lane, its own thread and event loop (`20-architecture.md` §6.2), so `OrderStateFeed` gets each publish on the serving loop through `call_soon_threadsafe`, never awaited, as a machine on any other event loop must. The lane writes its audit records and `machine_events` rows through its own writer and sink (#913's L2), so neither waits on the serving loop, and signs and sends its venue calls from its own trading port (#913's L1d), so none of them waits there either; the order-entry gate it reads in place, never waiting there (#913's L4). Its private streams' items still reach it from the serving loop, a batch at a time across the lane bridge (ruling Q2 (b), `20-architecture.md` §6.2). The gateway answers `sub`, `snap`, `resync` and deltas only from what was published, never imports the `candleviewer.statechart` package or its runtime, and never holds or queries an `Interpreter`. An import-linter `forbidden` contract keeps `candleviewer.ws` off that package and off `xstate_statemachine`, because the existing C-2.20 contract covers only the market-data modules. **Status: built (E17-T08 publisher, slices 1, 1b, 2a, 2b, 2c and 2d; C-4.13 waiver on #414, issuecomment-6223511770).** The server parses the topic, authorises `sub` per entity and answers it from the registry. The registry is built: it refuses a payload that breaks §15.10, coalesces each entity's fan-out (Coalescing and options, below), wakes a pending subscription, keeps a terminal entry for 60 s and revokes the subscriptions of a removed entry with `topic_removed`, audited `evicted`. The statechart feed is built (`CvStateFeedPlugin`, its port and the adapter `RegistryFeed`), and the modules that run a machine of four kinds attach it, binding each entry's scope from their own record when they build or restore the machine: `session` (B16, in `auth`, built when a session's chart is first used, on the real backend), `replay` (B12, on the real backend), `alert` (B10, behind `alerts_evaluator_enabled` and `rules_evaluator_enabled`) and `book` (B14, behind `ingestion_ws_enabled`), and the OMS runtime attaches the `order` kind (B1, E29-T04 slice 3, `OrderStateFeed`, bound per order with its account, on the real backend). A stopped machine removes its entry, except an `order` machine's: `OrderStateFeed` removes none, so one stopped before its last step leaves its entry as last published; a terminal one stays 60 s. A re-fire of a finished alert builds its fresh chart before the old one stops, so the entry passes to it and no subscriber is revoked. The other eight kinds (`trade_group`, `leg`, `algo`, `recording`, `live_gate`, `kill_switch`, `reconciliation` and `risk_lockout`) have no runtime machine yet: the module that builds one attaches `feed_plugins(...)` then, and until it does no entity of the kind has an entry. In the check order below, a subscriber therefore gets `forbidden` when the kind's permission or a `deny_pending_decision` cell refuses it; otherwise `account_scope_denied` for an account-scoped kind and `forbidden` for a user-scoped kind (`alert`, `replay`, `session`), the refusals a foreign entity gets, for an entity with no entry; and `sub_ok` with `snapshot_pending: true` for an unscoped kind with no entry.

| Topic                     | Options               | Snapshot                            | Default throttle | Payload schema                                   |
| ------------------------- | --------------------- | ----------------------------------- | ---------------- | ------------------------------------------------ |
| `machines.{entity}.state` | universal only (§5.1) | The entity's latest published state | 100 ms           | [`MachineStateUpdate`](#1510-machinestateupdate) |

**Entity grammar.** `{entity}` is `{kind}` for a singleton, otherwise `{kind}:{id}`. The kind set is closed. `uuid` means the lowercase canonical form (`0a000000-0000-4000-8000-000000000001`), so each machine has exactly one topic name, and `symbol` is the §13 `symbol`. An unknown kind, or an id that does not fit its kind, is `invalid_topic_format`. The longest topic, `machines.reconciliation:{uuid}.state`, has 66 characters; every topic fits the §13 `topic` pattern and its 120-character limit. `book:{symbol}` names the B14 machine of the symbol's active book tier: the supervisor keys its machines by environment, symbol and tier depth, but the tier is internal, so a tier change continues on the same topic.

| B     | `{entity}`                    | `machine_kind`                    | Id format | Scope (bound by the owning module) | `context_summary` keys                         |
| ----- | ----------------------------- | --------------------------------- | --------- | ---------------------------------- | ---------------------------------------------- |
| B1    | `order:{order_id}`            | `order`                           | uuid      | the order's account                | `symbol`, `halted_by_kill`, `recon_misses`     |
| B2    | `trade_group:{group_id}`      | `trade_group`                     | uuid      | every leg's account                | —                                              |
| B3    | `leg:{leg_id}`                | `leg`                             | uuid      | the leg's account                  | —                                              |
| B4–B7 | `algo:{algo_id}`              | `oco`, `iceberg`, `twap`, `chase` | uuid      | the run's account                  | —                                              |
| B10   | `alert:{alert_id}`            | `alert`                           | uuid      | its user (`user_id`)               | `severity`, `delivery_attempts`, `storm_count` |
| B11   | `recording:{symbol}`          | `recording`                       | symbol    | none                               | `symbol`, `gap_count_24h`                      |
| B12   | `replay:{replay_id}`          | `replay`                          | uuid      | its user (`user_id`)               | —                                              |
| B14   | `book:{symbol}`               | `book`                            | symbol    | none                               | `symbol`, `resync_count`                       |
| B16   | `session:{session_id}`        | `session`                         | uuid      | its user (`user_id`)               | `mfa_satisfied`, `step_up_failures`            |
| B17   | `live_gate`                   | `live_gate`                       | singleton | none                               | —                                              |
| B18   | `kill_switch`                 | `kill_switch`                     | singleton | none                               | `scope`, `cancel_working`, `flatten`           |
| B19   | `reconciliation:{account_id}` | `reconciliation`                  | uuid      | that account                       | —                                              |
| B20   | `risk_lockout:{account_id}`   | `risk_lockout`                    | uuid      | that account                       | —                                              |

B8 `position_protection`, B9 `rule_instance`, B13 `ws_conn` and B15 `paper_account` have no public id yet (§16.6 W9), so they are not in the grammar.

**Scope binding.** Each registry entry carries the immutable scope in the column above. The owning module takes it from its own record, not from the machine's context (the B4–B7, B10 and B12 contexts hold no account or user), and binds it when it builds the machine and again when it restores one. An entry of a scoped kind that has no scope is refused to every role: `decide()` refuses a missing account to every role, and a user-scoped kind has no wider view (D2 on #414). The publisher counts and logs each such entry when it is published (Observability, below), so a missing binding is never a silent refusal.

**Payload** ([`MachineStateUpdate`](#1510-machinestateupdate); the field list is owned by `24-internal-schemas.md` §17.6). A `snap` and a `d` carry the same whole object. A `d` replaces the previous payload; nothing is merged.

- `state` is the published state: the active direct child of the chart root. The `order` and `session` charts are parallel, so `state` is the active state of their first region (`lifecycle`, `auth`), and `regions` maps every region to its active state. Values are the chart's own state ids (`statechart/machines/*.machine.json`, C-2.19) and change only with `machine_hash`. `state` is never a nested path, and never the owning section's domain enum (`orders.state` and the other domain topics carry those).
- `tags` is the sorted union of the chart `tags` on every active state, for example `terminal`, `protected`, `naked`, `trading_blocked` or `critical`.
- `degraded` is the `chain_trips` latch (`29-statechart-adoption-plan.md` §1.3). While it is set, the synchronous `ChainTripLatch.admit_command` refuses order-path commands for the machine until an operator acknowledges it (C-2.21). As built, the feed sends `chain_trips > 0` read from the interpreter, a count that never goes down, so an acknowledgement (E42) does not clear it on this topic yet. It is unrelated to the `degraded` chart tag.
- `machine_hash` is the chart's sha256 (`machine_hashes.lock`), so a client can tell when it is reading a chart build it was not built against.
- `environment` and `updated_at_ms` (the time of the reported change) are always present; `context_summary` is optional.

**`context_summary` redaction.** These rules also bind the context summary of E42-T07. Only the keys listed for the kind above are sent, and a kind with none never sends the field; §15.10 closes the keys per `machine_kind`. Values are scalars read from the machine's own context, each sent only when it has its §15.10 type. As built, `book` and `recording` send the entity's own symbol while the context holds none, and `alert` sends no `severity` (B10 never writes it). Never sent:

- secrets, keys, signatures or tokens (C-2.7, C-12.6);
- user ids or names (C-12.4);
- free text such as `reason` or `error`, and `_fault` or `_deferred`;
- `*_us` deadlines, exchange ids such as `order_link_id`, and ids of other entities;
- prices, quantities, P&L, balances or limits, which have their own topics, because a machine's context is not the book of record (`28` §1.3 A7);
- counts that span accounts.

Adding a key is a contract change to this table and to §15.10.

**Snapshot and deltas.** The server keeps each entity's latest payload in a registry that only the publisher writes.

- An authorised `sub` gets `sub_ok` with `snapshot_pending: true`, then a `snap` from the registry (`meta.reason: initial`).
- There is never a `snap` without a published state. For a scoped kind, an entity with no entry (unknown, not yet published or removed) is refused exactly like a foreign one (Authorisation, below); the client subscribes again once the entity appears on its domain topic. For an unscoped kind (`recording`, `book`, `live_gate`, `kill_switch`), an entity with no entry is not refused, because there is no scope to protect: the subscription stays `snapshot_pending` until the first publish on its topic wakes it (§7.7). A pending `machines` subscription is never retried on inbound frames. A `symbol` that is not a known instrument is `unsupported_symbol`.
- A `machines` subscription never takes an upstream or bar lease and never triggers auto-record. A `recording:` or `book:` entity counts toward the 40-symbol cap per connection (§16.2).
- Every later published state, once coalesced (Coalescing and options, below), is a `d` on the subscription's own sequence (§7.7). `resync` works as for every topic (§7.4, §7.5).
- A machine is published when it enters its initial state, on every transition, once at bring-up after a restore (a restore re-runs no entry action, `28` §21.4; the restore path runs the bring-up after `start()` and before the journal replay), and whenever `degraded` changes (the first `chain_trips` above 0, live or restored).
- The registry holds one entry per running machine, so it is bounded by the live interpreters it mirrors (C-2.18). The payload whose `tags` contain `terminal` is the entity's last; a later one that holds `terminal` too (a parallel chart's next step, such as B16 `elevation` on a revocation) replaces it. The entry stays for 60 s from the first, and at most 10 000 terminal entries are kept, oldest removed first (§16.2). A payload without `terminal` after it is refused.
- When an entry is removed (retention expiry, a supervisor stopping its machine, the machine dying into the library's `error` status, or shutdown), each live subscription to it gets `revoked` with `topic_removed`. `resubscribe_allowed` is `true` for an unscoped kind, whose fresh `sub` is accepted as pending, and `false` for a scoped kind, whose fresh `sub` is refused. A `sub` that such a removal ends before its reply is the case of §5.2 (#2896).

**Coalescing and options.** Whole-object last-write-wins, with at most one pending payload per subscription (§8.2). A burst of transitions, such as a chain of `after:` timers, therefore yields one `d` carrying the latest state. Intermediate states are not delivered: this is a state topic, not an event log (history is in `machine_events`, E42-T07). As built (E17-T08 slice 2a), the registry coalesces each entity at the family's 100 ms (§8.6): the first payload after a quiet window goes out at once, and a later one is recorded at once, so a `snap` or `resync` reads it, and goes out when the window closes, the latest only. Each subscription's pacer window (§8.2) applies on top.

- Structured only: `encoding: "binary"` is `encoding_unsupported`.
- Universal options only: any other key, including `exchange_account_ids`, is `invalid_options`.
- As a private topic it cannot be replayed (`replay_session_id` is `invalid_options`), and its snapshots are never shared between subscriptions.
- `snapshot: false` needs `from_seq`, as on every topic (otherwise `invalid_options`), and is then always answered with `snapshot_forced: true`, because no per-entity history is kept.

**Authorisation.** Checked per entity at `sub`, in this order; the first step that refuses decides the result.

1. **Permission.** Lacking the kind's read permission is `forbidden`.
2. **Role.** A `deny_pending_decision` cell (W6–W8) is `forbidden` for every entity of that kind.
3. **Registry and scope.** The decision reads the in-memory registry entry synchronously, never through an awaited lookup, so it cannot interleave with a §9.5 re-evaluation (SR-189).
   - Account-scoped kind (B1, B3, B4–B7, B20): an entity with no entry, an entry with no account, or an account outside the caller's grants is `account_scope_denied`, with the §6.2 message.
   - User-scoped kind (B10, B12, B16): an entity with no entry, an entry with no user, or another user's entity is `forbidden`, Owner included (D2).
   - B2 and B19 reach this step only for the Owner until W6 and W8 are decided, and then follow the account-scoped results. An unscoped kind has nothing to check here (Snapshot and deltas, above).

The columns use the actors and outcomes of the RBAC matrix (`services/api/tests/contract/rbac/matrix.yaml`). The entity is on account A, which only `manager_with_grant` holds; for `alert`, `replay` and `session`, the entity is the caller's own. An unauthenticated caller always gets `not_authenticated`.

| B     | Kind             | Read rule (the REST read it mirrors)                              | owner    | manager_with_grant | manager_without_grant  | viewer                 | State                        |
| ----- | ---------------- | ----------------------------------------------------------------- | -------- | ------------------ | ---------------------- | ---------------------- | ---------------------------- |
| B1    | `order`          | `orders:read` on its account (`GET /orders/{orderId}`)            | `sub_ok` | `sub_ok`           | `account_scope_denied` | `account_scope_denied` | executable                   |
| B2    | `trade_group`    | `orders:read`; a group spans accounts                             | `sub_ok` | `forbidden`        | `forbidden`            | `forbidden`            | `deny_pending_decision` (W6) |
| B3    | `leg`            | `orders:read` on its account (`GET /trade-groups/{tradeGroupId}`) | `sub_ok` | `sub_ok`           | `account_scope_denied` | `account_scope_denied` | executable                   |
| B4–B7 | `algo`           | `orders:read` on its account (E33-T02)                            | `sub_ok` | `sub_ok`           | `account_scope_denied` | `account_scope_denied` | executable                   |
| B10   | `alert`          | `alerts:read`, own alerts (`GET /alerts/{alertId}`)               | `sub_ok` | `sub_ok`           | `sub_ok`               | `sub_ok`               | executable                   |
| B11   | `recording`      | `recording:read` (`GET /recording/status`)                        | `sub_ok` | `sub_ok`           | `sub_ok`               | `sub_ok`               | executable                   |
| B12   | `replay`         | `replay:read`, own sessions (`GET /replay/sessions/{replayId}`)   | `sub_ok` | `sub_ok`           | `sub_ok`               | `sub_ok`               | executable                   |
| B14   | `book`           | `marketdata:read`, as `book.{symbol}.{depth}`                     | `sub_ok` | `sub_ok`           | `sub_ok`               | `sub_ok`               | executable                   |
| B16   | `session`        | own sessions, no permission (`GET /me/sessions`)                  | `sub_ok` | `sub_ok`           | `sub_ok`               | `sub_ok`               | executable                   |
| B17   | `live_gate`      | none defined                                                      | `sub_ok` | `forbidden`        | `forbidden`            | `forbidden`            | `deny_pending_decision` (W7) |
| B18   | `kill_switch`    | `orders:read` (`GET /trading/kill-switch`)                        | `sub_ok` | `sub_ok`           | `sub_ok`               | `sub_ok`               | executable                   |
| B19   | `reconciliation` | none defined                                                      | `sub_ok` | `forbidden`        | `forbidden`            | `forbidden`            | `deny_pending_decision` (W8) |
| B20   | `risk_lockout`   | `positions:read` on its account (`GET /risk/summary`)             | `sub_ok` | `sub_ok`           | `account_scope_denied` | `account_scope_denied` | executable                   |

- **Owner.** The Owner may watch every entity of an account-scoped or unscoped kind: C-12.4 makes the Owner full admin, `decide()` grants the Owner every account, and the statechart inspector (E42-T07, E42-S08) is an Owner surface. A user-scoped kind (`alert`, `replay`, `session`) stays self-scoped for every role, Owner included, because it mirrors self-scoped REST reads (D2 on #414).
- **No existence oracle.** A refusal depends only on the kind and the caller, never on whether the entity exists or whose it is, and the server does the same work for an unknown entity as for a foreign one.
- **`deny_pending_decision`.** A cell whose rule waits for an owner decision (§16.6 W6–W8). It is not the RBAC matrix's `not_executable` (authorisation unreachable in CI): its cells run and expect `forbidden`. The publisher slice (E17-T08, #3000) added this table to the matrix as executed per-kind cells (13 kinds × 5 actors).
- **On a change.** Every RBAC change (§9.5) re-applies the whole row to each live subscription, not just the permission. A subscription the new principal may no longer hold is revoked with `permission_revoked` (role or permission lost, so a demoted Owner loses `trade_group`, `live_gate` and `reconciliation`) or `account_scope_changed` (account lost), with `resubscribe_allowed: false`. A disabled user gets `bye` with 4403, and a revoked own session closes with 4401.
- **Audit.** Each refusal (`ws.subscribe.denied`; up to the first 10 of a `sub` frame, §5.2; within the §4.3 budget) and revocation (`ws.subscription.revoked`) of a `machines` subscription records the full `ch` and one internal reason, which goes only where the non-Owner projection drops it: the `reason` column, and the `after_state` of the one record a `sub` frame's refusals share, which lists the first 10 (§5.2). It is `role`, `unknown`, `foreign` or `unscoped` on an authorisation refusal (any other refusal records its §10.2 code), and `role`, `foreign` or `evicted` on a revocation (C-12.8). The `action`, `object_kind`, `outcome` and `severity` are identical for every reason, so the fields a Manager can read about their own events (SR-067) never vary with it (the non-Owner projection is being narrowed by E42-T02 F9). The reason stays server-side; the client sees only the codes above. `evicted` is used only when a subscription is revoked, so no tombstone of a removed entity is kept, and a later `sub` to it is `unknown`. A removal's rows are written by one task, one row at a time, as a resync's are; past 4 096 `revoked` frames waiting for it, the oldest removal's rows are dropped, and when it ends (a cancellation at shutdown) so are the rows still waiting: each counted as `abandoned` in `cv_ws_audit_failures_total` and logged (`ws machine revocations not audited`: `cause`, and the first 10 `actor_user_ids`).

**Observability.** `cv_machine_ws_publish_total{entity_kind}` counts one per payload the publisher records, not per subscriber frame. `entity_kind` takes only the kind names above. The publisher registers it in the metric catalogue next to E50-T60's `cv_machine_*` families. `cv_machine_ws_scope_missing_total{entity_kind}` counts each payload of a scoped kind published without a scope, with a warning log; any increase is a binding defect, because that entry is refused to every role. `cv_machine_ws_registry_full_total{entity_kind}` counts each payload for a new entity refused because the registry is full (§16.2), with an error log. A later payload whose scope differs from its entry's keeps the entry's scope, with a warning log. A payload that breaks §15.10 is refused before anything is recorded, with an error log naming the field (never a value), and one without `terminal` after the entity's terminal payload is refused with a warning log. Each of these logs writes at most one line per kind per minute; the counters carry the rate of the two counted ones, and the other three logs are not counted. Subscribe outcomes stay on `cv_ws_subscribe_total{topic="machines",result}`.

---

## 7. Snapshot + delta semantics, sequencing and resync

### 7.1 The contract

For every stream (§3.3), the server guarantees:

1. The first data frame after a successful `sub` (with `snapshot: true`) is a `snap`. It carries complete state and an initial sequence `s0`.
2. Every subsequent `d` on that stream carries `s = previous_s + 1`.
3. Applying every `d` in order to the `snap` state yields exactly the server's state, except for a `bars` update the server lost without a gap (§3.4).
4. A `snap` may appear at **any** time (server-initiated resync, §7.4). It resets the baseline; the client discards prior state for that stream.

The client guarantees:

1. It tracks `last_seq` per stream: per topic, and per topic and `rs` on replay (§11).
2. On receiving `d` with `s != last_seq + 1`, it **immediately discards local state for that stream** and issues `resync`. It does **not** attempt to patch around the gap.
3. It never renders state assembled across a gap.

```mermaid
sequenceDiagram
    participant C as Client
    participant S as Server
    C->>S: sub { ch: book.BTCUSDT.50 }
    S-->>C: sub_ok { ok, snapshot_pending }
    S-->>C: snap  s=1000  (full 50x2 levels, xu, xseq)
    S-->>C: d     s=1001
    S-->>C: d     s=1002
    Note over S,C: network drops s=1003
    S-->>C: d     s=1004
    C->>C: gap! discard book state
    C->>S: resync { ch: book.BTCUSDT.50, last_seq: 1002 }
    S-->>C: snap  s=1005  (fresh full book)
    C->>C: rebuild, resume rendering
```

### 7.2 Snapshot frame

```jsonc
{
  "t": "snap",
  "ch": "book.BTCUSDT.50",
  "s": 1000,
  "ts": 1789132262400,
  "e": "b",
  "p": "<binary: header body_kind=1 + 100 records + 16-byte trailer>",
}
```

Structured equivalent (`cv.v1.json`, or `encoding: "structured"`):

```jsonc
{
  "t": "snap",
  "ch": "book.BTCUSDT.50",
  "s": 1000,
  "ts": 1789132262400,
  "e": "j",
  "p": {
    "symbol": "BTCUSDT",
    "depth": 50,
    "price_scale": 1,
    "qty_scale": 3,
    "xu": 884120113,
    "xseq": 77120044901,
    "bids": [
      ["63120.40", "12.501"],
      ["63120.30", "4.220"],
    ],
    "asks": [
      ["63120.60", "9.870"],
      ["63120.70", "18.004"],
    ],
    "stale": false,
  },
}
```

Every `snap` additionally carries, for _any_ topic:

| Field                      | Meaning                                                                                                  |
| -------------------------- | -------------------------------------------------------------------------------------------------------- |
| `price_scale`, `qty_scale` | Scaling exponents for that symbol's binary frames; valid until the next `snap`, except `bars` (§3.4).    |
| `stale`                    | True if the snapshot may be behind the live market (two causes below). The UI shows the staleness badge. |
| `estimated`                | True on topics whose content is heuristic (some `metrics` series).                                       |
| `source`                   | `"live"` or `"replay"`.                                                                                  |

**`stale`.** It is true for one of two causes: the backend's own upstream feed for the topic is behind its freshness SLO (§6 names the SLO per family); or, for `bars` and `indicators`, the series' builder is quarantined, so the series is frozen at its last state for as long as a consumer holds it. The wire does not tell the causes apart, and neither does the UI: it shows one staleness badge, as `25-market-data-trust-contract.md` §3 requires of a stale stream. The cause is in the server's logs and metrics, not on the wire (`24-internal-schemas.md` §3.5 for a quarantine). `stale` travels as `meta.stale` (§13 `snapMeta`), not in the payload, so a binary and a structured snapshot carry it alike, and every chunk of a chunked set repeats it (§3.6). A server sends it only when true, and a client reads an absent `stale` as `false`. `stale` describes the snapshot as built. The server need not send a new `snap` when a topic later becomes stale (§7.4 lists the triggers), so a client also keeps its own staleness indicator (25 §3). A `d` never carries `meta.stale` and never clears it: a client holds it from the `snap` that set the stream's baseline until the stream's next `snap`. Where `book`'s payload also declares `stale` (§14.1), the two agree. A per-item `stale` (`ticker`, §14.8; `wallet`, §15.4) is a different flag that `meta.stale` does not summarise.

A `snap` over 4 MiB arrives as a chunk set (§3.6). The client assembles the set in order and applies it when its final chunk, the one with a non-null `s` (a binary chunk also has `partial` cleared; a structured chunk has no `partial`, §3.6), has arrived. A `snap` of the same subscription (the same `ch` and, on replay, the same `rs`) with a new `id`, or with none, replaces an incomplete set whatever its `reason`: the client discards the chunks it holds and starts again from that frame. When `unsub_ok`, or a `revoked` that ends the subscription (§9.5), arrives, the client discards the set with the rest of that subscription's state.

### 7.3 Delta frame

Book delta, structured form:

```jsonc
{
  "t": "d",
  "ch": "book.BTCUSDT.50",
  "s": 1001,
  "ts": 1789132262452,
  "e": "j",
  "p": {
    "xu": 884120114,
    "xseq": 77120044902,
    "bids": [
      ["63120.40", "11.900"],
      ["63120.20", "0"],
    ],
    "asks": [["63120.60", "0"]],
    "coalesced": false,
  },
}
```

Semantics, identical in binary and structured form:

- A level with size `"0"` is **removed**.
- A level not mentioned is **unchanged**.
- Levels outside the subscribed depth are never sent; if the top-of-book moves such that a previously-sent level falls outside depth, it is sent with size `0` so the client's window stays exactly `depth` levels per side.

### 7.4 Server-initiated resync

The server sends a fresh `snap` without being asked when:

| Trigger                                                    | Reason                                                                                     |
| ---------------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| Upstream Bybit book desync (gap in `u`)                    | Bybit provides no checksum; the only correct recovery is drop-and-rebuild (digest 06 §19). |
| Upstream reconnect / resubscribe                           | Continuity across the upstream gap cannot be proven.                                       |
| Backpressure overflow on that topic (§8.4)                 | Cheaper and safer than replaying a deep queue.                                             |
| `ctl` that invalidates state (depth, grouping, metric set) | New state identity; draws on the §7.5 budget.                                              |
| A scope narrowing (§9.5)                                   | Removed-account rows must not outlive it (§9.5).                                           |
| Instrument metadata revision (tick size change)            | Scales in prior frames are no longer valid.                                                |
| Replay seek                                                | The replay clock jumped.                                                                   |
| Bar series generation change, up or down (`bars.*`, §8.2)  | A new epoch (cold start, #2662) or a rebuild swap (ADR-0033): any change is a swap.        |
| Bar series re-read that adds or replaces bars, drops none  | `bars.*` only: the series was not `hydrated` or was `gapped`; its generation is unchanged. |

The `snap` carries `reason` so the client can distinguish a routine attach from an incident:

```jsonc
{
  "t": "snap",
  "ch": "book.BTCUSDT.200",
  "s": 4402,
  "ts": 1789133100000,
  "e": "b",
  "meta": { "reason": "upstream_desync", "previous_seq": 4401 },
  "p": "<binary>",
}
```

`reason` ∈ `initial` | `client_resync` | `upstream_desync` | `upstream_reconnect` | `backpressure` | `reconfigure` | `instrument_revision` | `replay_seek` | `generation_swap` | `history_repair`.

`reason` stays a closed `enum` in the schema (§13 `snapMeta`), and so in the generated TypeScript union: it is the server's set, pinned to the server's own list by a unit test. It is open for clients. A client MUST NOT reject a frame, or validate `reason`, against that `enum`; it treats a `reason` it does not know as a routine re-snapshot, discarding the topic's state and replacing it with the `snap` (§7.1, C5, C18). The openness is a documented rule (this paragraph, C18, the schema `description`, §16.5), not something the schema enforces, so a later reason is additive under C-6.3 (a field documented as open-ended) provided clients follow it.

A `bars.*` subscription gets the `instrument_revision` snap too: the server re-snapshots every subscription of the symbol. Bars scales are per frame (§3.4), so a decoder needs nothing from it and it is a plain re-snapshot. A tick-size change also starts a new epoch, and so a new generation, for range and renko series (ADR-0033), so the same event can be followed by a `generation_swap` snap. Both are routine.

`generation_swap` applies to live `bars.*` and `indicators.*` subscriptions (§6.1); `footprint.*` follows once it has a producer (#2197), its items carrying the bar key already (#2529). A replay subscription never sees it: a rebuild swap is deferred (or the rebuild refused with `bar_rebuild_busy`) while a replay session reads the series (ADR-0033, Decision 2, item 6), and a generation change after a seek arrives as `replay_seek`. A series' generation is an opaque epoch that a builder cold start (#2662) or an ADR-0033 rebuild swap replaces, normally with a higher one. **Any change of generation, in either direction, is a swap:** clients compare generations for equality only, and the server never drops an emission as stale for carrying a lower one. The server sends a `snap`, never a `d`; the bars the client holds belong to the previous generation, so it MUST replace its whole series with the snapshot's bars and never merge bars across generations (§8.2). One live builder serves a series at a time. That is a server invariant, which the rebuild flip (E12-S12, #535) must keep, with no client backstop: a client has no check for a `d` item at a generation other than its series', so a violation would merge generations silently. Nor does the server rate-limit its own swap snapshots (§7.5's rebuild budget covers only snapshots a `resync`, `ctl` or `sub` frame causes): the invariant is what bounds them, and `cv_ws_resync_total{reason="generation_swap"}` shows a storm. An ADR-0033 rebuild swap also invalidates REST cursors over that series (22-api promises `invalid_cursor` on `/market/bars`, which the route does not enforce yet); a cold-start epoch does not, but a client cannot tell the two apart, so it restarts its history paging on any swap and does not wait for `invalid_cursor`. A swap is routine, not an incident.

`history_repair` applies to live `bars.*` and `indicators.*` subscriptions only: replay bars are never served from the live series store, so a replay subscription never gets it. On `indicators.*` a repair re-primes the series' instances from the repaired series (24 §7.4), so each live subscription of the channel that is not paused gets the `snap`, whatever its `history`; the rest of this paragraph is about `bars.*`. A `bars` snapshot is built from the series as the server holds it (§6.1), and a held series can lack stored bars. The trigger is in the series store's terms (`bars/series_store.py`): a series is `hydrated` once a read has taken its stored tail complete (no row withheld on an integrity mismatch, SR-E12-11, and none skipped as malformed or missing a value) in its current generation, and `gapped` when a live close skipped indexes past its stored rows. The row bound of §6.1 alone does not degrade a read: a read it started later than its window leaves the series `hydrated` (unless a row was withheld or skipped, as for any read), and after it a first close above index 0 of a series that holds no bar is not a gap (bars below its start may exist), so the bound never starts a re-read. A re-read of a series that was not `hydrated` or was `gapped` is a repair when it completes and changes the bars the series serves by adding or replacing a bar and dropping none. The store as built never replaces a held bar (the live version wins over its stored row), so today a repair only adds. A re-read that loses a bar the series held (for example one the writer never landed) is no repair and sends no `snap`, even if it also adds bars. The series' subscribers keep their snapshot until another `snap`, so such a chart gets the missing bars by resubscribing or over REST (§6.1); a clean re-read of this kind leaves the series `hydrated` and not `gapped`, so the store does not read it again. A held bar below the re-read's oldest bar does not count as dropped when it opened before the read's start (its window, or the later start the row bound of §6.1 gives a non-time read), the series is at its 1 000-bar cap, or the read hit its row limit (1 000 rows fetched, so the query stopped at its limit, and any left out, for example a skipped row, leave the series short of full): it lies outside every snapshot's span, which a client re-reads over REST (§6.1). After a repair the server sends a fresh `snap` with this reason to each live subscription of the series that is not paused and whose `snap` the repair changes: one with `history` above 0 whose newest `history` bars (§6.1) include a bar added or replaced (a `history: 0` snapshot is empty, so it never changes). A paused subscription consumes no sequence number (§5.4), so it takes no `snap`; the one its resume brings is built from the repaired series. A subscription that already awaits a `snap` keeps that `snap`'s reason (§7.7), so the repair reaches it under that reason. A repair never changes the generation: the store's re-read keeps the one the series names (a generation change is `generation_swap`, C14), so the bars a client holds keep their `(generation, index)` keys (§8.2). A client handles it as any `snap` (§7.1, C5): it replaces its series with the snapshot's bars and takes their generation from those bars, not from the reason label (a `snap` already pending keeps its reason, §7.7, even if a generation swap followed it), and reads any bars older than the snapshot's span over REST again (§6.1). It needs no rule of its own: a client that does not know the reason treats it as a routine re-snapshot (C18), so adding the reason is an additive change under C-6.3.

As a server-initiated trigger, `history_repair` is outside the §7.5 rebuild budget: it never draws on it and is never refused by it. Its bound is part of the contract: a completed re-read sends each subscription at most one `history_repair` `snap`; the store runs at most one re-read of a series at a time, starts none sooner than its `retry_after_s` after the last completed one (5 s today, `bars/series_store.py`), and none while the series is complete by the store's two flags, `hydrated` and not `gapped`. A hole inside the stored rows is not flagged: a row the writer never landed leaves a series complete in this sense, while a row the reader skips or withholds leaves it not `hydrated`, so it is read again. It is routine, not an incident: `cv_ws_resync_total{reason="history_repair"}` counts each `snap` sent under it, as it does every reason but `initial`, and it is logged at `info` (§7.7).

_As built (#2787):_ `create_app` sets the series store's repair hook to `BarsPublisher.history_repair` (`ws/bars_publish.py`), then the indicator engine's own (E13-T02), so each re-read that repairs a series sends this reason, whoever started the read: a subscriber's `ensure`, or the heal driver (`bars/heal_driver.py`), a supervised task that each second re-reads, at most four at once, the held series that are not complete and due. The hook is the only caller, and the store calls it right after its fold with no `await` between.

`upstream_desync` and `backpressure` are counted as incidents in Prometheus (`cv_ws_resync_total{reason}`) with alert thresholds in `06-performance-and-load-standard.md`.

_Removed by #2409 (2026-10-30):_ the flag-off path also sent `upstream_desync` after a `d` it failed to emit (#3363), as it had no `backpressure` ladder. On the one outbound path a `d` that fails to emit drops a throttled topic to its `backpressure` snapshot, and closes the connection `internal_error` for `orders` and `executions` (§8.4, §10.1), so a failed emission never shows as `upstream_desync`. The hub keeps #3363's containment for a sink other than the gateway's pipeline; the gateway registers none.

### 7.5 Client-initiated resync

```jsonc
{
  "t": "resync",
  "id": "c-0040",
  "ch": "book.BTCUSDT.50",
  "p": { "last_seq": 1002, "reason": "sequence_gap" },
}
```

The server replies with a `snap` on that stream (correlated by `ch`, and `rs` on replay, not by `id`). Rate limit: **5 resyncs per stream per minute**; exceeding it by resyncs alone returns `err` `resync_rate_limited` and the server closes the subscription with `revoked`, because a client resyncing in a tight loop is broken and is consuming snapshot-build cost that harms every other consumer. That revocation writes one `ws.subscription.revoked` row (reason `resync_rate_limited`), which names the subscription (§9.5), through the bounded writer of a §9.5 change, and counts in `cv_ws_revoked_total{reason="resync_rate_limited"}` (SR-187, #2174).

**The subscription a `resync` names (#3218).** A `resync` names the stream it lost as that stream's frames do: the envelope `ch`, with the envelope `rs` of a replay stream (§11). The server resolves it, whatever its `reason`, to the subscription of `ch` in that replay session, or to the live one when there is no `rs`: a `resync` without `rs` never reaches a replay stream. `p.sub_id` (§5.2) is an optional pin: when sent, it must be the `sub_id` of the subscription that `ch` and `rs` name.

```jsonc
{
  "t": "resync",
  "id": "c-0041",
  "ch": "book.BTCUSDT.200",
  "rs": "bb000000-0000-4000-8000-000000000001",
  "p": { "last_seq": 77, "reason": "sequence_gap", "sub_id": "s_07" },
}
```

Here, in a `sub`'s `replay_session_id` (§5.2) and wherever a request carries `rs` (§5.3, §5.4), a uuid is the §13 `$defs/uuid` form: 36 characters, ASCII hex digits in 8-4-4-4-12 groups, each in either letter case; any other spelling (`urn:uuid:`, braces, no hyphens) is not one. The server compares `rs` in canonical lower case, the form of every `rs` it sends. `null` counts as absent for `rs` and `sub_id`. A `resync` is refused by the first of these that applies:

1. a `ch` that is present and not `null` but is not a topic name: `invalid_options`, `field` `ch`, with no `ch` (below);
2. no `ch`, a `p` that is not an object, an unknown `reason`, or a `last_seq` that is neither an integer nor `null`: `frame_malformed` (§7.7);
3. an `rs` that is not a uuid: `invalid_options`, `field` `rs`;
4. a `sub_id` that is not a string of 1 to 64 characters: `invalid_options`, `field` `sub_id`;
5. no subscription of `ch` in that session (without `rs`, no live one), or a `sub_id` that is not its own: `not_subscribed`.

No refusal re-snapshots, revokes, spends any of the limit above or counts as a protocol strike (§4.3), and none echoes a malformed value. An `err` with a `ch` that answers a `resync` or a `ctl` (§5.4) also carries the request's `rs` when that is a uuid, in canonical form. A `not_subscribed` after a `revoked` or `unsub_ok` that ended the stream is a routine race: the client drops that stream's resync and state, does not retry, and sends a new `sub` only if a consumer still wants the stream. A `not_subscribed` to a `resync` that carried a `sub_id`, with no such frame before it, means the id was stale: the client ends the stream with an `unsub` (naming its `rs` on replay), subscribes again, and takes a `sub_id` only from the latest `sub_ok` on this connection. The `snap` that answers carries the subscription's `rs`, as each of its data frames does. The limit above is kept per resolved subscription: per `ch` and, on replay, per `ch` and that subscription's `rs`. So the share is per stream: a live stream and its replay twins never spend each other's resyncs, and the connection's total stays bounded by the 200-subscription cap, the inbound frame rate (§8.5, §16.2) and the connection's limit below.

The envelope `ch` follows the `ctl` rule (§5.4): a `ch` that is present and not `null`, but is not a topic name, gets `err` `invalid_options` (`field`: `ch`) with no `ch` (#2572). That takes no snapshot, spends none of the limit above and does not revoke the subscription.

**One rebuild budget (SR-193, #2293; per user, #3476).** The 5 a minute above is one topic's share of a budget per connection that every snapshot a `resync`, `ctl` or `sub` frame causes draws on: each `resync`, each `ctl` answered `resnapshot: true` (§5.4) and each `sub` entry that starts a subscription (§5.2), a §7.6 attach that takes no `snap` included. It has three limits over a sliding 60 s: **5 per topic** (on replay, per topic and `rs`), one **per connection** and one **per user**, which all of the user's connections share (§16.2). Every draw counts toward the connection's limit and toward its user's too: however many connections a user holds, together they draw at most that limit in any 60 s. A `resync` or a `ctl` also counts toward its topic's, and so does a `sub` of a topic that the connection unsubscribed, or lost to a `revoked`, less than 60 s before; any other `sub` counts toward the connection's and the user's limits only. The budget lasts as long as the connection, so an `unsub` and a new `sub` reset nothing; the user's limit is kept while the user has a draw in the window, so neither a new connection nor a reconnect resets it. Over budget, a `ctl` is refused whole (§5.4), a `sub` entry gets `ok: false` (§5.2) and a `resync` gets `err`, each with `resync_rate_limited`. The refused `resync`'s subscription continues, unless all 5 of its topic's draws in the window are resyncs: that is the loop above, and it is revoked (AC-17). A refused request is not a protocol strike (§4.3), draws nothing, and counts only as an inbound frame (§8.5). Every other §7.4 trigger is no frame of this connection's: it never draws and is never refused, the overflow ladder's `backpressure` snapshots included (§8.4). A replay seek is the replay API's (§11): its control route is to bound it with its REST rate limit, not this budget.

### 7.6 Attaching without a snapshot

A client that already bootstrapped over REST may attach to deltas only:

```jsonc
{
  "t": "sub",
  "id": "c-0050",
  "p": {
    "snapshot": false,
    "topics": [
      { "ch": "bars.BTCUSDT.time.1", "opts": { "from_seq": 0, "from_ts_ms": 1789132000000 } },
    ],
  },
}
```

The server accepts this **only** when it can prove continuity: it holds state covering `from_ts_ms` and no resync occurred since. Otherwise it answers `sub_ok` with `ok: true, snapshot_forced: true` and sends a `snap` anyway. The client must handle the forced snapshot; it may not assume its REST-derived state survived. `from_seq` is a whole number, 0 or more, and never `null` (§13.5); a `sub` with `snapshot: false` and no `from_seq` is `invalid_options` (§5.1). The server reads the key and not its value yet: every such attach is forced (§7.7).

### 7.7 As built (E17-S03, #2178; wired by #377)

- Each (connection, subscription) has its own sequence domain. A `snap` takes exactly one sequence number. `meta.previous_seq` is present whenever an earlier `snap` or `d` existed.
- While a subscription is `snapshot_pending`, no `d` is sent on it. Snapshots come from the owning module (book, bars, order-flow). Until a module's adapter has landed (#2197 order-flow), its families stay `snapshot_pending` and no `snap` is emitted; a `book` subscription (#2196) is snapped only while its book is live, and a `bars` one (#2195) only from the live series it holds; each stays pending otherwise. Such a pending subscription is never an error; the §6.1 `bars.*` refusals happen at subscribe, before it is pending. A `footprint.*` subscription stays pending until #2197, but it is bounded at subscribe as §6.1 says.
- `snapshot: false` without provable continuity is answered with `snapshot_forced: true` (§7.6).
- `book` topics (#2196) never claim continuity: the book module keeps no delta history and the book publisher starts its deltas at the attach point, so every `snapshot: false` attach to a `book` topic is `snapshot_forced` until a publisher catch-up exists. A `book` snapshot holds the best `min(depth, tier)` levels per side, the tier being the depth the book module keeps for the symbol, and its `depth` field is that served depth (`sub_ok`'s `effective.depth` still echoes the topic's). After that `snap`, a `book` subscription gets `d` frames at the same served depth: each carries the levels that changed inside the window, and a level that leaves the window is sent once with size `"0"` (§7.3), so the client's window stays exactly the served depth. A desync of the book, or a swap of the symbol's tier, re-snapshots every `book` subscription of the symbol with `upstream_desync` (§7.4); the book going live flushes the subscriptions that await their first `snap`. A snapshot that leaves the live book unchanged (Bybit's depth-1 keepalive resend, 24 §2.2) is not a book event and produces no `d`.
- `wallet` snapshots come from the accounts module (#837): the health of every monitored account of the subscription and the balance of each one that has a wallet snapshot, in account order (§15.4). The family is private, so its snapshot is never cached or shared, and the module keeps no delta history, so every `snapshot: false` attach to a `wallet` topic is `snapshot_forced`, as for `book`.
- `ticker` snapshots come from the ingestion module's merged state of each symbol (24 §2.3) through the ticker adapter of E08-T08 (#4707, `ingestion/ticker_topic.py`). A subscription is snapped only once every symbol it names has a complete merged state, so no frame carries a half-populated item; a symbol still warming holds it pending under the rule above, never an error, with no time limit, and one pending over 5 s is counted (§16.6 W11). A `ticker.{symbol}` of an unknown instrument is refused `unsupported_symbol` at `sub`, and so is a batched `ticker` whose `symbols` option names one (§5.2). Deltas carry each symbol's latest state, whole items last-write-wins (§8.2), under the subscription's throttle (250 ms by default, §6.1). Every holder of a symbol shares one upstream subscription, released 30 s after the last one leaves (§6.2), and an instrument revision re-snapshots the symbol's `ticker` subscriptions with `instrument_revision` (§7.4).
- A `resync` with no `ch` (absent or `null`), a `p` that is not an object, an unknown `reason` or a `last_seq` that is neither an integer nor `null` is answered with `err` `frame_malformed`. A `ch` that is present and not `null`, but is not a topic name, is answered with `invalid_options` instead (§7.5, #2572).
- A §7.4 resync of a subscription that already awaits a `snap` keeps that `snap`'s `reason`, as `ctl` does (§5.4), except that `upstream_desync`, an incident, replaces any reason but `initial` and `backpressure` (#2831).
- A topic held for a `backpressure` snapshot (§8.4 step 2) answers a client resync (§7.5) with that `snap` only: the resync still draws on the rebuild budget (§7.5), and the overflow ladder alone sends the `snap` (#2831).
- A user's rebuild limit (§7.5, #3476) lives in the gateway process while the user has a draw in the last 60 s, so it survives closing every connection and reconnecting; a restart empties it. It is per process: ADR-0004 runs one gateway process, and a second would keep its own limit, a residual to record if one is ever added. An accepted `sub` entry holds one of its user's draws until it starts or ends, so connections that subscribe at once never pass the limit together, and an entry that ends while it waits draws nothing on its user. A user's first `user` refusal in a window also writes one `ws.rebuild.refused` audit record after that request's reply: `actor_user_id`, the socket it was refused on (its session in `session_id`, its `connection_id` in `after_state`, #415), the topic's family as `object_id` (a `machines` topic: its `ch`), `reason` `user`. The window is marked as that record is written, so a request that ends before it leaves the record to the user's next refusal. Later refusals in that window write none; they are counted and logged only.
- Every `revoked` frame, including the §7.5 `resync_rate_limited` one, always carries `resubscribe_allowed`. It is `true` only when a scope narrowed and some accounts were kept (E17-S02, #2159), or when a `machines` entry of an unscoped kind was removed (`topic_removed`, §6.4).
- Snapshots over 4 MiB are chunked. Public snapshots are cached per topic and identity. Private snapshots are never cached or shared.
- Metrics: `cv_ws_resync_total{reason}`, `cv_ws_snapshot_bytes{topic}`, `cv_ws_snapshot_build_seconds{topic}`, `cv_ws_sequence_gaps_detected_total`, `cv_ws_stale_topics_in_use` and `cv_ws_rebuild_refused_total{kind,cause}` (SR-193: one per refused request or `sub` entry; `kind` and `cause` carry the log line's `path` and `scope`, below). A `bars` snapshot built while its series' builder is quarantined (#2195), or while its trade feed is behind the §6 freshness SLO (#2487), counts as stale, as does a `book` or `indicators` snapshot behind its §6 SLO. The gauge reflects each topic's last served snapshot, so it changes only when a snapshot of that topic is served: a quarantine or a stall shows from the next one, and the topic stays counted after its builder is replaced, or its subscriptions end, until another one is served. _As built (#3202, #2487):_ the server sends `meta.stale: true` on a snapshot built while it is stale (§7.2), so the gauge and the wire come from one flag. Both causes are reported: the quarantine (`bars`, `indicators`) and the §6 freshness SLO (`book` from `BookStream.is_stale`, the verdict `GET /market/orderbook` serves; `bars` and `indicators` from `TradeStream.is_stale`).
- Logs (E17-T06, #571): each line carries `connection_id` and never a frame, a payload or a token. `ws resync` is logged for every `snap` but `initial` (`warning` for `upstream_desync` and `backpressure`, `info` for the rest; with `ch`, `rs` when the stream is a replay session's (in canonical lower case), `reason`, `previous_seq`). A §7.5 `resync` of a subscribed `ch` logs `ws client resync` with `ch`, `rs` when the stream is a replay session's (in canonical lower case), `client_reason`, `server_seq` (the last number the server allocated on that stream: the `ch`, or its replay twin in the `rs` session) and `client_last_seq`, which is left out unless it is an integer from 0 to 2^53 - 1 (`warning` for `sequence_gap`, `info` for the other reasons). A request the rebuild budget refuses also logs `ws resync rate limited` (`warning`, with `ch`, `rs` when the stream is a replay session's (in canonical lower case; a `sub` frame's is its `replay_session_id` in that form), `path`, `scope`, `limit` and `window_s`): one line per refused `resync` (with its `client_reason`) or `ctl`, and one per `sub` frame with refused topics, naming the first refused topic's `ch` and `scope` and how many were refused (`count`). `path` is `resync`, `ctl` or `sub`; `scope` is the limit that refused, `topic`, `connection` or `user`, the first in that order that refuses, and `limit` its value. A connection logs at most 10 such lines per `path` in a 60 s window, then one more: the first refusal past those 10 logs its own line, flagged `capped: true` (it names its `ch` and `rs` like the others); later refusals in that window are only counted. A line the socket's own handler logs carries the upgrade's `request_id`; one a publisher or a revocation triggers carries that trigger's context instead.

---

## 8. Throttling, coalescing and backpressure

### 8.1 The three mechanisms, and when each applies

| Mechanism      | What it does                                                               | Applied to                                                                      | Loss of information?                                    |
| -------------- | -------------------------------------------------------------------------- | ------------------------------------------------------------------------------- | ------------------------------------------------------- |
| **Throttling** | Releases a topic's pending updates at most once per `throttle_ms`.         | All topics except `orders`, `executions` and `system` flag frames.              | No — state is complete at each emission.                |
| **Coalescing** | Merges all pending updates for a topic into one frame.                     | Book, bars, footprint, indicators, heatmap, metrics, ticker, positions, wallet. | Intermediate _frames_ are lost; final _state_ is exact. |
| **Shedding**   | Drops the subscription and forces a re-snapshot, or closes the connection. | Last resort under sustained overflow.                                           | Yes — recovered by re-snapshot.                         |

### 8.2 Coalescing rules per topic family

| Family                          | Coalescing rule                                                                                                                                                             | Rationale                                                                    |
| ------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------- |
| `book`                          | Per price level, last-write-wins; deletes win over earlier updates at the same level. The publisher's own window: below.                                                    | The book is a map; only the current value matters.                           |
| `bars`                          | Per bar `(generation, index)`, last-write-wins; a confirmed bar never replaced by an unconfirmed one, except a confirmed update with `amended: true` (below).               | The in-progress bar is overwritten many times per second (up to 4×/s, §6.1). |
| `footprint`                     | Per (bar, price) cell, the bar keyed by `(generation, index)` (below); values summed for the _same_ bar, replaced across bars.                                              | Cells are cumulative within a bar.                                           |
| `indicators`                    | Per point `(key, generation, index)`, last-write-wins; an `amended` point replaces the stored one (§6.1).                                                                   | Points of closed bars; a late trade amends some.                             |
| `heatmap`                       | Per time-bucket column, last-write-wins; whole columns dropped only if the bucket is complete and already sent. A merged binary window leaves as one `d` per column (§3.6). | Columns are the atomic render unit.                                          |
| `metrics`                       | Per series (metric code and `params`), last point wins.                                                                                                                     | Scalar time series.                                                          |
| `ticker`, `wallet`, `positions` | Whole-object last-write-wins.                                                                                                                                               | Snapshot-shaped.                                                             |
| `machines`                      | Whole-object last-write-wins; at most one pending payload per subscription (§6.4).                                                                                          | A state topic: only the latest state matters.                                |
| `trades`, `liquidations`        | **Append, never merge** — throttling batches them into arrays.                                                                                                              | Every print matters for the tape and CVD.                                    |
| `orders`, `executions`          | **Never coalesced, never throttled.**                                                                                                                                       | State-machine transitions and fills must be seen individually.               |
| `system`                        | `feature_flags`: per flag key, last-write-wins, a key is never dropped. `notice`, `kill_switch`, `shutdown_notice`, `account_notice`: **never coalesced**.                  | A flag delta carries only changed keys; notices are events.                  |

**Bar key (#2014).** Within a channel (one `spec_hash`) every bar — of every `bar_type`, time bars included — is keyed by `(generation, index)` (24 §3.1), never by `t_ms`: non-time bars can share an open time, and `index` restarts at 0 only inside a fresh generation/epoch (ADR-0033; a builder cold start begins one, #2662). No two bars of one channel share `(generation, index)`, barring the clock-regression residual and a restore whose tape lost trades after the watermark (24 §3.5). A channel streams one generation at a time; any change of generation, in either direction, is a swap and arrives as a new snapshot (ADR-0033 client ingestion): a `snap` with `meta.reason: "generation_swap"` (§7.4), never a `d`. Clients compare generations for equality only, and MUST replace their whole series with that snapshot, never merging bars across generations. The server never drops an emission as stale for carrying a lower generation. One live builder serves a series at a time, which is what lets a channel stream one generation at a time: a server invariant that the rebuild flip (E12-S12, #535) must keep, with no client backstop (§7.4). Clients key their bar stores the same way. **Footprint bars take the same key (#2529; decided with E12-T06):** §14.4 bar items carry `generation` and `index`, and so does each CVWB kind-5 group prefix (`format_version = 2`, §3.4), so two footprint bars that share an open time are never merged: the coalescer keys them by `(generation, index)` (#3297), and an item without the key is malformed, merged or queued whole (§8.6 Failures). The coalescer keys two generations apart but does not police them: a generation change arrives as a `snap` (§7.4), and the server discards the window that predates it. Footprint items carry no `amended` (§14.4 has no such field, and kind-5 group `flags` bit1 stays reserved), so the carve-out below does not apply to them, and this contract defines no way to republish a late trade into a confirmed footprint bar: clients keep a confirmed footprint bar as received (the coalescer holds that within one window only: an update to a footprint bar confirmed earlier in the window breaks this rule, so it is refused `unmergeable`, §8.4 step 4), the series' `bars` topic carries the `amended` bar, and that bar's footprint cells are corrected only by the next `snap`, which is authoritative (§7.1). Delivering a late trade on `footprint` sooner is decided with the producer (#2197) and would be additive.

**Amended bars (#2018, 24 §3.2).** A late trade can re-close an already-confirmed bar; the server then emits a `confirm: true` item with `amended: true` at the same `(generation, index)`. This is the one carve-out to "confirmed is final": a confirmed→confirmed replacement is permitted (and coalesced last-write-wins) only when the incoming item sets `amended`. A confirmed→unconfirmed replacement is never permitted. Clients replace the stored bar by key and re-render it (on a binary `bars` subscription the stored bar never holds `close_t_ms`, `min_delta` or `max_delta`, whichever encoding the frame came in: §3.4). A kind-4 record carries no amended bit, so the server always sends an amended close in a structured (`e: "j"`) `d` frame, even on a binary subscription (§3.4 structured fallback), and a client MUST apply it by this rule whichever encoding the rest of the subscription uses.

**Footprint increments (#412).** A `footprint` delta carries, per cell, the volume added since the previous frame of the same bar: `bid_volume`, `ask_volume`, `delta`, `total_volume` and `trades` are increments that clients add to the stored cell, which is what makes summing lossless. Every other bar or cell field (`poc_price`, the value area, `is_poc`, `imbalances`, `unfinished_auction`, the bar-level `delta`) is the bar's current value and replaces the stored one.

**Completed heatmap buckets (#412).** Once a bucket's `complete: true` column has been sent, the server drops any later column for that bucket instead of re-sending or regressing it.

**Positions removed, then re-opened (#412).** `removed` ids apply after the `positions` upserts of the same frame. When a position id is removed and then upserted again within one window, the server closes the frame before the upsert, so the removal and the re-open reach the client in two frames.

**Wallet balances and account health (E27-T04).** A `wallet` frame carries two keyed lists, each merged last-write-wins per key: `balances` per (`exchange_account_id`, `coin`) and `health` per `exchange_account_id` (§15.4). `health` entries apply in arrival order: `changed_at_ms` follows the wall clock, which can step back, so it dates a state and never orders two entries. A delta that only reports health carries an empty `balances`; it still changes state, so it is merged and never discarded as carrying nothing new, and a merged frame keeps the latest `health` entry of every account its window touched.

**Client rules the merges rely on (#412).** Clients enforce the bar confirmed/amended precedence themselves, so a window's merge never has to know what earlier windows sent. Within one `positions` frame, `removed` applies after the upserts. An entity whose `updated_at_ms` equals the stored one replaces it (the later frame wins; §15). Event-like metrics (`iceberg`, `stop_run`, `absorption`, `exhaustion`) keep only the latest point of a window, as any series does.

**Families without a merge rule (#412).** `profile`, `trade_groups`, `rules`, `alerts` and `recorder` are throttled but never merged: the frames a window collects leave back to back when it closes, unchanged. Their frames count against the §8.4 budget like any other, and overflow follows the §8.4 ladder.

A coalesced frame sets `coalesced: true` (structured) or header flag bit1 (binary), and carries `coalesced_count` — the number of source updates merged. The UI uses this to drive the "feed compressed" indicator on the tape-speed widget rather than silently under-reporting activity.

**Book cadence (E21-T01, #604).** The book publisher windows its own deltas and does not depend on the pacer: each depth's window is the one in the §6.1 table, a window leaves as one `d` under the per-level rule above, a `throttle_ms` above it is applied by the connection's pacer on top.

### 8.3 Adaptive throttling

The server tracks per-connection outbound queue depth and round-trip `ping`/`pong` latency, and classifies each connection every second:

| Class         | Condition                            | Server behaviour                                                                 |
| ------------- | ------------------------------------ | -------------------------------------------------------------------------------- |
| `healthy`     | queue < 25 % of budget, RTT < 150 ms | Honour requested throttles.                                                      |
| `lagging`     | queue 25–60 %, or RTT 150–500 ms     | Multiply non-critical throttles by 2; force `coalesce: true`.                    |
| `saturated`   | queue 60–90 %, or RTT > 500 ms       | Multiply by 4; drop `heatmap` and `profile` to 1 000 ms; emit a `system` notice. |
| `overflowing` | queue > 90 %                         | §8.4.                                                                            |

The queue depth is the larger of the byte and frame fractions of the §8.4 budget. RTT is sampled with a server `ping` every classification interval (§9.1); while a probe is unanswered, its age counts as the RTT. A class worsens at once and improves only after two consecutive samples of a better class, so throttles do not oscillate.

Class changes, in both directions, are announced so the UI can be honest about degraded fidelity:

```jsonc
{
  "t": "d",
  "ch": "system",
  "s": 88,
  "ts": 1789133200000,
  "e": "j",
  "p": {
    "kind": "connection_quality",
    "class": "saturated",
    "queue_pct": 72,
    "rtt_ms": 640,
    "applied": {
      "throttle_multiplier": 4,
      "forced_coalesce": true,
      "degraded_topics": ["heatmap.BTCUSDT", "profile.BTCUSDT.volume"],
    },
  },
}
```

### 8.4 Backpressure and overflow (arch P6)

Each connection has a **bounded** outbound budget: 8 MiB or 2 000 frames, whichever binds first. There is no growth path (a closing connection's one `bye` aside: "Closing under the budget") — this is the property that makes a pathological client harmless.

**Rollout (E17-T03, #412).** §8.1 to §8.4, and the two figures elsewhere that repeat them (the RTT probe in §9.1, the queue budget in §16.2), describe the one outbound path every connection runs on. They landed in slices (#412) behind `CV_WS_BACKPRESSURE_ENABLED`, a C-4.13 flag whose off state kept an unbudgeted 1 024-frame FIFO bound; its default flipped on with #4883 (2026-10-29, once #410's chaos scenarios 2 and 3 passed, E17-Q03's run was recorded (#568) and #571's gauges landed), and #2409 removed the flag and that path on 2026-10-30.

**Lanes.** The queue has two lanes, and the priority lane is sent first. The priority lane carries every control frame (`welcome`, `auth_ok`, `sub_ok`, `unsub_ok`, `ctl_ok`, `err`, `permission_change`, `revoked`, `ping`, `pong`, `bye`) and every `orders`, `executions` and `system` frame: the frames that step 1 never drops. The normal lane carries the rest. Order holds within a lane, so `sub_ok` precedes an `orders` snapshot, `auth_ok` precedes the `system` frames after it, and `permission_change` precedes an `orders` `revoked`. A control frame can overtake queued market data, so one that ends or resets a subscription's stream makes the frames of that subscription still queued on the normal lane stale, and queuing it drops them together with the subscription's pending updates (§8.1): nothing of the old stream arrives after `unsub_ok`, after the `ctl_ok` of a re-snapshot, after a `revoked`, or after a scope narrowing (§9.5). What the priority lane holds of that subscription (`orders`, `executions`) is queued ahead of the control frame in the same lane and is delivered before it, so it is not dropped, unless a change withdrew a grant or a permission (§9.5). Both lanes count toward the same 8 MiB / 2 000-frame budget: a peer that cannot drain the priority lane gets the step 3 close like any other, and no lane is unbounded (C-2.18).

**Closing under the budget.** Every server-initiated close flushes under one 2 s deadline: the close flush the gateway already has (`CLOSE_FLUSH_TIMEOUT_S`, the term §9.4 budgets), never a second 2 s on top of it. The `bye` is always enqueued on the priority lane (as built, in a terminal slot sent after what the close keeps of that lane: §8.6) before the 2 s deadline is armed, and the deadline runs from the moment the close is queued, independently of the writer, so a writer parked in a send is cancelled at the deadline: the server abandons an undeliverable flush, never the attempt. Once a close is queued, its `bye` and the close marker (the writer's cue to send the close frame with its code; not a frame itself) are the only items admitted past the budget. A connection queues one `bye`, since the first close wins (§8.6), so the bound holds to within one small frame, and the budget never refuses the `bye`, so the attempt is never abandoned (WS-D01). A close that ends the identity (token expiry, session revocation, a disabled user: §4.3, §9.5) and every `slow_consumer` close (step 3, and the eviction of a connection whose `permission_change` or `revoked` could not be sent: §4.3) clear both lanes and send the `bye` next. Every other server-initiated close (`shutdown`, `heartbeat_timeout`, `client_rate_limited`, `internal_error` and the rest) sends what the priority lane holds, then the `bye`, and discards the normal lane. On deadline expiry the flush is abandoned and the transport closes with no `bye` (§4.4). The audit row and `cv_ws_closes_total` still carry the reason of the `bye` that was queued, and the expiry is observable: the row carries `flush_abandoned: true`, next to the `trigger` that §4.3 defines for it (`flush_deadline` only when the close had no step 3 trigger), and `cv_ws_overflow_total{reason="close_flush_deadline"}` counts it, recorded when the deadline expires, whatever the close reason, in addition to `close_budget` or `close_redrop` when step 3 fired (step 4). So that series counts every expired flush, not only the closes an overflow caused, and a step 3 close whose flush also expires counts under two values. The slow-consumer `bye` carries `retry_after_ms` 3 000 and one fixed, generic `message` for both step 3 triggers: a `redrop` close happens under budget, so the message never quotes a size. The close's audit row records the trigger and any expiry (§4.3).

On overflow the server acts in this order:

1. **Drop the queued frames and coalescable pending state** of the offending topics and mark them `resnapshot_required`. The offending topics are the throttled topics that hold queued frames or a pending window, taken largest first by those bytes (a live and a replay subscription of one topic each on its own) until the queue, pending windows included, is back under the 50 % of step 2: a topic that is not needed for that keeps its frames and its window, and gets no `backpressure` snapshot (#4833). When all of them together do not take the queue under that line, every one is dropped, and step 3 decides. Over the `bars` share alone, every `bars` topic that holds state is dropped ("`bars.*` share" below). Every throttled topic can be dropped this way, the append-only `trades` and `liquidations` included; a dropped topic recovers through its snapshot (step 2), never by a replay of what was dropped. `orders` and `executions` (never throttled), control frames (`sub_ok`, `err`, `pong`, ...) and `system` frames are never dropped. A paused subscription (§5.4) is shed without the mark: its queued frames and throttle window are discarded, no `backpressure` snapshot is sent for it, and the `reconfigure` snapshot that its resume answers with recovers it.
2. Send `snap` with `reason: "backpressure"` for each such topic once the queue drains below 50 %. Snapshots are queued one at a time, each only while the queue, earlier snapshots included, is still below 50 %.
3. Send `bye` with `slow_consumer` and close `4429` when either:
   - the queue is still over budget after the drop, because what remains cannot be dropped: `orders` or `executions`, or a backlog of control or `system` frames (S6); or
   - three drops in a row each remove a subscription's `backpressure` snapshot before it was sent: the client drains too slowly for that topic to recover (a snapshot larger than the budget never could). The count is per subscription; a run ends, and the count starts again, when that snapshot is sent or its frames go for another reason (the subscription is paused, re-pended by another path, or ended).
4. Record `cv_ws_overflow_total{reason}`, where `reason` is `drop` (step 1), `drop_share` (step 1 for the `bars` topics alone, over their share: "`bars.*` share" below), `unmergeable` (step 1 for a topic whose update breaks its merge rule, such as one to a footprint bar confirmed earlier in its window: a producer bug, counted apart from `drop`, #3297), `resnapshot` (step 2), `close_budget` / `close_redrop` (the two step-3 triggers), `close_flush_deadline` (not a ladder step: a close of any reason whose 2 s flush expired, counted in addition to its step 3 value when step 3 fired; see "Closing under the budget"), or `withdrawn` (not a ladder step either: one per queued frame dropped because a change withdrew a grant or a permission, §9.5), and, if step 3 fires, write a `warning` audit entry: the connection's close audit, `ws.connection.closed` with reason `slow_consumer` (#2486), not a second action. The trigger is in both records: the metric's `close_budget` or `close_redrop`, and the row's `after_state.trigger` (`budget` or `redrop`); like every close audit, the row is best effort, bounded at 2 s (§4.3).

A client that is closed as a slow consumer should reconnect with backoff and _reduce its subscription set_ — the `bye` payload names the topics that were most expensive (up to five, by queued plus pending bytes when the overflow began, largest first; empty when no topic held any):

```jsonc
{
  "t": "bye",
  "ts": 1789133300000,
  "p": {
    "code": 4429,
    "reason": "slow_consumer",
    "message": "Client is not draining its outbound queue.",
    "retry_after_ms": 3000,
    "reconnect": true,
    "hint": {
      "most_expensive_topics": [
        "heatmap.BTCUSDT",
        "book.BTCUSDT.500",
        "footprint.BTCUSDT.tick.1000",
      ],
    },
  },
}
```

**Snapshot size while the client drains (#2552).** Step 2 queues a `backpressure` snapshot as soon as the queue is below 50 %, so a snapshot queued while the client is still draining has only the rest of the budget: as little as about half of it (4 MiB or 1 000 frames). A larger one is dropped again by the next over-budget check and queued again at a later drain; it is delivered once the client has drained enough for it to fit, and a snapshot that never fits ends in the step-3 close.

**`bars.*` share (SR-E12-07).** The queued `d` and `snap` frames of `bars` topics, live and replay, may take at most 50 % of the budget: half of each limit, 4 MiB or 1 000 frames by default, whichever binds first. It is a share, not a lane: `bars` frames keep their order on the normal lane, the other families may still use the whole budget, and a throttle window's pending state is not counted. When a check finds the share exceeded and the budget not, step 1 runs for `bars` alone: every `bars` subscription that holds queued frames or window state is dropped and marked, and the queued frames of a `bars` topic that is paused, awaits another snapshot or is no longer subscribed go too. No frame of another family is dropped, so `book` and `trades` keep their `s` and get no `snap`. Each `bars` topic so dropped counts as `drop_share` (step 4). In step 2 a `bars` snapshot waits while the queued `bars` frames hold half of the share or more, without holding back the snapshots queued after it, and the three-redrop close of step 3 applies to it as to any other. So a `bars` snapshot queued while the client drains has as little as half the share, and one larger than the share never fits: it always ends in the redrop close. The largest, `history` at its bound with every field at its widest, is about 0.96 MB: within half the share at the default budget (2 MiB) and at the `Settings` floors (1 MiB). By `ITEM_MAX_BYTES` alone it could be about 2.05 MB, which still fits half the default share. A bar item wider than about 1 046 B would not fit half the floors' share, and a full-history snapshot could then be dropped again before it is sent; a test pins the fit. The frame limit binds as well: a kind-4 snapshot takes one frame per 2³²−1 ms (about 49.7 days) of bar span (§16.2), and the SR-E12-02 window (`bars/limits.py`) bounds the read behind a snapshot to about 400 days, so about 9 frames. A series the server keeps can hold more than its window holds, up to 1 000 bars (§6.1); at 1d, 1 000 bars take 20 frames. Both figures (about 9 and 20) are within the 500 frames of half the share at the default budget and the 64 at the floors. At 1w, 1 000 bars would take 125 frames, more than the 64 at the floors, but a 1w series is read at 57 bars and holds 1 000 only after 943 weekly closes. An attach or reconnect of many `bars` topics whose snapshots pass the share at once is handled the same way, even for a client that reads promptly: those topics are shed, and their snapshots come back as `backpressure` snaps, one at a time below half the share. A redrop close fired by a share check names only `bars` topics in its `bye.hint`. Over the budget the ladder runs as above, every family alike.

### 8.5 Client-side obligations

- **Backgrounded windows.** When the Electron window or browser tab is hidden, the client MUST `ctl` all visual topics to ≥1 000 ms. It MUST NOT unsubscribe (that would force a full re-snapshot on return).
- **Off-screen panes.** A pane scrolled out of view goes to 1 000 ms; a collapsed pane unsubscribes from its visual topics entirely.
- **Render decoupling.** The renderer runs off `requestAnimationFrame`, never off frame arrival. Feed cadence (10–200 ms upstream) and render cadence (60 fps) are independent — this is explicitly called out because coupling them is the classic cause of jank under burst (digest 06 §19).
- **Inbound rate limit.** Clients may send at most 30 frames/second and 300 frames/minute. Exceeding yields `err` `client_rate_limited`, then close `4429`. Both limits count tokens: a frame takes one, plus one per full 32 KiB of its encoded bytes and one per full 4 096 of its values (§3.6), so a frame at the 256 KiB cap takes 9 for its bytes and one at the value bound 4 for its values, whatever its size. A MessagePack frame's values are bounded before decode by twice its size (its decoder charges a container twice, and a value takes at least a byte); it also takes one token per full 512 containers, bounded by its size, as its decoder runs a step per container; and what those bounds took past the counts its decoder made is given back right after the decode; a frame that opens with `t: "pong"` and turns out to be another kind is counted by the rate as well. Every frame, of every kind, is charged as it arrives, before it is decoded (#4924), so a refused frame is never read and its `err` carries no `id`. A client that reconnects and re-subscribes its whole set (§9.2) with the widest `sub`s takes 18 tokens. From `auth_ok` on, a frame's tokens past the first (its bytes and values terms) are also drawn from one decode budget per user, shared by all of that user's sockets: 192 at once, refilled at 12 a second, an orchestrator contract decision of 2026-10-29 (#4924). Its size is twice every socket a user may hold (8) re-subscribing its whole set at once with the widest `sub`s: 2 × 8 × 4 `sub`s × 3 tokens past the first. It holds two such reconnects so that a second one within §9.2's backoff is not refused. A user's budget outlives their last socket until it has refilled to 192 (at most 16 s), an orchestrator contract decision of 2026-10-29 (#4924): a socket that authenticates within that time gets it back at its level, so closing every socket and reconnecting does not refill it. A frame it cannot cover is refused on its own socket as the rate refuses one. A frame of more than one token is also decoded only in its user's decode turn, an orchestrator contract decision of 2026-10-29 (#4924): one such frame at a time across the user's sockets, each holding the turn through its whole handling (decode and dispatch, which for a `sub` can span several loop turns) and released after it. The weight taken before decode decides which frames take the turn: on MessagePack that bound is drawn from the frame's size, so every MessagePack frame of 512 bytes or more takes it, and briefly draws on the user's budget, refunded after decode. On JSON only a frame that really weighs more than one token does. A socket waits for the turn, first come first served, and is never refused for it, so it waits for at most one such frame from each of the user's other sockets. Frames of one token, and every frame before `auth_ok`, draw on their socket's rate only. Before `auth_ok` a `pong` counts like any other frame. From `auth_ok` on, each `pong` (a frame whose first member is `t: "pong"`, as for the size bound below) first takes from its own per-connection budget, 4 a second and at most 8 at once, which the rate does not count: about twice the `ping`s the server sends (the RTT probe's one per classification, every 500 ms at the `CV_WS_CLASSIFY_INTERVAL_MS` floor, §8.6, and the idle heartbeat's, §9.1), so a client that answers every server `ping` never exhausts it. A `pong` past the budget counts like any other frame.
- **`pong` size.** A client `pong` carries `t`, the echoed `id` of the server `ping` it answers (§9.1) and, optionally, the heartbeat `p` (§13.6), so any `pong` that answers a server `ping` is well under 256 bytes. From `auth_ok` on, a `pong` larger than 256 bytes closes the connection with `bye` `protocol_violation` and `1002` (§4.4). For this bound, the server may count a frame whose first member is `t: "pong"` as a `pong` even if the rest of it would not parse.
- **Rebuild budget (§7.5).** The client coalesces identity `ctl` changes (the 400 ms debounce of §6.1.1) and treats a refused `ctl` or `sub` entry as not applied, keeping the last `effective` options (C4). It backs off a few seconds before it retries and never retries in a loop: the back-off is kept for each stream (`ch` and `rs`) and holds every `ctl` of it, a throttle change too, for 5 s, then twice as long after each further refusal, up to 60 s; the stream's twin (the same `ch`, another `rs`) is not held; when it is over the client asks for what is wanted then, not for the refused `ctl`. With no draws for 60 s, a connection's limits are empty; a user's empties once none of its connections has drawn for 60 s.

### 8.6 As built (E17-T03, #412)

This is the one outbound path (#2409 removed `CV_WS_BACKPRESSURE_ENABLED` on 2026-10-30; §8.4 Rollout). D1 to D17 are the orchestrator's rulings on #412, and D18 on its follow-up #3268.

- **One encode, two lanes (D1, D13).** From `accept`, each frame is encoded once, at push, in the negotiated subprotocol and counted at that wire length; both encoders refuse a NaN or an infinity (§10.1). A frame over 4 MiB is logged and sent, never refused (#2818). Data frames are keyed by subscription, `(ch, rs)`, so a drop of a live subscription never touches the replay one of the same `ch`; `bye.hint` names topics, counting the two together. It ranks them by queued plus pending bytes at an overflow's first check over each limit, before its drop: every topic but `system` over the budget, `orders` and `executions` included (with none, the share's ranking), and the `bars` topics over their share. It keeps each ranking until a check or a `drain` finds no subscription that is neither ended, paused nor parked awaiting its `backpressure` snapshot and none of those snapshots queued unsent: every check tests this before its limits, and a check that does not close leaves both limits met, so a later overflow ranks afresh (#3365). Until the first `auth_ok` no topic can be dropped, so an overflow is step 3 at once, with an empty hint.
- **Closes (D3, D15).** A close takes a slot outside both lanes, never counted, which holds its `bye` and close marker: the place where §8.4 enqueues the `bye`, sent after what the close keeps of the priority lane (nothing, for a `slow_consumer` or identity-ending close). The first close wins: a later identity-ending close only clears the priority lane too, and the 2 s deadline, on the event loop's clock, stays the first close's; an expiry counts once per connection. The token-expiry and `heartbeat_timeout` closes are queued by a timer the connection owns, at their deadline (#3100), so their 2 s starts then even while the writer is parked in a send. A server fault's `bye` and `1011` get what is left of a close's deadline, or a fresh 2 s when no close is under way. The registry's eviction sends step 3's `bye` (`retry_after_ms` 3 000, the generic message) with no `hint`.
- **Invalidation (D1, D2).** The drop of "Lanes" runs once per operation, before its reply or `revoked` is queued, for every subscription the operation made stale: an `unsub` (the one subscription each of its entries ends, §5.3), a revocation, a refused upstream subscribe, the release at a close, a `ctl` that re-snapshots, and a permission change (the dropped and the narrowed together). It takes their normal-lane frames and windows; a permission change has already dropped every queued frame of those, from both lanes, before it (the purge of §9.5, #415); a `backpressure` mark stays, and `drain` deletes it unsent once the subscription has ended. A narrowed subscription is re-pended `reconfigure` after that drop unless another reason is pending or it is paused: a paused one takes no `snap` and no `s`, and its resume answers with that `reconfigure` snap, built under the narrowed scope. Once the change's frames are queued only what it re-pended is snapshotted. A build that raises there is contained (§10.1); only a failure that escapes that containment evicts the socket, like a stalled send, and the fan-out goes on.
- **Steps 1 and 2 (D14, D16, D17).** Step 1 drops every throttled topic that holds queued normal-lane frames or window state when the check runs, not only the one that went over; the frames of a topic that is paused, awaits another snapshot or is no longer subscribed go too, uncounted. A check runs after every push but a non-final `snap` chunk and after every paced update, so the budget can be exceeded by one chunk set while it is queued: the check after its last chunk drops the set whole or closes, in the same synchronous turn. `drain` is the only sender of `backpressure` snapshots (the hub has no trigger for them, D14). It runs in the writer's turn, before each send and when a drop wakes it, never inside a push, and queues one snapshot per call. A snapshot that does not queue (its source not ready, a build that raises, or a chunk that re-marks it: §10.1) is parked, then retried when its source rebuilds or by a coarse timer, once per `CV_WS_CLASSIFY_INTERVAL_MS`, whose pass tries the parked snapshots in turn and ends at the first that does not queue; a failed one goes behind the others. A topic paused after its mark gets no snapshot while paused, and its resume is answered by exactly one, labelled `backpressure` (the mark it kept).
- **Pacing (D7, D12).** The hub's deltas go through the connection's pacer: `orders` and `executions` frame by frame, never throttled or coalesced, and every other family in its window, which the writer's turn closes on time (its idle wait is cut to the next close, and a window armed to close sooner wakes it). The first update after a quiet window leaves at once (the leading edge, kept: D12; except `trade_groups` behind an open `positions` window, D18), so the one frame with `coalesced_count` 500 of #412's scenario "Coalescing is lossless in state" holds on a warm window, and on a cold lane the same 500 updates leave as 1 and 499. A paced `d`'s fan-out span (budget #6) starts at its release from the window and includes its time in the outbound queue (D7). A window carries its last update's `meta`, and a `machines` window keeps one payload, replaced whole, whatever `coalesce` says. A window is bounded (4 096 merge keys, 20 000 appended items, 256 whole frames, 8 MiB estimated) and counts against the budget before any push; past a bound, or at an update its merge cannot represent (`unmergeable`), its topic drops to a `backpressure` snapshot. A window open at a pause is discarded unsent when it closes. Once a close is queued no update is taken, so an `orders` flood stops at the 2 000 frames of the budget and the update that ended it. A subscription that has ended is refused every `d` and `snap`, whatever still holds it.
- **Order between windows (§16.1 S5, D18).** Per connection (§12.2), a `trade_groups` window never closes before a `positions` window that was open when one of its updates arrived (one whose close has passed is open until it leaves), whether its own lane is cold (no leading edge then), its `throttle_ms` shorter or its last emit earlier; a class change re-times the two in causal order. Windows that close together leave `positions` first, in the same writer's turn. `positions`, `orders` and `executions` are never delayed, and nothing leaves before its own `throttle_ms` (§8.1). A `trade_groups` frame waits for the `positions` window open when its update arrived: at most one window after the writer's next turn, plus one more for each `trade_groups` update that lands in a new `positions` window while that turn runs late. The window is the `positions` subscription's effective `throttle_ms` × the class multiplier (100 ms by default; a client that slows `positions`, for example to 1 000 ms for an off-screen pane, §8.5, slows `trade_groups` with it). A held window counts against the budget and the window's 256-frame bound, and is shed like any other: a held window refused at that bound counts in `cv_ws_overflow_total{reason="drop"}` and re-snapshots the topic, though the client is not slow. Live deltas only: a topic that is paused, shed at step 1 or awaiting its `snap` recovers through that `snap` and keeps no causal place.
- **Coalesced frames (#3268).** A merged window carries `coalesced: true` and its `coalesced_count` (§8.2) on every family whose payload declares them: `book`, `bars` and `footprint`, `trades` (E22-T02, #654), and `heatmap`, `indicators`, `metrics`, `ticker`, `positions` and `wallet`, which set them only above a count of 1. The count sums its updates' own counts, each at least 1, so a producer's `coalesced_count` holds through a window. A `trades` window appends, so it always carries `coalesced_count` ≥ 1, the real number of source batches it appended, whether or not it merged (§14.2; #654's publisher sets it); the "only above a count of 1" rule is for the six families that follow it. A `liquidations` batch, whose §14.9 declares neither field, discloses no count. Against the §8.4 budget a `trades` or `liquidations` window counts 1: it is one frame, however many batches it appended. #571's conflation series (`cv_ws_conflated_total`, `cv_ws_coalesced_updates`) count the pacer's own merges, the updates a window merged, never a producer's carried count. A `machines` window discloses nothing: §15.10 declares neither field. A merging heatmap window starts from the snapshot before it, whatever its reason or encoding: no column of a bucket that snapshot sent complete is sent again (within the 2 000-bucket memory, as a window's own), and an update that only repeats what it sent is discarded. While `coalesce: false` is honoured, a heatmap frame leaves whole but for the same rule, applied as it is queued and again as it leaves: its columns of a bucket already sent complete (by the snapshot or an earlier window, within that memory, or by an earlier frame of its own window or an earlier column of its own frame) are dropped, whether they repeat that column or differ from it. A frame that lost columns leaves structured, its part dropped, as a merged window does; one left with no column is not sent, even when a root field of it changed, where a merging window sends that field with `columns: []` (#3423). Two of these rules are exceptions to this section's scope: those six families disclose a producer's count above 1 (none passes one today), and a paced family's update carries its structured body, a CVWB part only beside it, so a publish without one is refused before the fan-out, and an account event (`publish_private`) before any of its frames.
- **Body kinds (#3353).** On a binary subscription a merged window keeps its family's body kind when every update in it came with a part of that kind: `book` as one kind-2 delta and `trades` as one kind-3 batch, at the scales those parts share, and `bars` through the kind-4 encoder of an unmerged `d`, at scales that hold every bar (§3.4). A `bars` window leaves structured only by §3.4's trigger, or for an item kind 4 cannot read (a producer bug; `BarsPublisher` never sends one), never refused; when its bars span more than one frame (§3.6) it leaves as several kind-4 `d` frames, each flagged `coalesced`, the first carrying the window's counts and the rest 1, so Σ(`coalesced_count` − 1) stays the window's N − 1 and #571's series count the window once, on that frame. A window with an update that came without a part leaves structured, as that update would. So does a `book` or `trades` window that one frame cannot hold (parts at other scales, levels past their fields, or prints more than 2³²−1 ms apart), outside §3.2's exception: no live window reaches it, though a replay across a recording gap that long can. A `trades` window leaves structured as well when it holds a cluster of more than one print, when it carries `dropped` prints, or when the symbol's effective big-trade threshold or its over-flagging cap state changed since the subscription's last frame, since kind 3 has no field for `cluster_size`, `dropped`, `big_trade_threshold` or the cap fields (§3.4; E22-T02, #654; E22-S02, #715). That is how a binary subscription gets them: no new body kind, field or `format_version`. `footprint` windows stay structured until its producer adds a merged-window encoder (a `_BODY_KINDS` entry and an `_encoded` arm; #593). A `heatmap` window stays structured until its producer's encoder lands (#605, the same two parts); a binary one then leaves as consecutive kind-6 `d` frames, one per column (§3.6), each flagged `coalesced`, the first carrying the window's counts and the rest 1, as a `bars` window's frames do, unless a column carries `samples` or a non-zero off-window total (§14.5 defines both): kind 6 has no field for them (§3.4, `estimated` bit0 only), so that window leaves structured with the `columns` array of §14.5, as a `trades` window with a cluster does (BQ-8; no new body kind, field or `format_version`). A structured subscription's window is built from bodies alone.
- **Classification (D10).** The writer's turn classifies every `CV_WS_CLASSIFY_INTERVAL_MS`, 1 000 ms by default (500 to 10 000, #3045), where E17-T03's plan said every 2 s: first one interval after the first `auth_ok` (a re-`auth` does not restart it), then on a fixed grid (a late turn takes one, not the ones it missed), before the turn closes due windows. The depth counts the windows' pending state, and one that is not finite reads as a full queue. `overflowing` paces as `saturated` (×4, `heatmap` and `profile` at most one frame a second, coalescing forced) and is announced like any class; the ladder still runs on every push. A notice goes out through §15.9's view after a budget check (a principal with no role is classified but gets none); one that takes the queue over budget closes `slow_consumer`, and nothing follows it. `coalesce: false` holds only while `healthy`, and `applied.forced_coalesce` says when the server merges anyway; no topic is flagged.
- **`bars.*` share (SR-E12-07, #399).** The queue counts its `bars` frames apart, in bytes and frames, as they are queued, sent and dropped: one family test per droppable frame and two integer additions per `bars` frame, with no container, closure or dict operation. The share's limits are fixed when the queue is built, half of each limit rounded down (2 MiB and 128 frames at the `Settings` floors), so the check after each push and paced update stays O(1) while neither the budget nor the share is exceeded. `drain` passes over a held `bars` entry to the next one. Only queued frames count: a `bars` window merges per `(generation, index)` and leaves at its close, so it does not grow with a slow reader.
- **RTT probe (§9.1).** Right after a classification the server queues a `ping` on the priority lane if no probe is outstanding and half an interval has passed since the last one, so a tick that runs early still probes. Its `id` is `s-rtt-<n>-<token>`, a counter and a fresh 48-bit CSPRNG token per probe, so no id follows from an earlier one and a predicted id matches nothing. The RTT runs from the probe's queueing to the `pong`'s receipt, floored at 0, so a probe waiting behind a send in progress counts that wait. #412's scenario "Degradation is announced" reads "within 2 seconds" as "at the first classification after the probe's age passes 500 ms" (D12); at the 1 s default the worst phase announces a rise 1.999 s after it. A client that does not answer server `ping`s reads `saturated` from its second classification on (C6; the web client's `pong` is #413).
- **Heartbeat.** The idle `ping` of §9.1 is unchanged, but while the probe runs the outbound traffic never idles for 20 s, so it does not fire; liveness rests on `heartbeat_timeout` (45 s with no inbound traffic).
- **Failures (D9).** An update or a window that raises is contained to its subscription: a throttled topic drops to its `backpressure` snapshot and counts as a malformed update, and `orders` or `executions` close the connection `internal_error`; a log line that raises skips neither. A snapshot whose build raises, flushed or re-snapshotted by the hub (§7.4), is contained the same way, uncounted (§10.1). For a throttled topic, an update or window that raises, a snapshot that fails and a frame the encoder refuses log at most one line per family per `CV_WS_CLASSIFY_INTERVAL_MS`, with a `suppressed` count; an update the window refuses as malformed logs each time (#3286). `cv_ws_malformed_updates_total{topic}` keeps the exact count. An update that breaks its merge rule (`unmergeable`) is a producer bug too, counted apart under its own reason and logged each time, as a malformed one is: footprint bars merge by `(generation, index)`, so updates to bars that share an open time merge, each into its own bar, and only an update to a bar already confirmed in its window takes that path (#3297). `cv_ws_snapshot_bytes` and `cv_ws_resync_total` still count a snapshot one of whose chunks was refused.
- **Defaults and series (D6).** The batched `ticker` defaults to 250 ms (§6.1, the #2823 ruling), where E17-T03's plan said 500 ms. #412 emits `cv_ws_overflow_total{reason}` and `cv_ws_malformed_updates_total{topic}`; the class, queue, RTT, conflated and coalesced series that the ticket and ruling D6 name are #571's, per process, not per connection. A slow-consumer close counts in `cv_ws_closes_total{reason}`, and its audit is the `ws.connection.closed` row (§4.3).
- **Rollout record.** The flag went on by default with #4883 (2026-10-29) once #410's chaos scenarios 2 and 3 had passed (scenario 2 records the D8 evidence: the accounting asserted at every budget check, and the tracemalloc peak with its ratio to the accounted bytes), E17-Q03's load run was recorded (#568; profile B's full-rate pass is a GA-host item, the R1 note on #571), #571's gauges had landed with the overhead re-measured, and #413 (the web client's `pong`, C6) had closed; #2409 removed it on 2026-10-30.

---

## 9. Heartbeats, timeouts, reconnection and RBAC revocation

### 9.1 Heartbeats

- The **client** sends `ping` every `welcome.heartbeat.interval_ms` (15 s default). The server replies `pong` echoing `id` and including its own clock.
- The **server** also sends unsolicited `ping` when it has sent nothing for 20 s; the client MUST reply `pong` within 10 s (size and budget after `auth_ok`: §8.5).
- The **server** also sends `ping` every `CV_WS_CLASSIFY_INTERVAL_MS` (1 s) as the RTT probe for adaptive throttling (§8.3); the client replies `pong` echoing `id`, as for any server ping.
- Either side seeing no traffic at all for `heartbeat.timeout_ms` (45 s) closes the connection.

```jsonc
{ "t": "ping", "id": "c-hb-118", "ts": 1789133400000, "p": { "client_ms": 1789133400000 } }
{ "t": "pong", "id": "c-hb-118", "ts": 1789133400012, "p": { "server_ms": 1789133400012, "rtt_hint_ms": 12 } }
```

WebSocket-level ping/pong control frames are _also_ enabled at the transport layer for proxy keepalive, but application-level `ping` is what drives the RTT measurement used by adaptive throttling (§8.3) — transport pings are invisible to the application in browsers.

**RTT probe (#2552).** The server keeps at most one RTT probe `ping` outstanding per connection and retires one left unanswered for 10 s (its age counts as one RTT sample, and a fresh probe follows). A `pong` whose `id` is not the outstanding probe's (unknown, already answered or retired) is ignored at the cost of one comparison; it creates no state.

### 9.2 Reconnection

Client reconnect policy is mandated (it is a contract-test assertion, not a suggestion):

| Attempt | Delay  | Jitter  |
| ------- | ------ | ------- |
| 1       | 500 ms | ±250 ms |
| 2       | 1 s    | ±500 ms |
| 3       | 2 s    | ±1 s    |
| 4       | 5 s    | ±2 s    |
| 5       | 10 s   | ±5 s    |
| 6+      | 30 s   | ±10 s   |

- Full jitter is mandatory — a deterministic backoff turns a server restart into a synchronised thundering herd from every open pane.
- On close codes `1002`, `4400`, `4403` the client does **not** auto-reconnect; it surfaces an error, because retrying a protocol or authorisation fault is pure load.
- On `4401` the client refreshes its token over REST **first**, then reconnects, unless the `bye` says `reconnect: false` (`session_revoked`, §4.3): the session is over, and the client does not refresh or reconnect with it (§4.4).
- The client shows a connection-state chip (`live` / `reconnecting` / `degraded` / `offline`) at all times; charts render last-known state greyed with a staleness age.

### 9.3 Resubscription after reconnect

There is **no session resumption** in v1. A new connection starts from `hello` and re-subscribes from scratch; every topic re-snapshots. Rationale: resumption requires the server to buffer per-topic history against a possibly-never-returning client, which contradicts the bounded-memory principle (arch P6). The cost is bounded — a full re-snapshot of a realistic 4-pane workspace is ~600 KiB binary — and the correctness benefit is absolute.

The client SHOULD restore subscriptions in priority order so the screen becomes useful fastest: `system` (implicit) → private (`orders`, `positions`, `executions`, `wallet`) → the focused pane's topics → other panes' topics.

### 9.4 Planned shutdown

Before a deploy or restart the server broadcasts on `system`, then closes with `1001` after a 5-second grace period:

```jsonc
{
  "t": "d",
  "ch": "system",
  "s": 91,
  "ts": 1789133500000,
  "e": "j",
  "p": {
    "kind": "shutdown_notice",
    "reason": "deploy",
    "closing_in_ms": 5000,
    "message": "Backend restarting for release 1.0.1.",
    "expected_downtime_ms": 20000,
  },
}
```

The UI uses `expected_downtime_ms` to show a countdown instead of a bare "disconnected", and — critically — **disables the order ticket** for the duration, because a restart mid-submission is exactly when a double-send would happen.

**As built (#2546).** The sequence runs when the server is asked to exit (SIGTERM, Ctrl+C), before uvicorn's own shutdown. uvicorn fails every open WebSocket with `1012` before the application's shutdown hook runs, so the planned shutdown cannot live in that hook. Order:

1. The server stops accepting connections. A client that reconnects during the grace is refused at TCP and retries with backoff, instead of connecting and then getting a bare `1012`.
2. Every authenticated connection whose principal holds a role gets the `shutdown_notice` (§15.9).
3. After the grace period, every connection gets `bye` `shutdown` with `retry_after_ms` = `expected_downtime_ms`, then close `1001`.
4. uvicorn's shutdown and the application's teardown follow.

The grace and downtime come from `CV_WS_SHUTDOWN_GRACE_MS` and `CV_WS_SHUTDOWN_EXPECTED_DOWNTIME_MS`. The grace must fit the api stop budget (`CV_API_STOP_BUDGET_S`, 30 s by default) together with the 2 s socket flush, the bounded uvicorn drain, one module's hard stop bound (its 15 s grace plus 1 s) and two 0.1 s ticks of uvicorn's, so it is at most 6.8 s at the defaults; settings refuse a larger one. That maximum is a limit, not a target: the sum then equals the budget and the other modules' normal stop time has nothing left (the 5 s default leaves 1.8 s). The lifespan's own stops before the module teardown are outside that sum. Most are short (health, the pools, the background tasks), but two can use the whole budget alone: `BarsRuntime.stop` (up to 30 s) and the metrics listener's drain (no bound); bounding them is #2878. The drain (`CV_UVICORN_DRAIN_TIMEOUT_S`, 5 s by default) may not be shorter than one close can need after `WsRuntime.stop()` stopped waiting, the 2 s flush plus the 2 s audit write, so 4 s, and settings refuse a shorter one: a close that stays within those bounds attempts its `ws.connection.closed` row (§4.3) until its own 2 s bound, and uvicorn's drain does not cut that attempt short (at the 4 s floor the margin is only uvicorn's 0.1 s settle sleep; the 5 s default leaves 1.1 s). A handler that outlives the drain is still cancelled, and its row can be lost; waiting for such tails is #2827, which adds a 2 s term to the sum. Three cases still close with uvicorn's own `1012`, and no `bye`:

- the development reloader (`--reload`), which runs a plain uvicorn server;
- a forced exit: a second Ctrl+C (SIGINT), before or during the grace, cuts the planned shutdown short and uvicorn then skips the application's teardown. A cut-short shutdown logs the warning `planned ws shutdown cut short` (reason `force_exit`, lifespan teardown skipped, and `started` for whether the planned shutdown had begun);
- a failed planned shutdown: it logs `planned ws shutdown failed` with its traceback, and uvicorn's shutdown and the application's teardown still run.

A client treats `1012` like `1001`: it reconnects with backoff (§4.4). In the last two cases the server has marked itself as shutting down, so the close audit row (§4.3) says `shutdown`, except that a send that fails after the host closed the socket can make it say `client_closed` (§4.3); under `--reload` it says `client_closed`. The start of the planned shutdown logs `open_connections` and `notified_connections`: the open connections, and the authenticated ones among them, which are offered the `shutdown_notice` (step 2: a connection whose principal holds no role gets none).

### 9.5 Mid-connection authorisation changes

Authorisation is re-evaluated on every change to the user's roles, permissions or account grants, and on kill-switch transitions. Affected subscriptions are ended with `revoked` (except a scope narrowing that keeps some accounts, which continues in place, below) — never silently emptied, which would look like a flat book or a closed position.

**A role change ends the user's sessions (SR-013, #2101).** A change to a user's role set (`setUserRoles`, or `updateUser` with `roles`) first revokes every live session of the user (`22-api-openapi.yaml`, `setUserRoles`, "Sessions"). Each socket on one of those sessions, or on an older session of its rotation family that has not re-`auth`ed yet, gets `bye` `session_revoked` and closes `4401`, as every published revocation does (§4.3). So the user's own sockets never take a role change in place: the user signs in again and authenticates under the new roles. The re-evaluation below still runs after the revocation, for the sockets that view the user from another user's session (§9.6). A change to account grants revokes no session (SR-013 lists role changes): it is applied in place, as below.

Before any `revoked` frames, the server sends one `permission_change` frame carrying the connection's re-resolved identity, so the client can refresh its permission-gated UI without a reconnect. It is sent on registry-driven re-evaluations (role, permission and grant changes, and kill-switch transitions, applied through `ConnectionRegistry`), even when no subscription is affected. The in-place re-`auth` path (§4.3) does not send it: it answers with `auth_ok` and forwards only the `revoked` frames. The payload is the identity subset of `auth_ok` (`user_id`, `roles`, `permissions`, `account_scope`), so it carries no `session_id`, `token_expires_at_ms`, `kill_switch`, `username` or `allowed_environments`; the session itself is unchanged. `account_scope` is built as in `auth_ok`: for an **owner** it is `[]`, meaning **all** accounts (an owner holds no per-account grants), while for a manager or viewer it lists the grants that currently permit access (§4.3), so `[]` there means none. Schema: §13.4.

```jsonc
{
  "t": "permission_change",
  "ts": 1789133600000,
  "p": {
    "user_id": "9f1c2b4e-0a1d-4f2b-9e3a-11c0ffee0001",
    "roles": ["manager"],
    "permissions": ["marketdata:read", "orders:read"],
    "account_scope": ["a1000000-0000-4000-8000-000000000001"],
  },
}
```

Then one `revoked` frame per affected subscription:

```jsonc
{
  "t": "revoked",
  "ch": "positions",
  "ts": 1789133600000,
  "p": {
    "reason": "account_scope_changed",
    "message": "Access to account a1000000-…-0002 was withdrawn.",
    "removed_accounts": ["a1000000-0000-4000-8000-000000000002"],
    "resubscribe_allowed": true,
    "sub_id": "s_02",
  },
}
```

`reason` ∈ `permission_revoked` | `account_scope_changed` | `user_disabled` | `session_revoked` | `key_revoked` | `account_disabled` | `replay_session_ended` | `resync_rate_limited` | `topic_removed`.

Each `revoked` names the subscription it concerns (#3218): `p.sub_id` always, and the envelope `rs` when it is a replay subscription (§11). So a `replay_session_ended` never reads as the end of a live twin, and a narrowing that continues a subscription names the one it continues. Its `ws.subscription.revoked` row names it the same way, in `after_state` beside `removed_accounts`: `sub_id`, and `rs` on replay, with the socket's `connection_id`; its session is in the row's `session_id` column, as in the close row (#415). The revocations an in-place re-`auth` applies write their rows too, once its `auth_ok` and `revoked` frames are queued (#415). They name the session the accepted `auth` puts the socket on (after a refresh rotation, its successor session, §4.1), so the rows of that narrowing, every later `ws.subscribe.denied`, `ws.subscription.revoked` and `ws.rebuild.refused` row and the close row name the new session; rows written before it keep the earlier one (#415).

If the user is disabled entirely, the server sends `bye` with `4403` and closes. A live session of a disabled (or deleted) user that no disable revoked (#2911) is revoked as `user_disabled` the first time a request authenticates it, idle-locked or not: a REST request that authenticates the session by its access token (or, on an operation allowed while idle-locked, by its `cv_refresh` cookie), a `POST /auth/refresh` that presents its refresh token, which is refused all the same (#3331), or a socket `auth`. `POST /auth/logout` is the exception: it identifies the session without that check and ends it as a logout. The revocation is published, so the REST request answers 401 and every socket already running on that session ends with `bye` `user_disabled` and `4403`. The socket whose first `auth` presented the token is not registered yet: it gets `err` `auth_failed` like any refused `auth` (§4.3), not `bye` `user_disabled`. If only a scope narrowed, other subscriptions continue untouched and `resubscribe_allowed: true` invites the client to re-subscribe with the reduced set. The invitation is optional: that `revoked` does not end the subscription, which continues with the kept accounts. The next data frame on that `ch` is the `reconfigure` `snap` described next, which the client applies as a new baseline (§7.1, item 4); a new `sub` is needed only to change the set.

**A withdrawn grant's queued frames (#415).** A withdrawn grant's queued frames are dropped; `permission_change` follows. A permission that a role change removes is withdrawn the same way, through the same path: one rule at the sending boundary (C-12.4). When a change revokes or narrows a subscription (its grant is removed or frozen, the topic's permission is removed, or both at once), every `d` and `snap` of it still queued is dropped before any frame that announces the change (`permission_change`, `revoked`, or `auth_ok` after an in-place re-`auth`) is queued, from both lanes (§8.4), the priority lane's `orders` and `executions` included. A frame is never split, so a narrowed subscription's queued frames all go, those of the accounts it keeps too. The frames of every other subscription and of `system` keep their place and order, and a frame whose send has begun completes. `cv_ws_overflow_total{reason="withdrawn"}` counts each frame dropped (§8.4 step 4). A socket that the change evicts (§8.6) closes `slow_consumer` with nothing queued ahead of its `bye` (the step 3 `bye`); one whose close is already under way keeps that close (the first wins), sealed, and counts no second. No frame changes shape, and the change is audited by its `ws.subscription.revoked` rows, as before.

**A revoked key or a disabled account (E27-S04).** `reason` `key_revoked` (the account's last signable key revoked) and `account_disabled` (the account disabled) end the account's subscriptions on every account-scoped topic: `orders`, `positions`, `executions`, `wallet`, `trade_groups` and `rules`. The account's `machines.{order|leg|algo|risk_lockout}.state` and `machines.reconciliation:{account_id}.state` subscriptions end with the same reason as these §6.2 families (§6.4), being that account's alone, with `resubscribe_allowed: false`, implemented with B4; a `machines.trade_group:{group_id}.state` subscription spans accounts and, like the `trade_groups` family, continues while any leg's account stays in scope, ending only when none does (for non-Owners W6 and W8 govern). Per case, as §7 says (`resubscribe_allowed` is `true` only when a scope narrowed and some accounts were kept): a subscription left with no accounts ends with `resubscribe_allowed: false`; a subscription that names other accounts too narrows instead (`removed_accounts` the revoked or disabled account), keeps its other accounts and carries `resubscribe_allowed: true`. `permission_change` is sent first, then the narrowing, as above. A new `sub` naming the removed account is refused for it with `account_scope_denied` (§6.2: the account is narrowed away when the `sub` names an account in scope beside it) until the key is replaced (`key_revoked`: a new key makes the account signable again) or the account re-enabled (`account_disabled`).

**Narrowed subscriptions (E17-T03).** A subscription that kept some accounts is not left holding what it received under the old scope. The narrowing also drops the subscription's pending updates (§8.1) before any frame that announces it is queued. Then the server re-pends the subscription for a `snap` with `reason: "reconfigure"` (§5.4: unless another reason is already pending; §7.7: no `d` is sent until that `snap`); the `snap` is built under the new scope, carries only the kept accounts and replaces everything the client holds for that topic. So no row of a removed account reaches the client once the change is made, ahead of the frame that announces it or after it. A subscription dropped outright loses its pending updates the same way.

### 9.6 View-as sessions (read-only, #3085)

An Owner can view the app as another user, read-only (`22-api-openapi.yaml`, "View-as session"; SCR-124). The view-as context belongs to one session: every socket authenticated on that session follows it, and sockets on the viewer's other sessions are unaffected. The gateway enforces these rules synchronously from the session's server-side state, as REST does (C-2.21).

- **Scope.** While the context is live, the session's `auth_ok` (§4.3) carries its own `user_id` and `session_id` and the target's `roles`, `permissions` and `account_scope`. `account_scope` is built for the target as §4.3 builds it for a Manager or Viewer; a target is never an Owner. Every `sub` is authorised against that scope by §6.3 and §6.4 exactly as if the target had sent it: topics and entities scoped to the subscriber's own data (`alerts`, and the user-scoped kinds `alert`, `replay` and `session` of §6.4) resolve to the target, and `system` content is filtered by the target's role and, for an `account_notice`, cut to the target's `account_scope` (§15.9). Nothing the viewer may see and the target may not is delivered. View-as is the one audited exception to §6.4's rule that a user-scoped kind stays self-scoped for every role: only for the life of a context, and only on its session, the target's own entities are the subscriber's. A change to the target's roles or grants re-evaluates the session's sockets as §9.5 re-evaluates the target's own.
- **Action frames.** `cv.v1` has no action frame. Every client frame type of §3.1 (`hello`, `auth`, `ping`, `pong`, `sub`, `unsub`, `ctl`, `resync`) reads or tunes the connection; orders and every other change go over REST (§1.2), where a viewing session is read-only. A client frame type added later that changes server-side state is an action frame unless the change that adds it lists it here as a read frame. While the session holds a context, the server answers every action frame with `err` `view_as_read_only` (§10.2) carrying the frame's `id`, keeps the socket open, changes nothing, and writes one `admin.view_as_refused` record whose object is the frame type, never its payload, within the viewer's refusal record budget (`22-api-openapi.yaml`, "View-as session"). If that record is due and cannot be written, the `err` is sent anyway. A frame type this document does not define stays a protocol violation (§4.3).
- **Start and end.** Starting a context, or ending a live one with `DELETE /auth/session/view-as`, replaces the socket's scope, and §9.5 only narrows a scope in place, so neither is applied in place. The server drops every frame still queued for each socket authenticated on the session, sends `bye` `view_as_changed` with `reconnect: true` and closes `4401`, as a revocation does (§4.3). The client reconnects (§9.2), re-reads `GET /auth/session/view-as` and authenticates again. The new `auth_ok` and every subscription are evaluated afresh in the new scope (§9.3), so no subscription, sequence number or queued frame from one scope reaches the client in the other.
- **Server-side end.** When the server ends the context (at `expires_at`, or when the viewer or the target stops being eligible), the sockets end the same way, but with `bye` `view_as_expired` (`reconnect: false`) and close `4403`, so the client does not reconnect on its own (§9.2). A disabled viewer is the exception: the disable revokes the viewer's sessions, and §9.5 ends every socket of a disabled user with `bye` `user_disabled` and close `4403`. The viewer's viewing sockets, which the registry holds under their target and finds by their viewer, end that way too, counted in `cv_ws_revoked_total{reason="user_disabled"}` as the user's own sockets are, and not with `view_as_expired`. A disabled target is the other case: its viewers' sockets end `view_as_expired` and are not counted there, since they are not the disabled user's own. While the context is held, an `auth` or re-`auth` on the session is refused with that `bye` and close (§4.3). The client clears the context over REST (`DELETE /auth/session/view-as`), then connects again.
- **In-place re-`auth`.** A refresh rotation carries the context to the successor session, so a re-`auth` with the successor's token keeps the socket and its scope (§4.1). A re-`auth` whose session's view-as state differs from the socket's (it holds no context, or another one) gets `bye` `view_as_changed` and close `4401` instead of `auth_ok`.
- **Audit.** Every record the gateway writes for a socket of the session (`ws.subscribe.denied`, `ws.connection.closed`, `admin.view_as_refused`) names the viewer and the viewer's session as the actor, never the target.

---

## 10. Error frames and the error-code catalogue

### 10.1 Error frame shape

Errors mirror the REST problem model (`22-api-openapi.yaml` §C2) so the same client-side error-mapping table serves both surfaces.

```jsonc
{
  "t": "err",
  "id": "c-0010",
  "ch": "footprint.BTCUSDT.time.5",
  "ts": 1789133700000,
  "p": {
    "code": "invalid_options",
    "message": "min_stack must be between 2 and 10.",
    "retryable": false,
    "field": "min_stack",
    "request_id": "urn:cv:req:0193f2bd-4411-7c02-9911-aa22bb33cc44",
    "close": false,
  },
}
```

- `id` present → the error answers a specific client request.
- `ch` present → the error is scoped to one topic; other topics are unaffected.
- Neither present → connection-level error.
- `close: true` → a `bye` and close frame follow immediately.

**Outbound encode or emit failure (E17-T03).** A frame the server cannot encode, or whose emission raises (a non-finite number, say), is a server fault; a frame that only meets a full queue is not, that is the §8.4 ladder. What follows depends on the frame (§8.4 lanes):

- A **droppable** frame (a `d` or `snap` of a throttled topic): its topic drops to a `backpressure` re-snapshot (§8.4 steps 1 and 2) and the failure counts as a malformed update (`cv_ws_malformed_updates_total`); the connection stays open. A snapshot that itself cannot be built or encoded is parked and retried on the drain cadence (a coarse timer, or when its source rebuilds), never once per send or in a hot loop.
- A **non-droppable** frame (`orders`, `executions`, a control frame or `system`): the connection closes with `bye` `internal_error` and `1011` (§4.4). It fails closed and never drops silently, because a client that missed an order transition or a `revoked` would act on a false state. The close is audited (`ws.connection.closed`, reason `internal_error`, `warning`: §4.3) and counted (`cv_ws_closes_total{reason="internal_error"}`), and the offending frame is logged by type, topic family and error class, never its payload.

_As built (#412, #3268):_ a snapshot the server flushes (after a `sub`, a `ctl`, a narrowing or a source rebuild) whose build raises is contained to its subscription. For a throttled topic it drops to the ladder's `backpressure` snapshot, which `drain` parks and retries with the connection open, and it is not counted as a malformed update; for `orders` or `executions` the connection closes `internal_error`. So the retried `snap` says `meta.reason: "backpressure"` whatever reason the failed one was built for (`initial` or `reconfigure`; a first snapshot carries no `previous_seq`), counts in `cv_ws_resync_total{reason="backpressure"}` and logs `ws resync` at `warning`; the failure itself logs `ws snapshot failed`, by family and error class. The hub's own re-snapshot of a topic (§7.4) is contained the same way, its retry labelled `backpressure` too, so the other connections still get their `snap` (#3262).

_Removed by #2409 (2026-10-30):_ the flag-off path encoded at send, so a frame its encoder could not serialise faulted the writer, and its handler sent `bye` and `1011` with no flush deadline; it wrote a non-finite number as `NaN` or `Infinity`; and it left a raising snapshot or `d` of any family pending (#3262, #3363), with the registry's `settle` logging each failure unthrottled. None of that exists now: a frame is encoded once, at push, and the bullets and the _As built_ note above are the whole behaviour. A writer that raises for any other reason still ends the connection `internal_error`: the handler sends `bye` and `1011` under the close flush deadline (§4.4, §8.4).

### 10.2 Catalogue

**Single canonical registry.** This table is **not** an independently maintained list. It is a _rendering of a partition of the one product-wide error registry_ that lives in `22-api-openapi.yaml`:

- `x-error-codes` — codes that can appear in an HTTP `problem+json` body. Seven of them are dual-surface (marked `surface: [rest, ws]`) and appear in this table with identical slug and identical meaning: `forbidden`, `account_scope_denied`, `no_data_recorded`, `degraded_data`, `exchange_unavailable`, `internal_error`, `view_as_read_only`.
- `x-error-codes-ws` — WS-only transport/stream codes with no REST analogue as a _status_, each carrying a `rest_analogue` field pointing at the nearest REST code so the client's single error-mapping table can collapse both surfaces.

`tools/errorcodes/generate.py` emits `error_codes.py` and `errorCodes.ts` from that YAML alone, and CI gate **`error_registry_single_source`** (`22-api-openapi.yaml` §`x-contract-validation.gates`) asserts that the _Code_ column below equals the union of the two registry blocks — exactly, no extras, no omissions. Adding a code here without adding it there fails the build, and vice versa; drift between the two documents is structurally impossible rather than merely discouraged.

The `REST` column shows the REST code a client may fold this into; “=” means the very same code exists on both surfaces.

| Code                       | Scope      | `retryable` | REST                   | Meaning / client action                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| -------------------------- | ---------- | ----------- | ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `protocol_violation`       | connection | no          | —                      | Frame out of order or malformed envelope. Fix the client; closes.                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `frame_malformed`          | connection | no          | —                      | Malformed inbound frame (§3.6): invalid or over-bound JSON or MessagePack, a frame of the wrong kind for the connection's subprotocol, a binary body inconsistent with its header, or a `resync` with no `ch`, a `p` that is not an object, an unknown `reason`, or a `last_seq` that is neither an integer nor `null` (§7.7). A `resync` is answered with `err` alone, no strike. Each of the rest counts a strike; the third closes with `bye` `bad_client` and `4400` instead of another `err`. |
| `unsupported_protocol`     | connection | no          | —                      | No mutually supported subprotocol.                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `not_authenticated`        | connection | no          | `unauthenticated`      | Frame sent before `auth_ok`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `auth_failed`              | connection | no          | `unauthenticated`      | Token invalid or signature rejected. Re-login.                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `auth_timeout`             | connection | no          | —                      | No `auth` within 10 s.                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `token_expired`            | connection | yes         | `unauthenticated`      | Refresh over REST and re-`auth` (in place or on a new socket).                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `forbidden`                | any        | no          | =                      | Missing permission for the topic family.                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `account_scope_denied`     | any        | no          | =                      | None of the requested accounts are in scope.                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `view_as_read_only`        | any        | no          | =                      | Action frame on a view-as session (§9.6); `cv.v1` defines none yet. Nothing changes.                                                                                                                                                                                                                                                                                                                                                                                                               |
| `unknown_topic`            | topic      | no          | `not_found`            | Not in the catalogue, or a `bars.*` or `indicators.*` topic not served, or a `heatmap.*` topic while the byte budget is off (§6.1).                                                                                                                                                                                                                                                                                                                                                                |
| `invalid_topic_format`     | topic      | no          | `validation_failed`    | Malformed topic (bad depth, dotted `param`, unknown bar type), a depth not offered (500 while `heatmap_depth_500` is off), or bad spec (§6.1).                                                                                                                                                                                                                                                                                                                                                     |
| `unsupported_symbol`       | topic      | no          | `unsupported_category` | Not one of the exchange's USDT linear perpetuals, or unknown instrument.                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `invalid_options`          | topic      | no          | `validation_failed`    | Bad value or key; `field` names it; an unknown key gets `p` (§5.4) or `opts` (§5.1). Also a request-level refusal: a malformed `sub` or `unsub`, or a `ctl` or `resync` naming a bad `ch` or `rs`, or a `resync` naming a bad `sub_id`, gets it with no `ch`, and `field` is `p`, `topics`, `topics[i]`, `topics[i].ch`, `ch`, `rs` or `sub_id`.                                                                                                                                                   |
| `encoding_unsupported`     | topic      | no          | —                      | Binary requested on a structured-only topic.                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `subscription_limit`       | topic      | yes         | `rate_limited`         | A subscription (§3.6), bars spec or instance cap (§6.1), the deep-book cap, a heatmap spec cap or a subscription quota (§16.2) is reached. Unsubscribe one.                                                                                                                                                                                                                                                                                                                                        |
| `too_many_topics`          | request    | yes         | `rate_limited`         | More than 50 topics in one `sub`. Split the request.                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `duplicate_subscription`   | topic      | no          | `conflict`             | Already subscribed; use `ctl` to retune.                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `not_subscribed`           | topic      | no          | `not_found`            | `ctl`/`resync` naming no subscription: none on the topic or with its `rs`/`sub_id`.                                                                                                                                                                                                                                                                                                                                                                                                                |
| `resync_rate_limited`      | topic      | yes         | `rate_limited`         | §7.5 budget spent: refused; spent by resyncs alone, a `resync` revokes. Back off.                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `client_rate_limited`      | connection | yes         | `rate_limited`         | Inbound frame rate or per-user connect rate (`bye`, §4.3) exceeded. Back off.                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `slow_consumer`            | connection | yes         | —                      | Outbound queue overflow; closes `4429`.                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `no_data_recorded`         | any        | no          | =                      | Topic needs recorded history that does not exist. Start recording first.                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `degraded_data`            | any        | yes         | =                      | Upstream stale beyond SLO; data will resume. Show the staleness badge.                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `exchange_unavailable`     | any        | yes         | =                      | Upstream disconnected; subscription stays open and will re-snapshot.                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `replay_session_not_found` | topic      | no          | `not_found`            | Unknown or destroyed `replay_session_id`.                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `replay_session_ended`     | topic      | no          | `gone`                 | Replay finished or was destroyed; subscription revoked.                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `internal_error`           | any        | yes         | =                      | Server fault; `request_id` correlates to logs and the audit trail.                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `user_disabled`            | connection | no          | `forbidden`            | The account was disabled mid-session. `bye` + close `4403` follow; do not reconnect.                                                                                                                                                                                                                                                                                                                                                                                                               |

**Scope `any`.** The registry gives the seven dual-surface codes (`forbidden`, `account_scope_denied`, `no_data_recorded`, `degraded_data`, `exchange_unavailable`, `internal_error` and `view_as_read_only`) the scope `any`, because each also answers a REST request. The column therefore says nothing about where one lands on the socket: that is the frame's own addressing (§10.1), a `ch` scoping it to that topic, an `id` alone to that request, and neither to the connection.

`mfa_enrollment_required` is deliberately absent from this table: it is a REST-only code (`x-error-codes`). An enrolment-only session never gets past `auth` (§4.3), so the WebSocket carries that refusal only as `bye.reason`, never as an `err` code.

`view_as_expired` is absent for the same reason: a session whose view-as context the server ended never gets past `auth` (§4.3, §9.6), so the WebSocket carries it only as `bye.reason`. The other view-as codes (`view_as_self_target`, `view_as_owner_target`, `view_as_active`) answer `POST /admin/view-as` only.

### 10.3 Mapping to UI treatment

| Class                   | Codes                                                        | UI                                                              |
| ----------------------- | ------------------------------------------------------------ | --------------------------------------------------------------- |
| Fatal, user must act    | `auth_failed`, `forbidden`, `user_disabled`                  | Modal, route to login or an explanatory screen.                 |
| Transient, self-healing | `degraded_data`, `exchange_unavailable`, `token_expired`     | Inline staleness badge + connection chip; no modal.             |
| Client bug              | `protocol_violation`, `frame_malformed`, `invalid_options`   | Console error + a "report a bug" toast; never a silent swallow. |
| Capacity                | `slow_consumer`, `subscription_limit`, `client_rate_limited` | Toast advising fewer panes; auto-reduce throttles.              |
| View-as read-only       | `view_as_read_only`                                          | The control stays disabled, with the read-only reason (§9.6).   |
| Rebuild budget (§7.5)   | `resync_rate_limited`                                        | Inline pane notice; last options kept (C4); no modal (#3149).   |

---

## 11. Replay sessions over the same socket

Replay uses the **same topics, the same framing and the same code path** on both sides (arch P2). The only difference is the clock. One topic is live only: a replay `sub` of `indicators.*` gets `unknown_topic` (§6.1).

1. Create the session over REST: `POST /replay/sessions` → `{ id, state: "buffering", … }`.
2. Subscribe on the WS with `replay_session_id` set:

```jsonc
{
  "t": "sub",
  "id": "c-0060",
  "p": {
    "replay_session_id": "bb000000-0000-4000-8000-000000000001",
    "topics": [
      { "ch": "book.BTCUSDT.200", "opts": { "encoding": "binary" } },
      { "ch": "trades.BTCUSDT", "opts": { "encoding": "binary" } },
      { "ch": "footprint.BTCUSDT.time.5", "opts": { "encoding": "binary" } },
    ],
  },
}
```

3. Control playback over REST (`POST /replay/sessions/{id}/control`); the WS reflects the result.

Rules:

- Data frames from a replay session carry `source: "replay"` in `snap` metadata and header flag bit2 in binary frames. A client MUST render replay data in a visually distinct chrome so it can never be mistaken for live.
- `ts` on replay frames is the **original recorded time**, not wall-clock. The envelope adds `wt` (wall-clock send time) on replay frames so latency instrumentation still works.
- A `seek` produces `snap` frames with `reason: "replay_seek"` on every subscribed topic.
- `pause` stops frames; sequence numbers simply stop advancing. No keepalive frames are sent on paused topics, but the connection heartbeat continues.
- Reaching `to` puts the session in `finished` and emits one `revoked` per topic with `reason: "replay_session_ended"`.
- Live and replay subscriptions **may coexist** on one connection (a live DOM beside a replayed chart), and so may two replay sessions of one topic. They are distinct subscriptions; `book.BTCUSDT.200` live and `book.BTCUSDT.200` replay are disambiguated by `sub_id`, and replay frames carry `rs` (the replay session id) in the envelope. These frames name one stream by its `ch` and `rs`, no `rs` meaning the live one (#3218): its data frames; the client's `resync`, `ctl` and `unsub` (§7.5, §5.4, §5.3); `ctl_ok` and `revoked`, which carry its `sub_id` too (§5.4, §9.5); each `sub_ok` and `unsub_ok` result (§5.2, §5.3); and an `err` with a `ch` that answers a `resync` or `ctl` naming one (§7.5).
- These names are additive (§2.3) and `cv.v1` stays, with one change of meaning recorded in §16.1 (2026-10-17): a `resync`, `ctl` or `unsub` without `rs` names the live stream only.
- Private topics **cannot** be replayed. A `sub` with `replay_session_id` that names `orders`/`positions`/`executions`/`wallet` is rejected with `invalid_options`. Paper-trading state during replay comes from the paper matcher on the normal private topics, tagged `is_paper: true` (the `environment` field keeps its real value — `demo`, or `live` when replaying live-recorded data — because the environment and the paper/real distinction are orthogonal).

```mermaid
sequenceDiagram
    participant C as Client
    participant R as REST API
    participant W as WS
    C->>R: POST /replay/sessions {symbols, from, to, speed:1}
    R-->>C: 201 { id: bb00…, state: buffering }
    C->>W: sub { replay_session_id: bb00…, topics:[book, trades, footprint] }
    W-->>C: sub_ok (all ok)
    W-->>C: snap (source: replay, reason: initial) × 3
    C->>R: POST /replay/sessions/bb00…/control { action: play }
    W-->>C: d … d … d …   (recorded ts, wall-clock wt)
    C->>R: POST /replay/sessions/bb00…/control { action: seek, to: … }
    W-->>C: snap (reason: replay_seek) × 3
    W-->>C: d … (from the new position)
    Note over W,C: reaching `to`
    W-->>C: revoked (reason: replay_session_ended) × 3
```

---

## 12. Worked example sessions

`welcome.features.coalescing` is `true` in the sessions, as on every server (§4.2).

### 12.1 Cold start of a trading workspace (happy path)

```jsonc
// 1. open wss://…/api/v1/ws with Sec-WebSocket-Protocol: cv.v1.msgpack, cv.v1.json
// 2. handshake
C→S {"t":"hello","id":"c-1","p":{"client":"candleviewer-web","client_version":"1.0.0","shell":"electron","protocol":"cv.v1","capabilities":["binary_book","binary_bars","binary_footprint","binary_heatmap","coalescing","replay"],"clock_ms":1789132261980}}
S→C {"t":"welcome","id":"c-1","ts":1789132262002,"p":{"protocol":"cv.v1","encoding":"msgpack","server_version":"1.0.0","connection_id":"ws_0193f2bc1d40","server_time_ms":1789132262002,"clock_skew_ms":22,"auth_required":true,"auth_timeout_ms":10000,"heartbeat":{"interval_ms":15000,"timeout_ms":45000},"limits":{"max_subscriptions":200,"max_topics_per_request":50,"max_inbound_frame_bytes":262144,"max_outbound_frame_bytes":4194304,"min_throttle_ms":50,"max_symbols_per_connection":40},"features":{"replay":true,"binary_payloads":true,"coalescing":true}}}

// 3. authenticate
C→S {"t":"auth","id":"c-2","p":{"access_token":"eyJhbGciOiJFZERTQSJ9…","environments":["live","demo"]}}
S→C {"t":"auth_ok","id":"c-2","ts":1789132262110,"p":{"user_id":"9f1c2b4e-0a1d-4f2b-9e3a-11c0ffee0001","username":"basiltt","roles":["owner"],"permissions":["marketdata:read","orders:read","orders:write","positions:read","positions:write","executions:read","accounts:read","rules:read","alerts:read","recording:read","audit:read"],"account_scope":[],"allowed_environments":["live","demo"],"session_id":"5e1a0c33-2b44-4f10-9a22-77aa11bb22cc","token_expires_at_ms":1789132862110,"kill_switch":{"engaged":false,"scope":"global"},"git_sha":"a91f0c3"}}
S→C {"t":"snap","ch":"system","s":1,"ts":1789132262112,"e":"j","p":{"kind":"health","health":"healthy","kill_switch":{"engaged":false,"scope":"global"},"feature_flags":{"trading.live_enabled":false,"rules.graph_editor":true},"exchange":{"public_ws":"connected","private_ws":"connected","rest":"healthy"},"clock_offset_ms":4,"degraded_topics":[]}}

// 4. subscribe (private first, then the focused pane). An Owner's account_scope is [] (§4.3), so an
//    account-scoped private topic takes its ids from REST GET /exchange-accounts (§6.2)
C→S {"t":"sub","id":"c-3","p":{"snapshot":true,"topics":[
      {"ch":"orders","opts":{"exchange_account_ids":["a1000000-0000-4000-8000-000000000001","a1000000-0000-4000-8000-000000000002"]}},
      {"ch":"positions","opts":{"exchange_account_ids":["a1000000-0000-4000-8000-000000000001","a1000000-0000-4000-8000-000000000002"]}},
      {"ch":"executions","opts":{"exchange_account_ids":["a1000000-0000-4000-8000-000000000001","a1000000-0000-4000-8000-000000000002"]}},
      {"ch":"wallet","opts":{"exchange_account_ids":["a1000000-0000-4000-8000-000000000001","a1000000-0000-4000-8000-000000000002"]}},
      {"ch":"book.BTCUSDT.50","opts":{"throttle_ms":50,"encoding":"binary"}},
      {"ch":"trades.BTCUSDT","opts":{"encoding":"binary"}},
      {"ch":"bars.BTCUSDT.time.1","opts":{"encoding":"binary","include_delta":true,"history":500}},
      {"ch":"footprint.BTCUSDT.time.5","opts":{"encoding":"binary","price_grouping":1,"imbalance_ratio":3,"min_stack":3,"history":60}},
      {"ch":"metrics.BTCUSDT","opts":{"metrics":["cvd","tape_acceleration","adx"]}},
      {"ch":"ticker.BTCUSDT"}]}}
S→C {"t":"sub_ok","id":"c-3","ts":1789132262290,"p":{"results":[
      {"ch":"orders","ok":true,"sub_id":"s_01","snapshot_pending":true,"effective":{"exchange_account_ids":["a1000000-0000-4000-8000-000000000001","a1000000-0000-4000-8000-000000000002"],"throttle_ms":0}},
      {"ch":"positions","ok":true,"sub_id":"s_02","snapshot_pending":true,"effective":{"exchange_account_ids":["a1000000-0000-4000-8000-000000000001","a1000000-0000-4000-8000-000000000002"],"throttle_ms":100}},
      {"ch":"executions","ok":true,"sub_id":"s_03","snapshot_pending":true,"effective":{"exchange_account_ids":["a1000000-0000-4000-8000-000000000001","a1000000-0000-4000-8000-000000000002"],"throttle_ms":0}},
      {"ch":"wallet","ok":true,"sub_id":"s_04","snapshot_pending":true,"effective":{"exchange_account_ids":["a1000000-0000-4000-8000-000000000001","a1000000-0000-4000-8000-000000000002"],"throttle_ms":500}},
      {"ch":"book.BTCUSDT.50","ok":true,"sub_id":"s_05","snapshot_pending":true,"effective":{"throttle_ms":50,"encoding":"binary","depth":50}},
      {"ch":"trades.BTCUSDT","ok":true,"sub_id":"s_06","snapshot_pending":true,"effective":{"throttle_ms":100,"encoding":"binary"}},
      {"ch":"bars.BTCUSDT.time.1","ok":true,"sub_id":"s_07","snapshot_pending":true,"effective":{"throttle_ms":250,"encoding":"binary","include_delta":true,"history":500}},
      {"ch":"footprint.BTCUSDT.time.5","ok":true,"sub_id":"s_08","snapshot_pending":true,"effective":{"throttle_ms":250,"encoding":"binary"}},
      {"ch":"metrics.BTCUSDT","ok":true,"sub_id":"s_09","snapshot_pending":true,"effective":{"throttle_ms":250}},
      {"ch":"ticker.BTCUSDT","ok":true,"sub_id":"s_10","snapshot_pending":true,"effective":{"throttle_ms":250}}]}}

// 5. snapshots, then the live tail
S→C {"t":"snap","ch":"book.BTCUSDT.50","s":1000,"ts":1789132262400,"e":"b","p":"<CVWB kind=1, 100 records, trailer xu/xseq>"}
S→C {"t":"snap","ch":"orders","s":1,"ts":1789132262402,"e":"j","p":{"orders":[{"id":"0a000000-0000-4000-8000-000000000001","exchange_account_id":"a1000000-0000-4000-8000-000000000001","symbol":"BTCUSDT","side":"buy","order_type":"limit","intent":"entry","state":"partially_filled","qty":"0.500","filled_qty":"0.200","remaining_qty":"0.300","price":"63100.00","avg_fill_price":"63099.80","stop_loss":"62900.00","take_profit":"63600.00","environment":"live","updated_at_ms":1789132211000}]}}
S→C {"t":"snap","ch":"bars.BTCUSDT.time.1","s":1,"ts":1789132262404,"e":"b","meta":{"reason":"initial","spec_hash":"5b1e0c7d9a4f2e3b8c6d0a1f9e2b7c4d3a6f8e1b0c9d2a5f7e4b3c8d1a0f6e9b","build_version":1,"include_delta":true},"p":"<CVWB kind=4, 500 records>"}
S→C {"t":"d","ch":"book.BTCUSDT.50","s":1001,"ts":1789132262452,"e":"b","p":"<CVWB kind=2, 3 records>"}
S→C {"t":"d","ch":"bars.BTCUSDT.time.1","s":2,"ts":1789132262480,"e":"b","meta":{"include_delta":true},"p":"<CVWB kind=4, 1 record (forming bar)>"}
S→C {"t":"d","ch":"trades.BTCUSDT","s":2,"ts":1789132262500,"e":"b","p":"<CVWB kind=3, 14 records>"}
S→C {"t":"d","ch":"metrics.BTCUSDT","s":2,"ts":1789132262650,"e":"j","p":{"symbol":"BTCUSDT","series":[{"metric":"cvd","estimated":false,"unit":"base_volume","t_ms":1789132262600,"v":"-453.122"},{"metric":"tape_acceleration","estimated":false,"unit":"ratio","t_ms":1789132262600,"v":"1.42"},{"metric":"adx","estimated":false,"unit":"index","t_ms":1789132262600,"v":"28.10"}]}}
// ... book s=1002 to 1023 omitted ...
// s=1024 is a multiple of 32, so the book frame is sampled: it alone carries a span id (§3.1)
S→C {"t":"d","ch":"book.BTCUSDT.50","s":1024,"ts":1789132263604,"e":"b","sp":"7c1e9a04d3b58f62","p":"<CVWB kind=2, 2 records>"}
S→C {"t":"d","ch":"book.BTCUSDT.50","s":1025,"ts":1789132263656,"e":"b","p":"<CVWB kind=2, 3 records>"}
```

### 12.2 A fill arriving while a trade group is filling

```jsonc
S→C {"t":"d","ch":"executions","s":12,"ts":1789132311402,"e":"j","p":{"executions":[{"id":"0e000000-0000-4000-8000-000000000001","exec_id":"b2f9c5a1-77d0-4c1a-9a02-cc1f2e3d4a5b","order_id":"0a000000-0000-4000-8000-000000000001","exchange_account_id":"a1000000-0000-4000-8000-000000000001","symbol":"BTCUSDT","side":"buy","exec_qty":"0.200","exec_price":"63099.80","exec_value":"12619.96","fee":"6.941","fee_coin":"USDT","is_maker":false,"exec_type":"Trade","exec_pnl":"0","ts_ms":1789132311402}]}}
S→C {"t":"d","ch":"orders","s":13,"ts":1789132311404,"e":"j","p":{"orders":[{"id":"0a000000-0000-4000-8000-000000000001","exchange_account_id":"a1000000-0000-4000-8000-000000000001","symbol":"BTCUSDT","state":"partially_filled","filled_qty":"0.200","remaining_qty":"0.300","avg_fill_price":"63099.80","updated_at_ms":1789132311404,"change":"fill"}]}}
S→C {"t":"d","ch":"positions","s":9,"ts":1789132311460,"e":"j","p":{"positions":[{"id":"0d000000-0000-4000-8000-000000000001","exchange_account_id":"a1000000-0000-4000-8000-000000000001","symbol":"BTCUSDT","side":"long","position_idx":0,"size":"0.200","avg_price":"63099.80","mark_price":"63118.90","unrealised_pnl":"3.82","liq_price":"57021.40","stop_loss":"62900.00","take_profit":"63600.00","native_stop_present":true,"trade_group_id":"0c000000-0000-4000-8000-000000000001","r_multiple":"0.10","updated_at_ms":1789132311460}]}}
S→C {"t":"d","ch":"trade_groups","s":4,"ts":1789132311462,"e":"j","p":{"trade_groups":[{"id":"0c000000-0000-4000-8000-000000000001","status":"partially_open","updated_at_ms":1789132311462,"totals":{"requested_legs":3,"submitted_legs":2,"rejected_legs":1,"filled_qty":"0.200","target_qty":"0.496"},"legs":[{"id":"0b000000-0000-4000-8000-000000000001","exchange_account_id":"a1000000-0000-4000-8000-000000000001","status":"partially_filled","filled_qty":"0.200"},{"id":"0b000000-0000-4000-8000-000000000002","exchange_account_id":"a1000000-0000-4000-8000-000000000001","status":"submitted","filled_qty":"0"},{"id":"0b000000-0000-4000-8000-000000000003","exchange_account_id":"a1000000-0000-4000-8000-000000000001","status":"rejected","error":{"code":"risk_limit_breached","message":"max_daily_loss_usd 1500 already realised (-1522.40)","retryable":false}}]}]}}
```

Note the ordering guarantee: **`executions` is emitted before the `orders` transition it caused, and before the `positions` update it produced.** Causal order is preserved across private topics on one connection, so a UI that updates position-from-fill never sees the effect before the cause.

### 12.3 Sequence gap and recovery

```jsonc
S→C {"t":"d","ch":"book.BTCUSDT.50","s":1002,"ts":1789132262504,"e":"b","p":"<…>"}
// s=1003 lost in transit
S→C {"t":"d","ch":"book.BTCUSDT.50","s":1004,"ts":1789132262608,"e":"b","p":"<…>"}
C→S {"t":"resync","id":"c-90","ch":"book.BTCUSDT.50","p":{"last_seq":1002,"reason":"sequence_gap"}}
S→C {"t":"snap","ch":"book.BTCUSDT.50","s":1005,"ts":1789132262700,"e":"b","meta":{"reason":"client_resync","previous_seq":1004},"p":"<CVWB kind=1, full book>"}
```

A replay stream beside that live one (§11, #3218) recovers the same way. Its frames, its `resync`, `ctl` and `unsub` and the answers name it by `rs`, and the live stream is never touched:

```jsonc
// the live book.BTCUSDT.50 above is s_05 (§12.1); the client adds a replay stream of it
C→S {"t":"sub","id":"c-91","p":{"replay_session_id":"bb000000-0000-4000-8000-000000000001","topics":[{"ch":"book.BTCUSDT.50","opts":{"encoding":"binary"}}]}}
S→C {"t":"sub_ok","id":"c-91","ts":1789132262710,"p":{"results":[{"ch":"book.BTCUSDT.50","ok":true,"sub_id":"s_11","rs":"bb000000-0000-4000-8000-000000000001","snapshot_pending":true,"effective":{"throttle_ms":50,"encoding":"binary","depth":50}}]}}
S→C {"t":"snap","ch":"book.BTCUSDT.50","rs":"bb000000-0000-4000-8000-000000000001","s":1,"ts":1788980400000,"wt":1789132262720,"e":"b","meta":{"reason":"initial","source":"replay"},"p":"<CVWB kind=1, full book>"}
S→C {"t":"d","ch":"book.BTCUSDT.50","rs":"bb000000-0000-4000-8000-000000000001","s":2,"ts":1788980400100,"wt":1789132262820,"e":"b","p":"<…>"}
// s=3 of the replay stream lost in transit
S→C {"t":"d","ch":"book.BTCUSDT.50","rs":"bb000000-0000-4000-8000-000000000001","s":4,"ts":1788980400300,"wt":1789132263020,"e":"b","p":"<…>"}
C→S {"t":"resync","id":"c-92","ch":"book.BTCUSDT.50","rs":"bb000000-0000-4000-8000-000000000001","p":{"last_seq":2,"reason":"sequence_gap","sub_id":"s_11"}}
S→C {"t":"snap","ch":"book.BTCUSDT.50","rs":"bb000000-0000-4000-8000-000000000001","s":5,"ts":1788980400350,"wt":1789132263100,"e":"b","meta":{"reason":"client_resync","previous_seq":4,"source":"replay"},"p":"<CVWB kind=1, full book>"}
// the replay pane scrolls out of view: its ctl names the replay stream, the live s_05 keeps 50 ms
C→S {"t":"ctl","id":"c-93","ch":"book.BTCUSDT.50","rs":"bb000000-0000-4000-8000-000000000001","p":{"throttle_ms":1000}}
S→C {"t":"ctl_ok","id":"c-93","ch":"book.BTCUSDT.50","rs":"bb000000-0000-4000-8000-000000000001","ts":1789132263200,"p":{"effective":{"throttle_ms":1000},"sub_id":"s_11"}}
// the session reaches its end: the replay stream ends, the live s_05 goes on
S→C {"t":"revoked","ch":"book.BTCUSDT.50","rs":"bb000000-0000-4000-8000-000000000001","ts":1789132270000,"p":{"reason":"replay_session_ended","message":"The replay session ended.","resubscribe_allowed":false,"sub_id":"s_11"}}
// a new consumer's client_restart resync that crossed the revoked: no subscription of book.BTCUSDT.50 has that rs now
C→S {"t":"resync","id":"c-94","ch":"book.BTCUSDT.50","rs":"bb000000-0000-4000-8000-000000000001","p":{"reason":"client_restart"}}
S→C {"t":"err","id":"c-94","ch":"book.BTCUSDT.50","rs":"bb000000-0000-4000-8000-000000000001","p":{"code":"not_subscribed","message":"ctl/resync on a topic with no subscription","retryable":false,"close":false}}
// the pane of a second session R2 (its stream s_12, subscribed like s_11) closes: the unsub names R2 only
C→S {"t":"unsub","id":"c-95","rs":"bb000000-0000-4000-8000-000000000002","p":{"topics":["book.BTCUSDT.50"]}}
S→C {"t":"unsub_ok","id":"c-95","ts":1789132270100,"p":{"results":[{"ch":"book.BTCUSDT.50","ok":true,"ended":[{"sub_id":"s_12","rs":"bb000000-0000-4000-8000-000000000002"}]}]}}
```

### 12.4 Upstream desync (Bybit `u` gap) — server-initiated

```jsonc
S→C {"t":"d","ch":"system","s":14,"ts":1789132900000,"e":"j","p":{"kind":"exchange_state","public_ws":"resyncing","message":"Orderbook update-id gap on BTCUSDT; rebuilding.","affected_symbols":["BTCUSDT"]}}
S→C {"t":"snap","ch":"book.BTCUSDT.50","s":2210,"ts":1789132900400,"e":"b","meta":{"reason":"upstream_desync","previous_seq":2209},"p":"<CVWB kind=1, full book>"}
S→C {"t":"d","ch":"system","s":15,"ts":1789132900420,"e":"j","p":{"kind":"exchange_state","public_ws":"connected","message":"Orderbook rebuilt.","affected_symbols":["BTCUSDT"]}}
```

A `bars` snapshot of a series whose builder is quarantined carries `meta.stale: true` (§7.2), on the envelope because a binary `p` has no field for it:

```jsonc
S→C {"t":"snap","ch":"bars.BTCUSDT.time.5","s":1,"ts":1789133400104,"e":"b","meta":{"reason":"initial","spec_hash":"28b67c7f595026a05e32d74ef3ef4505b05a12c9411ed5087c963ca3c5306307","build_version":1,"include_delta":false,"stale":true},"p":"<CVWB kind=4, 500 records>"}
```

A healthy series' snapshot has no `stale` key.

### 12.5 Kill-switch engaged by another session

```jsonc
S→C {"t":"d","ch":"system","s":22,"ts":1789133000000,"e":"j","p":{
  "kind":"kill_switch",
  "kill_switch":{"engaged":true,"scope":"global","engaged_at_ms":1789133000000,"engaged_by":"9f1c2b4e-0a1d-4f2b-9e3a-11c0ffee0001","engaged_by_username":"basiltt","reason":"Exchange behaving abnormally — manual halt"},
  "actions":{"orders_cancelled":7,"positions_flattened":3,"rules_disarmed":4},
  "severity":"critical"}}
```

The frame above is as the Owner receives it. A Manager or Viewer receives the §15.9 cut: no `engaged_by`, `engaged_by_username`, `reason` or `actions`, and only the accounts its `account_scope` lists.

The UI must disable order entry on this frame alone, as C12 says, without waiting for a REST poll.

An account notice (§15.9) names its accounts only in `exchange_account_ids`. Account `…0002` loses
its private stream: the Owner and a Manager granted that account receive the frame below, while a
Manager granted only account `…0001` receives nothing, and its `system` `s` does not move.

```jsonc
S→C {"t":"d","ch":"system","s":23,"ts":1789133300000,"e":"j","p":{"kind":"account_notice","severity":"warning","reason":"oms.account_resyncing","message":"An account is resynchronising; its orders and positions are being verified.","exchange_account_ids":["a1000000-0000-4000-8000-000000000002"],"changed_at_ms":1789133300000}}
```

### 12.6 Subscribing to a symbol with no recorded history

```jsonc
C→S {"t":"sub","id":"c-70","p":{"topics":[{"ch":"footprint.SOLUSDT.time.5","opts":{"encoding":"binary","history":60}}]}}
S→C {"t":"sub_ok","id":"c-70","ts":1789133100000,"p":{"results":[{"ch":"footprint.SOLUSDT.time.5","ok":true,"sub_id":"s_40","snapshot_pending":true,"warning":{"code":"no_data_recorded","message":"SOLUSDT recording started 00:04:12 ago; only 1 complete bar of history is available."}}]}}
S→C {"t":"snap","ch":"footprint.SOLUSDT.time.5","s":1,"ts":1789133100100,"e":"b","meta":{"reason":"initial","recording_started_at_ms":1789132848000,"history_bars":1},"p":"<CVWB kind=5, 1 bar>"}
```

Subscribing to a symbol that is **not recorded at all** triggers auto-record (owner decision #4 — "auto-record any symbol with an open chart") and returns the same warning with `history_bars: 0`. Live topics (`book`, `trades`, `ticker`) work immediately for any symbol regardless of recording state; only the derived, history-dependent topics are affected. `bars.*` never carries this warning: an empty `bars` array is its signal (§6.1).

### 12.7 Slow consumer degradation, then recovery

```jsonc
S→C {"t":"d","ch":"system","s":30,"ts":1789133200000,"e":"j","p":{"kind":"connection_quality","class":"saturated","queue_pct":72,"rtt_ms":640,"applied":{"throttle_multiplier":4,"forced_coalesce":true,"degraded_topics":["heatmap.BTCUSDT"]}}}
S→C {"t":"snap","ch":"heatmap.BTCUSDT","s":812,"ts":1789133201000,"e":"b","meta":{"reason":"backpressure","previous_seq":811},"p":"<CVWB kind=6 columns>"}
// client reacts: collapses two panes, lowers throttles
C→S {"t":"ctl","id":"c-80","ch":"book.BTCUSDT.500","p":{"throttle_ms":500}}
S→C {"t":"ctl_ok","id":"c-80","ch":"book.BTCUSDT.500","ts":1789133202000,"p":{"effective":{"throttle_ms":500},"resnapshot":false,"sub_id":"s_12"}}
C→S {"t":"unsub","id":"c-81","p":{"topics":["heatmap.BTCUSDT","profile.BTCUSDT.volume"]}}
S→C {"t":"unsub_ok","id":"c-81","ts":1789133202100,"p":{"results":[{"ch":"heatmap.BTCUSDT","ok":true,"ended":[{"sub_id":"s_13"}]},{"ch":"profile.BTCUSDT.volume","ok":true,"ended":[{"sub_id":"s_14"}]}]}}
S→C {"t":"d","ch":"system","s":31,"ts":1789133210000,"e":"j","p":{"kind":"connection_quality","class":"healthy","queue_pct":8,"rtt_ms":31,"applied":{"throttle_multiplier":1,"forced_coalesce":false,"degraded_topics":[]}}}
```

### 12.8 Watching an order's machine state (`machines.{entity}.state`, §6.4)

```jsonc
// a manager granted account a1…01 only: the order is on a1…01, the lockout is on a1…02
C→S {"t":"sub","id":"c-100","p":{"topics":[{"ch":"machines.order:0a000000-0000-4000-8000-000000000001.state"},{"ch":"machines.risk_lockout:a1000000-0000-4000-8000-000000000002.state"}]}}
S→C {"t":"sub_ok","id":"c-100","ts":1789134000000,"p":{"results":[{"ch":"machines.order:0a000000-0000-4000-8000-000000000001.state","ok":true,"sub_id":"s_41","snapshot_pending":true,"effective":{"throttle_ms":100,"encoding":"structured","coalesce":true}},{"ch":"machines.risk_lockout:a1000000-0000-4000-8000-000000000002.state","ok":false,"error":{"code":"account_scope_denied","message":"None of the requested accounts are in scope."}}]}}
S→C {"t":"snap","ch":"machines.order:0a000000-0000-4000-8000-000000000001.state","s":1,"ts":1789134000010,"e":"j","meta":{"reason":"initial","source":"live"},"p":{"machine_kind":"order","state":"submitted","regions":{"lifecycle":"submitted","protection":"sl_pending"},"tags":[],"degraded":false,"machine_hash":"a4a60305c0d8189ab5cb4b83c09b817c83692a5950bf8467b75431360cb024ca","environment":"live","updated_at_ms":1789133999990,"context_summary":{"symbol":"BTCUSDT","halted_by_kill":false,"recon_misses":0}}}
// a fill and the exchange-confirmed native SL land inside one 100 ms window: one d, latest state only
S→C {"t":"d","ch":"machines.order:0a000000-0000-4000-8000-000000000001.state","s":2,"ts":1789134000120,"e":"j","p":{"machine_kind":"order","state":"partially_filled","regions":{"lifecycle":"partially_filled","protection":"sl_present"},"tags":["protected"],"degraded":false,"machine_hash":"a4a60305c0d8189ab5cb4b83c09b817c83692a5950bf8467b75431360cb024ca","environment":"live","updated_at_ms":1789134000101,"context_summary":{"symbol":"BTCUSDT","halted_by_kill":false,"recon_misses":0}}}
// later the owner withdraws the manager's grant on a1…01 (after the §9.5 permission push)
S→C {"t":"revoked","ch":"machines.order:0a000000-0000-4000-8000-000000000001.state","ts":1789134060000,"p":{"reason":"account_scope_changed","message":"Access to one or more accounts was withdrawn.","removed_accounts":["a1000000-0000-4000-8000-000000000001"],"resubscribe_allowed":false,"sub_id":"s_41"}}
```

The refused lockout and an unknown order id would get the identical `account_scope_denied` result, so the reply never says whether an entity exists (§6.4).

---

## 13. JSON Schemas — control frames

All schemas are JSON Schema **2020-12**. They live in the repo as
`packages/ws-schemas/src/*.schema.json` and are the artefact the contract tests validate every
recorded frame against (`03-testing-strategy.md` §contract). `$id` values are stable URIs;
`cv://ws/v1/...` resolves to that package.

Shared definitions used throughout:

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/common.schema.json",
  "title": "CandleViewer WS — shared definitions",
  "$defs": {
    "decimal": {
      "type": "string",
      "pattern": "^-?[0-9]+(\\.[0-9]+)?$",
      "description": "Arbitrary-precision decimal as a string; never a JSON number."
    },
    "symbol": { "type": "string", "pattern": "^[A-Z0-9]{2,20}USDT$" },
    "uuid": { "type": "string", "format": "uuid" },
    "epochMs": {
      "type": "integer",
      "minimum": 0,
      "maximum": 9007199254740991,
      "description": "Epoch milliseconds, UTC."
    },
    "seq": { "type": ["integer", "null"], "minimum": 0 },
    "topic": {
      "type": "string",
      "minLength": 1,
      "maxLength": 120,
      "pattern": "^[a-z_]+(\\.[A-Za-z0-9:_-]+)*$"
    },
    "subId": {
      "type": "string",
      "minLength": 1,
      "maxLength": 64,
      "description": "A subscription's id (§5.2): opaque, compared for equality only, never reused on the connection."
    },
    "environment": {
      "$comment": "Mirrors OpenAPI `Environment` / Postgres `exchange_env` exactly. `paper` is NOT a member: paper trading is the orthogonal boolean `is_paper`, because a paper fill still belongs to a real environment (demo, or live during a replay) and collapsing the two would lose that.",
      "enum": ["live", "demo", "testnet"]
    },
    "isPaper": {
      "type": "boolean",
      "default": false,
      "description": "True when the fill/order came from the paper matcher rather than the exchange. Mirrors the `is_paper` column."
    },
    "side": { "enum": ["buy", "sell"] },
    "barType": {
      "enum": ["time", "tick", "volume", "range", "delta", "renko", "pnf", "heikin_ashi"]
    },
    "depth": { "enum": [1, 50, 200, 500] },
    "indicatorInstance": {
      "type": "object",
      "description": "indicators.* (§6.1): one server instance a subscription reads.",
      "required": ["indicator"],
      "properties": {
        "indicator": {
          "type": "string",
          "pattern": "^[a-z][a-z0-9_]{0,31}$",
          "description": "The id of a REST listIndicators descriptor whose compute is server."
        },
        "params": {
          "type": "object",
          "maxProperties": 16,
          "additionalProperties": { "type": ["number", "string", "boolean"], "maxLength": 64 },
          "description": "Values for the descriptor's params_schema; an absent param takes its default. Never clamped (§6.1)."
        }
      },
      "additionalProperties": false
    },
    "errorCode": {
      "$comment": "GENERATED from 22-api-openapi.yaml x-error-codes-ws + x-error-codes[surface contains ws]. Do not hand-edit; CI gate error_registry_single_source regenerates and diffs.",
      "enum": [
        "protocol_violation",
        "frame_malformed",
        "unsupported_protocol",
        "not_authenticated",
        "auth_failed",
        "auth_timeout",
        "token_expired",
        "user_disabled",
        "forbidden",
        "account_scope_denied",
        "view_as_read_only",
        "unknown_topic",
        "invalid_topic_format",
        "unsupported_symbol",
        "invalid_options",
        "encoding_unsupported",
        "subscription_limit",
        "too_many_topics",
        "duplicate_subscription",
        "not_subscribed",
        "resync_rate_limited",
        "client_rate_limited",
        "slow_consumer",
        "no_data_recorded",
        "degraded_data",
        "exchange_unavailable",
        "replay_session_not_found",
        "replay_session_ended",
        "internal_error"
      ]
    },
    "error": {
      "type": "object",
      "required": ["code", "message"],
      "properties": {
        "code": { "$ref": "#/$defs/errorCode" },
        "message": { "type": "string", "maxLength": 1000 },
        "retryable": { "type": "boolean", "default": false },
        "field": { "type": "string" },
        "request_id": { "type": "string" },
        "close": { "type": "boolean", "default": false }
      },
      "additionalProperties": false
    },
    "snapMeta": {
      "type": "object",
      "properties": {
        "reason": {
          "enum": [
            "initial",
            "client_resync",
            "upstream_desync",
            "upstream_reconnect",
            "backpressure",
            "reconfigure",
            "instrument_revision",
            "replay_seek",
            "generation_swap",
            "history_repair"
          ],
          "description": "The server's closed set. A client MUST NOT validate against it: an unknown value is a routine re-snapshot (§7.4, C18)."
        },
        "previous_seq": { "$ref": "#/$defs/seq" },
        "recording_started_at_ms": { "$ref": "#/$defs/epochMs" },
        "history_bars": { "type": "integer", "minimum": 0 },
        "source": { "enum": ["live", "replay"], "default": "live" },
        "spec_hash": {
          "type": "string",
          "pattern": "^[0-9a-f]{64}$",
          "description": "bars snapshots: the series' bar spec (SR-E12-14)."
        },
        "build_version": {
          "type": "integer",
          "minimum": 1,
          "description": "bars snapshots: the lowest bar builder version among the bars sent (SR-E12-14, §6.1)."
        },
        "include_delta": {
          "type": "boolean",
          "description": "bars snapshots and deltas: echoes the subscription's include_delta, so a kind-4 delta of 0 is never read as real (§6.1)."
        },
        "stale": {
          "type": "boolean",
          "default": false,
          "description": "snapshots: true when the topic's state may be behind the live market (§7.2). Absent means false. Never on a d."
        },
        "coverage_holes": {
          "type": "array",
          "description": "bars snapshots: the ranges within the snapshot's span that the server could not serve, listed so a client never reads that span as complete (§6.1, #5396). The same key and item shape as REST `DataMeta.coverage_holes` (22). Sorted, at most 12 entries: past that the oldest are joined into one range, which may cover bars sent. Repeated on every chunk of a chunked set (§3.6). Absent means none recorded. Never on a d.",
          "items": {
            "type": "object",
            "required": ["start_us", "end_us"],
            "properties": {
              "start_us": {
                "type": "integer",
                "description": "Gap start, exchange epoch microseconds (inclusive)."
              },
              "end_us": {
                "type": "integer",
                "description": "Gap end, exchange epoch microseconds (exclusive)."
              }
            }
          }
        }
      },
      "additionalProperties": false
    }
  }
}
```

### 13.1 Envelope

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/envelope.schema.json",
  "title": "CandleViewer WS envelope",
  "type": "object",
  "required": ["t"],
  "properties": {
    "t": {
      "enum": [
        "hello",
        "welcome",
        "auth",
        "auth_ok",
        "sub",
        "sub_ok",
        "unsub",
        "unsub_ok",
        "snap",
        "d",
        "resync",
        "revoked",
        "permission_change",
        "ping",
        "pong",
        "err",
        "ctl",
        "ctl_ok",
        "bye"
      ]
    },
    "id": {
      "type": "string",
      "maxLength": 64,
      "description": "Correlation id; echoed on replies."
    },
    "ch": { "$ref": "cv://ws/v1/common.schema.json#/$defs/topic" },
    "s": { "$ref": "cv://ws/v1/common.schema.json#/$defs/seq" },
    "ts": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
    "wt": {
      "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs",
      "description": "Wall-clock send time; present only on replay frames where `ts` is the recorded time."
    },
    "rs": {
      "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid",
      "description": "Replay session id (§11): on a replay subscription's data frames, `ctl_ok` and `revoked`, on a client `resync`, `ctl` or `unsub` naming one (§5.3, §5.4, §7.5), and on an `err` with a `ch` that answers a `resync` or `ctl` (§7.5); never on a live stream's."
    },
    "sp": {
      "type": "string",
      "minLength": 16,
      "maxLength": 16,
      "pattern": "^[0-9a-f]{16}$",
      "not": { "const": "0000000000000000" },
      "description": "Span id of a sampled frame (W3C span-id form, never all zeros); only on a snap or d that carries s, never on the system topic (§3.1)."
    },
    "e": { "enum": ["j", "b", "b64"], "default": "j" },
    "meta": { "$ref": "cv://ws/v1/common.schema.json#/$defs/snapMeta" },
    "p": {}
  },
  "additionalProperties": false,
  "allOf": [
    {
      "if": { "properties": { "t": { "const": "d" } }, "required": ["t"] },
      "then": { "required": ["ch", "s", "ts", "p"], "properties": { "s": { "type": "integer" } } }
    },
    {
      "if": { "properties": { "t": { "const": "snap" } }, "required": ["t"] },
      "then": { "required": ["ch", "s", "ts", "p"] }
    },
    {
      "if": { "properties": { "e": { "const": "b" } }, "required": ["e"] },
      "then": { "properties": { "p": { "type": "string", "contentEncoding": "binary" } } }
    },
    {
      "if": { "required": ["sp"] },
      "then": {
        "properties": {
          "t": { "enum": ["snap", "d"] },
          "ch": { "not": { "const": "system" } },
          "s": { "type": "integer" }
        },
        "required": ["s"]
      }
    }
  ]
}
```

A `snap` sent as a chunk set (§3.6) carries `s: null` on every chunk but the last, which takes the set's one sequence number; the chunks share one `id`. The envelope has no `partial` field: `partial` is a CVWB header bit (§3.4), so on either encoding the shared `id` marks a `snap` as a chunk of a set (a single-frame `snap` has none) and `s: null` marks a chunk that is not the last; the set is assembled and applied as §7.2 says. That `id` is an opaque server-minted set id, never a request's: clients compare it for equality only. No other frame carries `s: null`: a single-frame `snap`, the final chunk and every `d` carry an integer `s` (§7.1). The schema states it: `s` is required on every `snap` (`null` only on a chunk that is not the last) and is an integer on every `d`.

### 13.2 `hello`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/hello.schema.json",
  "type": "object",
  "required": ["client", "client_version", "protocol"],
  "properties": {
    "client": { "type": "string", "maxLength": 60 },
    "client_version": { "type": "string", "maxLength": 32 },
    "shell": { "enum": ["electron", "browser", "other"] },
    "protocol": { "const": "cv.v1" },
    "encodings": { "type": "array", "items": { "enum": ["binary", "structured"] } },
    "capabilities": {
      "type": "array",
      "items": {
        "enum": [
          "binary_book",
          "binary_bars",
          "binary_trades",
          "binary_footprint",
          "binary_heatmap",
          "coalescing",
          "replay",
          "partial_snapshots"
        ]
      }
    },
    "locale": { "type": "string", "maxLength": 16 },
    "clock_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" }
  },
  "additionalProperties": false
}
```

### 13.3 `welcome`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/welcome.schema.json",
  "type": "object",
  "required": [
    "protocol",
    "encoding",
    "server_version",
    "connection_id",
    "server_time_ms",
    "auth_required",
    "heartbeat",
    "limits"
  ],
  "properties": {
    "protocol": { "const": "cv.v1" },
    "encoding": { "enum": ["msgpack", "json"] },
    "server_version": {
      "type": "string",
      "minLength": 1,
      "maxLength": 32,
      "pattern": "^[!-~](?:[ -~]*[!-~])?$"
    },
    "git_sha": {
      "type": "string",
      "description": "Not sent (E09-X02 F-8): the exact build comes only after authentication, as auth_ok.git_sha (§4.3). Kept declared and optional, as cv.v1 admits it."
    },
    "connection_id": { "type": "string" },
    "server_time_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
    "clock_skew_ms": { "type": "integer" },
    "auth_required": { "type": "boolean" },
    "auth_timeout_ms": { "type": "integer", "minimum": 1000, "maximum": 60000 },
    "heartbeat": {
      "type": "object",
      "required": ["interval_ms", "timeout_ms"],
      "properties": {
        "interval_ms": { "type": "integer", "minimum": 1000, "maximum": 120000 },
        "timeout_ms": { "type": "integer", "minimum": 5000, "maximum": 300000 }
      },
      "additionalProperties": false
    },
    "limits": {
      "type": "object",
      "required": [
        "max_subscriptions",
        "max_topics_per_request",
        "max_inbound_frame_bytes",
        "max_outbound_frame_bytes",
        "min_throttle_ms",
        "max_symbols_per_connection"
      ],
      "properties": {
        "max_subscriptions": { "type": "integer" },
        "max_topics_per_request": { "type": "integer" },
        "max_inbound_frame_bytes": { "type": "integer" },
        "max_outbound_frame_bytes": { "type": "integer" },
        "min_throttle_ms": { "type": "integer" },
        "max_symbols_per_connection": { "type": "integer" }
      },
      "additionalProperties": false
    },
    "features": { "type": "object", "additionalProperties": { "type": "boolean" } }
  },
  "additionalProperties": false
}
```

### 13.4 `auth`, `auth_ok`, `permission_change`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/auth.schema.json",
  "type": "object",
  "required": ["access_token"],
  "properties": {
    "access_token": { "type": "string", "minLength": 20, "maxLength": 4096 },
    "environments": {
      "type": "array",
      "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/environment" },
      "description": "Environments this connection intends to observe; intersected with the token's grants."
    }
  },
  "additionalProperties": false
}
```

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/auth_ok.schema.json",
  "type": "object",
  "required": [
    "user_id",
    "roles",
    "permissions",
    "account_scope",
    "session_id",
    "token_expires_at_ms"
  ],
  "properties": {
    "user_id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
    "username": { "type": "string" },
    "roles": {
      "type": "array",
      "items": {
        "enum": ["owner", "manager", "viewer"],
        "x-db-enum": "role_name",
        "description": "Closed set: OpenAPI RoleName / role_name enum (22-api-openapi.yaml) and CONSTITUTION C-12.4 (Owner, Manager, Viewer); custom roles are out of scope for v1."
      }
    },
    "permissions": { "type": "array", "items": { "type": "string" } },
    "account_scope": {
      "type": "array",
      "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" }
    },
    "allowed_environments": {
      "type": "array",
      "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/environment" }
    },
    "session_id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
    "token_expires_at_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
    "kill_switch": { "$ref": "cv://ws/v1/system.schema.json#/$defs/killSwitch" },
    "git_sha": {
      "type": "string",
      "description": "The exact build (CV_GIT_SHA), sent only after authentication (E09-X02 F-8; §4.3)."
    }
  },
  "additionalProperties": false
}
```

`permission_change` (S→C, §9.5) carries a dedicated payload schema:

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/permission_change.schema.json",
  "type": "object",
  "required": ["user_id", "roles", "permissions", "account_scope"],
  "properties": {
    "user_id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
    "roles": {
      "type": "array",
      "items": {
        "enum": ["owner", "manager", "viewer"],
        "x-db-enum": "role_name",
        "description": "Closed set: OpenAPI RoleName / role_name enum (22-api-openapi.yaml) and CONSTITUTION C-12.4 (Owner, Manager, Viewer); custom roles are out of scope for v1."
      }
    },
    "permissions": { "type": "array", "items": { "type": "string" } },
    "account_scope": {
      "type": "array",
      "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" }
    }
  },
  "additionalProperties": false
}
```

### 13.5 `sub`, `sub_ok`, `unsub`, `unsub_ok`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/sub.schema.json",
  "type": "object",
  "required": ["topics"],
  "properties": {
    "topics": {
      "type": "array",
      "minItems": 1,
      "maxItems": 50,
      "items": {
        "type": "object",
        "required": ["ch"],
        "properties": {
          "ch": { "$ref": "cv://ws/v1/common.schema.json#/$defs/topic" },
          "opts": {
            "anyOf": [{ "$ref": "#/$defs/options" }, { "$ref": "#/$defs/indicatorOptions" }]
          }
        },
        "additionalProperties": false
      }
    },
    "snapshot": { "type": "boolean", "default": true },
    "replay_session_id": {
      "oneOf": [{ "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" }, { "type": "null" }]
    }
  },
  "additionalProperties": false,
  "$defs": {
    "options": {
      "type": "object",
      "description": "Union of universal and topic-specific options. Unknown keys are rejected with `invalid_options`.",
      "properties": {
        "throttle_ms": { "type": "integer", "minimum": 0, "maximum": 60000 },
        "encoding": { "enum": ["binary", "structured"] },
        "coalesce": { "type": "boolean", "default": true },
        "from_seq": { "type": "integer", "minimum": 0 },
        "from_ts_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },

        "min_size": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal", "maxLength": 32 },
        "cluster_window_ms": {
          "type": "integer",
          "minimum": 0,
          "maximum": 5000,
          "description": "The union's widest range, the batched `liquidations` one. `trades` takes 0–2000 (SR-E22-04, §6.1), and a value above it is `invalid_options`."
        },
        "cluster_tolerance_ticks": { "type": "integer", "minimum": 0, "maximum": 20 },

        "include_delta": { "type": "boolean" },
        "history": { "type": "integer", "minimum": 0, "maximum": 1000 },

        "price_grouping": { "type": "integer", "minimum": 1, "maximum": 1000 },
        "imbalance_ratio": { "type": "number", "minimum": 1.5, "maximum": 20 },
        "min_stack": { "type": "integer", "minimum": 2, "maximum": 10 },
        "min_imbalance_volume": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },

        "time_bucket_ms": {
          "enum": [100, 250, 500, 1000, 5000],
          "default": 500,
          "description": "Client SHOULD derive this per §6.1.1 rather than sending a constant; 500 is the non-visual-client fallback."
        },
        "depth": { "$ref": "cv://ws/v1/common.schema.json#/$defs/depth" },
        "window_seconds": { "type": "integer", "minimum": 10, "maximum": 900 },

        "split": { "enum": ["composite", "session", "fixed"] },
        "session_anchor": { "enum": ["utc_day", "funding_8h", "custom"] },
        "value_area_pct": { "type": "number", "minimum": 50, "maximum": 95 },

        "metrics": {
          "type": "array",
          "minItems": 1,
          "maxItems": 12,
          "items": { "type": "string", "minLength": 1, "maxLength": 64 }
        },
        "bar_type": { "$ref": "cv://ws/v1/common.schema.json#/$defs/barType" },
        "param": { "type": "string", "maxLength": 24 },
        "params": { "type": "object", "additionalProperties": true },

        "exchange_account_ids": {
          "type": "array",
          "maxItems": 25,
          "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" }
        },
        "symbols": {
          "type": "array",
          "minItems": 1,
          "maxItems": 40,
          "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" }
        },
        "open_only": { "type": "boolean" },
        "status": {
          "type": "array",
          "maxItems": 16,
          "items": { "type": "string", "minLength": 1, "maxLength": 64 }
        },
        "rule_ids": {
          "type": "array",
          "maxItems": 100,
          "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" }
        },
        "include_events": { "type": "boolean" },
        "unacked_only": { "type": "boolean" },
        "min_notional_usd": {
          "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal",
          "maxLength": 32
        }
      },
      "additionalProperties": false
    },
    "indicatorOptions": {
      "type": "object",
      "description": "The options of indicators.* (§6.1): a closed set of its own, because the union above already holds the 32 keys a MessagePack map may (§3.6, SR-185).",
      "required": ["instances"],
      "properties": {
        "throttle_ms": { "type": "integer", "minimum": 0, "maximum": 60000 },
        "encoding": { "enum": ["binary", "structured"] },
        "coalesce": { "type": "boolean", "default": true },
        "from_seq": { "type": "integer", "minimum": 0 },
        "from_ts_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
        "instances": {
          "type": "array",
          "minItems": 1,
          "maxItems": 8,
          "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/indicatorInstance" }
        },
        "history": { "type": "integer", "minimum": 0, "maximum": 1000, "default": 500 }
      },
      "additionalProperties": false
    }
  }
}
```

`opts` is the union `options` for every topic but `indicators.*`, which takes `indicatorOptions` (§6.1). The union already holds 32 keys, the most a MessagePack map may carry (§3.6), so a topic that needs a new option gets a closed set of its own rather than widening the union.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/sub_ok.schema.json",
  "type": "object",
  "required": ["results"],
  "properties": {
    "results": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["ch", "ok"],
        "properties": {
          "ch": { "$ref": "cv://ws/v1/common.schema.json#/$defs/topic" },
          "ok": { "type": "boolean" },
          "sub_id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/subId" },
          "rs": {
            "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid",
            "description": "On each result of a replay `sub` but the `system` one, accepted or refused (§5.2)."
          },
          "snapshot_pending": { "type": "boolean" },
          "snapshot_forced": { "type": "boolean" },
          "effective": { "type": "object", "additionalProperties": true },
          "warning": { "$ref": "cv://ws/v1/common.schema.json#/$defs/error" },
          "error": { "$ref": "cv://ws/v1/common.schema.json#/$defs/error" }
        },
        "additionalProperties": false
      }
    }
  },
  "additionalProperties": false
}
```

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/unsub.schema.json",
  "type": "object",
  "required": ["topics"],
  "properties": {
    "topics": {
      "type": "array",
      "minItems": 1,
      "maxItems": 50,
      "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/topic" }
    }
  },
  "additionalProperties": false
}
```

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/unsub_ok.schema.json",
  "type": "object",
  "required": ["results"],
  "properties": {
    "results": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["ch", "ok"],
        "properties": {
          "ch": { "$ref": "cv://ws/v1/common.schema.json#/$defs/topic" },
          "ok": { "type": "boolean" },
          "noop": { "type": "boolean" },
          "ended": {
            "type": "array",
            "minItems": 1,
            "description": "What this entry ended (§5.3).",
            "items": {
              "type": "object",
              "required": ["sub_id"],
              "properties": {
                "sub_id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/subId" },
                "rs": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" }
              },
              "additionalProperties": false
            }
          }
        },
        "additionalProperties": false
      }
    }
  },
  "additionalProperties": false
}
```

### 13.6 `ctl`, `ctl_ok`, `resync`, `revoked`, `ping`/`pong`, `bye`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/ctl.schema.json",
  "type": "object",
  "minProperties": 1,
  "properties": {
    "throttle_ms": { "type": "integer", "minimum": 0, "maximum": 60000 },
    "coalesce": { "type": "boolean" },
    "depth": { "$ref": "cv://ws/v1/common.schema.json#/$defs/depth" },
    "price_grouping": { "type": "integer", "minimum": 1, "maximum": 1000 },
    "metrics": {
      "type": "array",
      "minItems": 1,
      "maxItems": 12,
      "items": { "type": "string", "minLength": 1, "maxLength": 64 }
    },
    "instances": {
      "type": "array",
      "minItems": 1,
      "maxItems": 8,
      "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/indicatorInstance" },
      "description": "indicators.* only (§6.1); a change triggers `resnapshot: true`."
    },
    "min_size": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal", "maxLength": 32 },
    "time_bucket_ms": {
      "enum": [100, 250, 500, 1000, 5000],
      "description": "Re-derived bucket (§6.1.1); triggers `resnapshot: true`."
    },
    "paused": {
      "type": "boolean",
      "description": "Client-side pause; the server stops emitting but keeps state."
    }
  },
  "additionalProperties": false
}
```

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/ctl_ok.schema.json",
  "type": "object",
  "required": ["effective"],
  "properties": {
    "effective": { "type": "object", "additionalProperties": true },
    "resnapshot": {
      "type": "boolean",
      "default": false,
      "description": "When true, a fresh `snap` follows and prior state must be discarded."
    },
    "sub_id": {
      "$ref": "cv://ws/v1/common.schema.json#/$defs/subId",
      "description": "The subscription the `ctl` retuned (§5.4); a replay one's `rs` is on the envelope."
    }
  },
  "additionalProperties": false
}
```

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/resync.schema.json",
  "type": "object",
  "required": ["reason"],
  "properties": {
    "last_seq": { "$ref": "cv://ws/v1/common.schema.json#/$defs/seq" },
    "reason": {
      "enum": ["sequence_gap", "decode_error", "state_corrupt", "client_restart", "manual"]
    },
    "sub_id": {
      "$ref": "cv://ws/v1/common.schema.json#/$defs/subId",
      "description": "Optional pin: the `sub_id` of the subscription the envelope `ch` and `rs` name (§7.5)."
    }
  },
  "additionalProperties": false
}
```

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/revoked.schema.json",
  "type": "object",
  "required": ["reason", "message"],
  "properties": {
    "reason": {
      "enum": [
        "permission_revoked",
        "account_scope_changed",
        "user_disabled",
        "session_revoked",
        "key_revoked",
        "account_disabled",
        "replay_session_ended",
        "resync_rate_limited",
        "topic_removed"
      ]
    },
    "message": { "type": "string" },
    "removed_accounts": {
      "type": "array",
      "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" }
    },
    "resubscribe_allowed": { "type": "boolean", "default": false },
    "sub_id": {
      "$ref": "cv://ws/v1/common.schema.json#/$defs/subId",
      "description": "The subscription revoked or narrowed (§9.5); a replay one's `rs` is on the envelope."
    }
  },
  "additionalProperties": false
}
```

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/heartbeat.schema.json",
  "title": "ping / pong payloads",
  "type": "object",
  "properties": {
    "client_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
    "server_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
    "rtt_hint_ms": { "type": "integer", "minimum": 0 }
  },
  "additionalProperties": false
}
```

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/bye.schema.json",
  "type": "object",
  "required": ["code", "reason", "message"],
  "properties": {
    "code": { "enum": [1000, 1001, 1002, 1009, 1011, 1013, 4400, 4401, 4403, 4429] },
    "reason": { "type": "string", "maxLength": 64 },
    "message": { "type": "string", "maxLength": 1000 },
    "retry_after_ms": { "type": "integer", "minimum": 0 },
    "reconnect": { "type": "boolean" },
    "hint": {
      "type": "object",
      "properties": {
        "most_expensive_topics": {
          "type": "array",
          "maxItems": 5,
          "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/topic" }
        }
      },
      "additionalProperties": false
    }
  },
  "additionalProperties": false
}
```

---

## 14. JSON Schemas — public data payloads

These describe the **structured** form. The binary form of the same topic carries exactly the
same information in the layout of §3.4; the contract tests decode binary frames and validate the
result against these schemas, which is what keeps the two representations from drifting.

### 14.1 `BookSnapshot` / `BookDelta`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/book.schema.json",
  "title": "book.{symbol}.{depth}",
  "type": "object",
  "required": ["symbol", "bids", "asks"],
  "properties": {
    "symbol": { "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" },
    "depth": { "$ref": "cv://ws/v1/common.schema.json#/$defs/depth" },
    "price_scale": { "type": "integer", "minimum": 0, "maximum": 18 },
    "qty_scale": { "type": "integer", "minimum": 0, "maximum": 18 },
    "xu": {
      "type": "integer",
      "description": "Bybit orderbook update id `u`, for diagnostics only."
    },
    "xseq": { "type": "integer", "description": "Bybit cross-topic sequence `seq`." },
    "bids": {
      "$ref": "#/$defs/levels",
      "description": "Descending by price. Size \"0\" deletes the level."
    },
    "asks": {
      "$ref": "#/$defs/levels",
      "description": "Ascending by price. Size \"0\" deletes the level."
    },
    "stale": { "type": "boolean", "default": false },
    "coalesced": { "type": "boolean", "default": false },
    "coalesced_count": { "type": "integer", "minimum": 1 }
  },
  "additionalProperties": false,
  "$defs": {
    "levels": {
      "type": "array",
      "items": {
        "type": "array",
        "minItems": 2,
        "maxItems": 2,
        "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" }
      }
    }
  }
}
```

### 14.2 `TradesBatch`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/trades.schema.json",
  "title": "trades.{symbol}",
  "type": "object",
  "required": ["symbol", "trades", "big_trade_threshold"],
  "properties": {
    "symbol": { "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" },
    "trades": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["ts_ms", "price", "size", "side"],
        "properties": {
          "id": { "type": "string" },
          "ts_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
          "price": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "size": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "side": {
            "$ref": "cv://ws/v1/common.schema.json#/$defs/side",
            "description": "Taker/aggressor side, taken directly from Bybit `S`."
          },
          "is_block_trade": { "type": "boolean", "default": false },
          "is_liquidation": { "type": "boolean", "default": false },
          "cluster_size": { "type": "integer", "minimum": 1, "default": 1 },
          "is_big_trade": {
            "type": "boolean",
            "default": false,
            "description": "The big-trade engine's flag against the effective threshold (24 §2.10); never recomputed by a client. On a cluster, true when any member print is flagged: the engine exposes no cluster-level evaluation, only per-print flags (§6.1)."
          },
          "tick_direction": { "enum": ["PlusTick", "ZeroPlusTick", "MinusTick", "ZeroMinusTick"] }
        },
        "additionalProperties": false
      }
    },
    "dropped": {
      "type": "integer",
      "minimum": 0,
      "description": "Prints filtered out by `min_size` since the previous frame, plus any shed when more items than the option set's pending bound waited for one frame (§6.1); never silent."
    },
    "big_trade_threshold": {
      "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal",
      "description": "The engine's current effective big-trade threshold for the symbol, absolute: base units in `absolute_size` mode, USDT in `notional` and `percentile` (§6.1). Every frame of the `trades` publisher (E22-T02, #654) carries it. A kind-3 body has no slot for it (§3.4): a binary client keeps the value from `sub_ok.effective` and the latest structured frame."
    },
    "cap_active": {
      "type": "boolean",
      "default": false,
      "description": "The engine's over-flagging cap is in force for the symbol (24 §2.10; E22-S02, #715): level state, on every frame while capped, and absent or false otherwise (§6.1). A kind-3 body has no slot for it (§3.4)."
    },
    "flagged_fraction": {
      "type": "string",
      "pattern": "^(0([.][0-9]+)?|1([.]0+)?)$",
      "description": "While capped: the flagged share of the trailing window's prints at the latest threshold refresh, a decimal string from 0 to 1. The engine re-tests the cap at every refresh with no hysteresis, so the share is above 0.2 at every refresh that keeps the cap (24 §2.10)."
    },
    "suggested_value": {
      "type": "string",
      "pattern": "^[0-9]+([.][0-9]+)?$",
      "description": "While capped: the advisory's suggested value, in the configured mode's unit (24 §2.10 `BigTradeAdvisoryEvent.suggested_value`). In `absolute_size` and `notional` modes it is the trailing window's p80, which would flag at most 20 %. In `percentile` mode it is the configured percentile, unchanged, because raising it does not end the over-flagging; the cap is the remedy. A non-negative decimal string."
    },
    "threshold_abs": {
      "type": "string",
      "pattern": "^[0-9]+([.][0-9]+)?$",
      "description": "While capped: the engine's threshold before the cap, absolute, as the advisory's `threshold_abs` (24 §2.10). In `absolute_size` and `notional` modes it is the configured value; in `percentile` mode it is the estimated level of the configured percentile. It sits beside the effective `big_trade_threshold`, in the same unit: a non-negative decimal string."
    },
    "coalesced": { "type": "boolean", "default": false },
    "coalesced_count": {
      "type": "integer",
      "minimum": 1,
      "description": "Source batches this frame appended (§8.6)."
    }
  },
  "if": { "properties": { "cap_active": { "const": true } }, "required": ["cap_active"] },
  "then": { "required": ["flagged_fraction", "suggested_value", "threshold_abs"] },
  "else": {
    "not": {
      "anyOf": [
        { "required": ["flagged_fraction"] },
        { "required": ["suggested_value"] },
        { "required": ["threshold_abs"] }
      ]
    }
  },
  "additionalProperties": false
}
```

### 14.3 `BarsBatch`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/bars.schema.json",
  "title": "bars.{symbol}.{bar_type}.{param}",
  "type": "object",
  "required": ["symbol", "bar_type", "param", "bars"],
  "properties": {
    "symbol": { "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" },
    "bar_type": { "$ref": "cv://ws/v1/common.schema.json#/$defs/barType" },
    "param": { "type": "string", "maxLength": 24 },
    "bars": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["generation", "index", "t_ms", "o", "h", "l", "c", "v", "confirm"],
        "properties": {
          "generation": {
            "type": "integer",
            "minimum": 0,
            "description": "ADR-0033 series generation (= epoch): an opaque id that a builder cold start or a rebuild replaces, normally with a higher one; index restarts inside it. Compare for equality only: a change in either direction is a new epoch. Never read it as a time. Part of the coalescing key (§8.2)."
          },
          "index": {
            "type": "integer",
            "minimum": 0,
            "description": "Bar index, strictly increasing within a generation; with generation, the coalescing key (§8.2). t_ms may repeat for non-time bars."
          },
          "t_ms": {
            "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs",
            "description": "Bar open time."
          },
          "close_t_ms": {
            "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs",
            "description": "Present for non-time bars."
          },
          "o": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "h": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "l": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "c": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "v": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "turnover": {
            "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal",
            "description": "Price × qty, an exact decimal string. CVWB kind 4 rounds it half-even to qty_scale (§3.4)."
          },
          "trades": { "type": "integer", "minimum": 0 },
          "confirm": {
            "type": "boolean",
            "description": "False for the in-progress bar. A client MUST NOT treat it as closed."
          },
          "amended": {
            "type": "boolean",
            "default": false,
            "description": "Optional. True when a late trade re-closed an already-confirmed bar at this (generation, index); the client replaces the stored bar by key and re-renders (§8.2). Structured payloads only: binary records carry no amended bit, so a frame that carries an amended close is always sent structured, even on a binary subscription (§3.4)."
          },
          "gap_before": {
            "type": "boolean",
            "default": false,
            "description": "Optional. True when a discontinuity in the series precedes this bar (24 §3.3): for a time bar, intervals with no print before it; for a range bar, a price jump of at least two range widths. Not data loss: that is tape_gap. Kind 4 carries it as flags bit1 (§3.4). Absent means false (22 `Bar.gap_before`)."
          },
          "partial": {
            "type": "boolean",
            "default": false,
            "description": "Optional. True when the bar is not built from a complete tape window (24 §3.1), such as the first bar a builder forms after it starts inside the bar's window. Kind 4 carries it as flags bit2 (§3.4). Absent means false (22 `Bar.partial`)."
          },
          "tape_gap": {
            "type": "boolean",
            "default": false,
            "description": "Optional. True when the recorded trade tape had a gap affecting this bar (24 §3.1), so prints may be missing from it: the per-bar data-loss marker the E12 integrity statement binds to (#538). Kind 4 carries it as flags bit3 (§3.4). Absent means false: no marker recorded (22 `Bar.tape_gap`)."
          },
          "delta": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "cvd": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "min_delta": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "max_delta": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" }
        },
        "additionalProperties": false
      }
    },
    "coalesced": { "type": "boolean", "default": false },
    "coalesced_count": { "type": "integer", "minimum": 1 }
  },
  "additionalProperties": false
}
```

`generation` is an opaque u64 epoch, not always `0`: a builder cold start moves a series to a new one, normally higher (24 §3.1, §3.5). Clients compare for equality; a change in either direction is a new epoch (§8.2). They never read it as a time.

The item's `gap_before`, `partial` and `tape_gap` are bar flags (22 `Bar`, 24 §3.1); its `partial` is unrelated to the CVWB header's `partial` chunk bit (§3.6). `gap_before` marks a discontinuity in the series, not data loss; data loss is `tape_gap` per bar and REST `meta.coverage_holes` per range. An absent flag reads `false`, meaning no marker recorded, so a server or a stored bar that predates them is read as unflagged (#5396).

`BarsBatch` has no `stale` field: a bars snapshot's staleness is `meta.stale` (§7.2, §13 `snapMeta`), the same in both encodings.

### 14.4 `FootprintUpdate`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/footprint.schema.json",
  "title": "footprint.{symbol}.{bar_type}.{param}",
  "type": "object",
  "required": ["symbol", "bar_type", "param", "bars"],
  "properties": {
    "symbol": { "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" },
    "bar_type": { "$ref": "cv://ws/v1/common.schema.json#/$defs/barType" },
    "param": { "type": "string", "maxLength": 24 },
    "tick_size": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
    "price_grouping": { "type": "integer", "minimum": 1 },
    "bars": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["generation", "index", "t_ms", "cells"],
        "properties": {
          "generation": {
            "type": "integer",
            "minimum": 0,
            "description": "ADR-0033 series generation (= epoch), as for the `bars[]` item (§14.3): an opaque id that a builder cold start or a rebuild replaces, normally with a higher one; index restarts inside it. Compare for equality only: a change in either direction is a new epoch. Never read it as a time. Part of the bar key (§8.2)."
          },
          "index": {
            "type": "integer",
            "minimum": 0,
            "description": "Bar index, strictly increasing within a generation; with generation, the bar key (§8.2), which also joins this bar to the same bar on the series' bars topic (§6.1). t_ms may repeat for non-time bars."
          },
          "t_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
          "close_t_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
          "confirm": { "type": "boolean" },
          "poc_price": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "value_area_high": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "value_area_low": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "delta": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "unfinished_auction": {
            "type": "object",
            "properties": { "high": { "type": "boolean" }, "low": { "type": "boolean" } },
            "additionalProperties": false
          },
          "cells": {
            "type": "array",
            "items": {
              "type": "object",
              "required": ["price", "bid_volume", "ask_volume"],
              "properties": {
                "price": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                "bid_volume": {
                  "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal",
                  "description": "Volume traded into the bid (taker sells)."
                },
                "ask_volume": {
                  "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal",
                  "description": "Volume traded into the ask (taker buys)."
                },
                "delta": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                "total_volume": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                "trades": { "type": "integer", "minimum": 0 },
                "is_poc": { "type": "boolean", "default": false }
              },
              "additionalProperties": false
            }
          },
          "imbalances": {
            "type": "array",
            "items": {
              "type": "object",
              "required": ["price", "direction", "ratio"],
              "properties": {
                "price": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                "direction": { "$ref": "cv://ws/v1/common.schema.json#/$defs/side" },
                "ratio": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                "stacked": { "type": "boolean", "default": false },
                "stack_size": { "type": "integer", "minimum": 1 },
                "estimated": { "type": "boolean", "default": false }
              },
              "additionalProperties": false
            }
          }
        },
        "additionalProperties": false
      }
    },
    "coalesced": { "type": "boolean", "default": false },
    "coalesced_count": { "type": "integer", "minimum": 1 }
  },
  "additionalProperties": false
}
```

### 14.5 `HeatmapColumn`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/heatmap.schema.json",
  "title": "heatmap.{symbol}",
  "type": "object",
  "required": ["symbol", "time_bucket_ms", "columns"],
  "properties": {
    "symbol": { "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" },
    "time_bucket_ms": {
      "enum": [100, 250, 500, 1000, 5000],
      "description": "Effective bucket in force, echoing what the client derived per §6.1.1 (or 500 if the client sent none)."
    },
    "price_grouping": { "type": "integer", "minimum": 1 },
    "depth": { "$ref": "cv://ws/v1/common.schema.json#/$defs/depth" },
    "columns": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["t_ms", "price_min", "price_step", "bids", "asks"],
        "properties": {
          "t_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
          "price_min": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "price_step": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "bids": {
            "type": "array",
            "items": { "type": "number", "minimum": 0 },
            "maxItems": 512,
            "description": "Resting bid size per price row, ascending from `price_min`."
          },
          "asks": { "type": "array", "items": { "type": "number", "minimum": 0 }, "maxItems": 512 },
          "samples": {
            "type": "integer",
            "minimum": 0,
            "description": "Book states aggregated into the column (24 §6.1). Present only when lower than the bucket's native count, the 100 ms deadlines inside it (a stall or gap; 0 is a column the engine missed, 24 §6.3); absent on a complete column."
          },
          "off_window_bid_qty": {
            "type": "number",
            "minimum": 0,
            "description": "Resting bid size outside the column's price window (24 §6.2 step 4). Present only when non-zero, and so only on the structured wire."
          },
          "off_window_ask_qty": {
            "type": "number",
            "minimum": 0,
            "description": "As `off_window_bid_qty`, for asks."
          },
          "complete": {
            "type": "boolean",
            "description": "False while the time bucket is still accumulating."
          }
        },
        "additionalProperties": false
      }
    },
    "max_value": { "type": "number" },
    "estimated": { "type": "boolean", "default": false },
    "coalesced": { "type": "boolean", "default": false },
    "coalesced_count": { "type": "integer", "minimum": 1 }
  },
  "additionalProperties": false
}
```

**Complete column (BQ-8; the one definition).** A column is complete when its `samples` equals its bucket's native sample count: the native `column_ms` deadlines (100 ms, 24 §6.1, `HeatmapGridSpec`) that fall inside the bucket, so a 500 ms bucket has 5, and 250 ms buckets alternate 2 and 3. `samples` is present on a column only when it is lower than that count (a stall or a gap, including 0), and `off_window_bid_qty` and `off_window_ask_qty` are present only when non-zero. A heatmap window in which any column carries `samples` or a non-zero off-window total leaves structured; one in which none does may leave as kind-6 frames (§3.4, §8.6), which carry neither.

### 14.6 `ProfileUpdate`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/profile.schema.json",
  "title": "profile.{symbol}.{kind}",
  "type": "object",
  "required": ["symbol", "kind", "profiles"],
  "properties": {
    "symbol": { "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" },
    "kind": { "enum": ["volume", "delta", "tpo"] },
    "split": { "enum": ["composite", "session", "fixed"] },
    "profiles": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["period_start_ms", "rows"],
        "properties": {
          "period_start_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
          "period_end_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
          "total_volume": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "poc_price": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "value_area_high": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "value_area_low": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "naked_poc": { "type": "boolean" },
          "rows": {
            "type": "array",
            "items": {
              "type": "object",
              "required": ["price", "volume"],
              "properties": {
                "price": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                "volume": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                "buy_volume": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                "sell_volume": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                "delta": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                "tpo_count": { "type": "integer", "minimum": 0 }
              },
              "additionalProperties": false
            }
          },
          "hvn": {
            "type": "array",
            "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" }
          },
          "lvn": {
            "type": "array",
            "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" }
          }
        },
        "additionalProperties": false
      }
    }
  },
  "additionalProperties": false
}
```

### 14.7 `MetricsUpdate`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/metrics.schema.json",
  "title": "metrics.{symbol}",
  "type": "object",
  "required": ["symbol", "series"],
  "properties": {
    "symbol": { "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" },
    "bar_type": { "$ref": "cv://ws/v1/common.schema.json#/$defs/barType" },
    "param": { "type": "string" },
    "series": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["metric", "t_ms", "v"],
        "properties": {
          "metric": {
            "enum": [
              "cvd",
              "delta",
              "min_max_delta",
              "trades_per_sec",
              "volume_per_sec",
              "book_updates_per_sec",
              "tape_acceleration",
              "imbalance_ratio",
              "absorption",
              "exhaustion",
              "iceberg",
              "stop_run",
              "adx",
              "atr",
              "hurst",
              "regime",
              "vwap",
              "open_interest_delta",
              "funding_basis",
              "liquidation_intensity"
            ]
          },
          "t_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
          "v": {
            "oneOf": [
              { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
              { "type": "null" }
            ]
          },
          "unit": {
            "enum": ["base_volume", "index", "ratio", "confidence", "usd", "price", "count"]
          },
          "estimated": {
            "type": "boolean",
            "default": false,
            "description": "True for heuristic metrics (iceberg, stop_run, absorption, exhaustion)."
          },
          "params": { "type": "object", "additionalProperties": true },
          "meta": {
            "type": "object",
            "additionalProperties": true,
            "description": "Event detail for event-like metrics, e.g. {price, side, reloads}."
          }
        },
        "additionalProperties": false
      }
    },
    "coalesced": { "type": "boolean", "default": false },
    "coalesced_count": { "type": "integer", "minimum": 1 }
  },
  "additionalProperties": false
}
```

### 14.8 `TickerUpdate`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/ticker.schema.json",
  "title": "ticker.{symbol} / ticker",
  "type": "object",
  "required": ["tickers"],
  "properties": {
    "tickers": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["symbol", "last_price", "ts_ms"],
        "properties": {
          "symbol": { "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" },
          "last_price": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "mark_price": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "index_price": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "bid1_price": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "bid1_size": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "ask1_price": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "ask1_size": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "price_change_pct_24h": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "high_24h": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "low_24h": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "volume_24h": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "turnover_24h": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "open_interest": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "open_interest_value": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "funding_rate": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "next_funding_time_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
          "ts_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
          "stale": { "type": "boolean", "default": false }
        },
        "additionalProperties": false
      }
    },
    "coalesced": { "type": "boolean", "default": false },
    "coalesced_count": { "type": "integer", "minimum": 1 }
  },
  "additionalProperties": false
}
```

**Per-item `stale` and the 24 h range (E08-T08).** An item's `stale` is `true` while its symbol's
merged ticker state is older than 5 s, the ticker staleness threshold of the ingestion stream
(20 §3.1): no upstream push has reached the symbol for that long. When a symbol crosses it, the
server sends its item once more, with the last values and `stale: true`, under the subscription's
throttle; the next fresh push clears the flag, as its item carries `stale: false` or no `stale`,
which a client reads as `false`. A `snap` item whose state is already that old carries
`stale: true`. The flag is per symbol: a batched frame can mix stale and fresh items, and
`meta.stale` (§7.2) does not summarise them. `high_24h` and `low_24h` are the highest and lowest
traded price of the last 24 h, from Bybit's `highPrice24h` and `lowPrice24h`. An item carries both
whenever its symbol's merged state has them and leaves them out, never `null`, otherwise; they
stay optional, so a merged state is complete without them (24 §2.3).

### 14.9 `LiquidationBatch`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/liquidations.schema.json",
  "title": "liquidations.{symbol} / liquidations",
  "type": "object",
  "required": ["liquidations"],
  "properties": {
    "liquidations": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["symbol", "ts_ms", "side", "price", "size"],
        "properties": {
          "symbol": { "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" },
          "ts_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
          "side": { "$ref": "cv://ws/v1/common.schema.json#/$defs/side" },
          "price": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "size": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "notional_usd": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "cluster_size": { "type": "integer", "minimum": 1, "default": 1 }
        },
        "additionalProperties": false
      }
    },
    "note": {
      "type": "string",
      "description": "Bybit batches at most one allLiquidation push per symbol per 500 ms; counts are lower bounds."
    }
  },
  "additionalProperties": false
}
```

### 14.10 `IndicatorSeriesBatch`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/indicators.schema.json",
  "title": "indicators.{symbol}.{bar_type}.{param}",
  "type": "object",
  "required": ["symbol", "bar_type", "param", "instances"],
  "properties": {
    "symbol": { "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" },
    "bar_type": { "$ref": "cv://ws/v1/common.schema.json#/$defs/barType" },
    "param": { "type": "string", "maxLength": 24 },
    "instances": {
      "type": "array",
      "description": "A snapshot holds every instance of the subscription (at most 8); a d holds those with a new or amended point.",
      "items": {
        "type": "object",
        "required": ["key", "indicator", "params", "outputs", "build_version", "points"],
        "properties": {
          "key": { "type": "string", "pattern": "^[0-9a-f]{64}$" },
          "indicator": { "type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$" },
          "params": {
            "type": "object",
            "additionalProperties": { "type": ["number", "string", "boolean"] }
          },
          "outputs": {
            "type": "array",
            "minItems": 1,
            "items": { "type": "string", "pattern": "^[a-z][a-z0-9_]{0,31}$" }
          },
          "build_version": { "type": "integer", "minimum": 1 },
          "points": {
            "type": "array",
            "maxItems": 1000,
            "items": {
              "type": "object",
              "required": ["generation", "index", "t_ms", "v"],
              "properties": {
                "generation": {
                  "type": "integer",
                  "minimum": 0,
                  "description": "The bar's series generation, as on bars.* (§14.3); compare for equality only."
                },
                "index": { "type": "integer", "minimum": 0 },
                "t_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
                "v": {
                  "type": "array",
                  "minItems": 1,
                  "items": {
                    "oneOf": [
                      { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                      { "type": "null" }
                    ]
                  },
                  "description": "One value per output, in outputs order (below); null when there is none."
                },
                "amended": { "type": "boolean", "default": false }
              },
              "additionalProperties": false
            }
          }
        },
        "additionalProperties": false
      }
    },
    "coalesced": { "type": "boolean", "default": false },
    "coalesced_count": { "type": "integer", "minimum": 1 }
  },
  "additionalProperties": false
}
```

`key` is the instance's `spec_hash` (24 §7.4) and `build_version` the kernel build that computed its points (IR-20). `outputs` are the descriptor's output ids (22 `IndicatorDescriptor.outputs`), in the order of each point's `v`. A point is keyed by `(key, generation, index)` (§8.2); `t_ms` is its bar's open time, which non-time bars can share, and `amended` marks a point a late trade changed (§6.1). A value is the kernel's float64 written as its shortest round-trip digits (Python `repr`, JavaScript `Number.prototype.toString`) in plain positional form, with no exponent, and `-0` as `0`: `1e-7` is `"0.0000001"`. Parsed with `float()` or `Number()`, it is the same float64, so a client can compare the worker mirror with the kernel bit for bit (ADR-0034). An output with no value (warmup, a zero divisor) is `null`, never `0` and never `NaN`. The structured form is the only form: the topic has no binary form (§6.1).

---

## 15. JSON Schemas — private data payloads

Every private payload carries `environment` so a UI showing live and demo side by side can never
confuse them (arch P9), and every entity carries `updated_at_ms` so late-arriving frames can be
discarded rather than applied out of order; an entity whose `updated_at_ms` equals the stored one
replaces it (the later frame wins).

### 15.1 `OrderUpdate`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/orders.schema.json",
  "title": "orders",
  "type": "object",
  "required": ["orders"],
  "properties": {
    "orders": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["id", "exchange_account_id", "symbol", "state", "updated_at_ms"],
        "properties": {
          "id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
          "exchange_account_id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
          "trade_group_id": {
            "oneOf": [{ "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" }, { "type": "null" }]
          },
          "trade_group_leg_id": {
            "oneOf": [{ "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" }, { "type": "null" }]
          },
          "parent_order_id": {
            "oneOf": [{ "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" }, { "type": "null" }]
          },
          "order_link_id": { "type": "string", "maxLength": 36 },
          "exchange_order_id": { "type": ["string", "null"] },
          "symbol": { "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" },
          "side": { "$ref": "cv://ws/v1/common.schema.json#/$defs/side" },
          "order_type": { "enum": ["market", "limit"] },
          "intent": {
            "enum": [
              "entry",
              "stop_loss",
              "take_profit",
              "scale_in",
              "scale_out",
              "flatten",
              "reverse",
              "algo_child"
            ]
          },
          "state": {
            "enum": [
              "new",
              "pending_submit",
              "submitted",
              "accepted",
              "partially_filled",
              "filled",
              "pending_cancel",
              "cancelled",
              "pending_amend",
              "rejected",
              "expired",
              "untracked",
              "triggered",
              "unknown",
              "quarantined",
              "killed",
              "held"
            ],
            "description": "The persisted order state (`order_state`); the chart-to-database mapping is in 24-internal-schemas.md §8.2 (added by E29-T03's implementation). Open-ended for readers: a client must not reject the frame or drop the order for a state it does not know; it shows the order as live (non-terminal) until its id arrives in `removed`. Adding a state is an additive change (C-6.3)."
          },
          "lifecycle_state": {
            "enum": [
              "draft",
              "validated",
              "submitting",
              "submitted",
              "triggered",
              "partially_filled",
              "cancel_pending",
              "amend_pending",
              "unknown",
              "quarantined",
              "untracked",
              "held",
              "filled",
              "cancelled",
              "rejected",
              "expired",
              "killed",
              null
            ],
            "description": "The B1 chart state of the order, verbatim (`OrderLifecycleState`); null until the OMS records it. Open-ended for readers, as `state` is: an unknown value reads as live, and adding one is an additive change (C-6.3)."
          },
          "qty": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "filled_qty": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "remaining_qty": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "price": {
            "oneOf": [
              { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
              { "type": "null" }
            ]
          },
          "avg_fill_price": {
            "oneOf": [
              { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
              { "type": "null" }
            ]
          },
          "time_in_force": { "enum": ["GTC", "IOC", "FOK", "PostOnly"] },
          "reduce_only": { "type": "boolean" },
          "close_on_trigger": { "type": "boolean" },
          "position_idx": { "enum": [0, 1, 2] },
          "trigger_price": {
            "oneOf": [
              { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
              { "type": "null" }
            ]
          },
          "trigger_by": { "enum": ["LastPrice", "MarkPrice", "IndexPrice", null] },
          "trigger_direction": { "enum": ["rise", "fall", null] },
          "take_profit": {
            "oneOf": [
              { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
              { "type": "null" }
            ]
          },
          "stop_loss": {
            "oneOf": [
              { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
              { "type": "null" }
            ]
          },
          "tpsl_mode": { "enum": ["Full", "Partial"] },
          "algo_kind": { "enum": ["none", "oco", "iceberg", "twap", "chase", "scaled", "bracket"] },
          "environment": { "$ref": "cv://ws/v1/common.schema.json#/$defs/environment" },
          "is_paper": { "$ref": "cv://ws/v1/common.schema.json#/$defs/isPaper" },
          "rejected_reason": { "type": ["string", "null"] },
          "change": {
            "enum": [
              "created",
              "submitted",
              "ack",
              "fill",
              "amend",
              "cancel",
              "reject",
              "expire",
              "reconcile"
            ],
            "description": "What caused this frame; drives UI animation and the order-timeline widget."
          },
          "updated_at_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" }
        },
        "additionalProperties": false
      }
    },
    "removed": {
      "type": "array",
      "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
      "description": "Order ids that left the open set (terminal state) and may be dropped from the live view."
    }
  },
  "additionalProperties": false
}
```

### 15.2 `PositionUpdate`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/positions.schema.json",
  "title": "positions",
  "type": "object",
  "required": ["positions"],
  "properties": {
    "positions": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["id", "exchange_account_id", "symbol", "side", "size", "updated_at_ms"],
        "properties": {
          "id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
          "exchange_account_id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
          "symbol": { "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" },
          "side": { "enum": ["long", "short", "flat"] },
          "position_idx": { "enum": [0, 1, 2] },
          "size": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "avg_price": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "mark_price": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "position_value": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "leverage": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "margin_mode": { "enum": ["cross", "isolated", "portfolio"] },
          "unrealised_pnl": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "realised_pnl_session": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "liq_price": {
            "oneOf": [
              { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
              { "type": "null" }
            ]
          },
          "bust_price": {
            "oneOf": [
              { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
              { "type": "null" }
            ]
          },
          "take_profit": {
            "oneOf": [
              { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
              { "type": "null" }
            ]
          },
          "stop_loss": {
            "oneOf": [
              { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
              { "type": "null" }
            ]
          },
          "trailing_stop": {
            "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal",
            "description": "Price distance, not a percentage (Bybit semantics)."
          },
          "tpsl_mode": { "enum": ["Full", "Partial"] },
          "native_stop_present": {
            "type": "boolean",
            "description": "False violates the safety invariant (arch P4); the OMS re-asserts the stop and raises a critical alert."
          },
          "trade_group_id": {
            "oneOf": [{ "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" }, { "type": "null" }]
          },
          "r_multiple": {
            "oneOf": [
              { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
              { "type": "null" }
            ]
          },
          "environment": { "$ref": "cv://ws/v1/common.schema.json#/$defs/environment" },
          "is_paper": { "$ref": "cv://ws/v1/common.schema.json#/$defs/isPaper" },
          "updated_at_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" }
        },
        "additionalProperties": false
      }
    },
    "removed": {
      "type": "array",
      "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
      "description": "Positions that went flat; applied after this frame's `positions` upserts."
    },
    "coalesced": { "type": "boolean", "default": false },
    "coalesced_count": { "type": "integer", "minimum": 1 }
  },
  "additionalProperties": false
}
```

### 15.3 `ExecutionUpdate`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/executions.schema.json",
  "title": "executions",
  "type": "object",
  "required": ["executions"],
  "properties": {
    "executions": {
      "type": "array",
      "items": {
        "type": "object",
        "required": [
          "id",
          "exec_id",
          "order_id",
          "exchange_account_id",
          "symbol",
          "side",
          "exec_qty",
          "exec_price",
          "ts_ms"
        ],
        "properties": {
          "id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
          "exec_id": {
            "type": "string",
            "description": "Exchange fill id; unique, used for dedupe."
          },
          "order_id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
          "exchange_account_id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
          "trade_group_id": {
            "oneOf": [{ "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" }, { "type": "null" }]
          },
          "symbol": { "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" },
          "side": { "$ref": "cv://ws/v1/common.schema.json#/$defs/side" },
          "exec_qty": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "exec_price": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "exec_value": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "fee": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "fee_rate": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "fee_coin": { "type": "string" },
          "is_maker": { "type": "boolean" },
          "exec_type": { "enum": ["Trade", "AdlTrade", "Funding", "BustTrade", "Settle"] },
          "exec_pnl": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "environment": { "$ref": "cv://ws/v1/common.schema.json#/$defs/environment" },
          "is_paper": { "$ref": "cv://ws/v1/common.schema.json#/$defs/isPaper" },
          "ts_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" }
        },
        "additionalProperties": false
      }
    }
  },
  "additionalProperties": false
}
```

### 15.4 `WalletUpdate`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/wallet.schema.json",
  "title": "wallet",
  "type": "object",
  "required": ["balances"],
  "properties": {
    "balances": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["exchange_account_id", "coin", "equity", "updated_at_ms"],
        "properties": {
          "exchange_account_id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
          "coin": { "type": "string" },
          "equity": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "wallet_balance": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "available_balance": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "unrealised_pnl": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "realised_pnl_today": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "account_im_rate": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "account_mm_rate": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
          "risk_cap_usage": {
            "type": "object",
            "description": "Live usage against the account profile's risk caps; drives the risk gauge.",
            "properties": {
              "daily_loss_usd": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
              "daily_loss_limit_usd": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
              "open_positions": { "type": "integer" },
              "max_open_positions": { "type": "integer" },
              "locked_out_until_ms": {
                "oneOf": [
                  { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
                  { "type": "null" }
                ]
              }
            },
            "additionalProperties": false
          },
          "environment": { "$ref": "cv://ws/v1/common.schema.json#/$defs/environment" },
          "is_paper": { "$ref": "cv://ws/v1/common.schema.json#/$defs/isPaper" },
          "stale": { "type": "boolean", "default": false },
          "stale_since_ms": {
            "oneOf": [
              { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
              { "type": "null" }
            ]
          },
          "updated_at_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" }
        },
        "additionalProperties": false
      }
    },
    "health": {
      "type": "array",
      "items": {
        "type": "object",
        "required": [
          "exchange_account_id",
          "state",
          "reason",
          "heartbeat_age_ms",
          "rest_only",
          "changed_at_ms"
        ],
        "properties": {
          "exchange_account_id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
          "state": { "enum": ["healthy", "degraded", "down"] },
          "reason": {
            "enum": ["ws_heartbeat", "rest_only", "ws_silent", "no_success", "never_connected"]
          },
          "heartbeat_age_ms": { "type": ["integer", "null"], "minimum": 0 },
          "rest_only": { "type": "boolean" },
          "changed_at_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" }
        },
        "additionalProperties": false
      }
    },
    "coalesced": { "type": "boolean", "default": false },
    "coalesced_count": { "type": "integer", "minimum": 1 }
  },
  "additionalProperties": false
}
```

**Staleness and account health (E27-T04).** `stale` and `stale_since_ms` mirror REST
`balance_stale` and `balance_stale_since`. A `health` entry is REST `AccountHealth` for one
account, with `changed_at_ms` for `changed_at` and `heartbeat_age_ms` as of the frame's `ts`. Health
is reported apart from balances, so an account with no wallet snapshot is covered too: the snapshot
lists every monitored account of the subscription, and a delta carries an account's entry when
monitoring starts and on every `state` transition. A delta changes only what it carries: balance
items per `exchange_account_id` and `coin`, health entries per `exchange_account_id`, each
last-write-wins (§8.2); a delta that only reports health has an empty `balances`. Health rides on
`wallet` because `wallet` is narrowed to granted accounts (§6.3); `system` names an account only
in a list cut to the connection's grants (an `account_notice`, a kill switch, §15.9).

### 15.5 `TradeGroupUpdate`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/trade_groups.schema.json",
  "title": "trade_groups",
  "type": "object",
  "required": ["trade_groups"],
  "properties": {
    "trade_groups": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["id", "status", "updated_at_ms"],
        "properties": {
          "id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
          "client_group_ref": { "type": "string" },
          "symbol": { "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" },
          "side": { "$ref": "cv://ws/v1/common.schema.json#/$defs/side" },
          "intent": { "type": "string" },
          "status": {
            "enum": [
              "draft",
              "submitting",
              "partially_open",
              "open",
              "closing",
              "closed",
              "failed",
              "cancelled"
            ]
          },
          "atomicity": { "enum": ["best_effort", "all_or_none"] },
          "algo_kind": { "enum": ["none", "oco", "iceberg", "twap", "chase", "scaled", "bracket"] },
          "rule_id": {
            "oneOf": [{ "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" }, { "type": "null" }]
          },
          "legs": {
            "type": "array",
            "items": {
              "type": "object",
              "required": ["id", "exchange_account_id", "status"],
              "properties": {
                "id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
                "exchange_account_id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
                "account_profile_id": {
                  "oneOf": [
                    { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
                    { "type": "null" }
                  ]
                },
                "sequence_no": { "type": "integer" },
                "status": {
                  "enum": [
                    "pending",
                    "submitted",
                    "rejected",
                    "open",
                    "partially_filled",
                    "filled",
                    "cancelled",
                    "closed",
                    "error"
                  ]
                },
                "target_qty": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                "filled_qty": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                "avg_entry_price": {
                  "oneOf": [
                    { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                    { "type": "null" }
                  ]
                },
                "avg_exit_price": {
                  "oneOf": [
                    { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                    { "type": "null" }
                  ]
                },
                "native_sl_confirmed": { "type": "boolean" },
                "risk_usd": {
                  "oneOf": [
                    { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                    { "type": "null" }
                  ]
                },
                "realised_pnl": {
                  "oneOf": [
                    { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                    { "type": "null" }
                  ]
                },
                "fees_paid": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                "error": {
                  "oneOf": [
                    { "type": "null" },
                    {
                      "type": "object",
                      "required": ["code", "message"],
                      "properties": {
                        "code": { "type": "string" },
                        "message": { "type": "string" },
                        "exchange_ret_code": { "type": ["integer", "null"] },
                        "retryable": { "type": "boolean" }
                      },
                      "additionalProperties": false
                    }
                  ]
                }
              },
              "additionalProperties": false
            }
          },
          "totals": {
            "type": "object",
            "properties": {
              "requested_legs": { "type": "integer" },
              "submitted_legs": { "type": "integer" },
              "rejected_legs": { "type": "integer" },
              "filled_qty": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
              "target_qty": { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
              "realised_pnl": {
                "oneOf": [
                  { "$ref": "cv://ws/v1/common.schema.json#/$defs/decimal" },
                  { "type": "null" }
                ]
              }
            },
            "additionalProperties": false
          },
          "updated_at_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" }
        },
        "additionalProperties": false
      }
    }
  },
  "additionalProperties": false
}
```

**Who receives a group (E28-T05).** A group reaches a subscription only when its effective
`exchange_account_ids` hold every leg's account (SR-E28-21). It is never sent in part: a group the
caller may not see whole is never sent, as if it did not exist. `client_group_ref` stays declared in
the `v: 1` schema and is never populated on this topic (SR-E28-21); `listTradeGroups` and
`getTradeGroup` serve it only to the Owner and the group's creator. The `status` option keeps a
frame whose group status, before or after the change, is one it lists; a value outside
`TradeGroupStatus` matches nothing.

**Snapshot and deltas (E28-T05).** The snapshot holds the active groups (`submitting`,
`partially_open`, `open`, `closing`) with every leg. A delta holds `id`, `status`,
`updated_at_ms`, `totals` and the changed legs only. A terminal status is the group's last frame.
One delta per committed change, released through the 100 ms window, never merged (§8.2, #412).
A subscription gets at most one frame per change: a group that enters its view is sent whole
instead, as a snapshot item, on its creation and when the `status` option lists the status after
the change and not the one before. A group that enters by a final status (`closed`, `failed`,
`cancelled`) is sent whole as its first and last frame, so a `status` option that lists only final
statuses has an empty snapshot. A changed leg is sent whole, and a delta about the group alone
carries no `legs`. A leg's `error` is `null` when the leg stores neither a code nor a message, else
both, `""` standing for the one not stored.

**Start, resync and order (E28-T05).** A subscription made before the topic's model is loaded at
start is sent its pending `snap` (§7.7) once the load lands. A frame the server could not publish
re-snapshots every `trade_groups` subscription with reason `upstream_desync` (§7.4), from the model
the change already moved. `trade_groups` is published apart from an account event, so D18 holds it
behind a `positions` window open when it arrives (§16.1 S5).

### 15.6 `RuleUpdate`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/rules.schema.json",
  "title": "rules",
  "type": "object",
  "properties": {
    "rules": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["id", "mode", "updated_at_ms"],
        "properties": {
          "id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
          "name": { "type": "string" },
          "mode": { "enum": ["disabled", "simulate", "armed"] },
          "active_version_id": {
            "oneOf": [{ "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" }, { "type": "null" }]
          },
          "version": { "type": "integer" },
          "last_run_status": { "enum": ["running", "ok", "error", "aborted", "throttled", null] },
          "fire_count_24h": { "type": "integer" },
          "next_eligible_fire_at_ms": {
            "oneOf": [
              { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
              { "type": "null" }
            ],
            "description": "Set while a cooldown guard is active."
          },
          "updated_at_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" }
        },
        "additionalProperties": false
      }
    },
    "events": {
      "type": "array",
      "description": "Present only when subscribed with include_events: true.",
      "items": {
        "type": "object",
        "required": ["rule_id", "run_id", "kind", "ts_ms"],
        "properties": {
          "rule_id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
          "run_id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
          "kind": {
            "enum": [
              "evaluated",
              "suppressed",
              "action_sent",
              "action_result",
              "error",
              "started",
              "finished",
              "confirmation_pending",
              "confirmation_expired"
            ]
          },
          "ts_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
          "payload": { "type": "object", "additionalProperties": true }
        },
        "additionalProperties": false,
        "allOf": [
          {
            "if": { "properties": { "kind": { "const": "confirmation_pending" } } },
            "then": {
              "required": ["payload"],
              "properties": {
                "payload": {
                  "required": ["confirmation_id", "expires_at_ms"],
                  "properties": {
                    "confirmation_id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
                    "expires_at_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" }
                  },
                  "additionalProperties": false
                }
              }
            }
          },
          {
            "if": { "properties": { "kind": { "const": "confirmation_expired" } } },
            "then": {
              "required": ["payload"],
              "properties": {
                "payload": {
                  "required": ["confirmation_id", "reason"],
                  "properties": {
                    "confirmation_id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
                    "reason": { "enum": ["ttl", "restart"] }
                  },
                  "additionalProperties": false
                }
              }
            }
          }
        ]
      }
    }
  },
  "additionalProperties": false
}
```

**Confirmation events (E35-T14, #5006).** A fire of a rule with `limits.require_confirmation: true` that waits for a human (`24-internal-schemas.md` §11.5, "The confirmation queue") is announced by one `confirmation_pending` event, sent as the fire is queued: its `rule_id` and `run_id` name the rule and the fire, and its `payload` the confirmation's id (`22-api-openapi.yaml` `RuleFireConfirmation.id`, the id `confirmRuleFire` and `rejectRuleFire` take) and `expires_at_ms`, when its time runs out on the database's clock. A fire whose time runs out, or that a restart ends, is announced by one `confirmation_expired` event: `reason` `ttl` when its 60 s ran out, `restart` when a restart ended it. Neither payload carries a figure, an account or a parameter, and the schema above closes both. A confirmed, rejected or dropped fire sends no `confirmation_expired`: its outcome is the run's own `action_result` and `finished` events. The two kinds are announcements on the `rules` topic and are never `listRuleRunEvents` rows: `22-api-openapi.yaml`'s `RuleEvent.kind` keeps its seven kinds. They are additive (C-6.3), the `kind` of a `rules` frame's `events` being an open enum (§2.3, §16.5), and like every kind here they reach a subscription only with `include_events: true`; serving the topic's `events` to clients is E35-S06's (#865), so until it lands E35-T14 publishes them on the bus's `rules` domain only.

**Who receives a rule (#3488).** A `rules` frame, a `snap` or a `d`, reaches a connection only for a rule its principal may read over REST at that moment (`24-internal-schemas.md` §15.2, `04-security-program.md` §7.2.2 rows 24 and 25): the Owner role reads every rule; anyone else only a rule they own whose every version's accounts are all still among their view grants; a deleted rule is no one's. Another user's rule, whether it names accounts or none, is not theirs whatever their grants (C-12.4). One predicate decides it for both transports, `RulesManager._visible`, the check behind `GET /rules` and `GET /rules/{ruleId}`, applied per rule when the hub publishes the frame, to the principal as it is then (`ConnectionAuthz.apply_snapshot` swaps it in before the §9.5 re-evaluation), so a revoked grant ends the delivery of every rule that named it with no frame of its own. A frame already waiting in a pacing window (§8.1: the subscription's effective `throttle_ms` times the §8.3 class multiplier, 250 ms by default) leaves as it was judged, and a grants change that alters what a user may read re-snapshots their `rules` subscriptions (E35-S06). The family's account scope and the `exchange_account_ids` and `rule_ids` options only narrow it further, never widen it. The topic name holds no rule id (§6), so no `sub` is refused for the rules it names: its `sub_ok` is the same for a rule the caller may read, one they may not and one that does not exist, and `effective` echoes `rule_ids` as sent. The hub refuses a `rules` publish that names no such check (`SequencingHub.publish(viewer=)`), so no producer can leave it out.

### 15.7 `AlertUpdate`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/alerts.schema.json",
  "title": "alerts",
  "type": "object",
  "required": ["deliveries"],
  "properties": {
    "deliveries": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["id", "alert_id", "channel", "status", "message", "fired_at_ms"],
        "properties": {
          "id": { "type": "integer" },
          "alert_id": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" },
          "channel": { "enum": ["in_app", "email", "webhook", "push", "desktop"] },
          "status": { "enum": ["queued", "sent", "failed", "suppressed", "acked"] },
          "severity": { "enum": ["debug", "info", "warning", "error", "critical"] },
          "title": { "type": "string" },
          "message": { "type": "string" },
          "symbol": {
            "oneOf": [{ "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" }, { "type": "null" }]
          },
          "fired_at_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
          "acked_at_ms": {
            "oneOf": [
              { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
              { "type": "null" }
            ]
          },
          "error": { "type": ["string", "null"] }
        },
        "additionalProperties": false
      }
    },
    "unacked_count": { "type": "integer", "minimum": 0 }
  },
  "additionalProperties": false
}
```

### 15.8 `RecorderUpdate`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/recorder.schema.json",
  "title": "recorder",
  "type": "object",
  "required": ["overall", "symbols"],
  "properties": {
    "overall": { "enum": ["healthy", "degraded", "warning", "down"] },
    "role_restricted": { "type": "boolean" },
    "policy": {
      "type": "object",
      "required": [
        "autostart_delay_s",
        "autostop_grace_s",
        "max_symbols",
        "warn_pct",
        "autostop_pct",
        "halt_pct",
        "autorecord_enabled"
      ],
      "properties": {
        "autostart_delay_s": { "type": "integer", "minimum": 0 },
        "autostop_grace_s": { "type": "integer", "minimum": 0 },
        "max_symbols": { "type": "integer", "minimum": 1 },
        "warn_pct": { "type": "integer", "minimum": 1, "maximum": 100 },
        "autostop_pct": { "type": "integer", "minimum": 1, "maximum": 100 },
        "halt_pct": { "type": "integer", "minimum": 1, "maximum": 100 },
        "autorecord_enabled": { "type": "boolean" }
      },
      "additionalProperties": false
    },
    "connections": {
      "type": "array",
      "items": {
        "type": "object",
        "properties": {
          "endpoint": { "type": "string" },
          "state": { "enum": ["connecting", "connected", "degraded", "disconnected"] },
          "subscribed_topics": { "type": "integer" },
          "reconnects_last_hour": { "type": "integer" },
          "last_ping_ms": { "type": "integer" }
        },
        "additionalProperties": false
      }
    },
    "symbols": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["symbol", "state"],
        "properties": {
          "symbol": { "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" },
          "state": {
            "enum": ["idle", "starting", "recording", "degraded", "stopping", "stopped", "error"]
          },
          "reason": {
            "enum": ["manual", "chart_open", "position_open", "rule_dependency", "alert_dependency"]
          },
          "pinned": { "type": "boolean" },
          "lingering": { "type": "boolean" },
          "linger_until_ms": {
            "oneOf": [
              { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
              { "type": "null" }
            ]
          },
          "refusal": {
            "enum": ["symbol_cap", "disk_pressure", "chart_open", "position_open", null],
            "description": "Why the server refuses the next start (symbol_cap, disk_pressure) or stop (chart_open, position_open) of this symbol; null or absent when none. A role-restricted frame never carries position_open (R-I2). Open-ended for readers: adding a value is an additive change (C-6.3)."
          },
          "lag_ms": { "type": "integer" },
          "rows_last_hour": { "type": "integer" },
          "dropped_messages": {
            "type": "integer",
            "description": "Non-zero is an incident, not a warning."
          },
          "resyncs_last_hour": { "type": "integer" },
          "disk_bytes": { "type": "integer" },
          "last_event_at_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" }
        },
        "additionalProperties": false
      }
    },
    "ingest_rate_msgs_per_sec": { "type": "integer" },
    "write_backlog_rows": { "type": "integer" },
    "storage": {
      "type": "object",
      "properties": {
        "disk_free_bytes": { "type": "integer" },
        "daily_growth_bytes": { "type": "integer" },
        "cap_bytes": { "type": "integer", "minimum": 1 },
        "used_bytes": {
          "type": "integer",
          "minimum": 0,
          "description": "Recorded bytes (QuestDB plus Parquet), the meter's numerator over cap_bytes; not the volume's used space."
        },
        "level": { "enum": [0, 1, 2, 3] },
        "write_gate": { "enum": ["open", "closed"] },
        "write_gate_reason": {
          "enum": ["disk_halt", "volume_refused", null],
          "description": "Why the write gate is closed, null when open. Open-ended for readers: adding a value is an additive change (C-6.3)."
        },
        "accelerate_retention": { "type": "boolean" },
        "projected_full_at_ms": {
          "oneOf": [{ "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" }, { "type": "null" }]
        }
      },
      "additionalProperties": false
    }
  },
  "additionalProperties": false
}
```

**Recording status fields (E16-D02, #323; served by E16-T08, #492).** All are optional, so a frame
without them is valid (§2.3). A symbol in the stop grace window (B11 `lingering`) keeps its `state`
(`recording`, or `degraded` while a stream is unhealthy) and adds `lingering: true` and the
`linger_until_ms` deadline (null otherwise); it can already be past while the startup warm-up holds
stop decisions: show "stopping", never a negative count. `refusal` is the server's reason, never
derived from `reason`, null when none: `symbol_cap` or `disk_pressure` for a start it refuses (an
`idle` entry: a refused start has no row; from level 2, and on a refused volume, chart-open starts
only), `chart_open` or `position_open` for a stop it refuses (a position open never stops,
INV-B11-a; with both, `position_open`, so a protected symbol never reads as gated). `storage.level`
is the ladder step (0 normal, 1 warn, 2 autostop, 3 halt), latched with hysteresis: never derive it
from `used_bytes` and `cap_bytes`. `write_gate: "closed"` means rows of symbols without an open
position are dropped as gaps while the rest keep writing, so a symbol stays `recording`, gated; the
level is then 3 and `write_gate_reason` is `disk_halt`, or `volume_refused` when the recording
volume was refused at boot (root missing, unreadable or shared with backend state, SR-096), which
wins over `disk_halt`. `accelerate_retention` follows the ladder's own step, not `level`: on from
step 2, it holds until recorded bytes are below 75 % of `cap_bytes` and free space is above 25 % of
the volume, so it can outlive the step; a refused volume's `level: 3` does not turn it on.
`cap_bytes` is the `CV_DISK_CAP_GB` budget (× 10^9 bytes) for recorded bytes (QuestDB plus Parquet,
not the volume's used space), and `used_bytes` is those recorded bytes, the meter's numerator (the
sum of REST `tiers[]` `questdb` and `parquet`). `role_restricted: true` marks a role-reduced set
(R-I2): a missing symbol is unknown, never "not recording"; it follows role, not what was withheld,
and such a set never carries `refusal: "position_open"`, which would reveal a position. `policy` is
the recorder policy the server reads from its settings, the same fields as REST
`RecorderPolicySettings`: read-only and sent whole, so a client explains a countdown or a refusal
with it. `refusal` and `write_gate_reason` are open-ended for readers (C-6.3).

### 15.9 `SystemUpdate`

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/system.schema.json",
  "title": "system",
  "type": "object",
  "required": ["kind"],
  "properties": {
    "kind": {
      "enum": [
        "health",
        "kill_switch",
        "feature_flags",
        "exchange_state",
        "connection_quality",
        "shutdown_notice",
        "degraded_data",
        "clock_drift",
        "notice",
        "account_notice"
      ]
    },
    "severity": { "enum": ["debug", "info", "warning", "error", "critical"] },
    "message": { "type": "string" },

    "health": { "enum": ["healthy", "degraded", "warning", "down"] },
    "components": {
      "type": "array",
      "items": {
        "type": "object",
        "properties": {
          "name": { "type": "string" },
          "state": { "enum": ["healthy", "degraded", "warning", "down"] },
          "detail": { "type": "string" },
          "last_good_at": { "type": "string", "format": "date-time" }
        },
        "additionalProperties": false
      }
    },

    "kill_switch": { "$ref": "#/$defs/killSwitch" },
    "actions": {
      "type": "object",
      "properties": {
        "orders_cancelled": { "type": "integer" },
        "positions_flattened": { "type": "integer" },
        "rules_disarmed": { "type": "integer" }
      },
      "additionalProperties": false
    },

    "feature_flags": { "type": "object", "additionalProperties": true },

    "exchange": {
      "type": "object",
      "properties": {
        "public_ws": { "enum": ["connected", "connecting", "resyncing", "disconnected"] },
        "private_ws": { "enum": ["connected", "connecting", "resyncing", "disconnected"] },
        "rest": { "enum": ["healthy", "degraded", "rate_limited", "down"] },
        "rate_budget_free_pct": { "type": "number", "minimum": 0, "maximum": 100 }
      },
      "additionalProperties": false
    },
    "public_ws": { "enum": ["connected", "connecting", "resyncing", "disconnected"] },
    "private_ws": { "enum": ["connected", "connecting", "resyncing", "disconnected"] },
    "affected_symbols": {
      "type": "array",
      "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" }
    },

    "class": { "enum": ["healthy", "lagging", "saturated", "overflowing"] },
    "queue_pct": { "type": "number", "minimum": 0, "maximum": 100 },
    "rtt_ms": { "type": "integer", "minimum": 0 },
    "applied": {
      "type": "object",
      "properties": {
        "throttle_multiplier": { "type": "number" },
        "forced_coalesce": { "type": "boolean" },
        "degraded_topics": {
          "type": "array",
          "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/topic" }
        }
      },
      "additionalProperties": false
    },

    "reason": { "type": "string" },
    "exchange_account_ids": {
      "type": "array",
      "minItems": 1,
      "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" }
    },
    "changed_at_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
    "closing_in_ms": { "type": "integer" },
    "expected_downtime_ms": { "type": "integer" },
    "clock_offset_ms": { "type": "integer" },
    "degraded_topics": {
      "type": "array",
      "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/topic" }
    }
  },
  "additionalProperties": false,
  "$defs": {
    "killSwitch": {
      "type": "object",
      "required": ["engaged", "scope"],
      "properties": {
        "engaged": { "type": "boolean" },
        "scope": { "enum": ["global", "accounts"] },
        "exchange_account_ids": {
          "type": "array",
          "items": { "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" }
        },
        "engaged_at_ms": {
          "oneOf": [{ "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" }, { "type": "null" }]
        },
        "engaged_by": {
          "oneOf": [{ "$ref": "cv://ws/v1/common.schema.json#/$defs/uuid" }, { "type": "null" }]
        },
        "engaged_by_username": { "type": ["string", "null"] },
        "reason": { "type": ["string", "null"] }
      },
      "additionalProperties": false
    }
  }
}
```

**Break-glass notice (E09-S11, SR-023).** While an offline break-glass Owner reset is unresolved
(a critical `system_events` row with component `auth` and kind `break_glass_used`), a **first**
authentication receives one `system` frame of `kind: "notice"` right after `auth_ok`: `severity`
`critical`, a role-neutral `message` and `reason` `auth.break_glass_used`. Every role receives the
same frame; it names no user, and the details stay in `system_events`. An in-place re-auth does not
repeat it. The server reads the state at start-up and then every minute, never per connection, so
a resolved event stops the notice within a minute. Order entry keys on the `reason` code, never on
`severity` `critical`: this notice does not disable order entry, while a read-only code (below)
does. This uses the existing schema; no schema change.

**Read-only / degraded notice (E27-T02, E27-T03).** When the server's process read-only gate
changes — the mesh binding self-check, a KEK rotation, the credential key (KEK) being
unavailable or the stored-key self-check — every authenticated connection whose principal holds a
role (§15.9) receives a `system` frame of `kind: "notice"` using only the fields above:
`severity` (`critical` while trading is disabled, `info` when it is re-enabled), a role-neutral
`message`, and `reason` carrying the machine code. The code set is **open**; current values are
`secrets.kek_unavailable`, `secrets.kek_rotation`, `secrets.kek_rows_stranded`,
`net.public_binding_detected`, `net.off_mesh_binding_detected`,
`net.binding_check_failed`, `net.self_check_timed_out`, `net.binding_safe`,
`accounts.key_selfcheck_failed`, `accounts.key_verification_stale` and
`accounts.key_selfcheck_unavailable`. The last three are the stored-key self-check's:
`accounts.key_selfcheck_failed`: a stored key failed the key gate (`createApiKey`, steps 1 to 7);
`accounts.key_verification_stale`: a stored key has no passing check inside the check interval
plus 15 minutes (SR-E27-18); `accounts.key_selfcheck_unavailable`: the stored keys could not be
checked. They latch until a restart whose start-up check passes, and the notice and its message
name no key and no account. Two are the KEK rotation's (#2266): `secrets.kek_rotation`: a KEK
re-wrap run (`rewrapKek`) latched order entry before its first row; `secrets.kek_rows_stranded`:
the process started without a KEK version that unrevoked API key rows of its environment are
still wrapped under. The first latches until the restart that ends the rotation and the second
until a restart that finds no such row; neither notice names a key or an account. The clear-state
message is "Read-only mode cleared." It does not
claim trading is enabled, because the kill switch,
risk lockouts or a session downgrade may still block it. While the
gate is closed, the same notice is pushed right after `auth_ok` on a **first** authentication, so
a client connecting after the transition still disables order entry (CMP-092). It is not repeated
on an in-place re-auth. Internal details (listening addresses, remediation text) are never sent
to clients; they appear in logs and `/readyz` only. This uses the existing schema; no schema
change.

**Feature-flag and maintenance pushes (E42-T03).** After a flag write commits, every
authenticated connection that the flag's `visibility` admits receives a `system` frame of
`kind: "feature_flags"` within 2 s. `visibility` is a mandatory per-flag registry attribute with
no default: `all_roles`, or `owner_only` for a flag that only owner sessions receive
(`21-database-schema.md` §10.7 gives each flag's). These frames bypass the 1 s `system`
throttle (§8.1): flag writes are rare Owner-only actions, so they stay within the 2 s bound.
`feature_flags` carries **only the changed keys**, each resolved for that connection's user
exactly as `GET /admin/feature-flags` resolves it, so a client merges the frame into the set it
holds rather than replacing the set. A key the role may not see is omitted, and a frame left with
no key is not sent, so a manager or viewer never learns an owner-only key. The topic snapshot
carries the full set the role may see. Turning `maintenance.mode` on or off also sends
`kind: "notice"` to every connection within 2 s, with `reason` `maintenance.enabled` (severity
`warning`) or `maintenance.disabled` (severity `info`) and a role-neutral `message`. This uses
the existing schema; no schema change.

**Per-role filtering (SR-188, #2175).** Each connection gets its own view of a `system` frame,
decided when the frame is queued for it, under the principal applied at that moment. A role or
grant change (§9.5) or an in-place re-`auth` therefore applies to every later frame. A frame
left out takes no `s` (S3). The Owner receives every frame whole. A Manager or Viewer receives
`kind`, `severity`, `message` and the fields below for the frame's `kind`; any other field is
left out. So `message` must be role-neutral in every kind, as the notices above require. A frame
of any other `kind` is sent to nobody, and so is every frame to a connection whose principal
holds no role (the deny-all principal of a failed load, and every socket on the fake backend).
Such a frame, a `kill_switch` frame with no `kill_switch` object and a frame that breaks the
`exchange_account_ids` rule below are counted by `cv_ws_system_frames_withheld_total` (20 §12.1);
the last two are left out of every connection but the Owner's.

| `kind`               | Fields a Manager or Viewer also receives                                                                                                                                                                                             |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `health`             | `health`, `components` (each with only `name`, `state`, `last_good_at`; never `detail`, `04-security-program.md` §7.2.2 row 48), `exchange`, `clock_offset_ms`, `degraded_topics`, `kill_switch` and `feature_flags` (each as below) |
| `kill_switch`        | `kill_switch` with only `engaged`, `scope`, `engaged_at_ms` and the `exchange_account_ids` the connection's `account_scope` lists (or `[]`); a frame with no `kill_switch` object goes to the Owner only, counted as `invalid_body`  |
| `feature_flags`      | `feature_flags` with only the keys whose registry `visibility` admits the role, never one that no flag definition names; left out when none remains, and then a frame of this kind is not sent                                       |
| `exchange_state`     | `exchange`, `public_ws`, `private_ws`, `affected_symbols`                                                                                                                                                                            |
| `connection_quality` | `class`, `queue_pct`, `rtt_ms`, `applied`                                                                                                                                                                                            |
| `shutdown_notice`    | `reason`, `closing_in_ms`, `expected_downtime_ms`                                                                                                                                                                                    |
| `degraded_data`      | `degraded_topics`, `affected_symbols`                                                                                                                                                                                                |
| `clock_drift`        | `clock_offset_ms`                                                                                                                                                                                                                    |
| `notice`             | `reason`                                                                                                                                                                                                                             |
| `account_notice`     | `reason`, `changed_at_ms`, `exchange_account_ids` (cut to the connection's `account_scope`; a frame left with none is not sent, and one whose list names no account goes to the Owner only, counted as `invalid_body`)               |

So who engaged the kill switch (`engaged_by`, `engaged_by_username`), its free-text `reason`, the
`actions` counts, the accounts outside the connection's scope, the `owner_only` flag keys and any
key that no flag definition names reach the Owner only.

Likewise `exchange` (in `health` and `exchange_state`) reaches a Manager or Viewer with only
`public_ws`, `private_ws` and `rest`; `applied` (in `connection_quality`) with only
`throttle_multiplier`, `forced_coalesce` and `degraded_topics`. Every other property of either
object is the Owner's alone until this section lists it: `rate_budget_free_pct` (E42-T05, its
first producer, decides who may see it) and any property an object gains later.

An engaged kill switch covers a connection, as of that frame, when its `scope` is `global`, or when
the `exchange_account_ids` that connection receives is not empty. Under `scope: "accounts"` a frame
always carries `exchange_account_ids`, and a Manager's or Viewer's list names only the covered
accounts it may view, so `[]` means that none of this connection's accounts is covered (C12).

`auth_ok.kill_switch` (§4.3) is cut by the same rule, on a first `auth` and on an in-place re-`auth`,
and is left out for a connection whose principal holds no role (the field is optional, §13.4).

**Account notices (SR-E29-10, #3864).** A fact about one exchange account, or a few, is a frame of
`kind: "account_notice"` and of no other kind, the kill switch aside, which keeps the accounts it
covers in its own `kill_switch.exchange_account_ids` (above); the frame names an account only in its
`exchange_account_ids`. The frame carries `severity`, `message`, `reason` and
`exchange_account_ids` (the accounts it concerns, at least one), a frame of the `oms.` family also
`changed_at_ms` (below), and no other field. `reason` is a
machine code from an **open** set; current values are `oms.account_resyncing` (the account's private
stream was lost and its orders and positions are being re-read, E29-T05), `oms.account_desync`
(reconciliation found a difference and is correcting it, E29-T06), `oms.account_stale`
(reconciliation has failed for 2 minutes and order entry for the account is refused, E29-T06),
`oms.account_synced` (the account is reconciled and live again) and `profiles.changed` (a trading
profile of the account, or its default binding, was written, E28-T02). A client keys on `reason`,
never on `severity`, and a reason's family is the part before its first `.`. A frame of the `oms.`
family reports the state of each account it names, so a client keeps the latest reason of the `oms.`
family per account id, which `oms.account_synced` clears. A `profiles.changed` frame, sent with
`severity: "info"`, is an event and reports no state: it neither sets nor clears an account's `oms.`
state, a client that holds the account's profiles re-reads them through its own grants
(`GET /exchange-accounts/{accountId}/profiles`), and no client keeps anything for the frame itself.
A reason of an `account_notice` outside the `oms.` family is an event too, kept for nothing, until
this section names its family as state. `message` is one role-neutral sentence per `reason`: it
names no account (no label, id or exchange uid) and counts none. An account's state reaches a
Manager or Viewer in an `account_notice` and in no other field: no `health` value, `components[]`
item, `exchange` word, `private_ws` word or `degraded_topics` entry is derived from it.

The Owner receives an `account_notice` whole. A Manager or Viewer receives it with
`exchange_account_ids` cut to the accounts its `account_scope` lists (§4.3), and only when one
remains: otherwise nothing is queued for that connection, no `s` is taken (S3) and nothing is
counted, as for a `feature_flags` frame left with no key. An `account_notice` whose
`exchange_account_ids` is missing or names no account, and a frame of any other `kind` that carries
`exchange_account_ids`, go to the Owner only, counted as `invalid_body`. The cut is made when the
frame is queued, as for every `system` frame: a grant withdrawn or added applies to every later
frame, a frame already queued when a grant is withdrawn is not recalled (§9.5), and a connection
that authenticates or gains a grant later is not sent the notices before it, the `oms.` family's
replay at a first authentication (below) aside. The new kind and the
new field are additive (C-6.3): `system.kind` is an open enum (§16.5), so a client ignores a
`kind` it does not know.

A producer gives `exchange_account_ids` as a list of strings, each an account id as its canonical
lowercase UUID text (`str(UUID)`), never a set and never a `UUID` object, so the Owner's whole frame
encodes as every other connection's cut does. Each producer maps a `reason` to one `severity` and one
`message` through a closed table that its code pins, and never builds a `message` from data; the
one exception is `oms.account_desync`, whose severity is chosen by the pass's own finding, as below.
E29-T05's row is `oms.account_resyncing`. E29-T06's three rows are its contract (#914), and its
producer's table pins them once its wiring lands:

| Reason                  | Severity                                                                                         | Message                                                                          |
| ----------------------- | ------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------- |
| `oms.account_resyncing` | `warning`                                                                                        | "An account is resynchronising; its orders and positions are being verified."    |
| `oms.account_desync`    | `warning`; `critical` for a pass that found an open position with no stop and no record in force | "Reconciliation found a difference on an account and is correcting it."          |
| `oms.account_stale`     | `critical`                                                                                       | "Order entry on an account is refused: reconciliation has failed for 2 minutes." |
| `oms.account_synced`    | `info`                                                                                           | "An account is reconciled and live again."                                       |

When E29-T06's rows fire (the orchestrator's ruling of record on #914, BQ-6 and BQ-9; `24-internal-schemas.md` §8.5):

- `oms.account_desync` is sent once per pass that applied at least one correction to tracked state, never once per row. A correction is a step sent to an order, a position corrected, or a stop attached or restored. It is `critical` for a pass that found an open position with no exchange-side stop and no recorded stop in force: that pass pages P1, lists the position in its report, and leaves the attach to E32-T02. A pass whose only finding is such a position sends it at `critical` too, though it applied no correction (BQ-9 and BQ-6).
- `oms.account_stale` is sent once per episode, when the 2-minute window of failed fetches ends and the account's reconciliation job locks (`stale_lockout`), so its order entry is refused with `account_stale`. That once is B19's notice: the standing's untimed broadcast of the same lock comes first (the replay at connect, below).
- `oms.account_synced` is sent once, on the first clean pass after a desync or stale episode, never on every clean pass. A clean pass applied no correction, left nothing for the Owner and listed no error, so a pass that found such a naked position is never clean. A stale episode ends only by the operator's decision (`resolveReconciliation`), so its `synced` follows the first clean pass after it. A pass the private stream's resync requests (the `reconnect` trigger) opens an episode too (E29-S07, the orchestrator's ruling of 2026-11-03), so its clean pass, or the first clean pass after it, sends `oms.account_synced`, which ends the resync's `oms.account_resyncing`. A resync whose `reconnect` request finds the account's pass running or backing off gets no pass of its own, so its `oms.account_resyncing` holds until the account's next resync whose pass runs, a desync or lock episode's `synced`, or a restart; a resync during a running `reconnect` pass ends at that pass's `synced`. The stream's first connection and a rejected frame also request a `reconnect` pass, with no `oms.account_resyncing` before it, so `oms.account_synced` may name an account the client holds no state for, and such a frame starts and ends no episode.

**Replay at connect (E29-S07, #1028).** While an account's latest notice of the `oms.` family is
not `oms.account_synced`, that notice is pushed right after `auth_ok` and the `system` snap (§12.1)
on a **first** authentication, as the read-only notice is (E27-T02, above), with the
`changed_at_ms` it was sent with. A lock is replayed from the reconciliation standing
(`24-internal-schemas.md` §8.5, the stale rule), which B19's restored state rebuilds after a
restart, and never from a notice alone: while the standing holds the account, its frame is
`oms.account_stale`, with the time of the lock's notice when this process sent it and with no
`changed_at_ms` otherwise, never a restart's time; once the standing no longer holds it, its last
`oms.account_stale` is not replayed. A lock the standing gains with no notice of its own, one
B19's restored state rebuilds after a restart or one set ahead of B19's notice, is broadcast at
once as `oms.account_stale` with no `changed_at_ms`, one frame per account, so a socket that
authenticated before the lock learns it too; B19's notice, when one follows, gives the lock its
time. Only the lock is read from the standing: every other state of the family is the notice as
the server keeps it in memory, so after a restart a desync or a resync is not replayed until the
account's next notice. A resync ends as every state of the family does, at `oms.account_synced`,
which the clean pass the resync requests sends (above): a socket open during the drop is sent it
live, and a later first authentication replays nothing for the account. A resync whose request
finds the account's pass running or backing off is replayed until that `synced` comes, as the
`synced` rule above says (its next resync whose pass runs, a desync or lock episode, or a
restart).
Each frame names one account, its state keyed by the account
id, so no state crosses environments (C-2.11). It is cut as every `account_notice` is: the Owner
receives it whole, a Manager or Viewer only for the accounts its `account_scope` lists, and nothing
when none remains. It is not repeated on an in-place re-auth. A grant gained in place (§9.5) is not
replayed: until the account's next notice or the client's next connection its state is unknown to
the client, which shows E29-D03's interim for it (§4.1: refusals turn its controls T2). A view-as
switch (§9.6) reconnects the socket, so its first `auth_ok` replays the target's accounts, cut to
the target's scope. The client keeps a replayed frame as state, like any other frame of the family,
and keys it on the account, `reason` and `changed_at_ms` or its absence: a frame equal in all three
to the state it holds is that state again, never a new episode, so reconnecting shows one state.
A frame for the same account and `reason` that adds a time to the state the client holds is that
state with its time, never a new episode: the standing's untimed `oms.account_stale` and B19's
timed one that follows are one lock.

**The transition time (E29-S07, #1028).** A frame of the `oms.` family carries `changed_at_ms`
(epoch ms, the server's clock): when the account entered the state its `reason` names. Every live
notice of the family carries it, and a notice sent again for the same state (a later pass's
`oms.account_desync`) carries its own time. A lock broadcast as the standing gains it (above)
carries none until B19's notice gives it one, a restored lock's replay carries none, and a notice
whose clock cannot be read is sent without it rather than not at all. No
other family carries it, so a `profiles.changed` frame never does. It names no account and counts
nothing, so a Manager or Viewer receives it with the rest of its cut (the table above). The field
is optional and additive (C-6.3): a reader ignores a field it does not know (§2.3).

### 15.10 `MachineStateUpdate`

Payload of `machines.{entity}.state` (§6.4). The per-kind `context_summary` keys are the §6.4 table;
the schema below closes `context_summary` per `machine_kind`, and its `allOf` must equal that table.
`state`, `regions` and `tags` take the chart's own identifiers, so they are typed as identifiers
here and checked against the charts by the contract test, never restated (C-2.19).

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "cv://ws/v1/machines.schema.json",
  "title": "machines.{entity}.state",
  "type": "object",
  "required": [
    "machine_kind",
    "state",
    "tags",
    "degraded",
    "machine_hash",
    "environment",
    "updated_at_ms"
  ],
  "properties": {
    "machine_kind": {
      "enum": [
        "order",
        "trade_group",
        "leg",
        "oco",
        "iceberg",
        "twap",
        "chase",
        "alert",
        "recording",
        "replay",
        "book",
        "session",
        "live_gate",
        "kill_switch",
        "reconciliation",
        "risk_lockout"
      ]
    },
    "state": { "type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$" },
    "regions": {
      "type": "object",
      "description": "Parallel charts only: region id -> active top-level state of that region.",
      "minProperties": 2,
      "maxProperties": 4,
      "propertyNames": { "type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$" },
      "additionalProperties": { "type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$" }
    },
    "tags": {
      "type": "array",
      "maxItems": 32,
      "uniqueItems": true,
      "items": { "type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$" }
    },
    "degraded": {
      "type": "boolean",
      "description": "chain_trips latch: order-path commands are refused until acknowledged."
    },
    "machine_hash": { "type": "string", "pattern": "^[0-9a-f]{64}$" },
    "environment": { "$ref": "cv://ws/v1/common.schema.json#/$defs/environment" },
    "updated_at_ms": { "$ref": "cv://ws/v1/common.schema.json#/$defs/epochMs" },
    "context_summary": {
      "type": "object",
      "minProperties": 1,
      "properties": {
        "symbol": { "$ref": "cv://ws/v1/common.schema.json#/$defs/symbol" },
        "halted_by_kill": { "type": "boolean" },
        "recon_misses": { "type": "integer", "minimum": 0 },
        "severity": { "enum": ["debug", "info", "warning", "error", "critical"] },
        "delivery_attempts": { "type": "integer", "minimum": 0 },
        "storm_count": { "type": "integer", "minimum": 0 },
        "gap_count_24h": { "type": "integer", "minimum": 0 },
        "resync_count": { "type": "integer", "minimum": 0 },
        "mfa_satisfied": { "type": "boolean" },
        "step_up_failures": { "type": "integer", "minimum": 0 },
        "scope": { "enum": ["global", "accounts"] },
        "cancel_working": { "type": "boolean" },
        "flatten": { "type": "boolean" }
      },
      "additionalProperties": false
    }
  },
  "additionalProperties": false,
  "allOf": [
    {
      "if": { "properties": { "machine_kind": { "const": "order" } } },
      "then": {
        "properties": {
          "context_summary": {
            "propertyNames": { "enum": ["symbol", "halted_by_kill", "recon_misses"] }
          }
        }
      }
    },
    {
      "if": { "properties": { "machine_kind": { "const": "alert" } } },
      "then": {
        "properties": {
          "context_summary": {
            "propertyNames": { "enum": ["severity", "delivery_attempts", "storm_count"] }
          }
        }
      }
    },
    {
      "if": { "properties": { "machine_kind": { "const": "recording" } } },
      "then": {
        "properties": {
          "context_summary": { "propertyNames": { "enum": ["symbol", "gap_count_24h"] } }
        }
      }
    },
    {
      "if": { "properties": { "machine_kind": { "const": "book" } } },
      "then": {
        "properties": {
          "context_summary": { "propertyNames": { "enum": ["symbol", "resync_count"] } }
        }
      }
    },
    {
      "if": { "properties": { "machine_kind": { "const": "session" } } },
      "then": {
        "properties": {
          "context_summary": { "propertyNames": { "enum": ["mfa_satisfied", "step_up_failures"] } }
        }
      }
    },
    {
      "if": { "properties": { "machine_kind": { "const": "kill_switch" } } },
      "then": {
        "properties": {
          "context_summary": { "propertyNames": { "enum": ["scope", "cancel_working", "flatten"] } }
        }
      }
    },
    {
      "if": { "required": ["context_summary"] },
      "then": {
        "properties": {
          "machine_kind": {
            "enum": ["order", "alert", "recording", "book", "session", "kill_switch"]
          }
        }
      }
    }
  ]
}
```

**Health components (E42-T05).** `components[]` in `kind: "health"` frames uses the component
names of `GET /admin/health` (`HealthReport.components[].name`), so a snapshot read over REST and
the deltas pushed here agree. A component name the client does not know is passed through, never
dropped. `not_deployed` exists only in the REST report; here it is sent as `state: "healthy"` with
`detail: "not deployed"`, matching its rank for `overall`. `last_good_at` is the component's last
healthy observation (`HealthReport.components[].last_good_at`), omitted until there is one, so a
tile can be marked stale instead of showing an old value. `detail` may name internal
dependencies, so it is sent to Owner sessions only; manager and viewer sessions get each
component's `name`, `state` and `last_good_at`, never `detail` (`04-security-program.md` §7.2.2
row 48). The only schema change is the optional `last_good_at`, which is additive.

---

## 16. Conformance, limits and test matrix

### 16.1 Normative requirements (MUST)

**Server MUST:**

<!-- prettier-ignore -->
| #   | Requirement                                                                                          |
| --- | ---------------------------------------------------------------------------------------------------- |
| S1  | Emit exactly one `sub_ok` result per requested topic, in request order.                              |
| S2  | Emit a `snap` before any `d` on a newly-subscribed topic (unless `snapshot:false` was accepted).     |
| S3  | Increment `s` by exactly 1 per delivered frame per stream; never reuse or skip.                      |
| S4  | Never coalesce or throttle `orders` or `executions`.                                                 |
| S5  | Preserve causal order across private topics: `executions` → `orders` → `positions` → `trade_groups`. |
| S6  | Bound the outbound queue; never buffer unboundedly (arch P6).                                        |
| S7  | Re-evaluate authorisation on every grant change and emit `revoked` for affected topics.              |
| S8  | Tag heuristic payloads `estimated: true` (arch P10).                                                 |
| S9  | Tag replay frames `source: "replay"` / header flag bit2 and populate `wt`.                           |
| S10 | Emit only error codes from the §10.2 catalogue.                                                      |
| S11 | Send `bye` before every server-initiated close. The exceptions are in §4.4 and §9.4; on deadline expiry the flush is abandoned and the transport closes with no `bye`. |
| S12 | Reject unknown option keys rather than ignoring them.                                                |
| S13 | Refuse the upgrade before `accept` when §2.5 fails; never negotiate, read or authenticate first.     |
| S14 | Put `sp` only on a sampled `snap`/`d` while CV_TELEMETRY_ENABLED is on; draw it fresh from a CSPRNG. |
| S15 | Filter each `system` frame per connection before queueing it, as §15.9 says (SR-188).                |
| S16 | On a view-as session, authorise every `sub` in the target's scope, refuse every action frame with `view_as_read_only`, and close the session's sockets on every start or end of its context (§9.6). |

**Client MUST:**

| #   | Requirement                                                                                 |
| --- | ------------------------------------------------------------------------------------------- |
| C1  | Send `hello` as the first frame and `auth` before any subscription.                         |
| C2  | Track `s` per stream (`ch`, `rs`) and resync on any gap without patching around it.         |
| C3  | Never treat `confirm: false` bars as closed.                                                |
| C4  | Honour `effective` options rather than assuming its requested values.                       |
| C5  | Discard state on `snap` and on `ctl_ok` with `resnapshot: true`.                            |
| C6  | Reply `pong` within 10 s of a server `ping` (size and budget after `auth_ok`: §8.5).        |
| C7  | Use full-jitter backoff and not auto-reconnect on `1002`/`4400`/`4403`.                     |
| C8  | Throttle to ≥1 000 ms when the window is hidden; unsubscribe collapsed panes.               |
| C9  | Decouple rendering from frame arrival (`requestAnimationFrame`).                            |
| C10 | Validate the binary `magic`/`format_version`; bars bodies must match length exactly (§3.4). |
| C11 | Render replay data in visually distinct chrome.                                             |
| C12 | Disable order entry while a `kill_switch` covers it (§15.9) and on `shutdown_notice`.       |
| C13 | Read `meta.include_delta`; treat a kind-4 `delta = 0` as real only if it is `true` (§6.1).  |
| C14 | Replace the whole series on a `generation_swap` snap; never merge generations (§7.4, §8.2). |
| C15 | Accept either encoding, frame by frame, on a binary `bars` subscription (§3.4, §6.1).       |
| C16 | Decode each `bars` CVWB frame with its own header's `price_scale`/`qty_scale` (§3.4).       |
| C17 | Apply an amended close (always sent structured) by the §8.2 rule (§3.4).                    |
| C18 | Treat an unknown snap `reason` as a routine re-snapshot; never validate it (§7.4, §16.5).   |
| C19 | Binary `bars`: ignore `close_t_ms`/`min_delta`/`max_delta` wherever they appear (§3.4).     |
| C20 | Name a replay stream by `rs` in `resync`, `ctl`, `unsub`; read `sub_id`, `rs` when present. |
| C21 | Show the staleness badge while the stream's last `snap` has `meta.stale: true` (§7.2).      |
| C22 | After a successful step-up, re-`auth` every open socket in place with its new token (§4.1). |

**Contract change, 2026-10-17 (#3218).** A `resync` or `ctl` without `rs` names the live subscription of its `ch` only, and an `unsub` entry without it ends only that one (§5.3, §5.4, §7.5). Before, a `resync` or `ctl` fell back to a replay subscription when the `ch` had no live one, and an `unsub` ended the replay subscriptions of its `ch` too. This changes meaning (C-6.3) before the protocol freeze (#572), within `cv.v1`: a replay stream always has an `rs` the client knows, the old fallback was the defect of #3218, and no shipped client sends a `resync` today; the web client's S4 (#413, per #3166) will send `rs` on every one. The server applies it from the #3218 server slice on. This is an orchestrator contract decision (2026-10-17); the owner may override it.

**Contract change, 2026-10-19 (#415).** `account_scope` in `auth_ok` and `permission_change`, and the accounts of a kill-switch view (§15.9), list the grants that currently permit access, so a frozen grant is no longer listed (§4.3, §9.5). Before, each listed every view grant, a frozen one too. This changes meaning (C-6.3) before the protocol freeze (#572), within `cv.v1`: no frame shape changes, a `sub` naming a frozen account was already refused, and no shipped client reads the list for a decision (`apps/web` validates `account_scope`'s shape, keeps the kill-switch list in state, and reads neither to decide). This is an orchestrator contract decision (2026-10-19); the owner may override it.

**Contract change, 2026-10-20 (#3864).** `system` gains `kind: "account_notice"` and an optional top-level `exchange_account_ids`, and `system.kind` becomes an open enum (§15.9, §16.5; SR-E29-10). This is additive (C-6.3): no shipped client validates `kind` (`apps/web` reads it as a string) and no producer sends either yet (E29-T05 is the first). This is an orchestrator contract decision (2026-10-20); the owner may override it.

**Contract change, 2026-10-25 (#906).** `account_notice` gains the `reason` `profiles.changed`
(§15.9): a trading profile of an account, or its default binding, was written. It is an event, not a
state, so it leaves an account's `oms.` state as it was, and a client that holds the account's
profiles re-reads them through its own grants. §15.9's keep-the-latest rule now covers the `oms.`
family only, and any other reason of an `account_notice` is an event until §15.9 names its family as
state; nothing depended on the wider reading, since no other reason existed. E28-K01's spike (#968,
ADR-0040 Decision 3) chose this reason to carry a profile change to open tickets inside the frozen
topic list; its producer is #906's bridge from the internal bus event `ProfilesChanged`,
which #906's slice D3a adds to 24 §9.2 (account and profile ids and versions, never a value or an
actor), and E28-S01 (#971) consumes it. This is additive (C-6.3): `reason` is an open set, the
frame's fields and its cut to the connection's grants are unchanged, and no shipped client keeps a
state per `reason` yet. This is an orchestrator contract decision (2026-10-25); the owner may
override it.

**Contract change, 2026-10-30 (#914).** §15.9's table gains E29-T06's three `account_notice` rows:
`oms.account_desync`, `oms.account_stale` and `oms.account_synced`, each with its severity, its one
message and the rule for when it is sent. The section already named the three reasons. A
desync's severity is `critical` for a pass that found an open position with no stop and no record
in force, the one reason whose severity its producer chooses. This is additive (C-6.3): `reason`
is an open set, the frame's fields and its cut are unchanged, and no producer sends these rows
until E29-T06's wiring lands. It is the orchestrator's ruling of record on #914 (BQ-6, BQ-9).

**Contract change, 2026-11-02 (#1028).** An `account_notice` of the `oms.` family gains an optional
`changed_at_ms` (`epochMs`, §15.9): when the account entered the state its `reason` names. A first
authentication is sent each account's state of the family right after the `system` snap (the
replay at connect, §15.9), cut as every `account_notice` is; a lock the reconciliation standing
gains with no notice of its own is broadcast at once without the field; and the clean pass a
resync requests sends `oms.account_synced`, which ends the resync. This is additive (C-6.3): the
field is optional and a reader ignores a field it does not know (§2.3); a client keeps a replayed
frame as the state it holds, keyed on the account, `reason` and `changed_at_ms`; and the
`oms.account_synced` a resync's pass sends means what that reason always meant, so no frame a
client already handles changes meaning. It is the orchestrator's ruling of record on #1028 (BQ-6 (a) with its riders) and,
for the resync's end, its ruling of 2026-11-03; a lock gained after a socket's `auth_ok` is this
change's own decision.

### 16.2 Limits summary

| Limit                          | Value                                                                                                                                                                                                                                   |
| ------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Max subscriptions / connection | 200                                                                                                                                                                                                                                     |
| Max topics / `sub` frame       | 50 (a longer frame is refused whole, §5.2)                                                                                                                                                                                              |
| Max topics / `unsub` frame     | 50 (a longer frame is refused whole, §5.3)                                                                                                                                                                                              |
| Max symbols / connection       | 40                                                                                                                                                                                                                                      |
| Max `bars.*` / connection      | 16 (SR-E12-07, §6.1)                                                                                                                                                                                                                    |
| Max deep `book.*` / connection | 4 (`ws.max_deep_book_subs`), per connection, per (symbol, depth ≥200) and per live or replay session; excess → `subscription_limit` (§6.1); not in `welcome.limits`; its weight: the subscription quota rows below                      |
| Max `heatmap.*` specs / symbol | 4 distinct (`depth`, `price_grouping`, `time_bucket_ms`) specs, live, every user together; excess → `subscription_limit` (§6.1); not in `welcome.limits`; the per-user share: the quota rows below                                      |
| Max `heatmap.*` specs / server | 32, live, every symbol and user together (≈ 500 MiB at the cap, 15.6 MiB a spec: the 2 000-column ring of the row below × 512 rows, the grid's `rows` (24 §6.1), × 16 B); excess → `subscription_limit` (§6.1); not in `welcome.limits` |
| `heatmap` snapshot bound       | 2 000 columns, and half of `CV_WS_QUEUE_BYTES` in wire bytes and of `CV_WS_QUEUE_FRAMES` in frames, whichever is fewest columns, at the producer read (§6.1)                                                                            |
| Max `heatmap.*` / connection   | 8 (interim); live and replay alike; excess → `subscription_limit` (§6.1); not in `welcome.limits`                                                                                                                                       |
| Max `heatmap.*` / user         | 16 (interim); across the user's connections, the acting user (§9.6); excess → `subscription_limit`; not in `welcome.limits`                                                                                                             |
| Max `heatmap.*` specs / user   | 8 distinct (interim): (symbol, `depth`, `price_grouping`, `time_bucket_ms`) specs held by the user's subscriptions, each counted once; excess → `subscription_limit`; not in `welcome.limits`                                           |
| Heatmap specs / user / symbol  | 2 distinct per symbol, per user (interim); the acting user (§9.6); excess → `subscription_limit`; not in `welcome.limits`                                                                                                               |
| Heatmap spec points / server   | 1 280 (interim): the live specs' weights, each at its bucket in either encoding, every symbol and user together, beside the two count caps above; excess → `subscription_limit` (§6.1); not in `welcome.limits`                         |
| Quota points / connection      | 200 (interim); under §16.3's sustained target with its reference workspace as the `heatmap.*` weight row charges; §8.4's budget holds a column sent structured for its book; excess → `subscription_limit`; not in `welcome.limits`     |
| Quota points / user            | 400 (interim); across the user's connections, the acting user (§9.6); excess → `subscription_limit`; not in `welcome.limits`                                                                                                            |
| Quota point                    | 64 wire rows a second (interim): 1 KiB/s of 16 B heatmap rows (§3.4); a `structured` heatmap is weighed at three times its binary rows (the `heatmap.*` weight row)                                                                     |
| `heatmap.*` weight             | ⌈rows × frames a second ÷ the quota point⌉ (interim), ×3 if `structured` or `depth` > 256 × `price_grouping`; rows: the lesser of `rows` and twice `depth`; frames: faster of `time_bucket_ms` and `throttle_ms`, the latter a margin   |
| Deep `book.*` weight           | ⌈rows × publishes a second ÷ the quota point⌉ (interim): 5 levels a publish at depth 200, measured on the recorded BTCUSDT capture, rounded up; scaled by depth for 500, an extrapolation; 10 publishes a second                        |
| `indicators` server instances  | 8 per `sub`; 8 / user, 32 / symbol, 128 (§6.1)                                                                                                                                                                                          |
| Max connections / user         | 8                                                                                                                                                                                                                                       |
| Connect rate / user / minute   | 20 (first successful `auth`s, sliding 60 s)                                                                                                                                                                                             |
| Upgrade request line + headers | 32 KiB; past it `400` from the HTTP layer                                                                                                                                                                                               |
| Upgrade complete within        | 10 s of opening; else closed, unanswered                                                                                                                                                                                                |
| Sockets awaiting `auth_ok`     | 64 per process; the next gets `1013` (§4.3)                                                                                                                                                                                             |
| Max inbound frame              | 256 KiB; 8 KiB until `auth_ok`                                                                                                                                                                                                          |
| Max values / inbound frame     | 16 384, either encoding; JSON over-counted before decode (§3.6)                                                                                                                                                                         |
| Inbound frame weight           | one token, plus one per full 32 KiB, 4 096 values and (MessagePack) 512 containers (§3.6, §8.5)                                                                                                                                         |
| Per-user decode budget         | 192 at once, refilled at 12/s, shared by a user's sockets (§8.5)                                                                                                                                                                        |
| Fragments per inbound message  | 64; past it `1009`, no `bye` (§3.6)                                                                                                                                                                                                     |
| Charge per inbound fragment    | 64 B against the 260 KiB transport cap (§3.6)                                                                                                                                                                                           |
| Inbound frames / connection    | 256 at once, refilled at 64/s; then `4429` (§4.4)                                                                                                                                                                                       |
| Max `pong` after `auth_ok`     | 256 bytes; a larger one closes `1002` (§8.5)                                                                                                                                                                                            |
| Max envelope `id`              | 64 characters (any other `id` is dropped, §3.1)                                                                                                                                                                                         |
| Max outbound frame             | 4 MiB (snapshots chunked, bars `d` split)                                                                                                                                                                                               |
| Max `bars` frame span (kind 4) | 2³²−1 ms after the frame base (§3.6)                                                                                                                                                                                                    |
| Outbound queue budget          | 8 MiB or 2 000 frames                                                                                                                                                                                                                   |
| `bars.*` share of that budget  | 50 % of each limit (SR-E12-07, §8.4)                                                                                                                                                                                                    |
| Min throttle                   | 50 ms (0 ms only for `orders`/`executions`)                                                                                                                                                                                             |
| Client inbound rate            | 30/s, 300/min; `pong` budget 4/s, 8 at once (§8.5)                                                                                                                                                                                      |
| Rebuild budget (§7.5)          | 5/stream, 400/connection, 1 600/user, sliding 60 s                                                                                                                                                                                      |
| `ws.subscribe.denied` records  | 20 per connection, sliding 60 s (§4.3)                                                                                                                                                                                                  |
| Heartbeat interval / timeout   | 15 s / 45 s                                                                                                                                                                                                                             |
| Auth timeout                   | 10 s; 3 failed attempts; each auth call 6 s                                                                                                                                                                                             |
| Replay `history` caps          | bars ≤1 000, footprint ≤200, heatmap window ≤900 s                                                                                                                                                                                      |
| Terminal machine retention     | 60 s, at most 10 000 entries (oldest first)                                                                                                                                                                                             |
| Machine registry entries       | 20 000, live and terminal; new entity refused                                                                                                                                                                                           |
| Terminal sweep batch           | 64 removals a timer callback, the rest next turn                                                                                                                                                                                        |
| Machine audit queue            | 4 096 revoked frames; the oldest removal's dropped                                                                                                                                                                                      |

**Subscription quotas (E21-X02, #652).** Every quota row above is interim, for the Owner to ratify. A subscription is weighed from its validated, effective options, at `sub` and at each `ctl` that changes them (§5.4), in quota points; every other family weighs nothing, and the `system` topic is never charged. A `structured` `heatmap.*` subscription weighs three times its binary weight, the per-row bound ratio of G-03 (§6.1), and so does one whose window cannot hold its depth, whatever its encoding; the server's spec points are the same in both encodings. A subscription whose window holds its depth is charged its binary weight in the binary encoding, and a column of it that the book's width sends structured (§3.4, BQ-8) stays within the connection's §8.4 byte budget and its slow-consumer close. The throttle leg of a `heatmap.*` weight is a margin, not a frame rate: a column is published once, at its close. A `sub` is charged before anything is held for it upstream, live and replay alike, and its weight is given back when it ends; each quota is checked per connection and per user, the user being the acting one (§9.6). A refusal is `subscription_limit` with a fixed message that names its limit and remedy, never another user's subscriptions or specs (HM-I04); it is counted in `cv_ws_subscription_quota_rejections_total{reason}`, as the deep-book cap's and the spec caps' refusals are, and writes no audit row. Worked weights:

| Subscription or spec                                                                                                          | Points |
| ----------------------------------------------------------------------------------------------------------------------------- | ------ |
| `heatmap.*`, `depth` 50, `time_bucket_ms` 1 000                                                                               | 2      |
| `heatmap.*`, `depth` 200, `time_bucket_ms` 500                                                                                | 13     |
| `heatmap.*`, `depth` 200, `time_bucket_ms` 500, `encoding` structured                                                         | 39     |
| `heatmap.*`, `depth` 200, `time_bucket_ms` 100                                                                                | 63     |
| `heatmap.*`, `depth` 500, `time_bucket_ms` 100, `price_grouping` 2                                                            | 80     |
| `heatmap.*`, `depth` 500, `time_bucket_ms` 100, `price_grouping` 1: a window short of `depth`                                 | 240    |
| `heatmap.*`, `depth` 500, `time_bucket_ms` 100, `price_grouping` 2, `throttle_ms` 50: the throttle a margin, not a frame rate | 160    |
| deep `book.*`, depth 200                                                                                                      | 1      |
| deep `book.*`, depth 500                                                                                                      | 2      |
| 32 heatmap specs at `time_bucket_ms` 100 and 512 rows (the server's)                                                          | 2 560  |

### 16.3 Performance budgets

Measured at the client, on the reference workspace (4 panes: 1 m chart, 5 m footprint, depth-50 DOM, tape) on BTCUSDT during a volatile session. Full method and thresholds in `06-performance-and-load-standard.md`.

**Measured status (E17-K01, 2026-10-06; laptop i7-8550U, headless Chromium, modelled workload, not a live capture).** Book-delta decode p99 0.004 ms (JSON) / 0.002 ms (binary); footprint 400-cell decode p99 0.35 ms (JSON) / 0.19 ms (binary); bandwidth 154 KiB/s raw JSON, 24 KiB/s with `permessage-deflate` (binary 50 raw). All three encodings are inside the targets; the fps row is still unmeasured. E17-Q03 (measured 2026-10-23: A PASS, B FAIL (rows fan-out p95, tick-to-decode, tick-to-pixel, full re-snapshot time, backpressure resyncs), C not attributable; bench runner, loopback, k6 decode-complete standing in for paint; profile A, one run of 1 h with the host quiet, passing every budget; three earlier A runs under contention missed budgets, fan-out p95 23.9 to 75.4 ms; profile C read fan-out p95 28.8 ms and tick-to-pixel 43 ms with the bench quiet but the host not quiet, so those misses are not attributable to the code; profile B failed in all three runs, the backend not answering its metrics scrapes in time in 7, 42 and 40 of 62): tick-to-decode p95 25 ms and p99 48 ms with the window wait excluded (100 ms and 118 ms with it), against 100 ms and 250 ms; fan-out p95 11.8 ms against 20 ms; tick-to-pixel p95 25 ms against 40 ms; full re-snapshot 15.8 KiB in 79 ms (book, trades and bars only); reference-workspace bandwidth 8.9 KiB/s; `upstream_desync` 0 per topic-hour by construction. See ADR-0005 Amendments 1 and 2 and `docs/qa/perf/e17-ws-load-report.md`.

| Metric                                         | Target                | Hard fail          |
| ---------------------------------------------- | --------------------- | ------------------ |
| Frame decode (binary book delta, 50 levels)    | < 0.15 ms p99         | > 0.5 ms           |
| Frame decode (footprint bar, 400 cells)        | < 1.0 ms p99          | > 3 ms             |
| End-to-end tick→pixel latency (local)          | < 40 ms p95           | > 120 ms           |
| Server→client bandwidth, reference workspace   | < 350 KiB/s sustained | > 1 MiB/s          |
| Full re-snapshot of the reference workspace    | < 700 KiB, < 400 ms   | > 2 MiB or > 1.5 s |
| Renderer frame rate under continuous feed      | 60 fps                | < 45 fps p95       |
| Resyncs per hour per topic (`upstream_desync`) | < 1                   | > 5                |

**Tick→pixel is tick→decode (E17-T07, #572).** The latency row starts when the server releases the frame that carries the tick and ends when the client has decoded it. The server's throttle wait is not part of it, because a print waits up to its throttle window (100 ms for `trades`) and a row that included the wait would fail by construction. Painting is the frame-rate row's. The run asks for the 50 ms throttle floor (§5.1) on every subscription, which is the most frames the protocol allows, so the decode it measures is the heaviest.

### 16.4 Test matrix

| Layer            | Test                                                                                                                                                                                                  | Asserts                                                   |
| ---------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------- |
| Contract         | Every recorded frame validates against its schema (§13–§15).                                                                                                                                          | Schema/impl parity; no undocumented fields.               |
| Contract         | Binary frame decoded → validated against the structured schema.                                                                                                                                       | Binary/structured equivalence.                            |
| Contract         | A binary `bars` subscription fed a frame kind 4 cannot carry (an amended close, an overflow, no instrument scales) gets it structured, with `s` contiguous; the client accepts both (C15, C17).       | §3.4, §3.6, §6.1.                                         |
| Unit             | Two kind-4 `bars` frames at different scales decode to the same values when each is decoded with its own header's scales (C16).                                                                       | §3.4.                                                     |
| Contract         | No emitted error code outside §10.2.                                                                                                                                                                  | Error catalogue closure.                                  |
| Contract         | `error_registry_single_source`: §10.2 code column == union of `x-error-codes-ws` and `x-error-codes[surface⊃ws]` in `22-api-openapi.yaml`; `$defs.errorCode` regenerated and byte-identical.          | One canonical error registry across REST + WS; no drift.  |
| Contract         | `ws_message_schemas`: every §13–§15 fenced schema passes JSON-Schema-2020-12 meta-validation; every `$ref` resolves inside the bundle; every §12 example frame validates against its declared schema. | Structural validity at a size manual review cannot cover. |
| Contract         | `machines.{entity}.state` frames validate against §15.10; kinds, states and tags match the charts; `context_summary` keys stay within the kind's §6.4 list.                                           | §6.4 grammar and redaction.                               |
| Contract         | A sampled `snap` or `d` carries an `sp` matching §13.1, only while CV_TELEMETRY_ENABLED is on. Unsampled, control and `system` frames and intermediate chunks carry none; no two frames share one.    | §3.1 `sp`, S14.                                           |
| Unit             | `heatmap_bucket_selection`: the §6.1.1 formula + ladder clamp returns the documented value for every row of the reference-display table, and the server applies `500` when the option is absent.      | W3 resolution is enforced, not aspirational.              |
| Unit             | Sequence generator never skips/reuses under concurrent topic writes.                                                                                                                                  | S3.                                                       |
| Unit             | Coalescer produces state identical to applying every source update.                                                                                                                                   | §8.2 correctness.                                         |
| Unit             | Book delta application (incl. size-0 deletes and depth-window eviction).                                                                                                                              | §7.3.                                                     |
| Integration      | Upstream `u` gap → `snap` with `reason: upstream_desync`.                                                                                                                                             | §7.4.                                                     |
| Contract         | A quarantined `bars` `snap` has `meta.stale: true` on every chunk, both encodings; a `d` or a healthy `snap` has none; a reference client shows the badge from that `snap` until the next one (C21).  | §7.2, §7.7, §13 `snapMeta`.                               |
| Integration      | A `bars` series generation change, up or down, yields a `snap` with `reason: generation_swap` and no `d`; the client replaces its whole series (C14).                                                 | §7.4, §8.2.                                               |
| Contract         | `bars.BTCUSDT.time.1`: snap + 50 deltas, both wires and encodings, §14.3-valid, `s` +1, at most one `confirm: false` a frame (newest), one in the series; snap has `spec_hash`, `build_version`.      | §6.1, §7.1, §14.3; C3, SR-E12-14 (E12-Q04).               |
| Contract         | Each documented `bar_type`: a non-time item carries `close_t_ms`, a time item none; `pnf`, `heikin_ashi`, ATR `renko` and a `param` over 24 characters are `invalid_topic_format`.                    | §6.1, §14.3 (E12-Q04).                                    |
| Contract         | One update script decoded from binary and from JSON is equal at each frame's scales; `turnover` rounds half-even to `qty_scale`; `close_t_ms`, `min_delta`, `max_delta` are structured only.          | §3.4; C15, C16, C19 (E12-Q04, AC5).                       |
| Contract         | No `BarsBatch` member is sent that §14.3 does not declare, and some structured frame of the run sends each one it declares, but the justified `cvd`.                                                  | §14.3, §6.1; dead-contract guard (E12-Q04).               |
| Contract         | Canary: a server that sends `closed` instead of `confirm` fails the suite, naming the member, the `ch` and §14.3.                                                                                     | 30 §5.3 exit criterion 7 (E12-Q04, AC3).                  |
| Contract         | `indicators.*` frames validate against §14.10; points are keyed by `(key, generation, index)`; an amended point carries `amended: true`; a generation change is a `generation_swap` `snap`.           | §6.1, §8.2, §14.10.                                       |
| Contract         | A `client_worker` or unknown indicator, a param out of bounds and a `compute` key are `invalid_options`; the 9th instance per user, 33rd per symbol and 129th per server are `subscription_limit`.    | §6.1 (SR-E13-01, SR-E13-03, IR-41).                       |
| Contract         | A replay `indicators.*` `sub` is refused `unknown_topic` and holds nothing; an instance primed from stored bars sends its `snap` once that read ends.                                                 | §6.1, §7.1.                                               |
| Contract         | `snapMeta.reason` is one ordered set in the schema, §7.4's list and `SNAP_REASONS`, `history_repair` among them; a client keeps a reason it does not know (C18).                                      | §7.4, §13, §16.5.                                         |
| Integration      | Grant revocation mid-stream → `revoked` within 1 s, other topics intact.                                                                                                                              | S7, §9.5.                                                 |
| Integration      | Token expiry → in-place re-`auth` preserves subscriptions and sequences.                                                                                                                              | §4.1.                                                     |
| Integration      | Replay subscribe → seek → finish emits the documented frame series.                                                                                                                                   | §11.                                                      |
| Integration      | A live and a replay stream of one `ch`: a gap on the replay one, and its `resync` with `rs`, re-snapshot it alone; a new replay consumer's `client_restart` gets its own `snap`.                      | §7.5, §11 (#3218); the limit per `ch` and `rs`.           |
| Contract         | A `resync` naming an unknown `rs` or `sub_id`, or a `sub_id` of another stream, gets `not_subscribed` and changes nothing; with no `rs`, it, `ctl` and `unsub` reach only the live stream.            | §5.3, §5.4, §7.5 resolution and refusal order (#3218).    |
| Contract         | A `ctl` or `unsub` naming `rs` retunes or ends that replay stream only, the live stream unchanged.                                                                                                    | §5.3, §5.4 (#3218).                                       |
| Contract         | `sub_ok` and `unsub_ok` results, `ctl_ok` and `revoked` name their subscription: `sub_id` (`ended` on `unsub_ok`), and `rs` on a replay one; an `err` answering a `resync` or `ctl` carries its `rs`. | §5.2, §5.3, §5.4, §7.5, §9.5 (#3218).                     |
| Integration      | A burst of transitions inside one throttle window yields one `d` with the latest state; a resubscribe mid-burst gets a `snap` of the latest state.                                                    | §6.4, §8.2.                                               |
| Chaos            | Kill the upstream public WS; assert resync, no gap delivered to client.                                                                                                                               | G3.                                                       |
| Chaos            | Client stops reading for 60 s; assert bounded memory, degradation order, `4429`.                                                                                                                      | §8.4, G4, S6.                                             |
| Chaos            | 5 000 msg/s burst on one symbol; assert coalescing and no sequence break.                                                                                                                             | §8.                                                       |
| Chaos            | Server restart during subscription; assert `shutdown_notice` then clean `1001`.                                                                                                                       | §9.4.                                                     |
| Load (k6)        | 8 connections × 40 symbols × full workspace for 1 h.                                                                                                                                                  | §16.3 budgets, zero resyncs from backpressure.            |
| E2E (Playwright) | Hidden tab drops throttles; restored tab does not re-snapshot.                                                                                                                                        | C8, §5.4.                                                 |
| E2E (Playwright) | Kill-switch frame disables the order ticket without a REST round-trip.                                                                                                                                | C12.                                                      |
| Security         | Token in query string is rejected; expired token closes `4401`.                                                                                                                                       | §4.3.                                                     |
| Security         | A missing, duplicated, `null` or unlisted `Origin` is refused before `accept` (`4403`, HTTP `403`) and never reaches auth; a listed `Origin` passes whatever `Sec-Fetch-Site` says.                   | §2.5, S13.                                                |
| Security         | Manager cannot subscribe to another manager's accounts, even by raw frame.                                                                                                                            | §6.3, arch P8.                                            |
| Security         | Fuzzed binary bodies never panic the server or the client decoder.                                                                                                                                    | C10, S12.                                                 |
| Security         | An unknown, unpublished or foreign entity gets the identical refusal; a grant change revokes a `machines` subscription.                                                                               | §6.4 (no existence oracle), S7.                           |
| Security         | A scoped `machines` entry without its scope is refused to every role; `sub` reads the in-memory entry synchronously; the owning module binds the scope at build and at restore.                       | §6.4 scope binding (fail closed).                         |
| Security         | Demoting the Owner re-applies every §6.4 row: its `trade_group`, `live_gate` and `reconciliation` subscriptions are revoked with `permission_revoked`.                                                | §6.4 on a change, S7.                                     |
| Security         | A view-as session is authorised in the target's scope only: an owner-only `system` kind, another user's entity or an account outside the target's grants is never delivered on it.                    | §9.6 scope, S16.                                          |
| Security         | Starting, ending and the server ending a view-as context close only that session's sockets (`view_as_changed` `4401`, `view_as_expired` `4403`); a held context refuses `auth`.                       | §9.6, §4.3, S16.                                          |
| Security         | A `ctl` re-snapshot loop on one topic and a 50-topic `unsub`/`sub` loop, run for 60 s, get `resync_rate_limited`: at most 5 re-snapshots per topic a minute, `sub` starts within §16.2 (AC-30).       | §5.2, §5.4, §7.5 (SR-193).                                |
| Security         | A user's sockets together get at most 1 600 rebuilds a minute, across reconnects; one `ws.rebuild.refused` record a window (AC-31).                                                                   | §7.5, §7.7 (#3476)                                        |

### 16.5 Validation tooling and the CI contract gate

Both this document and `22-api-openapi.yaml` are too large for manual review to guarantee structural correctness — 8 000+ lines of OpenAPI and 30+ embedded JSON Schemas. Correctness is therefore machine-enforced. The authoritative gate definitions live in `22-api-openapi.yaml` under **`x-contract-validation`** (the gates run in the `contract` job of `.github/workflows/_job-contract.yml`, blocking); `03-testing-strategy.md` §5 references that block rather than restating it.

| Gate                           | Tool                                                                                                                                          | Covers                                                                                                                                                                             |
| ------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `openapi_structural`           | `redocly lint --extends recommended` (+ `no-unresolved-refs`, `no-unused-components`, `operation-4xx-response`, `spec-strict-refs` as errors) | OpenAPI 3.1 structure, dangling `$ref`s, orphan components.                                                                                                                        |
| `openapi_jsonschema`           | `openapi-spec-validator` (independent implementation)                                                                                         | JSON-Schema-2020-12 keyword misuse; notably the YAML 1.1 `on:`/`off:`/`yes:`/`no:` boolean-coercion trap that silently corrupts a `required` list.                                 |
| `ref_closure`                  | `tools/contracts/check_refs.py` (planned: not written yet)                                                                                    | Every `$ref` resolves; every component referenced at least once.                                                                                                                   |
| `rbac_coverage`                | `tools/contracts/check_rbac.py` (planned: not written yet)                                                                                    | Every operation has `x-rbac`; every permission code exists in `x-permissions`; every order/position mutation declares `x-idempotency: required`.                                   |
| `enum_parity_db`               | `tools/contracts/check_enum_parity.py` (planned: not written yet)                                                                             | Each schema in `22-api-openapi.yaml`'s `covers` list matches its `x-db-enum` type as introspected from Postgres (`21-database-schema.md`), modulo a declared `x-db-enum-superset`. |
| `error_registry_single_source` | `tools/contracts/check_error_registry.py`                                                                                                     | §10.2 == the canonical registry; `rest_analogue` values resolve; generated enums are fresh.                                                                                        |
| `ws_message_schemas`           | `tools/contracts/validate_ws_schemas.py --draft 2020-12`                                                                                      | Every §13–§15 schema meta-validates; every §12 example validates.                                                                                                                  |
| `schemathesis_fuzz`            | `schemathesis run --checks all`                                                                                                               | Live-instance property fuzzing of all 166 operations.                                                                                                                              |
| `runtime_spec_parity`          | WS: `services/api/tests/contract/ws/test_ws_spec_parity.py` (E17-T07). REST: `tools/contracts/check_spec_drift.py` (planned: not written yet) | WS: the running gateway matches this document. REST: FastAPI's generated spec matches the hand-authored one. The spec is the source of truth; code moves to match.                 |

**Extraction step.** `tools/contracts/extract_ws_schemas.py` parses every fenced ```json block in §13–§15, keyed by its `$id`, and bundles them into `ws-schemas.json` — the single artefact consumed by the server (runtime response validation in dev/test), the TypeScript client codegen, and the `ws_message_schemas` gate. The Markdown is the source of truth; the bundle is always regenerated, never hand-edited.

**Open enums.** A server-to-client `enum` that clients must not reject, such as `snapMeta.reason` (§7.4, C18), `system.kind` (§15.9) and the `kind` of a `rules` frame's `events` (§15.6), is the server's closed set: the contract tests (§16.4) and a unit test hold the server to it. A client validates such a field as a string and never uses the `enum`, or the generated TypeScript union, as a decode check, so adding a member stays additive (C-6.3).

**WS wire gates (E17-T07, #572).** `wire_contract` (`tools/contracts/wire_contract.py`, tested by `services/api/tests/contract/ws/test_ws_wire_contract.py`) compares the wire the implementation speaks with `packages/protocol/wire-contract.v1.golden.json` and fails on a change `cv.v1` cannot take (§2.3); `runtime_spec_parity` for the WS surface (`services/api/tests/contract/ws/test_ws_spec_parity.py`, and the topic catalogue test beside it) compares the running gateway with this document: `welcome.limits` against §4.2, §16.2 row by row against the constants that enforce it, the §3.6 JSON and MessagePack bounds (SR-184, SR-185) against `ws/limits.py` and `ws/codec.py`, the §10.2 columns, the §4.4 codes, the §3.1 frame types, the §3.4 layout, the §4.3 settings, the §2.1 URL (against `WS_SERVER_BASE` and `WS_PATH` of `ws/gateway.py`) and the §2.2 subprotocols. Both run in the `contract` job and in the `py` job's contract lane; `make contracts` runs the first.

**Local pre-commit.** `make contracts` runs offline (no database, no running API): the bundle and constants freshness checks, `ws_message_schemas`, `error_registry_single_source` and the `wire_contract` check. The OpenAPI gates of the table are not in it. `enum_parity_db` and the live-instance run of `schemathesis_fuzz` need the docker-compose test environment and are not wired yet, and the REST half of `runtime_spec_parity` is planned the same way. The WS half needs no compose environment: it runs with `tests/contract` in the `contract` job and in the `py` job's contract lane.

**Status (E17-T07, 2026-10-20; E12-Q04, 2026-10-28).** Running in the `contract` job: `ws_message_schemas` (37 schemas, 59 examples), `error_registry_single_source` (29 WS codes reconciled), `wire_contract`, the WS half of `runtime_spec_parity`, the OpenAPI conformance test of `tests/contract` (`test_openapi_conformance.py`), and `schemathesis_fuzz` in part: `getKlines` and `getBars` are fuzzed in process (E12-Q04, `test_market_schemathesis_contract.py`); the live-instance run over every operation is not wired. The other gates of the table are specified here and in `22-api-openapi.yaml`; they are not wired, and a tool named above as planned is not written yet.

### 16.6 Open items tracked into implementation

| #      | Item                                                                                                                                                                                                                                                                                                                                                                                                                              | Owner                              | Resolution point           |
| ------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------- | -------------------------- |
| W1     | **Resolved 2026-10-06 (E17-K01).** Measured on the 4-pane reference workspace (laptop, modelled workload): JSON 153.6 KiB/s raw / 23.7 deflated; MessagePack-structured 113.6 / 3.7; binary 50.4 / 2.4. Workspace decode CPU JSON 0.76 ms/s, msgpack 1.58, binary 0.13. Gate verdict and the resulting data-plane decision: ADR-0005, Amend. 1-2; evidence `docs/plan/notes/e17-binary-vs-json.md`, `tests/perf/ws/results.json`. | Frontend + Architect               | Closed by E17-K01.         |
| W2     | **Resolved 2026-10-06 (E17-K01): keep depth 500** (enum unchanged). Wire cost at the 100 ms worst-case cadence: +2 KiB/s raw JSON over depth 200 (4.7 vs 2.7; 1.0 vs 0.5 deflated), 21 KB snapshot, decode p99 <= 0.013 ms JSON; real Bybit depth-500 cadence is 200 ms (ADR-0021). Stays opt-in per subscription. Ingestion/storage cost is ADR-0021's.                                                                          | Backend                            | Closed by E17-K01.         |
| ~~W3~~ | **CLOSED.** `heatmap.time_bucket_ms` is no longer a placeholder constant: §6.1.1 makes it a normative _derived_ value (device-pixel-per-column formula + ladder clamp + `500` server fallback), with bandwidth and snapshot-cap consequences specified. Design retains only the visual legibility band (2–8 device px), tracked as **DES-HEATMAP-01**, and cannot change it without editing §6.1.1.                               | Protocol + Chart Engine (resolved) | Resolved in this document. |
| W4     | Whether session resumption (§9.3) is worth adding in v2 once real reconnect frequency over Tailscale is known. **Deferred (E17-T07):** reviewed at the R2 exit (R2 ends 2026-12-24, `30-release-roadmap.md`), decided by 2026-12-31. `cv.v1` has no gap-fill request; every topic re-snapshots.                                                                                                                                   | Architect                          | Post-R2 review.            |
| W5     | **Resolved 2026-10-23 (E17-Q03, #568): per-family multipliers, (lagging, x4): book (x1, x1), trades (x1, x1), bars (x2, x4).** Book and trades: 54% and 27% of bytes, 27% and 24% relief at x4; bars 54%. Re-judged from run 39912100280; a second run agrees with one check waived offline. Run-time per-topic adaptation needs a product signal (#572). Data: `docs/qa/perf/e17-ws-load-report.md`, W5.                         | Backend                            | E17-Q03 (#568)             |
| W6     | `machines.{entity}.state` B2 `trade_group` for Manager and Viewer: a group spans accounts. Is it visible when any leg's account is granted, or only when all are? The group must not reveal legs on accounts the caller cannot see. Refused until decided (§6.4).                                                                                                                                                                 | Owner + Security                   | Before E34 consumes it.    |
| W7     | `machines.{entity}.state` B17 `live_gate` for Manager and Viewer: no REST read rule exists, and the gate reaches clients only as the `system` feature flag. Refused until decided (§6.4).                                                                                                                                                                                                                                         | Owner                              | Before E44 consumes it.    |
| W8     | `machines.{entity}.state` B19 `reconciliation` for Manager and Viewer: no REST read rule exists. Refused until decided (§6.4).                                                                                                                                                                                                                                                                                                    | Owner + Security                   | Before E45 consumes it.    |
| W9     | Public ids for `machines.{entity}.state`: B8 `position_protection` (per position, or per account and symbol, given hedge mode), B9 `rule_instance` (rule × scope; `scope_instance` contains `@`), B13 `ws_conn` (an internal connection key) and B15 `paper_account` (identity and owner). Not exposed until decided (§6.4).                                                                                                      | Architect                          | On first consumer need.    |
| W10    | **Contract set (#3218):** `ctl` and `unsub` name their stream like `resync`, by `ch` and the envelope `rs` only (no `rs`: the live one), as built since #3218's server slice (§5.3, §5.4). Left for #572: `sub_id` on `ctl` or `unsub` (a §13.5/§13.6 schema change), per-entry naming in one `unsub` (one `rs` covers the frame), and the `ch`-only lists of `system` (`degraded_topics`) and `bye.hint`.                        | Backend (#3218), Architect (#572)  | #3218 server slice; #572.  |
| W11    | **Accepted (#4707; orchestrator, 2026-10-28).** A `ticker` subscription waits for every symbol it names to complete (§7.7). A batched `ticker` naming an unknown instrument is refused at `sub` (§5.2), so only a known but slow symbol can hold one pending. One pending over 5 s (the ticker staleness threshold, 20 §3.1) stays pending, never an error, and counts once per wait in `cv_ws_snapshot_overdue_total{topic}`.    | Backend (E08-T08) + Architect      | E08-T08 implementation PR  |
