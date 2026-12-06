"""Typed application settings (M1 `config`).

Loads configuration from the environment only (`.env` file + `CV_*` env vars,
never a checked-in secrets file — C-12.9), per the layering documented in
`docs/plan/20-architecture.md` Sec.7.2: packaged defaults -> `infra/compose/.env`
-> environment variables -> Postgres-stored runtime settings -> per-user
preferences. Only the first two layers are implemented by this class; the
runtime/per-user layers are owned by M21 `admin`.

Security: `__repr__`/`__str__` never print secret values (redacting `__str__`
below) — an early instance of M24's redaction-filter requirement. Any field
whose name matches `(key|secret|token|password|dsn)` (case-insensitive) is a
`SecretStr` so it can never leak into logs, tracebacks or `repr()` by
accident. A setting that holds no secret keeps its name clear of the pattern
and, where its documented variable carries one of those words, reads that
variable through an alias (`rotation_policy_days` for
`CV_KEY_ROTATION_POLICY_DAYS`), so `repr()` shows it.
"""

from __future__ import annotations

import ipaddress
import math
import os
import re
from collections.abc import Mapping
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Final, Literal
from urllib.parse import urlsplit

from pydantic import (
    Field,
    SecretStr,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_core import InitErrorDetails
from pydantic_settings import BaseSettings, SettingsConfigDict

#: A linear-perpetual symbol, as `domain.primitives.Symbol` (M1 may not import `domain`).
_PinnedSymbol = Annotated[str, StringConstraints(pattern=r"^[A-Z0-9]{4,20}$")]
_QUESTDB_DEV_PASSWORD = "quest"  # noqa: S105 - the QuestDB OSS default, refused on live
_REDACT_NAME_RE = re.compile(r"(key|secret|token|password|dsn)", re.IGNORECASE)
#: QuestDB PGWire default port, for a `questdb_pg` `host[:port]` that omits the port.
QUESTDB_PG_DEFAULT_PORT = 8812
#: US-ACCT-010's caps on `account_heartbeat_s` and `account_down_s`, which are also their defaults.
#: Written once, here: M1 may not import `accounts`, and `accounts/health.py` imports them, so the
#: bounds below and `HealthThresholds` share one value.
ACCOUNT_HEARTBEAT_MAX_S: Final = 10.0
ACCOUNT_DOWN_MAX_S: Final = 30.0
#: US-ACCT-008's windows for `wallet_stale_s` (the `balance_stale` flag) and `wallet_reconcile_s`
#: (the REST truth-check after this long without a refresh): their defaults, and their caps too.
#: Written once, here, for the same reason as the account windows: `accounts/wallet.py` imports
#: them, so the bounds below and `WalletThresholds` share one value.
WALLET_STALE_S: Final = 10.0
WALLET_RECONCILE_S: Final = 60.0
#: `CV_OMS_STARTUP_WAIT_S`'s default: the OMS startup sweep's wait for the clock and the keys, and
#: the boot dead-man's-switch episode's wait, beyond the down window, for the private-stream
#: consumer's start (20 Sec.6.2). Written once, here, for the same reason: `accounts/health.py`
#: imports it as its backstop's default.
OMS_STARTUP_WAIT_DEFAULT_S: Final = 30.0

# #2565: timings of the planned shutdown that are code constants, not settings. They live in M1
# because `Settings` checks them against the configured terms (`_refuse_unfittable_stop_budget` sums
# them; the declared ranges of the drain and the budget are derived from them) and M1 may not import
# `ws` (its import contract) or `app` (a cycle). The code that spends them imports them from here,
# so the check and the shutdown share one value.
#: The grace `Supervisor.stop_all` gives each module's `stop()`.
TEARDOWN_BUDGET_S: Final = 15.0
#: What `Supervisor._stop_each` adds to that grace before it cuts a module's stop off. One hung
#: module therefore costs `TEARDOWN_STOP_CAP_S`, not the grace alone.
STOP_SLACK_S: Final = 1.0
TEARDOWN_STOP_CAP_S: Final = TEARDOWN_BUDGET_S + STOP_SLACK_S
#: How long a closing WS connection, and `WsRuntime.stop`, wait for `bye` and the close frame to
#: flush.
CLOSE_FLUSH_TIMEOUT_S: Final = 2.0
#: Upper bound on writing a closing WS connection's `ws.connection.closed` row; the teardown never
#: waits longer on the audit sink.
CLOSE_AUDIT_TIMEOUT_S: Final = 2.0
#: #2409: the refusal of a `.env` or environment that still sets the removed backpressure flag.
WS_BACKPRESSURE_FLAG_REMOVED: Final = (
    "CV_WS_BACKPRESSURE_ENABLED was removed in #2409 (the WS outbound pipeline always runs): "
    "delete the line"
)
#: #399: the refusal of a `.env` or environment that still sets the removed bars flag.
BARS_ENABLED_FLAG_REMOVED: Final = (
    "CV_BARS_ENABLED was removed in #399 (the bar builders and writer always run): delete the line"
)
#: The two fixed 0.1 s ticks of the exit path: uvicorn's main loop sees the exit request within
#: 0.1 s, and `Server.shutdown` sleeps 0.1 s before its drain. `PlannedShutdownServer`'s poll and
#: uvicorn's drain poll add nothing to the worst case: `asyncio.wait` returns on completion and
#: `wait_for` cuts at its timeout.
SHUTDOWN_TICKS_S: Final = 0.2
#: The shortest uvicorn drain `Settings` accepts: what one close can need after `WsRuntime.stop()`
#: stopped waiting. A writer stalled on a peer that stopped reading frees its handler only when
#: uvicorn's `connection.shutdown()` runs, after `stop()`'s flush wait. The handler then spends its
#: own flush wait and then the audit write. At the floor only the 0.1 s settle sleep before the
#: drain is the margin (the 5 s default leaves 1.1 s).
MIN_DRAIN_TIMEOUT_S: Final = math.ceil(CLOSE_FLUSH_TIMEOUT_S + CLOSE_AUDIT_TIMEOUT_S)
#: The smallest stop budget `Settings` accepts: no grace, the shortest drain, one module cut at its
#: hard bound, and the ticks.
MIN_STOP_BUDGET_S: Final = math.ceil(
    CLOSE_FLUSH_TIMEOUT_S + MIN_DRAIN_TIMEOUT_S + TEARDOWN_STOP_CAP_S + SHUTDOWN_TICKS_S
)
# #913 slice 3 (20 Sec.6.2, Sec.7.2): the OMS runtime's figures that its settings are checked
# against. M1 may not import `oms`, so they are spelled out; `oms_wiring.OmsBounds` derives the
# same from the pipeline's own bounds, and a test pins the two alike.
#: What a submission's bounds after its anchor add to the submit timeout, in seconds: `SEND`'s write
#: (1 s), B1's turn after the create (1 s), the result step (2 s) and four store bounds (2 s each).
OMS_AFTER_ANCHOR_S: Final = 12.0
#: The in-flight window's ceiling (SEC-S3D-02): the longest a crashed request's key stays
#: `409 idempotency_in_flight`.
OMS_INFLIGHT_STUCK_MAX_S: Final = 120.0
#: What the OMS runtime's stop keeps after its drain for its closers (the machines, the order lane's
#: own sink and audit writer, and its pool) and then the order lane's join, of the supervised OMS
#: module's grace (`TEARDOWN_BUDGET_S`).
OMS_STOP_RESERVE_S: Final = 5.0
#: E29-T05 S8b (20 Sec.6.2, the orchestrator's Q2 (a)): how long the OMS runtime's stop waits for
#: its private-stream consumer's stop, which runs beside its drain, so the stop takes the longer
#: of the two, then `OMS_STOP_RESERVE_S`. The consumer's own bound,
#: `stream_consumer.STOP_TIMEOUT_S`, spelled out as M1 may not import `oms`; a test pins the two
#: equal.
OMS_CONSUMER_STOP_S: Final = 2.0
#: The price band's default and bounds (22 `placeOrder`, #913 S4-S ruling Q3), the pipeline's own.
OMS_PRICE_BAND_DEFAULT: Final = Decimal("0.05")
OMS_PRICE_BAND_MIN: Final = Decimal("0.005")
OMS_PRICE_BAND_MAX: Final = Decimal("0.20")
#: E29-S06 (#981, 20 Sec.7.2): the closed-PnL comparison's detection settings, relative and an
#: absolute floor in USDT (PROPOSED), each above 0 and at most its maximum (`oms.closed_pnl_compare`
#: checks them again; M1 may not import `oms`, so they are spelled out).
OMS_CLOSED_PNL_TOLERANCE_REL_MAX: Final = Decimal("0.001")
OMS_CLOSED_PNL_TOLERANCE_ABS_MAX: Final = Decimal(1)
#: The OMS stores' per-statement cap in ms (#845; 20 Sec.7.2, 21 Sec.3.3.5, 24 Sec.8.2 S7): the
#: default every OMS store holds when built without the setting, and the setting's bounds, above
#: `CV_PERSIST_TIMEOUT` (1 s) and at most the default submit bound.
OMS_STATEMENT_TIMEOUT_DEFAULT_MS: Final = 2000
OMS_STATEMENT_TIMEOUT_MIN_MS: Final = 1500
OMS_STATEMENT_TIMEOUT_MAX_MS: Final = 5000

#: #4648: `CV_AUTH_LOGIN_FAILURE_FLOOR_MS`. A failed sign-in returns no sooner than this many
#: milliseconds after the attempt started, and since #4664 so does a refused second factor,
#: recovery code, step-up or step-up password re-check; this module owns the default
#: (`FailureHold` reads it).
AUTH_LOGIN_FAILURE_FLOOR_MS: Final = 500
#: The lowest accepted value. Below it a normal failed sign-in could take longer than the minimum
#: time, so failures would no longer all wait out the same deadline. Zero is refused: no setting
#: turns the minimum time off (C-4.14).
AUTH_LOGIN_FAILURE_FLOOR_MIN_MS: Final = 250
#: The highest accepted value: a typo guard, so a mistyped value cannot hold every failed sign-in,
#: a mistyped password included, for minutes.
AUTH_LOGIN_FAILURE_FLOOR_MAX_MS: Final = 5000

#: #4663: `CV_AUTH_LOGIN_VERIFY_CONCURRENCY`. Sign-in verification (the identifier lookup and the
#: password hash) runs for at most this many attempts at a time; an attempt beyond that is refused
#: at once with a retry-after instead of queueing. The sign-in hasher has a thread pool of its own
#: with this many workers, so an admitted attempt's hash never waits behind other work. A hash
#: whose attempt was cancelled still finishes on its worker, so after a cancellation an admitted
#: hash can briefly wait for that worker. Each hash uses four lanes (`DEFAULT_ARGON2_PARAMS` `p`),
#: so a value of about a quarter of the API container's CPUs keeps the hashes from competing for
#: CPU; a higher value admits more attempts at a time, each slower.
AUTH_LOGIN_VERIFY_CONCURRENCY: Final = 4
#: The lowest accepted value. Zero is refused: no setting refuses every sign-in.
AUTH_LOGIN_VERIFY_CONCURRENCY_MIN: Final = 1
#: The highest accepted value: a typo guard, so a mistyped value cannot start a pool of hundreds
#: of hashing threads.
AUTH_LOGIN_VERIFY_CONCURRENCY_MAX: Final = 32

#: E28-T05 (#909, SR-E28-22): `CV_TRADEGROUPS_PREVIEW_RATE_PER_USER_PER_SECOND`, the trade-group
#: preview's per-user token bucket, its rate and its burst alike (22 `previewTradeGroup`).
TRADEGROUPS_PREVIEW_RATE_PER_USER_PER_SECOND: Final = 20

#: E35 (#4834, G-2): `CV_RULES_CHECK_RATE_PER_USER_PER_SECOND`, the rate of the per-user token
#: bucket `validateRule` and `compileRule` share; its burst is twice the rate (22 `validateRule`).
RULES_CHECK_RATE_PER_USER_PER_SECOND: Final = 10
#: E35 (#4834, G-2): `CV_RULES_REFUSAL_BUDGET_PER_HOUR`, the refusal records of the rule routes a
#: user's refused writes leave in a rolling hour, per action (22 "Rule authoring refusal records").
RULES_REFUSAL_BUDGET_PER_HOUR: Final = 120


class Environment(StrEnum):
    """The three structural exchange environments (P9, `20-architecture.md` Sec.7.1).

    `live` | `demo` | `testnet` select hosts, keys, storage namespace and code
    paths — never inferred, always explicit (arch P9).
    """

    LIVE = "live"
    DEMO = "demo"
    TESTNET = "testnet"


class FeedMode(StrEnum):
    """`CV_FEED` switch (`20-architecture.md` Sec.7.3).

    `synthetic` replays `packages/fixtures/raw` at configurable rates so
    engineers and CI can work without exchange credentials; E2E tests and dev
    defaults never use `live` here (this is a *feed* toggle, orthogonal to
    `Environment`).
    """

    LIVE = "live"
    SYNTHETIC = "synthetic"


class RecorderWalDirError(ValueError):
    """`CV_RECORDER_WAL_DIR` is unsafe (relative, `..`, symlink, or outside the data dir)."""

    code = "recorder_wal_dir_invalid"


#: E42-T05 (#966): the database data directories, which no setting names: where the stack mounts
#: the Postgres and QuestDB volumes (`infra/compose/docker-compose.yml`, 21 §8.2). Fixed for v1:
#: the API container mounts neither, so this check is best-effort; the walk's refusals and a
#: volume of its own are the controls. Settings only if the backup engine makes PGDATA one.
DATABASE_DATA_DIRS: Final = ("/var/lib/postgresql", "/var/lib/questdb")


def _data_directories(data: Mapping[str, Any]) -> dict[str, Path]:
    """E42-T05: what `CV_BACKUP_ROOT` stays apart from, each resolved as the code that opens it
    takes it: the audit WAL's, the machine-event WAL's and checkpoints' directories, the
    recordings (the Parquet lake and the spill WAL), the bar state, the directories of the KEK
    handles, the KEK ack and the audit lane keys, and `DATABASE_DATA_DIRS`. A path is taken as
    written (a padded one keeps its spaces, a `~` is a directory name), except the spill WAL and
    the bar state: their `_anchor_*` rules strip and `~`-expand them, derive their defaults from
    the `~`-expanded lake, and so does this.
    An unknown `~user` there is a `ValueError` naming the setting, never its value."""

    def written(name: str) -> Path | None:
        value = data.get(name)
        return Path(value) if isinstance(value, str) and value.strip() else None

    def parent(name: str) -> Path | None:
        path = written(name)
        return None if path is None else path.parent

    def expanded(label: str, path: Path | None) -> Path | None:
        try:
            return path and path.expanduser()
        except RuntimeError:  # an unknown `~user`
            raise ValueError(
                f"CV_BACKUP_ROOT cannot be checked: ~ in {label} names no home directory"
            ) from None

    def anchored(name: str, label: str) -> Path | None:
        value = data.get(name)
        text = value.strip() if isinstance(value, str) else ""
        return expanded(label, Path(text)) if text else None

    lake = written("parquet_root")
    where = expanded("CV_PARQUET_ROOT", lake)  # what the anchors derive the two defaults from
    spill = anchored("recorder_wal_dir", "CV_RECORDER_WAL_DIR") or (
        where and where.resolve().parent / "recorder-wal"
    )
    bars = anchored("bars_state_root", "CV_BARS_STATE_ROOT") or (
        where and where.parent / "bars" / "state"
    )
    found = {
        "the directory of CV_AUDIT_WAL_PATH": parent("audit_wal_path"),
        "the directory of CV_AUDIT_CHECKPOINT_PATH": parent("audit_checkpoint_path"),
        "the directory of CV_MACHINE_EVENT_WAL_PATH": parent("machine_event_wal_path"),
        "CV_PARQUET_ROOT": lake,
        "CV_RECORDER_WAL_DIR": spill,
        "CV_BARS_STATE_ROOT": bars,
        "the audit export directory": where and where.resolve().parent / "audit-exports",
        "the directory of CV_KEK_HANDLE": parent("kek_handle"),
        "the directory of CV_KEK_PREV_HANDLE": parent("kek_prev_handle"),
        "the directory of CV_KEK_ACK_PATH": parent("kek_ack_path"),
        "the directory of CV_AUDIT_LANE_KEY_FILE": parent("audit_lane_mac_file"),
        "the directory of CV_AUDIT_LANE_PREVIOUS_KEY_FILE": parent("audit_lane_previous_mac_file"),
        **{directory: Path(directory) for directory in DATABASE_DATA_DIRS},
    }
    return {name: Path(os.path.realpath(p)) for name, p in found.items() if p is not None}


def _data_dir_of(parquet_root: str) -> Path:
    """`Settings.data_dir` for this `CV_PARQUET_ROOT`: its `~`-expanded, resolved parent."""
    return Path(parquet_root).expanduser().resolve().parent


def _expanded(path: Path) -> Path | None:
    """`path.expanduser()` for an anchor, or None for an unknown `~user`: the anchor then keeps
    its value, which `CV_BACKUP_ROOT`'s check refuses naming the setting, else the
    `model_post_init` re-expansion does, as before #5303. Never a refusal naming the user."""
    try:
        return path.expanduser()
    except RuntimeError:
        return None


#: Ports a browser leaves out of a serialised origin (WHATWG URL "special" schemes).
_DEFAULT_PORTS: dict[str, int] = {"http": 80, "https": 443, "ws": 80, "wss": 443}
_ORIGIN_SCHEME_RE = re.compile(r"[a-z][a-z0-9+.-]*")
_ORIGIN_LABEL = r"[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?"
_ORIGIN_HOST_RE = re.compile(rf"{_ORIGIN_LABEL}(?:\.{_ORIGIN_LABEL})*\.?")
#: An HTTP field name (RFC 9110 `token`), lowercase.
_FIELD_NAME_RE = re.compile(r"[!#$%&'*+.^_`|~0-9a-z-]+")
#: #306 (E10-S04): `CV_VERSION`'s bound is the build label's in `22` (`BuildInfo.version`,
#: `HealthReport.version`) and `23` §13.3 (`welcome.server_version`), the one the web client
#: keeps: 1 to 32 printable ASCII characters with no space at either end. The contract's own
#: pattern, read whole (`fullmatch`): Python's `$` also matches before a final line feed.
_BUILD_LABEL_MAX_LENGTH: Final = 32
_BUILD_LABEL_RE = re.compile(r"^[!-~](?:[ -~]*[!-~])?$")


def _is_origin_host(host: str) -> bool:
    if ":" in host:  # IPv6 literal; `urlsplit` drops the brackets
        try:
            return str(ipaddress.IPv6Address(host)) == host
        except ValueError:
            return False
    return _ORIGIN_HOST_RE.fullmatch(host) is not None


def is_serialised_origin(entry: str) -> bool:
    """#2239 (SR-042): True when `entry` is spelled exactly as a browser serialises an
    origin: `scheme://host[:port]` with a lowercase scheme and host, an ASCII (punycode)
    host or IP literal, no userinfo/path/query/fragment, and no explicit default port.
    `null` and wildcards never qualify."""
    try:
        parts = urlsplit(entry)
        port = parts.port
    except ValueError:
        return False
    host = parts.hostname or ""
    if not _ORIGIN_SCHEME_RE.fullmatch(parts.scheme) or not _is_origin_host(host):
        return False
    if "@" in parts.netloc or parts.path or parts.query or parts.fragment:
        return False
    if port is not None and (port == 0 or _DEFAULT_PORTS.get(parts.scheme) == port):
        return False
    netloc = f"[{host}]" if ":" in host else host
    return entry == f"{parts.scheme}://{netloc}" + ("" if port is None else f":{port}")


#: #2893 ruling 2's rider: every variable of this family counts, declared or not.
_EXCHANGE_KEY_VARIABLE_PREFIX = "CV_BYBIT_API_"


def _exchange_key_variable_set() -> bool:
    """#2386: `Settings` declares no exchange key field (C-2.7, C-12.2: keys live only in the
    envelope-encrypted secrets module), so the guards read only the *names* of the process
    environment; a value is never read."""
    return any(name.upper().startswith(_EXCHANGE_KEY_VARIABLE_PREFIX) for name in os.environ)


def _keyless_testnet_refusal(switch: str, environment: Environment | None) -> str | None:
    """The one rule for every test or perf switch (#2086 `CV_TEST_CLOCK`, #2097
    `CV_AUTH_PERF_ENABLED`): why *switch* may not be on, or None on testnet with no exchange
    key (no `CV_BYBIT_API_*` variable set). The message names the
    switch and the rule only, never a value."""
    if environment is not Environment.TESTNET:
        return f"{switch} is refused unless CV_ENVIRONMENT=testnet"
    if _exchange_key_variable_set():
        return f"{switch} is refused while an exchange key (CV_BYBIT_API_*) is configured"
    return None


#: #2893: a fixture scenario name: lowercase letters, digits and `_`, at most 64 characters.
_ACCOUNT_FIXTURE_SCENARIO_RE = re.compile(r"[a-z0-9_]{1,64}")


def _account_fixture_refusal(
    scenario: str | None,
    environment: Environment | None,
    feed: FeedMode | None,
    test_clock: bool,
) -> str | None:
    """#2893 rulings 2 and 10: why `CV_ACCOUNT_FIXTURE` may not be on, or None in dev/test: demo,
    the synthetic feed, no test clock (it needs testnet) and no `CV_BYBIT_API_*` variable at all.
    The rider: a set variable refuses, never is ignored, including a name `Settings` does not
    declare and would otherwise drop; only names are read, never a value. The message names the
    switch and the rule only."""
    if test_clock:
        return (
            "CV_ACCOUNT_FIXTURE is refused while CV_TEST_CLOCK is on: the fixture needs "
            "CV_ENVIRONMENT=demo and the test clock needs testnet"
        )
    if environment is not Environment.DEMO:
        return "CV_ACCOUNT_FIXTURE is refused unless CV_ENVIRONMENT=demo"
    if feed is not FeedMode.SYNTHETIC:
        return "CV_ACCOUNT_FIXTURE is refused unless CV_FEED=synthetic"
    if _exchange_key_variable_set():
        return "CV_ACCOUNT_FIXTURE is refused while any CV_BYBIT_API_* variable is set"
    if scenario is None:
        return "CV_ACCOUNT_FIXTURE is not set (CV_ACCOUNT_FIXTURE_DIR needs it)"
    if _ACCOUNT_FIXTURE_SCENARIO_RE.fullmatch(scenario) is None:
        return "CV_ACCOUNT_FIXTURE must be a scenario token: 1 to 64 of a-z, 0-9 and _"
    return None


def key_file_path_refusal(value: str) -> str | None:
    """ADR-0037 decision 6 (`24-internal-schemas.md` §15.6): why a key file path is refused, as
    a rule, or None. The rules of `CV_TEST_CLOCK_FILE` (#2728): absolute, without `..`, and
    neither the file nor a directory above it a symlink. A path it may not inspect (under a
    directory it may not search) is left to the open, whose `O_NOFOLLOW` also guards the last
    component against a swap after this check."""
    path = Path(value)
    if not path.is_absolute():
        return "must be an absolute path"
    if ".." in path.parts:
        return "must not contain '..'"
    if os.path.islink(path):
        return "must not be a symlink"
    if os.path.realpath(path) != str(path):
        return "must not be under a symlinked directory"
    return None


class Settings(BaseSettings):
    """Root application settings, populated from the environment only.

    `git_sha`/`version` are build-time metadata (E02-T08 packaging injects
    `CV_GIT_SHA`; defaults are `"unknown"`/the package version). `/healthz` and
    `/readyz` surface `version` (E02-T05 acceptance criterion 3) and never
    `git_sha`, which is read after authentication (E09-X02 F-8, #4222; the
    `/metrics` `build_info` gauge still carries it: #4206). `version` is also
    every `welcome`'s `server_version`, so one outside the build-label bound of
    `22` and `23` §13.3 refuses startup (#306).
    """

    model_config = SettingsConfigDict(
        env_prefix="CV_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="forbid",
        frozen=True,
        # #2086: hides the input from a refusal's message (`str()`) only. `errors()` and `json()`
        # still carry it, and a model validator's input is every setting, so every refusal is a
        # field validator (#2728, #5303): it reports only the offending field. The one refusal
        # in `model_post_init` builds its error with that field alone (`_refusal`).
        hide_input_in_errors=True,
    )

    environment: Environment = Environment.DEMO
    feed: FeedMode = FeedMode.SYNTHETIC
    feed_rate_hz: float = Field(default=2.0, gt=0.0)
    feed_sample_path: str = "packages/fixtures/raw/synthetic_sample.jsonl"

    # E04-T03: private-bind-only `/metrics` listener (`CV_METRICS_ENABLED`,
    # `CV_METRICS_BIND`). Non-private hosts are refused at startup.
    metrics_enabled: bool = True
    metrics_bind: str = "127.0.0.1:9108"

    # E04-T06: latency instrumentation + frontend telemetry push
    # (`CV_TELEMETRY_ENABLED`, `CV_TELEMETRY_SAMPLE_N`) and OpenTelemetry spans
    # on the ADR-0014 §5 paths only (`CV_OTEL_ENABLED`, `CV_OTEL_ENDPOINT`).
    telemetry_enabled: bool = True
    telemetry_sample_n: int = Field(default=100, ge=1)
    otel_enabled: bool = False
    otel_endpoint: str | None = None

    # E43-T01 (SR-112, C-12.10): `security.csp.tailnet_host`, the one extra `connect-src` origin
    # (https/wss) of the CSP header. A DNS name, validated at startup (`api/csp.py`); unset means
    # loopback only. `csp_report_enabled` turns the `/api/v1/csp-report` receiver on (default on).
    csp_tailnet_host: str | None = None
    csp_report_enabled: bool = True

    bind_host: str = "127.0.0.1"
    bind_port: int = 8080

    # E09-T04: Tailscale-only reachability guard (US-ONB-008). Comma-joined
    # CIDR list (e.g. "100.64.0.0/10,192.168.1.0/24"); loopback/`::1` are
    # always allowed in addition (see `candleviewer.net.cidr.CidrAllowList`).
    # A plain string (not a JSON array) so the deployment runbook/`.env` can
    # set it without quoting a JSON list. Empty by default so a forgotten env
    # var fails closed to loopback-only rather than silently allowing
    # everything.
    mesh_cidrs_csv: str = ""
    # Boot + hourly re-check cadence (Performance notes: must not block the
    # event loop; runs in a thread executor with a 2s timeout — see
    # `candleviewer.net.scheduler`).
    mesh_self_check_interval_s: float = Field(default=3600.0, gt=0.0)
    # No trusted proxy by default: `X-Forwarded-For` and friends are always
    # ignored unless both are set, and even then only the configured proxy's
    # own immediate peer address is trusted to supply the header. Set both or
    # neither, the address as an IP literal: anything else fails startup (#2275).
    mesh_trusted_proxy_header: str | None = None
    mesh_trusted_proxy_address: str | None = None

    # E09-S03: CSRF allow-list for cookie-authenticated `POST /auth/refresh`
    # (`CV_ALLOWED_ORIGINS`, comma separated, e.g. "http://127.0.0.1:5173").
    # Empty (default) fails closed: every cookie refresh is refused.
    # #2239 (SR-042/SR-183): also the WS upgrade allow-list (`23-ws-protocol.md`
    # §2.5); empty refuses every WS upgrade. Every entry must be a serialised
    # origin (`is_serialised_origin`); a bad entry fails startup.
    allowed_origins: str = ""

    pg_dsn: SecretStr = SecretStr("postgresql+asyncpg://cv:cv@localhost:5432/candleviewer")
    # E40-T01: `cv_owner` DSN used ONLY by the alert_deliveries retention purge
    # (trg_ad_append refuses DELETE for every other role). Unset => purge off.
    pg_owner_dsn: SecretStr | None = None
    # E43-T10 (#1238): only the offline audit-chain check's read-only login (`cv_ro` is enough).
    # Unset => `python -m candleviewer.audit_chain_verify` refuses to run, never using `pg_dsn`.
    audit_verify_dsn: SecretStr | None = None
    questdb_ilp: str = "questdb:9009"
    questdb_pg: str = "questdb:8812"
    # PG-wire credentials for the bars ILP sink probes (#2037).
    questdb_pg_user: str = "admin"
    questdb_pg_password: SecretStr = SecretStr("quest")
    parquet_root: str = "/data/parquet"

    # E07-T01: selects the M10 `storage` tier client implementations.
    # `"fake"` (the default) wires the in-memory fakes from
    # `candleviewer.storage.testing` and performs no I/O — this is what lets
    # `create_app()`/the supervisor boot with no database containers running
    # (ticket acceptance criterion 1). `"real"` is reserved for E07-T02/T03/
    # T04's engine clients; selecting it before those land is a configuration
    # error the storage service surfaces via `StorageTierUnavailable`.
    storage_backend: Literal["fake", "real"] = "fake"

    # #2152 (ADR-0009 Amendment 4, D3): the old env auth keys (hex, 32 bytes each), read only by
    # M2, which imports both once as a demo or testnet auth keyring at its first boot; later boots
    # warn and ignore them. Live always generates its keyring, so either one refuses a live start
    # (`auth_key_env_forbidden`, AC2). A blank value counts as unset (a compose passthrough).
    auth_totp_key_hex: SecretStr | None = None
    auth_recovery_hmac_key_hex: SecretStr | None = None
    auth_pepper: SecretStr = SecretStr("")
    # #2097: perf instrumentation for the k6 auth profile (`candleviewer.api.auth_perf`): the
    # owner-only `GET /auth/_perf/argon2-params` route and `Server-Timing` on the login challenge.
    # Refused at startup unless testnet with no exchange key (the #2086 gate).
    auth_perf_enabled: bool = False
    # #2090 (SR-041): dedicated CSRF-token HMAC key (hex, 32 bytes), separate from
    # the TOTP / recovery keys and the refresh tokens. Rotatable: move the old
    # value to `auth_csrf_previous_key_hex` (verify-only) for one refresh lifetime.
    auth_csrf_key_hex: SecretStr | None = None
    auth_csrf_previous_key_hex: SecretStr | None = None
    # #4648: the minimum time a failed sign-in takes, in ms (`AUTH_LOGIN_FAILURE_FLOOR_MS`). A field
    # check, so a value outside 250-5000 refuses startup without echoing another setting (#2728).
    auth_login_failure_floor_ms: int = Field(
        default=AUTH_LOGIN_FAILURE_FLOOR_MS,
        ge=AUTH_LOGIN_FAILURE_FLOOR_MIN_MS,
        le=AUTH_LOGIN_FAILURE_FLOOR_MAX_MS,
    )
    # #4663: how many sign-in verifications run at a time (`AUTH_LOGIN_VERIFY_CONCURRENCY`). A field
    # check, so a value outside 1-32 refuses startup without echoing another setting (#2728).
    auth_login_verify_concurrency: int = Field(
        default=AUTH_LOGIN_VERIFY_CONCURRENCY,
        ge=AUTH_LOGIN_VERIFY_CONCURRENCY_MIN,
        le=AUTH_LOGIN_VERIFY_CONCURRENCY_MAX,
    )
    # #3085: how often the view-as sweeper ends what no request ends (an expiry, a session's end,
    # an eligibility lost with no request coming) and writes a pending end's record late. HTTP
    # and the sockets act at once; the tick bounds only those ends and records.
    view_as_sweep_interval_s: float = Field(default=5.0, ge=1.0, le=60.0)
    # #3085: how long after its rotation a row whose context no other row carries waits to end it
    # `session_ended`. It must outlast the gap between a refresh's claim and its successor's
    # insert, which `SessionService.refresh` bounds from the claim's `revoked_at` stamp: the
    # claim's own waits (120 s) and the insert's (a pool checkout 30 s, a new asyncpg connection
    # 60 s, two statements of 30 s), 270 s in all. The floor keeps a margin of more than the
    # bound again: a shorter grace could end a context a slow successor's insert then carries.
    view_as_rotated_grace_s: float = Field(default=600.0, ge=600.0, le=3600.0)
    # #2086: server test clock for the seeded e2e stack (`candleviewer.auth.testnet_clock`).
    # Auth time = UTC + the offset in `CV_TEST_CLOCK_FILE`. Both are set together, and only on
    # testnet with no exchange key; anything else refuses startup (E16-FR-11). #2728: the file
    # path is absolute, without `..`, and no component of it is a symlink.
    test_clock: bool = False
    # Explicit validate_default: the gate must also run on the default (CV_TEST_CLOCK alone).
    test_clock_file: str | None = Field(default=None, validate_default=True)
    # #2893: the dev/test account fixture transport for the E27 fault-injection pack, a scenario
    # token. Its code is the dev-only `cvdev` package, outside the wheel and the image, reached
    # only through `candleviewer.account_fixture_wiring`. Allowed only on demo with the synthetic
    # feed, no test clock and no exchange key variable; anything else refuses startup (rulings 2
    # and 10). The optional state dir follows the test clock's path rules. Declared after every
    # setting the gate reads, so its field validator sees them in `info.data`.
    account_fixture: str | None = None
    # Explicit validate_default: the gate must also run on the default (CV_ACCOUNT_FIXTURE alone).
    account_fixture_dir: str | None = Field(default=None, validate_default=True)

    # E03-T10: bounds `pg_advisory_lock` acquisition in the boot-time
    # migration runner (`candleviewer.migrations.boot`). A deadlocked
    # migration in another process turns into a clear `CI-DEP-004` error at
    # this timeout instead of hanging startup indefinitely (ADR-0013 rule 9).
    migration_lock_timeout_s: float = Field(default=300.0, gt=0.0)

    # #2111 (E09-X04 R-5): the start-up and nightly audit chain verify job, `cv-audit-verify`
    # (24-internal-schemas.md section 15.4): the UTC hour of the daily run, and the deadline of
    # one run, at most 6 h (past it the run stops: recorded as stopped, never a success).
    audit_verify_nightly_hour_utc: int = Field(default=4, ge=0, le=23)
    audit_verify_nightly_deadline_s: float = Field(
        default=1800.0, gt=0.0, le=21600.0, allow_inf_nan=False
    )

    # E09-T02: `audit.emit` durably buffers to an on-disk WAL before writing
    # to `audit_log` (F8 — survives a Postgres outage), and the daily
    # checkpoint job appends the head hash to a file outside the database
    # volume so tail truncation is detectable even if Postgres data is lost. The OMS's order lane
    # keeps its own audit WAL in the same directory, `oms_lane.<name>` with its cursor and `.lock`
    # (#913 L2, `oms_wiring.lane_audit_wal`).
    audit_wal_path: str = "var/audit/audit.wal"
    audit_checkpoint_path: str = "var/audit/checkpoints.ndjson"
    # E50-T63: the WAL of the `machine_events` sink (`audit.machine_events`). Empty (default) =
    # beside `audit_wal_path` (`<its directory>/machine_events.wal`): compose's root filesystem is
    # read-only and the audit volume is the writable one. An explicit path's directory is a data
    # directory `CV_BACKUP_ROOT` stays apart from. Capped like the audit WAL, at least 1 MiB. The
    # order lane's own sink writes `oms_lane.<name>` beside it, a persistence bundle composed or
    # not (#913 L2, SEC-S3L2-03, `oms_wiring.lane_sink_wal`).
    machine_event_wal_path: str = ""
    machine_event_wal_max_bytes: int = Field(default=64 * 1024 * 1024, ge=1024 * 1024)
    # ADR-0037 decision 6 (#3009): the audit lane's key files, read once at boot by the composition
    # root (`candleviewer.audit_lane_wiring`). The key makes every lane frame, marker and note; the
    # previous key, set during a rotation, only verifies. Paths, not secrets: their names stay
    # clear of the redaction pattern and `repr()` shows them; the aliases keep the documented
    # variables, and are also the keywords `Settings(...)` takes. An explicit value is checked at
    # load like `CV_TEST_CLOCK_FILE`; the default only by the loader (`BaseSettings` validates
    # defaults unless told not to), so no boot changes here.
    audit_lane_mac_file: str = Field(
        default="/run/secrets/cv_audit_lane_key",
        alias="CV_AUDIT_LANE_KEY_FILE",
        validate_default=False,
    )
    audit_lane_previous_mac_file: str | None = Field(
        default=None, alias="CV_AUDIT_LANE_PREVIOUS_KEY_FILE"
    )

    # E42-T02 (contract #2392): per-user limits for `GET /admin/audit`.
    audit_query_rate_per_minute: int = Field(default=60, ge=1)
    audit_query_max_concurrent: int = Field(default=2, ge=1)
    # Capped at the relational pool's own 30 s statement timeout.
    audit_query_timeout_ms: int = Field(default=4000, ge=1, le=30_000)
    # Audit page reads in flight in the process; past it a read is 503 at once. At most the
    # audit pool's 10 base connections, so the audit writer always has connections left.
    # One slot is kept for the Owner, so at least 2: one for the Owner, one for others.
    audit_query_global_max_concurrent: int = Field(default=4, ge=2, le=10)
    # Per-user audit record budget (same contract). The owner has a separate, larger cap.
    audit_record_budget_per_hour: int = Field(default=120, ge=1)
    audit_record_budget_owner_per_hour: int = Field(default=600, ge=1)
    audit_read_flush_pages: int = Field(default=50, ge=1)
    audit_read_flush_seconds: float = Field(default=300.0, gt=0.0)
    audit_budget_tracked_users: int = Field(default=1024, ge=64)
    # #5331: the first admin-area read of each window is recorded and later reads are counted;
    # the window is this many seconds, 0 records every request (the escape hatch).
    admin_area_coalesce_seconds: int = Field(default=300, ge=0, le=3600)
    audit_inflight_writes: int = Field(default=64, ge=1)
    # #3085: the view-as refusal records' own hourly cap per viewer, the Owner's too (22 "View-as
    # session"); never a slot of the budget above, whose other settings they share.
    view_as_refusal_budget_per_hour: int = Field(default=120, ge=1)
    # E35 (#4834, G-2): the rule routes' refusal records (`rules.scope_denied`, `rules.arm`), each
    # action's own hourly cap per acting user, every role alike (22 "Rule authoring refusal
    # records"); never a slot of the budgets above, whose other settings they share.
    rules_refusal_budget_per_hour: int = Field(default=RULES_REFUSAL_BUDGET_PER_HOUR, ge=1)
    # E42-T02 verify (contract #2392/#2446): the most ids one `POST /admin/audit/verify` spans.
    audit_verify_max_span: int = Field(default=1_000_000, ge=1)
    # Runs per user in a rolling hour (only runs that start count), and each run's time bounds:
    # per statement (capped like the query budget) and overall (past it: 503, slot freed).
    audit_verify_rate_per_hour: int = Field(default=30, ge=1)
    audit_verify_statement_timeout_ms: int = Field(default=10_000, ge=1, le=30_000)
    audit_verify_deadline_s: float = Field(default=60.0, gt=0.0, le=600.0)
    # The most rendered UTF-8 bytes one entry may have for verify to fetch it (4 MiB; at most
    # the 8 MiB batch budget). A larger entry stops the run (503, `entry_too_large@<id>`). An
    # export reads such an entry alone (#889), so lowering this also isolates more entries there.
    audit_verify_max_entry_bytes: int = Field(default=4_194_304, ge=65_536, le=8_388_608)
    # E42-T02 export (#889, 22 `exportAuditLog`): the most entries one export's span may hold and
    # the most bytes its file may have as written (the gzip when compressed). Past either the job
    # fails `export_too_large` and leaves nothing on disk.
    audit_export_max_rows: int = Field(default=1_000_000, ge=1)
    audit_export_max_bytes: int = Field(default=1_073_741_824, ge=1)
    # #889 S10: the longest window one export may ask for, in days (past it `422`,
    # `max_export_range`), and the exports each user may start in a rolling hour (only an export
    # whose job is created counts; past it `429`).
    audit_export_max_range_days: int = Field(default=31, ge=1, le=3650)
    audit_export_rate_per_hour: int = Field(default=5, ge=1)
    # Download (#889 S9): a file is served until this long after its job succeeds (`expires_at`)
    # and deleted once found expired; each user downloads at most this many files in an hour.
    audit_export_ttl_s: int = Field(default=86_400, ge=1)
    audit_download_rate_per_hour: int = Field(default=20, ge=1)
    # #889 S7 (22 `rotateAuditSigningKey`): the signing-key rotations the environment may start in
    # a rolling hour; past it `429 rate_limited`. Only a rotation that starts counts.
    audit_signing_rotate_rate_per_hour: int = Field(default=3, ge=1)
    # Structure one Owner audit page serves, as the `{`, `[` and `,` of its states'
    # renderings; past it the remaining states are withheld (`detail.elided`). The page is
    # serialized on the event loop (C-2.17): the costliest page measured, 4-byte UTF-8
    # strings and then 17-digit floats up to the budget, renders in 29-35 ms at the
    # default and 33-37 ms at the maximum (#2467). The floor, two states at the 16 Ki-character
    # field cap, leaves budget room for one row's states.
    audit_page_structure_budget: int = Field(default=50_000, ge=32_768, le=65_536)

    # E27-T02 / e27-kek.md §4: KEK source vocabulary. `host-keychain` is a deprecated alias
    # of `handle` for one release. The KEK itself never enters Settings or os.environ.
    kek_source: Literal["handle", "file", "none", "host-keychain"] = "handle"
    kek_handle: str = "/run/secrets/cv_kek"
    kek_prev_handle: str | None = None  # only during a KEK rotation window
    kek_version: int = Field(default=1, ge=1)
    # Nonce-ack file: separate writable path (the handoff dir is mounted read-only).
    kek_ack_path: str | None = None
    dek_cache_ttl_s: float = Field(default=300.0, ge=0.0, le=300.0)

    # E04-T01: `configure_logging()` inputs. `log_format="console"` is only
    # permitted in dev/CI contexts — enforced by
    # `candleviewer.observability.logging.configure_logging`, not here.
    log_level: str = "info"
    log_format: Literal["json", "console"] = "json"
    # RFC 3339 instant; absent (`None`) means body logging is off (SR-123
    # default-off requirement). Kept as `str | None` rather than `datetime`
    # so an unparsable value fails fast at settings-load time with a clear
    # `CV_LOG_BODIES_UNTIL` error rather than silently becoming `None`.
    log_bodies_until: str | None = None

    # The exchange's receive window for signed calls; the REST client takes (0, 10000] only, so
    # anything else fails startup instead of leaving every stored key's self-check inconclusive.
    recv_window_ms: int = Field(default=5000, gt=0, le=10_000)
    # E27-T03 (#836): the deployment's egress IP, the one address a stored key's whitelist may
    # hold (SR-E27-04); configuration only, never a request header. Unset while keys are stored,
    # the key self-check latches order entry off.
    egress_ip: str | None = None
    # E27-T03: stored-key self-check cadence. C-12.2 asks for start-up and hourly, so no value
    # may lengthen it (C-4.14); the floor keeps a typo from flooding the audit log and the venue.
    # It is no secret, so its name stays clear of the redaction pattern and `repr()` shows it; the
    # alias keeps the documented variable, and is also the keyword `Settings(...)` takes.
    selfcheck_interval_s: float = Field(
        default=3600.0, ge=60.0, le=3600.0, alias="CV_KEY_SELFCHECK_INTERVAL_S"
    )
    max_ws_topics_per_conn: int = 64
    heatmap_cadence_ms: int = 100
    book_depth: int = 200
    recorder_retention_days: int = 30
    recorder_hot_days: int = 7
    # #2188 `RecordingPolicy` (20-architecture.md §7.2): a chart open this long starts auto-record;
    # a symbol no trigger holds lingers this long; `CV_RECORDER_AUTORECORD_ENABLED` gates
    # chart-open recording only, never a position or a manual row; the cap on recorded symbols.
    recorder_autostart_delay_s: int = Field(default=60, ge=0)
    recorder_autostop_grace_s: int = Field(default=1800, ge=0)
    recorder_autorecord_enabled: bool = True
    recorder_max_symbols: int = Field(default=20, ge=1)
    # E16-FR-01 (#1738): symbols recording for an open chart alone; per session, the distinct
    # chart-open symbols held and the new ones admitted in any 60 s.
    recorder_max_auto_symbols: int = Field(default=20, ge=1)
    recorder_max_auto_per_session: int = Field(default=20, ge=1)
    recorder_auto_start_rate_per_min: int = Field(default=10, ge=1)
    # #2223 (24 Sec.13.7): the periodic book seek anchor's cadence, at any book depth.
    recorder_snapshot_interval_s: int = Field(default=60, ge=1, le=3600)
    # E16-T03: StreamWriter spill WAL (bounded; SR-096 — a volume separate from the backend).
    # Empty (default) = `<data dir>/recorder-wal`, data dir = parent of `parquet_root`.
    recorder_wal_dir: str = ""
    recorder_wal_max_bytes: int = Field(default=1 << 30, ge=1 << 20)
    # #2048: max concurrent DuckDB scans for the /market/klines cold tier (C-2.18).
    cold_kline_concurrency: int = 2
    # #2523 lever 5: byte bound of the cold tier's LRU of kline pages, keyed by the files each
    # page was read from; a page over a quarter of it is not cached, and 0 turns the cache off.
    # Else 2 MiB (see its validator) to 1 GiB, a typo guard (as `replay_readahead_bytes`).
    cold_kline_page_cache_bytes: int = Field(default=64 * 1024 * 1024, ge=0, le=1 << 30)
    # #2060: seconds between reloads of the klines hot-retention rule (rules are editable).
    kline_boundary_refresh_s: int = 600
    # E16-T07 disk budget (ADR-0015 d6, 24-internal-schemas §13.4.1). 600 GB is the E16-K01
    # recommendation for <= 2 symbols at depth 200 (provisional until its live re-measure).
    disk_cap_gb: int = Field(default=600, gt=0)
    disk_warn_pct: int = Field(default=80, gt=0, le=100)
    disk_autostop_pct: int = Field(default=90, gt=0, le=100)
    disk_halt_pct: int = Field(default=95, gt=0, le=100)
    disk_sample_interval_s: float = Field(default=60.0, gt=0)
    # SR-096 escape hatch (recording volume shared with the backend): testnet only (E16-FR-11).
    allow_shared_volume: bool = False
    # E26-T01 replay sessions (24-internal-schemas §13.7): idle reclaim DESTROYs a session after
    # `CV_REPLAY_IDLE_TTL_S` with no control call (ticket: 2 h), checked every
    # `CV_REPLAY_RECLAIM_INTERVAL_S`; per-user open-session quota and window cap use the
    # ticket's keys `CV_REPLAY_MAX_SESSIONS_PER_USER` (2) and `CV_REPLAY_MAX_WINDOW_HOURS` (24).
    # `CV_REPLAY_MAX_LIFETIME_S` destroys a session that old whatever its activity (G6, #2673):
    # a bound, never off (C-4.14).
    replay_idle_ttl_s: float = Field(default=7200.0, ge=60.0, le=86400.0)
    replay_max_lifetime_s: float = Field(default=86400.0, ge=3600.0, le=604800.0)
    replay_reclaim_interval_s: float = Field(default=60.0, ge=1.0, le=3600.0)
    replay_max_sessions_per_user: int = Field(default=2, ge=1, le=16)
    replay_max_window_hours: int = Field(default=24, ge=1, le=24 * 31)
    # E08-T04: public WS ingestion skeleton flag (C-4.13: off by default;
    # removal tracked by E08-T05). Public data only — no credentials.
    ingestion_ws_enabled: bool = False
    # E17 client WS gateway (`23-ws-protocol.md` §4, §9.4): `CV_WS_*`. Defaults = the doc. #415
    # (E17-R-25): the inbound frame cap, the connections per user and the new sockets per user a
    # minute may be lowered, never raised past the protocol's values (threat model §6: a raise
    # needs a security review). M1 may not import `ws`, so the values are spelled out; a test pins
    # them to `ws.limits` and `ws.lifecycle`, and the frame cap to the server's transport cap.
    ws_auth_timeout_s: float = Field(default=10.0, gt=0, le=60)
    # Lowered, never raised: the gateway's cap is the contract value (`ws.limits`), the transport
    # closes a frame 4 KiB above it, and `welcome` advertises the effective value (#572).
    ws_max_inbound_frame_bytes: int = Field(default=262_144, ge=1024, le=262_144)
    # E17-T03 (#412): the per-connection outbound budget (§8.4) and the classification cadence
    # (§8.3) of the WS pipeline (coalescing, adaptive throttling and the §8.4 ladder), the one
    # outbound path since #2409 removed `CV_WS_BACKPRESSURE_ENABLED` (C-4.13). The contract
    # values (`ws.outbound.QUEUE_BYTES` / `QUEUE_FRAMES`) are the ceilings, so either may be lowered
    # and never raised (a raise needs a security review: E17 threat model §6). M1 may not import
    # `ws`, so the numbers are spelled out here and a test pins them. `create_app` reads them into
    # a `BackpressureConfig`. The floors are typo guards, not sizing:
    # a byte budget under one maximum outbound frame (4 MiB, as in `welcome.limits`) or a frame
    # budget under the 200 allowed subscriptions (256 leaves room for control replies) would close
    # a connection at its first large frame or round of snapshots. At a floor one maximum frame
    # fits (a test pins it) and nothing more is promised.
    # #2409: `CV_WS_BACKPRESSURE_ENABLED`, removed. A tombstone, never a value: an operator `.env`
    # or environment that still sets it is refused at load with `WS_BACKPRESSURE_FLAG_REMOVED`
    # (below), where `extra="forbid"` would say only "extra" and a bare environment variable would
    # be ignored. Nothing reads it; a later release may drop the tombstone.
    ws_backpressure_enabled: None = Field(default=None, exclude=True, repr=False)
    ws_queue_bytes: int = Field(default=8_388_608, ge=4_194_304, le=8_388_608)
    ws_queue_frames: int = Field(default=2_000, ge=256, le=2_000)
    ws_classify_interval_ms: int = Field(default=1_000, ge=500, le=10_000)
    ws_max_connections_per_user: int = Field(default=8, ge=1, le=8)
    # #2558: new sockets one user may authenticate per sliding 60 s (§4.3). The excess is refused
    # `bye client_rate_limited` + 4429 before `auth_ok`. Default = `ws.lifecycle` constant of the
    # same name, upper-cased.
    ws_max_auths_per_user_per_min: int = Field(default=20, ge=1, le=20)
    # E21-T01 (23 §6.1, §16.2, BQ-2): distinct (symbol, depth >= 200) `book` subscriptions per
    # connection (`ws.max_deep_book_subs`). Default = `ws.limits.MAX_DEEP_BOOK_SUBSCRIPTIONS`; it
    # may be lowered, never raised (the cap is the deep book's DoS control, E21 threat model).
    ws_max_deep_book_subs: int = Field(default=4, ge=1, le=4)
    # E21-T01 (BQ-1, C-4.13: off by default): `book.{symbol}.500` is offered and moves the symbol's
    # tier to 500; off, such a `sub` is `invalid_topic_format`. Never gates a safety invariant.
    heatmap_depth_500: bool = False
    # E21-T04 (#710, 24 §2.11): the liquidity tracker's keys (`liquidity.*`; `*_pct` are fractions,
    # `min_size` unset = 10 x the instrument's qty step). `liquidity_pinned_symbols` keep their
    # heatmap native column without a viewer and are tracked: the configured stand-in for the rule
    # engine's tracked symbols. Empty by default (no detection without a viewer's symbol pinned);
    # more than `liquidity_pin_max` is a config error at load, never a truncation.
    liquidity_bands_ticks: tuple[int, ...] = (5, 10, 25, 50, 100)
    liquidity_reload_consume_pct: Decimal = Field(
        default=Decimal("0.5"), gt=0, le=1, allow_inf_nan=False
    )
    liquidity_reload_replenish_pct: Decimal = Field(
        default=Decimal("0.9"), gt=0, le=1, allow_inf_nan=False
    )
    liquidity_reload_window_ms: int = Field(default=5_000, gt=0, le=60_000)
    liquidity_min_size: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    liquidity_pinned_symbols: tuple[_PinnedSymbol, ...] = ()
    liquidity_pin_max: int = Field(default=8, ge=1, le=32)
    ws_shutdown_grace_ms: int = Field(default=5000, ge=0, le=60_000)
    ws_shutdown_expected_downtime_ms: int = Field(default=20_000, ge=0, le=600_000)
    # #2565: the api container's SIGTERM -> SIGKILL budget (`CV_API_STOP_BUDGET_S`; the compose
    # files set `stop_grace_period` to the same value) and the bound on uvicorn's drain of open
    # connections (`timeout_graceful_shutdown`). With the WS grace they are the terms
    # `_refuse_unfittable_stop_budget` sums; it is a field validator on the drain, so the drain is
    # declared last. The declared minimums are the smallest values that can ever validate
    # (`MIN_STOP_BUDGET_S`, `MIN_DRAIN_TIMEOUT_S`).
    api_stop_budget_s: int = Field(default=30, ge=MIN_STOP_BUDGET_S, le=120)
    uvicorn_drain_timeout_s: int = Field(default=5, ge=MIN_DRAIN_TIMEOUT_S, le=30)
    # E12 #2031: the BarBuilderSet + BarWriter always run in the app (the `bars_enabled` flag,
    # C-4.13, was removed in #399). `bars_state_root` holds the 60 s state blobs, created
    # owner-only (0700) where the platform allows. Empty (default) = `<data dir>/bars/state`,
    # where the data dir is the parent of `parquet_root` (the app's only data-dir setting).
    # Otherwise it must be absolute and not a symlink; it is
    # normalised with expanduser().resolve() at settings load.
    bars_state_root: str = ""
    # #399: `CV_BARS_ENABLED`, removed. A tombstone like `ws_backpressure_enabled`: any value is
    # refused at load with `BARS_ENABLED_FLAG_REMOVED`; nothing reads it.
    bars_enabled: None = Field(default=None, exclude=True, repr=False)
    # E42-T05 (#966 Q7): the backup volume, the only place backup artefacts are read from
    # (`storage/backup_artefacts.py`); only the backup engine writes it. Empty (default) = unwired.
    # Declared after every path `_refuse_unsafe_backup_root` compares, so they are in `info.data`.
    backup_root: str = ""
    # E12-S04: renko builders (`bars.renko`, C-4.13: off by default; on in staging; the
    # descoping switch, removal at R2). Never gates a safety invariant (C-4.14).
    bars_renko_enabled: bool = False
    # E35-S02-B1 (#1809): run the deterministic rule evaluator in the app (C-4.13: off by
    # default). Never gates a safety invariant (C-4.14): native SL / scope checks stay on.
    rules_evaluator_enabled: bool = False
    # E40-T03: run the server-side alert evaluator (C-4.13: off by default until E40-T04's
    # dispatcher ships; removal with E40-Q02). Never gates a safety invariant (C-4.14).
    alerts_evaluator_enabled: bool = False
    # E40-T04: webhook alert delivery (`alerts.webhook_enabled`). Must stay off until E40-S03
    # ships the egress allow-list; the dispatcher refuses to build with it on.
    alerts_webhook_enabled: bool = False
    # E07-T05: retention scheduler flag (off by default) and cron expressions.
    retention_enabled: bool = False
    retention_cron: str = "0 3 * * *"
    export_cron: str = "15 2 * * *"
    compact_cron: str = "0 3 * * 0"
    # E16-T10: public trade-archive import (20-architecture.md §7.2). Concurrency and bandwidth
    # bound every download so an import never starves live ingestion (C-12.7); the archive base
    # is host-pinned by the adapter's allow-list; decompressed size is capped per file.
    import_max_concurrency: int = Field(default=2, ge=1, le=16)
    import_max_mbps: float = Field(default=50.0, gt=0.0, le=10_000.0)
    import_max_uncompressed_mb: int = Field(default=2048, ge=1)
    # `CV_BYBIT_ARCHIVE_BASE`: None = the adapter's pinned default origin.
    bybit_archive_base: str | None = None
    # E07-X02 (SR-094): weekly cold-tier checksum scrub (off by default, C-4.13).
    scrub_enabled: bool = False
    scrub_interval_s: int = 7 * 24 * 3600
    # E24-T02-F1: supervised settled-funding backfill/refresh (C-4.13: on by default; it only
    # runs when a hot-tier funding store and a REST fetcher exist; on the real backend no store
    # exists yet, so it is a no-op until #1939). Never gates a safety invariant.
    # funding_refresh_interval_s: seconds between refresh passes (also the failure-backoff cap).
    # funding_backfill_days: depth of the first (startup) backfill; later passes cover 2 days.
    funding_enabled: bool = True
    funding_refresh_interval_s: int = Field(default=3600, ge=60)
    funding_backfill_days: int = Field(default=30, ge=1, le=400)
    # E26-T02: replay read-ahead (ADR-0035 proposed; 20-architecture Sec.4.2), bounded in events
    # and bytes, whichever binds first, under a per-session memory ceiling. Defaults: ~30 s of
    # the busiest dense 200-depth minute E26-K01 measured.
    replay_readahead_events: int = Field(default=131_072, ge=1_024, le=4_194_304)
    replay_readahead_bytes: int = Field(default=64 << 20, ge=1 << 20, le=1 << 30)
    replay_memory_ceiling_bytes: int = Field(default=256 << 20, ge=2 << 20, le=4 << 30)
    # #2668 (G1, C-2.17): replay's share of the event loop, all sessions together
    # (`replay.budget.ReplayLoopBudget`): loop seconds per wall second, and the burst a quiet
    # loop banks. No off value (C-4.14); the bounds repeat the budget's own.
    replay_loop_share: float = Field(default=0.25, ge=0.01, le=0.5)
    replay_loop_burst_ms: int = Field(default=50, ge=5, le=250)
    order_rate_per_uid: int = 8
    native_sl_deadline_ms: int = 3000
    killswitch_on_disconnect_s: int = 30
    # #913 slice 3 (20 Sec.6.2, Sec.7.2): the OMS runtime's bounds, read once at its start
    # (`oms_wiring.OmsBounds` checks them together). The submit timeout bounds one create's whole
    # `place`; at most 6 s, so an entry's stop request, answered within 3 x `CV_PERSIST_TIMEOUT` +
    # it, lands 1 s inside the 10 s stop-request bound (the margin is clock skew and commit
    # latency), and B1's 10 s command timeout cuts no `place`.
    oms_submit_timeout_ms: int = Field(default=5000, ge=1000, le=6000)
    # A repeat is `409 idempotency_in_flight` this long (21 Sec.3.3.10): longer than the
    # submission's bounds after its anchor, so no repeat decides an anchor whose request may still
    # send (`_refuse_a_stuck_window_inside_the_bounds`), and at most `OMS_INFLIGHT_STUCK_MAX_S`.
    oms_inflight_stuck_s: float = Field(
        default=30.0, le=OMS_INFLIGHT_STUCK_MAX_S, allow_inf_nan=False
    )
    # The startup sweep's wait for the clock guard's first measurement and the key standing's
    # first read; the sweep must fit a deploy's 60 s `/readyz` smoke window. Account health's boot
    # dead-man's-switch episode waits as long, beyond the down window, for the private-stream
    # consumer's start (`HealthThresholds.startup_wait_s`, 20 Sec.6.2).
    oms_startup_wait_s: float = Field(
        default=OMS_STARTUP_WAIT_DEFAULT_S, ge=5.0, le=45.0, allow_inf_nan=False
    )
    # On stop, submits in flight get this long, then are cancelled; the private-stream consumer's
    # stop (`OMS_CONSUMER_STOP_S`) runs beside it. With `OMS_STOP_RESERVE_S` the runtime's stop
    # keeps within the supervised OMS module's grace (20 Sec.6.2); it is the lifespan's first stop
    # after the gateway's, which `_refuse_unfittable_stop_budget` counts.
    oms_drain_s: float = Field(
        default=10.0, ge=1.0, le=TEARDOWN_BUDGET_S - OMS_STOP_RESERVE_S, allow_inf_nan=False
    )
    # E28-T05 (#909): previews a user may make a second, and in one burst (`api/preview_limiter`).
    # A field check, so a value outside 1-100 refuses startup; no value switches the limit off.
    tradegroups_preview_rate_per_user_per_second: int = Field(
        default=TRADEGROUPS_PREVIEW_RATE_PER_USER_PER_SECOND, ge=1, le=100
    )
    # E35 (#4834, G-2): checks (validate and compile) a user may make a second (`api/rules`). A
    # field check, so a value outside 1-100 refuses startup; no value switches the limit off.
    rules_check_rate_per_user_per_second: int = Field(
        default=RULES_CHECK_RATE_PER_USER_PER_SECOND, ge=1, le=100
    )
    # #913 S4-S: the band (22 `placeOrder`, 24 Sec.8.4 step 3a); no off value (C-4.14).
    oms_price_band_pct: Decimal = Field(
        default=OMS_PRICE_BAND_DEFAULT,
        ge=OMS_PRICE_BAND_MIN,
        le=OMS_PRICE_BAND_MAX,
        allow_inf_nan=False,
    )
    # E29-S06 (#981, 24 Sec.8.13): a settled closed-PnL record is divergent past both, the
    # relative bound (`1e-8`, unvalidated until #843) and the absolute floor (0.01 USDT, PROPOSED).
    # Detection settings: parsed from their text as `Decimal`s, never through a float, no NaN or
    # infinity, above 0, and logged once at start (`ClosedPnlComparer`).
    oms_closed_pnl_tolerance_rel: Decimal = Field(
        default=Decimal("1e-8"), gt=0, le=OMS_CLOSED_PNL_TOLERANCE_REL_MAX, allow_inf_nan=False
    )
    oms_closed_pnl_tolerance_abs: Decimal = Field(
        default=Decimal("0.01"), gt=0, le=OMS_CLOSED_PNL_TOLERANCE_ABS_MAX, allow_inf_nan=False
    )
    # #845, #913 S4-G2: the OMS stores' per-statement cap, lock waits included, so a blocked order
    # write fails within it and order entry is refused (20 Sec.7.2); every store the runtime builds
    # that caps its statements reads it (`oms_wiring.pg_stores`), but the startup sweep, which keeps
    # its own 15 s, and the machine-event store, its own 2 s. Postgres reads 0 as no cap; the floor
    # leaves no off value (C-4.14).
    oms_statement_timeout_ms: int = Field(
        default=OMS_STATEMENT_TIMEOUT_DEFAULT_MS,
        ge=OMS_STATEMENT_TIMEOUT_MIN_MS,
        le=OMS_STATEMENT_TIMEOUT_MAX_MS,
    )
    # Live trading's process-level precondition, with the `trading.live_enabled` flag (rulings Q4,
    # Q6): a live account's order is admitted only while both are on; B17 stays the user's truth.
    trading_live_enabled: bool = False
    # E27-T04: account health windows, configurable as the ticket's Technical notes name them
    # (`CV_ACCOUNT_DOWN_S`, `CV_ACCOUNT_HEARTBEAT_S`). A heartbeat is the private WS's successful
    # auth reply, then any pong or topic message on that socket; the client pings every
    # account_heartbeat_s / 2 (5 s), not at the exchange's suggested 20 s.
    # The caps are US-ACCT-010's NFRs, not tuning room: a heartbeat older than 10 s must not show
    # healthy, and order entry must close within 30 s of the last WS or REST success. No value
    # switches either check off (C-4.14).
    account_heartbeat_s: float = Field(
        default=ACCOUNT_HEARTBEAT_MAX_S, gt=0.0, le=ACCOUNT_HEARTBEAT_MAX_S
    )
    account_down_s: float = Field(default=ACCOUNT_DOWN_MAX_S, gt=0.0, le=ACCOUNT_DOWN_MAX_S)
    # E27-T04 (US-ACCT-008): a wallet snapshot is `balance_stale` once older than
    # `CV_WALLET_STALE_S`, and a REST read truth-checks it after `CV_WALLET_RECONCILE_S` without a
    # refresh (while the private WS is down, every `CV_ACCOUNT_HEARTBEAT_S` instead). Two
    # thresholds, not one: the display flag and the reconciliation cadence. The caps are the
    # contract's, not tuning room: config may tighten a window, never loosen it, so that no value
    # (an infinite window, or milliseconds mistaken for seconds) switches the stale flag or the
    # truth-check off (C-4.14). The stale flag comes before the truth-check.
    wallet_stale_s: float = Field(
        default=WALLET_STALE_S, gt=0.0, le=WALLET_STALE_S, allow_inf_nan=False
    )
    wallet_reconcile_s: float = Field(
        default=WALLET_RECONCILE_S, gt=0.0, le=WALLET_RECONCILE_S, allow_inf_nan=False
    )
    # E27-T04: key-age policy (US-ACCT-005), deployment config for v1 (decision Q4 on #837).
    # Bounded so that no value switches the reminder off (C-4.14): overdue within a year, and a
    # warning window of at least a day that ends before the due date (Settings and the policy
    # check that). Age never disables a key. The day counts are no secret, so their names stay
    # clear of the redaction pattern and `repr()` shows them; the aliases keep the documented
    # variables, and are also the keywords `Settings(...)` takes.
    rotation_policy_days: int = Field(default=90, ge=2, le=365, alias="CV_KEY_ROTATION_POLICY_DAYS")
    rotation_warn_days: int = Field(default=14, ge=1, le=364, alias="CV_KEY_ROTATION_WARN_DAYS")

    git_sha: str = "unknown"
    version: str = "0.1.0"

    @property
    def mesh_cidrs(self) -> tuple[str, ...]:
        """`CV_MESH_CIDRS_CSV` split on commas, trimmed, empties dropped."""
        return tuple(part.strip() for part in self.mesh_cidrs_csv.split(",") if part.strip())

    @property
    def allowed_origin_set(self) -> frozenset[str]:
        """`CV_ALLOWED_ORIGINS` split on commas, trimmed, trailing `/` dropped."""
        return frozenset(
            o.strip().rstrip("/") for o in self.allowed_origins.split(",") if o.strip()
        )

    @property
    def data_dir(self) -> Path:
        """The data dir: the parent of `parquet_root`, with `~` expanded and the path resolved, so
        it is absolute and holds no `..`. The recorder WAL anchors in it (SR-097 pattern) and so
        does the lost-jobs count (E42-T05), whatever form `CV_PARQUET_ROOT` is given in."""
        return _data_dir_of(self.parquet_root)

    # #5303: the refusals below are field validators, each on the last field it reads, so a
    # refusal reports only the offending field; `info.data` holds the fields declared above it
    # that validated. A field that failed its own check is missing there, and has refused.

    @field_validator("liquidity_bands_ticks")
    @classmethod
    def _check_liquidity_bands(cls, bands: tuple[int, ...]) -> tuple[int, ...]:
        """E21-T04: the bands ascend and are positive."""
        if not bands or list(bands) != sorted(set(bands)) or bands[0] <= 0:
            raise ValueError("CV_LIQUIDITY_BANDS_TICKS must be distinct, positive and ascending")
        return bands

    @field_validator("liquidity_pinned_symbols")
    @classmethod
    def _check_liquidity_pins(cls, pins: tuple[str, ...]) -> tuple[str, ...]:
        """E21-T04: the pins are distinct."""
        if len(set(pins)) != len(pins):
            raise ValueError("CV_LIQUIDITY_PINNED_SYMBOLS must not repeat a symbol")
        return pins

    @field_validator("liquidity_pin_max")
    @classmethod
    def _check_liquidity_pin_cap(cls, pin_max: int, info: ValidationInfo) -> int:
        """E21-T04: the pins are within the cap (over the cap is refused, never truncated)."""
        pins = info.data.get("liquidity_pinned_symbols", ())
        if len(pins) > pin_max:
            raise ValueError(
                f"CV_LIQUIDITY_PINNED_SYMBOLS holds {len(pins)} symbols; "
                f"CV_LIQUIDITY_PIN_MAX is {pin_max}"
            )
        return pin_max

    @field_validator("allow_shared_volume")
    @classmethod
    def _refuse_shared_volume_outside_testnet(cls, value: bool, info: ValidationInfo) -> bool:
        """E16-FR-11 (#1741, SR-096): live and demo never boot with the shared-volume hatch."""
        if value and info.data.get("environment") is not Environment.TESTNET:
            raise ValueError(
                "CV_ALLOW_SHARED_VOLUME is refused when CV_ENVIRONMENT is live or demo"
            )
        return value

    @field_validator("kek_source")
    @classmethod
    def _refuse_file_kek_on_live(cls, value: str, info: ValidationInfo) -> str:
        """E27-T02 / e27-kek.md §4: fatal before any module starts (`kek_source_not_permitted`)."""
        if info.data.get("environment") is Environment.LIVE and value == "file":
            raise ValueError("kek_source_not_permitted: CV_KEK_SOURCE=file is refused in live")
        return value

    @field_validator("auth_totp_key_hex", "auth_recovery_hmac_key_hex")
    @classmethod
    def _blank_env_auth_key_is_unset(cls, value: SecretStr | None) -> SecretStr | None:
        """#2152: a blank old env auth key counts as unset (a compose passthrough), as a blank
        `CV_AUDIT_LANE_MAC_FILE` does. Live refuses a set one in `model_post_init`."""
        if value is None or not value.get_secret_value().strip():
            return None
        return value

    @field_validator("storage_backend")
    @classmethod
    def _refuse_dev_questdb_password_on_live(cls, value: str, info: ValidationInfo) -> str:
        """#2037 S1: live on the real backend must not use the QuestDB dev default password.
        On the backend field, declared after the password, so the password is never reported."""
        password = info.data.get("questdb_pg_password")
        if (
            info.data.get("environment") is Environment.LIVE
            and value == "real"
            and isinstance(password, SecretStr)
            and password.get_secret_value() == _QUESTDB_DEV_PASSWORD
        ):
            raise ValueError(
                "CV_QUESTDB_PG_PASSWORD must be set to a non-default value "
                "(environment=live, storage_backend=real)"
            )
        return value

    @field_validator("replay_memory_ceiling_bytes")
    @classmethod
    def _replay_ceiling_above_readahead(cls, ceiling: int, info: ValidationInfo) -> int:
        """E26-T02: the replay memory ceiling holds the read-ahead queue plus the stream windows."""
        readahead = info.data.get("replay_readahead_bytes")
        if readahead is not None and ceiling <= readahead:
            raise ValueError("CV_REPLAY_MEMORY_CEILING_BYTES must exceed CV_REPLAY_READAHEAD_BYTES")
        return ceiling

    @field_validator("recorder_wal_dir")
    @classmethod
    def _anchor_recorder_wal_dir(cls, value: str, info: ValidationInfo) -> str:
        """E16-T03 (SR-097 pattern): `CV_RECORDER_WAL_DIR` must be absolute, have no `..`
        segment, not be a symlink, and resolve inside the data dir (the parent of
        `parquet_root`). It is created with `mkdir(parents=True)`, so a traversal here would
        create directories anywhere."""
        parquet_root = info.data.get("parquet_root")
        if not isinstance(parquet_root, str):
            return value
        lake = _expanded(Path(parquet_root))
        text = value.strip()
        raw = _expanded(Path(text)) if text else lake and lake.resolve().parent / "recorder-wal"
        if lake is None or raw is None:
            return value
        root = lake.resolve().parent
        if not raw.is_absolute():
            raise RecorderWalDirError("CV_RECORDER_WAL_DIR must be an absolute path")
        if ".." in raw.parts:
            raise RecorderWalDirError("CV_RECORDER_WAL_DIR must not contain '..'")
        if raw.is_symlink():
            raise RecorderWalDirError("CV_RECORDER_WAL_DIR must not be a symlink")
        resolved = raw.resolve()
        if resolved == root or not resolved.is_relative_to(root):
            raise RecorderWalDirError(
                "CV_RECORDER_WAL_DIR must be inside the data dir (the parent of CV_PARQUET_ROOT)"
            )
        return str(resolved)

    @model_validator(mode="after")
    def _anchor_machine_event_wal(self) -> Settings:
        """E50-T63: an empty `CV_MACHINE_EVENT_WAL_PATH` sits beside the audit WAL."""
        if not self.machine_event_wal_path.strip():
            beside = Path(self.audit_wal_path).parent / "machine_events.wal"
            object.__setattr__(self, "machine_event_wal_path", str(beside))
        return self

    @field_validator("bars_state_root")
    @classmethod
    def _anchor_bars_state_root(cls, value: str, info: ValidationInfo) -> str:
        parquet_root = info.data.get("parquet_root")
        if not isinstance(parquet_root, str):
            return value
        raw = value.strip()
        lake = _expanded(Path(parquet_root))
        expanded = _expanded(Path(raw)) if raw else lake and lake.parent / "bars" / "state"
        if expanded is None:
            return value
        if raw and not expanded.is_absolute():
            raise ValueError("CV_BARS_STATE_ROOT must be an absolute path")
        if expanded.is_symlink():
            raise ValueError("CV_BARS_STATE_ROOT must not be a symlink")
        return str(expanded.resolve())

    @field_validator("audit_lane_mac_file", "audit_lane_previous_mac_file")
    @classmethod
    def _check_audit_lane_key_files(cls, value: str | None, info: ValidationInfo) -> str | None:
        """ADR-0037 decision 6: an explicit key file path obeys `key_file_path_refusal`; a blank
        one counts as unset (a compose passthrough), as an empty `CV_TEST_CLOCK_FILE` does. A
        field validator, so a refusal carries only this field's input (#2728, C-12.6)."""
        field = cls.model_fields[str(info.field_name)]
        if value is None or not value.strip():
            return field.default if isinstance(field.default, str) else None
        refusal = key_file_path_refusal(value)
        if refusal is not None:
            raise ValueError(f"{field.alias} {refusal}")
        return value

    def test_clock_refusal(self) -> str | None:
        """#2086: why the server test clock may not run here, or None on a keyless testnet."""
        return _keyless_testnet_refusal("CV_TEST_CLOCK", self.environment)

    @field_validator("test_clock_file")
    @classmethod
    def _refuse_test_clock_outside_keyless_testnet(
        cls, value: str | None, info: ValidationInfo
    ) -> str | None:
        """#2086 Q1 (E16-FR-11, E49 T-E1): the test clock moves auth time, so live, demo or a
        configured exchange key refuses startup before any module starts. #2728: the file path
        is absolute, without `..`, and neither it nor a directory above it is a symlink.

        A field validator, not a model one (#2728): a refusal's `errors()` and `json()` carry
        only this field's input, never another setting's value (C-12.6; `CV_BYBIT_API_*` is no
        setting, so `Settings` never holds its value; a `.env` entry fails startup, by name only).
        It also runs on the default, so
        `CV_TEST_CLOCK` alone is refused; `info.data` holds the
        fields declared above."""
        enabled = info.data.get("test_clock", False)
        if not enabled and not value:
            return value
        refusal = _keyless_testnet_refusal(
            "CV_TEST_CLOCK",
            info.data.get("environment"),
        )
        if refusal is not None:
            raise ValueError(refusal)
        if not (enabled and value):
            raise ValueError("CV_TEST_CLOCK and CV_TEST_CLOCK_FILE must be set together")
        path = Path(value)
        if not path.is_absolute():
            raise ValueError("CV_TEST_CLOCK_FILE must be an absolute path")
        if ".." in path.parts:
            raise ValueError("CV_TEST_CLOCK_FILE must not contain '..'")
        if path.is_symlink():
            raise ValueError("CV_TEST_CLOCK_FILE must not be a symlink")
        if os.path.realpath(path) != str(path):
            raise ValueError("CV_TEST_CLOCK_FILE must not be under a symlinked directory")
        return value

    def auth_perf_refusal(self) -> str | None:
        """#2097: why `CV_AUTH_PERF_ENABLED` may not be on here, or None on a keyless testnet.
        The app checks this again at build time (`api.auth_perf.auth_perf_enabled`)."""
        return _keyless_testnet_refusal("CV_AUTH_PERF_ENABLED", self.environment)

    @field_validator("auth_perf_enabled")
    @classmethod
    def _refuse_auth_perf_outside_keyless_testnet(cls, value: bool, info: ValidationInfo) -> bool:
        """#2097 Q1, the #2086 gate: perf instrumentation never runs in live or demo, or next
        to an exchange key; startup fails before any module starts. A field validator, not a
        model one: `hide_input_in_errors` hides input only from the message, and a model
        validator's `ValidationError.errors()` would still carry the whole input (C-12.6;
        `CV_BYBIT_API_*` is no setting, so `Settings` never holds its value; a `.env` entry fails
        startup, by name only).
        `info.data` holds the fields declared above."""
        if not value:
            return value
        refusal = _keyless_testnet_refusal(
            "CV_AUTH_PERF_ENABLED",
            info.data.get("environment"),
        )
        if refusal is not None:
            raise ValueError(refusal)
        return value

    def account_fixture_refusal(self) -> str | None:
        """#2893: why the account fixture transport may not run here, or None in dev/test. The
        dev package re-checks it, as `build_test_clock` does; the dir's path rules run at load."""
        return _account_fixture_refusal(
            self.account_fixture,
            self.environment,
            self.feed,
            self.test_clock,
        )

    @field_validator("account_fixture_dir")
    @classmethod
    def _refuse_account_fixture_outside_dev_test(
        cls, value: str | None, info: ValidationInfo
    ) -> str | None:
        """#2893 rulings 2 and 10: the fixture transport answers exchange calls for fabricated
        keys, so outside dev/test it refuses startup before any module starts, and a dir without
        the switch is refused rather than ignored. The dir is absolute, without `..`, and neither
        it nor a directory above it is a symlink (the test clock's rules, #2728).

        A field validator, not a model one (#2728): a refusal's `errors()` and `json()` carry only
        the dir's input, never another setting's value (C-12.6; `CV_BYBIT_API_*` is no
        setting, so `Settings` never holds its value; a `.env` entry fails startup, by name only).
        It also runs on the default, so `CV_ACCOUNT_FIXTURE` alone is gated; `info.data` holds the
        fields declared above. An empty dir alone counts as unset, as an empty `CV_TEST_CLOCK_FILE`
        does, so a blank passthrough never stops a boot; an empty switch is still refused."""
        scenario = info.data.get("account_fixture")
        if scenario is None and not value:
            return None
        refusal = _account_fixture_refusal(
            scenario,
            info.data.get("environment"),
            info.data.get("feed"),
            info.data.get("test_clock", False),
        )
        if refusal is not None:
            raise ValueError(refusal)
        if value is None:
            return value
        path = Path(value)
        if not path.is_absolute():
            raise ValueError("CV_ACCOUNT_FIXTURE_DIR must be an absolute path")
        if ".." in path.parts:
            raise ValueError("CV_ACCOUNT_FIXTURE_DIR must not contain '..'")
        if path.is_symlink():
            raise ValueError("CV_ACCOUNT_FIXTURE_DIR must not be a symlink")
        if Path(os.path.realpath(path)) != path:  # Path equality ignores a trailing `/`
            raise ValueError("CV_ACCOUNT_FIXTURE_DIR must not be under a symlinked directory")
        return value

    @field_validator("backup_root")
    @classmethod
    def _refuse_unsafe_backup_root(cls, value: str, info: ValidationInfo) -> str:
        """E42-T05: the test clock's path rules (#2728), not `/`, blank = unset; and none of
        `_data_directories`, nor inside or above one, so no catalogue `location` reaches their
        files through the root. A field validator, so a refusal carries only this value (#2728,
        C-12.6). Returned normalised (no trailing `/`), as `LocalArtefactStore` takes it."""
        if not value.strip():
            return ""
        path = Path(value)
        if not path.is_absolute():
            raise ValueError("CV_BACKUP_ROOT must be an absolute path")
        if path == Path("/"):
            raise ValueError("CV_BACKUP_ROOT must not be /")
        if ".." in path.parts:
            raise ValueError("CV_BACKUP_ROOT must not contain '..'")
        if path.is_symlink():
            raise ValueError("CV_BACKUP_ROOT must not be a symlink")
        if Path(os.path.realpath(path)) != path:
            raise ValueError("CV_BACKUP_ROOT must not be under a symlinked directory")
        for name, directory in _data_directories(info.data).items():
            if path.is_relative_to(directory) or directory.is_relative_to(path):
                raise ValueError(f"CV_BACKUP_ROOT must not be, contain or lie inside {name}")
        return str(path)

    @field_validator("ws_backpressure_enabled", mode="before")
    @classmethod
    def _refuse_the_removed_backpressure_flag(cls, value: object) -> None:
        """#2409: any value given at all is refused, with what to do; only the unset default,
        `None`, passes. The message names no value (C-12.6)."""
        if value is None:
            return None
        raise ValueError(WS_BACKPRESSURE_FLAG_REMOVED)

    @field_validator("bars_enabled", mode="before")
    @classmethod
    def _refuse_the_removed_bars_flag(cls, value: object) -> None:
        """#399: any value given at all is refused, with what to do; only the unset default,
        `None`, passes. The message names no value (C-12.6)."""
        if value is None:
            return None
        raise ValueError(BARS_ENABLED_FLAG_REMOVED)

    @field_validator("uvicorn_drain_timeout_s", mode="before")
    @classmethod
    def _explain_a_drain_below_the_floor(cls, value: Any) -> Any:
        """#2565: the floor is the declared range (`ge=MIN_DRAIN_TIMEOUT_S`); this runs first so
        a refusal says why. When the drain ends uvicorn cancels what is still running and sends
        the lifespan `shutdown` without awaiting the cancelled handlers, so a drain shorter than
        one close can need would cancel a handler that is still writing its
        `ws.connection.closed` row. Names and numbers only in the message."""
        try:
            seconds = int(value)  # an environment value arrives as a str
        except (TypeError, ValueError, OverflowError):  # OverflowError: `int(float("inf"))`
            return value  # not a number: the field's own check refuses it
        if seconds < MIN_DRAIN_TIMEOUT_S:
            raise ValueError(
                f"CV_UVICORN_DRAIN_TIMEOUT_S={seconds} is shorter than the {MIN_DRAIN_TIMEOUT_S} s "
                f"one WS close can need: CLOSE_FLUSH_TIMEOUT_S ({CLOSE_FLUSH_TIMEOUT_S:g} s) + "
                f"CLOSE_AUDIT_TIMEOUT_S ({CLOSE_AUDIT_TIMEOUT_S:g} s). uvicorn would cancel a "
                "handler that is still writing its ws.connection.closed row"
            )
        return value

    @field_validator("uvicorn_drain_timeout_s")
    @classmethod
    def _refuse_unfittable_stop_budget(cls, drain_s: int, info: ValidationInfo) -> int:
        """#2565: refuse a config whose planned shutdown cannot finish inside the container's stop
        budget. `candleviewer.server.PlannedShutdownServer` runs the WS grace, the close flush,
        uvicorn's drain and then the lifespan teardown one after another; a sum above
        `api_stop_budget_s` means the runtime SIGKILLs the teardown, so storage flushes and
        secrets zeroing never run. Only names and numbers go into the message, never a value that
        could be a secret.

        A field validator on the last of the three terms, not a model one (#2728 did the same
        for the test clock): a refusal's `errors()` and `json()` carry only this field's input,
        never every setting (C-12.6; `CV_BYBIT_API_*` is no setting, so `Settings`
        never holds its value; a `.env` entry fails startup, by name only). `info.data` holds the
        other two terms; one whose own check failed is absent, and its error is the one to report.

        The sum is the worst case of ONE hung module: `Supervisor._stop_each` cuts a stop off at
        its grace plus `STOP_SLACK_S` (`TEARDOWN_STOP_CAP_S`), and the two fixed ticks of the exit
        path add `SHUTDOWN_TICKS_S`. Several modules that each hang to their own bound would still
        outrun any budget, and the lifespan's own stops before `Supervisor.stop_all` are outside
        it: most are short, but `BarsRuntime.stop` (up to 30 s with bars on) and the metrics
        listener's unbounded drain can use the whole budget alone (#2878); the account health
        runtime's stop is bounded, at 25 s in three steps: `STOP_TIMEOUT_S` (11 s) for the loops
        and for the drain, `RELEASE_TIMEOUT_S` (3 s) for its pool. The OMS runtime's stop (#913
        slice 3E, SEC-S3B1-02) runs first after the gateway's, so only this sum's terms before
        the teardown come before it, and it is the one stop the sum lets run to its bound: the
        longer of `CV_OMS_DRAIN_S` and its private-stream consumer's stop, which runs beside the
        drain (`OMS_CONSUMER_STOP_S`, 2 s; E29-T05 S8b), plus `OMS_STOP_RESERVE_S`, at most
        `TEARDOWN_BUDGET_S` (the drain's ceiling is `TEARDOWN_BUDGET_S` less the reserve, and the
        consumer's stop is below it), inside `TEARDOWN_STOP_CAP_S`. Every config this accepts
        therefore leaves it its whole bound, its journal included: at the defaults it ends by 27.2
        of the 30 s. An OMS stop that uses its
        whole bound leaves `stop_all`, the KEK zeroing included, about 2.8 s at the defaults: it
        is the one hung module the sum covers, so a second one would outrun the budget. A sum
        exactly at the budget passes and leaves the other modules' normal stop time nothing, so
        the largest grace is a limit, not a recommendation. Integer milliseconds, so a boundary is
        not a float error.

        That cut is cooperative (#3361): `asyncio.timeout` cancels the stop once. A stop that
        swallows that cancellation and keeps waiting, or that blocks the event loop, holds
        `_stop_each`, and every stop after it, `secrets.stop()` zeroing the KEK included, until
        the runtime's SIGKILL at the budget; no in-process bound can cut it. That is accepted,
        not bounded: every module stop is our own code, which, with what it awaits, must honour
        cancellation and never block the loop (`.claude/rules/20-python-backend.md`, AGENTS.md
        §5.2), and an unzeroed KEK then lives no longer than the process, which the runtime
        kills at the budget."""
        grace_ms = info.data.get("ws_shutdown_grace_ms")
        budget_s = info.data.get("api_stop_budget_s")
        if grace_ms is None or budget_s is None:
            return drain_s  # that term's own check failed: its error is the one to report
        fixed_s = CLOSE_FLUSH_TIMEOUT_S + TEARDOWN_STOP_CAP_S + SHUTDOWN_TICKS_S
        needed_ms = grace_ms + drain_s * 1000 + round(fixed_s * 1000)
        if needed_ms > budget_s * 1000:
            raise ValueError(
                f"the planned shutdown needs {needed_ms / 1000:g} s but "
                f"CV_API_STOP_BUDGET_S={budget_s}: "
                f"CV_WS_SHUTDOWN_GRACE_MS={grace_ms} ({grace_ms / 1000:g} s) "
                f"+ WS close flush CLOSE_FLUSH_TIMEOUT_S ({CLOSE_FLUSH_TIMEOUT_S:g} s) "
                f"+ CV_UVICORN_DRAIN_TIMEOUT_S={drain_s} "
                f"+ one module's hard stop bound TEARDOWN_BUDGET_S + STOP_SLACK_S "
                f"({TEARDOWN_STOP_CAP_S:g} s) + SHUTDOWN_TICKS_S ({SHUTDOWN_TICKS_S:g} s). "
                "Lower the grace or the drain timeout, or raise CV_API_STOP_BUDGET_S together "
                "with the api service's stop_grace_period (infra/compose)"
            )
        return drain_s

    @field_validator("oms_closed_pnl_tolerance_rel", "oms_closed_pnl_tolerance_abs", mode="before")
    @classmethod
    def _refuse_a_float_tolerance(cls, value: object) -> object:
        """A float would reach the `Decimal` with its binary error (`1e-7` lands just below):
        only text or a `Decimal` is parsed (20 Sec.7.2)."""
        if not isinstance(value, str | Decimal):
            raise ValueError("a closed-PnL tolerance is given as text, never a float")
        return value

    @field_validator("oms_inflight_stuck_s")
    @classmethod
    def _refuse_a_stuck_window_inside_the_bounds(
        cls, stuck_s: float, info: ValidationInfo
    ) -> float:
        """#913 slice 3: a repeat decides an undecided anchor only once its request can no longer
        send, so the window outlasts the submission's bounds after its anchor (24 Sec.8.4). A field
        validator on the second term (#2728): a refusal carries this input alone (C-12.6); a
        submit timeout whose own check failed is absent, and its error is the one to report."""
        submit_ms = info.data.get("oms_submit_timeout_ms")
        if submit_ms is not None and not stuck_s > submit_ms / 1000 + OMS_AFTER_ANCHOR_S:
            raise ValueError(
                "CV_OMS_INFLIGHT_STUCK_S must be above the submission's bounds after its anchor: "
                f"CV_OMS_SUBMIT_TIMEOUT_MS / 1000 + {OMS_AFTER_ANCHOR_S:g} s"
            )
        return stuck_s

    @field_validator("account_down_s")
    @classmethod
    def _refuse_unordered_account_windows(cls, down_s: float, info: ValidationInfo) -> float:
        """E27-T04: the heartbeat window must end inside the down window, as `HealthThresholds`
        requires. A bad pair refuses startup here rather than failing wherever the wiring first
        builds one.

        A field validator on the second window, not a model one (#2728, #2565): a refusal's
        `errors()` and `json()` carry only this field's input, never every setting
        (C-12.6; `CV_BYBIT_API_*` is no setting, so `Settings` never holds its value; a `.env`
        entry fails startup, by name only).
        `info.data` holds the heartbeat window, declared first; one whose own check failed is
        absent, and its error is the one to report."""
        heartbeat_s = info.data.get("account_heartbeat_s")
        if heartbeat_s is not None and not heartbeat_s < down_s:
            raise ValueError("CV_ACCOUNT_HEARTBEAT_S must be less than CV_ACCOUNT_DOWN_S")
        return down_s

    @field_validator("wallet_reconcile_s")
    @classmethod
    def _refuse_unordered_wallet_windows(cls, reconcile_s: float, info: ValidationInfo) -> float:
        """E27-T04: the stale flag comes before the REST truth-check, as `WalletThresholds`
        requires. A field validator on the second window, as for the account windows, so a
        refusal never carries another setting (#2728, C-12.6); a stale window whose own check
        failed is absent from `info.data` and its error is the one to report."""
        stale_s = info.data.get("wallet_stale_s")
        if stale_s is not None and not stale_s < reconcile_s:
            raise ValueError("CV_WALLET_STALE_S must be less than CV_WALLET_RECONCILE_S")
        return reconcile_s

    @field_validator("rotation_warn_days")
    @classmethod
    def _refuse_unordered_key_rotation_windows(cls, warn_days: int, info: ValidationInfo) -> int:
        """E27-T04: the key-rotation warning must end inside the policy, as `KeyRotationPolicy`
        requires. A bad pair refuses startup here rather than failing wherever the wiring first
        builds one.

        A field validator on the second window, not a model one (#2728, #2565): a refusal's
        `errors()` and `json()` carry only this field's input, never every setting
        (C-12.6; `CV_BYBIT_API_*` is no setting, so `Settings` never holds its value; a `.env`
        entry fails startup, by name only).
        `info.data` holds the policy days, declared first and
        keyed by field name, not by alias; a value whose own check failed is absent, and its error
        is the one to report."""
        policy_days = info.data.get("rotation_policy_days")
        if policy_days is not None and not warn_days < policy_days:
            raise ValueError(
                "CV_KEY_ROTATION_WARN_DAYS must be less than CV_KEY_ROTATION_POLICY_DAYS"
            )
        return warn_days

    @field_validator("bind_host")
    @classmethod
    def _bind_host_not_wildcard(cls, value: str) -> str:
        """`CV_BIND_HOST` must never be `0.0.0.0` (C-12.9, no public exposure)."""
        if value == "0.0.0.0":  # noqa: S104  # nosec B104
            raise ValueError(
                "CV_BIND_HOST must not be 0.0.0.0 (see docs/plan/20-architecture.md Sec.7.2)"
            )
        return value

    @field_validator("feed_rate_hz")
    @classmethod
    def _feed_rate_positive(cls, value: float) -> float:
        """`CV_FEED_RATE_HZ` must be positive (acceptance criterion 2)."""
        if value <= 0:
            raise ValueError("CV_FEED_RATE_HZ must be > 0")
        return value

    @field_validator("cold_kline_page_cache_bytes")
    @classmethod
    def _refuse_a_page_cache_bound_under_2_mib(cls, value: int) -> int:
        """#2523 lever 5: under 2 MiB it holds few pages or none (each costs 384 KiB or more)."""
        if 0 < value < 2 << 20:
            raise ValueError("CV_COLD_KLINE_PAGE_CACHE_BYTES must be 0 (off) or 2 MiB to 1 GiB")
        return value

    @field_validator("allowed_origins")
    @classmethod
    def _allowed_origins_are_serialised(cls, value: str) -> str:
        """#2239 (SR-042): REST and the WS upgrade compare browser `Origin` headers exactly,
        so each entry (after `allowed_origin_set`'s trim and trailing-`/` drop) must be a
        serialised origin. A bad entry fails startup instead of silently never matching;
        blank segments between commas are ignored."""
        for part in value.split(","):
            entry = part.strip()
            if entry and not is_serialised_origin(entry.rstrip("/")):
                raise ValueError(
                    f"CV_ALLOWED_ORIGINS entry {entry!r} is not a serialised origin "
                    "(scheme://host[:port]: lowercase, ASCII host, no path, no default port)"
                )
        return value

    @field_validator("mesh_trusted_proxy_header")
    @classmethod
    def _trusted_proxy_header_is_a_field_name(cls, value: str | None) -> str | None:
        """#2275: an HTTP field name, lowercased as ASGI delivers it; blank means unset. A
        misspelt name (`X-Forwarded-For:`) would silently never be read: it fails startup."""
        name = (value or "").strip().lower()
        if not name:
            return None
        if _FIELD_NAME_RE.fullmatch(name) is None:
            raise ValueError(f"CV_MESH_TRUSTED_PROXY_HEADER {value!r} is not an HTTP header name")
        return name

    @field_validator("egress_ip")
    @classmethod
    def _egress_ip_is_one_address(cls, value: str | None) -> str | None:
        """E27-T03: one IP literal, normalised; blank means unset. A typo fails startup instead
        of failing every stored key's whitelist check."""
        text = (value or "").strip()
        if not text:
            return None
        try:
            return str(ipaddress.ip_address(text))
        except ValueError:
            raise ValueError(f"CV_EGRESS_IP {value!r} is not an IP address") from None

    @field_validator("mesh_trusted_proxy_address")
    @classmethod
    def _trusted_proxy_address_is_an_ip(cls, value: str | None) -> str | None:
        """#2275: the proxy's TCP peer address as an IP literal, normalised (an IPv4-mapped
        IPv6 address becomes IPv4, as `CidrAllowList` matches it); blank means unset. A
        hostname, `host:port` or CIDR never equals the peer, so the header would silently
        never be read and every client recorded as the proxy: it fails startup instead."""
        text = (value or "").strip()
        if not text:
            return None
        try:
            address = ipaddress.ip_address(text)
        except ValueError:
            raise ValueError(
                f"CV_MESH_TRUSTED_PROXY_ADDRESS {value!r} is not an IP address "
                "(the proxy's address as the API sees it, e.g. 127.0.0.1)"
            ) from None
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        return str(address)

    @field_validator("version")
    @classmethod
    def _version_is_a_build_label(cls, value: str) -> str:
        """#306 (E10-S04): `/healthz`, `/readyz` and every `welcome` carry `CV_VERSION`, and the
        web client drops a label outside the contract's bound, which turns SCR-157 off without a
        trace. Such a label refuses startup before any module starts; it is never cut or cleaned
        into a label no build has. A blank value is refused, not defaulted: it names no label.
        The message is fixed text naming the variable and the rule, and `hide_input_in_errors`
        keeps the label out of `str()`."""
        if len(value) > _BUILD_LABEL_MAX_LENGTH or _BUILD_LABEL_RE.fullmatch(value) is None:
            raise ValueError(
                f"CV_VERSION must be 1 to {_BUILD_LABEL_MAX_LENGTH} printable ASCII characters "
                "with no space at either end"
            )
        return value

    @field_validator("mesh_trusted_proxy_address")
    @classmethod
    def _trusted_proxy_set_together(cls, value: str | None, info: ValidationInfo) -> str | None:
        """#2275: with only one of the pair set the header is never read, so every request
        through the proxy would be recorded as the proxy: it fails startup instead. Declared
        after `_trusted_proxy_address_is_an_ip`, so it runs after it; a header that failed its
        own check is not in `info.data` and has refused already."""
        if "mesh_trusted_proxy_header" not in info.data:
            return value
        if (info.data["mesh_trusted_proxy_header"] is None) != (value is None):
            raise ValueError(
                "CV_MESH_TRUSTED_PROXY_HEADER and CV_MESH_TRUSTED_PROXY_ADDRESS "
                "must be set together"
            )
        return value

    def model_post_init(self, __context: object) -> None:
        """#2386: the public feed needs no key, so `CV_FEED=live` requires none.

        #2152 AC2: live refuses an env auth key (below), before any module starts.
        """
        # #2152 AC2: live generates its auth keyring inside M2, so an old env auth key refuses
        # the start before any module starts (`auth_key_env_forbidden`). Raised here, not in a
        # field validator, so the refusal carries a placeholder input and never the key itself.
        if self.environment is Environment.LIVE:
            env_keys = {
                "auth_totp_key_hex": self.auth_totp_key_hex,
                "auth_recovery_hmac_key_hex": self.auth_recovery_hmac_key_hex,
            }
            named = [f"CV_{field.upper()}" for field, key in env_keys.items() if key is not None]
            if named:
                field = named[0].removeprefix("CV_").lower()
                message = f"auth_key_env_forbidden: {' and '.join(named)} refused in live"
                raise _refusal(field, "(set)", message)
        # #5303: an anchor that met an unknown `~user` kept its value (`_expanded`); expanding
        # the three paths again raises the `RuntimeError` an unanchorable path always raised.
        for path in (self.parquet_root, self.recorder_wal_dir, self.bars_state_root):
            Path(path).expanduser()

    def __repr_args__(self) -> list[tuple[str | None, object]]:
        """Redact any field whose name looks like a secret before it is ever printed.

        Applies to `repr()`, `str()` and pydantic's own `__repr__` machinery,
        so `Settings` can never leak a DSN/key/token/password/secret into a
        log line, exception message or debugger dump (C-12.6/C-12.9).
        """
        redacted: list[tuple[str | None, object]] = []
        for name, value in super().__repr_args__():
            if name is not None and _REDACT_NAME_RE.search(name):
                redacted.append((name, "**redacted**"))
            else:
                redacted.append((name, value))
        return redacted


def _refusal(field: str, value: str, message: str) -> ValidationError:
    """#5303: a refusal raised after validation (`model_post_init`), built as the
    `ValidationError` a field validator on `field` raises, so it reports only that field."""
    detail = InitErrorDetails(
        type="value_error", loc=(field,), input=value, ctx={"error": ValueError(message)}
    )
    return ValidationError.from_exception_data(Settings.__name__, [detail], hide_input=True)


def refusal_messages(exc: ValidationError) -> list[str]:
    """#5303: each refusal of a settings load as `<field>: <message>`, for a boot site to report.
    Read without inputs, context or links: never another setting's value."""
    lines: list[str] = []
    for error in exc.errors(include_url=False, include_context=False, include_input=False):
        where = ".".join(str(part) for part in error["loc"]) or "settings"
        lines.append(f"{where}: {error['msg']}")
    return lines


#: #5303: the refusal for a path setting that begins with an unknown `~user`. Message only.
UNKNOWN_HOME_REFUSAL = "invalid settings: a path setting has a ~ that names no home directory"


class SettingsRefusedError(ValueError):
    """#5303: the settings refused to load; it carries the refusal messages only."""


def load_settings() -> Settings:
    """`Settings()` for a boot site: a refusal leaves as `SettingsRefusedError`, holding only
    `refusal_messages`, with no `__context__` or `__cause__` that keeps the original error."""
    try:
        return Settings()
    except ValidationError as exc:
        message = "invalid settings: " + "; ".join(refusal_messages(exc))
    except RuntimeError:  # an unknown `~user` met by `model_post_init`; its text names the path
        message = UNKNOWN_HOME_REFUSAL
    raise SettingsRefusedError(message)


def get_settings() -> Settings:
    """Return a fresh `Settings` instance built from the current environment.

    Not cached (`functools.lru_cache`) on purpose: tests construct many
    independent instances with different env vars (`monkeypatch.setenv`) and
    must not see a stale cached instance from an earlier test.
    """
    return Settings()
