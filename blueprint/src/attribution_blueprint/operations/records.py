# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Operational status records: their format, validation and redaction.

A record is one timestamped fact about operation: a pass or a workload attempt
started or finished, an evidence connector or an output succeeded or failed,
or monitoring checked a component. Producers report facts only, as
structured log events. The health rules supplied for the monitoring stack
derive health from them, and ``attribution_blueprint.operations.health`` is
the reference implementation of those rules, so changing a threshold never
needs a producer release.

``validate_record`` enforces the format: the fields each kind allows, value
formats and limits, and a scan that rejects credential-like text. A reason is a
structured code with allowlisted details and never free text; ``safe_reason``
builds one from an exception. ``redact_text`` is for producers' own local logs.

Field reference: ``blueprint/docs/operational_status.md``.
"""

from __future__ import annotations

import copy
import functools
import re
import socket
import ssl
import sys
import unicodedata
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict, TypeGuard, cast
from urllib.parse import unquote, urlsplit
from zoneinfo import available_timezones

from attribution_blueprint.exceptions import BlueprintComponentError

if TYPE_CHECKING:
    import requests

SCHEMA_VERSION = "1"
MAX_REDACTED_TEXT = 200
MAX_INTEGER = 2**53 - 1
MAX_STRING = 512
MAX_SELECTED_IDS = 100
REMOVED_MESSAGE = "[message removed: it may contain a credential]"


class ReasonCode(StrEnum):
    """A documented code for why a record has its status."""

    # Any kind of record
    EXCEPTION = "exception"
    TIMEOUT = "timeout"
    CONNECTION_FAILED = "connection_failed"
    HTTP_ERROR = "http_error"
    INVALID_RESPONSE = "invalid_response"
    NOT_CONFIGURED = "not_configured"
    INTERRUPTED = "interrupted"
    # Evidence
    MISSING_FILE = "missing_file"
    PERMISSION_DENIED = "permission_denied"
    BACKEND_UNAVAILABLE = "backend_unavailable"
    TRUNCATED = "truncated"
    NO_OBSERVATIONS = "no_observations"
    ENTRIES_DROPPED = "entries_dropped"
    INGEST_FAILED = "ingest_failed"
    # Passes and workload attempts
    DISCOVERY_INCOMPLETE = "discovery_incomplete"
    CONTEXTS_FAILED = "contexts_failed"
    EARLIER_CONFIG_FAILED = "earlier_config_failed"
    VERDICT_FAILED = "verdict_failed"
    NO_OUTPUT_ACCEPTED = "no_output_accepted"
    SESSION_CONFLICT = "session_conflict"
    CLEANUP_FAILED = "cleanup_failed"
    # Delivery
    WRITE_FAILED = "write_failed"
    FLUSH_FAILED = "flush_failed"
    CLOSE_FAILED = "close_failed"
    ACK_TIMEOUT = "ack_timeout"
    NOT_FOUND = "not_found"
    MISMATCH = "mismatch"
    # Probes
    UNHEALTHY = "unhealthy"
    UNREACHABLE = "unreachable"


class Operation(StrEnum):
    """What was being done, as a reason's ``operation`` detail names it."""

    DISCOVER = "discover"
    COLLECT = "collect"
    INGEST = "ingest"
    ATTRIBUTE = "attribute"
    WRITE = "write"
    FLUSH = "flush"
    CLOSE = "close"
    PROBE = "probe"
    READ_BACK = "read_back"
    REPORT = "report"


class Component(StrEnum):
    """The component a record describes."""

    BLUEPRINT = "blueprint"
    ATTRIBUTION_SERVICE = "attribution_service"
    KUBERNETES_DAEMON = "kubernetes_daemon"


class Kind(StrEnum):
    """What a record observed. Each kind allows its own statuses and fields."""

    PASS_STARTED = "pass_started"
    HEARTBEAT = "heartbeat"
    CONTEXT_STARTED = "context_started"
    CONTEXT_FINISHED = "context_finished"
    EVIDENCE = "evidence"
    DELIVERY = "delivery"
    PASS_FINISHED = "pass_finished"
    PROBE = "probe"


class SignalSource(StrEnum):
    """How an observation was made."""

    REPORT = "report"
    PROBE = "probe"
    SCRAPE = "scrape"


class Stage(StrEnum):
    """A stage of a pass, in the order a pass runs them."""

    DISCOVER = "discover"
    COLLECT = "collect"
    ATTRIBUTE = "attribute"
    OUTPUT = "output"


# Each value set is built from its enum, so the two never disagree. The tables keyed by kind give each kind its own
# values, so they are written out; tests check their kinds against Kind and their sources against SignalSource.
#
# The tables, and the private sets that validation and the health rules look values up in, hold the members' plain
# values. A record's values are then compared only with plain strings, as before the value sets were enums. That is
# faster, and a str subclass with its own equality gets the same result as before, because Python runs a subclass's
# comparison first against its base class, str, but not against an enum member. Statuses stay plain strings: each
# kind has its own set, and the sets share names such as failed, partial and ok.
REASON_CODES: frozenset[ReasonCode] = frozenset(ReasonCode)
OPERATIONS: frozenset[Operation] = frozenset(Operation)
COMPONENTS: frozenset[Component] = frozenset(Component)
STAGES: tuple[Stage, ...] = tuple(Stage)

STATUSES_BY_KIND: Mapping[str, frozenset[str]] = {
    Kind.PASS_STARTED.value: frozenset({"started"}),
    Kind.HEARTBEAT.value: frozenset({"running"}),
    Kind.CONTEXT_STARTED.value: frozenset({"started"}),
    Kind.CONTEXT_FINISHED.value: frozenset({"attributed", "failed", "conflicted"}),
    Kind.EVIDENCE.value: frozenset(
        {"ok", "partial", "empty", "collection_failed", "not_sent", "rejected", "unavailable", "truncated"}
    ),
    Kind.DELIVERY.value: frozenset({"acknowledged", "verified", "failed", "uncertain"}),
    Kind.PASS_FINISHED.value: frozenset({"succeeded", "partial", "failed", "no_work", "skipped"}),
    Kind.PROBE.value: frozenset({"ok", "failed", "unreachable"}),
}
SOURCES_BY_KIND: Mapping[str, frozenset[str]] = {
    **{kind: frozenset({SignalSource.REPORT.value}) for kind in STATUSES_BY_KIND},
    Kind.DELIVERY.value: frozenset({SignalSource.REPORT.value, SignalSource.PROBE.value}),
    Kind.PROBE.value: frozenset({SignalSource.PROBE.value, SignalSource.SCRAPE.value}),
}


class ExecutionIdentity(TypedDict):
    """Existing identity of one workload attempt, copied from its ExecutionContext."""

    context_id: str
    scheduler: NotRequired[str]
    job_id: NotRequired[str]
    attempt_id: NotRequired[str]
    cluster: NotRequired[str]


class Window(TypedDict):
    """A span of time between two record timestamps: the discovery window of a pass, or a maintenance window."""

    start: str
    end: str


class Selectors(TypedDict, total=False):
    """Explicit job selection a pass was given instead of, or in addition to, a time window."""

    ids: list[str]
    nodelist: str


class ReasonDetails(TypedDict, total=False):
    """Allowlisted, structured details of a reason. There is no free-text field."""

    error_type: str
    http_status: int
    errno: int
    operation: Operation
    endpoint: str
    attempts: int


class Reason(TypedDict):
    """Why a record has its status: a documented code and allowlisted details. Build it with ``safe_reason``.

    ``code`` and the ``operation`` detail hold a member or its plain value,
    as the fields of ``OperationalRecord`` that are typed with an enum do.
    """

    code: ReasonCode
    details: NotRequired[ReasonDetails]


class OperationalRecord(TypedDict):
    """One timestamped fact about operation, as a producer reports it. Build it with ``new_record``.

    The optional fields a record may have, and those it must have, depend on
    its ``kind``. ``validate_record`` enforces them, and the field reference
    lists them.

    A field typed with an enum, such as ``kind``, holds what the producer
    passed, a member or its plain value, and in a record read from JSON it
    holds the plain value; ``new_record`` without a ``source`` stores
    ``SignalSource.REPORT``. Both dump to the same JSON. Compare such a
    field with a member or a string, never through ``.name``, ``.value`` or
    ``is``. A serializer that accepts only exact types, such as
    ``yaml.safe_dump``, needs the plain values, which ``str()`` gives.
    """

    schema_version: str
    record_id: str
    kind: Kind
    installation_id: str
    component: Component
    source: SignalSource
    status: str
    observed_at: str
    path: NotRequired[str]
    environment: NotRequired[str]
    producer_id: NotRequired[str]
    collected_at: NotRequired[str]
    component_instance: NotRequired[str]
    component_version: NotRequired[str]
    config: NotRequired[str]
    config_fingerprint: NotRequired[str]
    timezone: NotRequired[str]
    selectors: NotRequired[Selectors]
    pass_id: NotRequired[str]
    seq: NotRequired[int]
    stage: NotRequired[Stage]
    execution: NotRequired[ExecutionIdentity]
    connector: NotRequired[str]
    evidence_source: NotRequired[str]
    destination: NotRequired[str]
    window: NotRequired[Window]
    counts: NotRequired[dict[str, int]]
    stage_ms: NotRequired[dict[Stage, int]]
    duration_ms: NotRequired[int]
    reason: NotRequired[Reason]


class OperationsError(BlueprintComponentError):
    """Base class for errors from the operational status format."""


class InvalidRecordError(OperationsError):
    """Raised by ``new_record`` when the record breaks the format, and by ``safe_reason`` for an undocumented code."""

    def __init__(self, problems: Sequence[str]) -> None:
        """Keep each problem as ``problems``, and join them into the message."""
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))

    def __reduce__(self):
        """Rebuild from the problems rather than the joined message."""
        return type(self), (self.problems,), self.__dict__


class InvalidTimestampError(OperationsError):
    """Raised for a moment without a time zone, or a timestamp that is not in the record format."""


_REQUIRED = (
    "schema_version",
    "record_id",
    "kind",
    "installation_id",
    "component",
    "source",
    "status",
    "observed_at",
)
_COMMON_OPTIONAL = frozenset(
    {"path", "environment", "producer_id", "collected_at", "component_instance", "component_version"}
)
_PASS_FIELDS = frozenset({"config", "pass_id", "seq"})
_SCOPE_FIELDS = frozenset({"window", "timezone", "selectors"})
_OPTIONAL_BY_KIND: Mapping[str, frozenset[str]] = {
    Kind.PASS_STARTED.value: _PASS_FIELDS | _SCOPE_FIELDS | {"config_fingerprint"},
    Kind.HEARTBEAT.value: _PASS_FIELDS | {"stage", "execution", "counts"},
    Kind.CONTEXT_STARTED.value: _PASS_FIELDS | {"execution", "stage"},
    Kind.CONTEXT_FINISHED.value: _PASS_FIELDS | {"execution", "stage", "stage_ms", "duration_ms", "reason"},
    Kind.EVIDENCE.value: (
        _PASS_FIELDS | {"execution", "connector", "evidence_source", "counts", "duration_ms", "reason"}
    ),
    Kind.DELIVERY.value: _PASS_FIELDS | {"execution", "destination", "counts", "duration_ms", "reason"},
    Kind.PASS_FINISHED.value: _PASS_FIELDS | _SCOPE_FIELDS | {"counts", "stage", "stage_ms", "duration_ms", "reason"},
    Kind.PROBE.value: frozenset({"config", "counts", "duration_ms", "reason"}),
}
_REQUIRED_BY_KIND: Mapping[str, tuple[str, ...]] = {
    Kind.PASS_STARTED.value: ("pass_id", "seq"),
    Kind.HEARTBEAT.value: ("pass_id", "seq"),
    Kind.CONTEXT_STARTED.value: ("pass_id", "seq", "execution"),
    Kind.CONTEXT_FINISHED.value: ("pass_id", "seq", "execution"),
    Kind.EVIDENCE.value: ("pass_id", "seq", "connector"),
    Kind.DELIVERY.value: ("destination",),
    Kind.PASS_FINISHED.value: ("pass_id", "seq"),
    Kind.PROBE.value: (),
}
_ALLOWED_BY_KIND: Mapping[str, frozenset[str]] = {
    kind: frozenset(_REQUIRED) | _COMMON_OPTIONAL | fields for kind, fields in _OPTIONAL_BY_KIND.items()
}
_EXECUTION_FIELDS = frozenset({"context_id", "scheduler", "job_id", "attempt_id", "cluster"})
_REASON_FIELDS = frozenset({"code", "details"})
# The fields that new_record always generates, never takes from its caller.
_GENERATED_FIELDS = ("schema_version", "record_id")
# The documented ranges of the http_status and errno reason details.
_MIN_HTTP_STATUS = 100
_MAX_HTTP_STATUS = 599
_MAX_ERRNO = 65_535


# The value sets as plain strings, which validation and the health rules look a record's values up in; see
# STATUSES_BY_KIND. The stage field is looked up in _STAGE_SET, and a stage_ms name is compared with each stage in
# _STAGE_VALUES instead (see _check_counts).
_COMPONENT_VALUES = frozenset(component.value for component in Component)
_STAGE_VALUES = tuple(stage.value for stage in Stage)
_STAGE_SET = frozenset(_STAGE_VALUES)
_REASON_CODE_VALUES = frozenset(code.value for code in ReasonCode)
_OPERATION_VALUES = frozenset(operation.value for operation in Operation)
# The kinds and the source that decide which fields a record must have, as plain strings.
_DELIVERY_KIND = Kind.DELIVERY.value
_PASS_SUMMARY_KINDS = (Kind.EVIDENCE.value, Kind.DELIVERY.value)
_PROBE_SOURCE = SignalSource.PROBE.value
# The problem with a record that has no documented kind, which validate_record reports alone. It is built once, so
# rejecting such a record does not list the kinds again.
_KIND_PROBLEM = f"kind must be one of {sorted(STATUSES_BY_KIND)}"
# Allowlisted reason details: how to tell a valid value, and how to describe one.
_DETAIL_CHECKS: Mapping[str, tuple[Callable[[Any], bool], str]] = {
    "error_type": (lambda v: isinstance(v, str) and _ERROR_TYPE.fullmatch(v) is not None, "an exception class name"),
    "http_status": (
        lambda v: _is_count(v) and _MIN_HTTP_STATUS <= v <= _MAX_HTTP_STATUS,
        f"an integer from {_MIN_HTTP_STATUS} to {_MAX_HTTP_STATUS}",
    ),
    "errno": (lambda v: _is_count(v) and 0 < v <= _MAX_ERRNO, f"an integer from 1 to {_MAX_ERRNO}"),
    "operation": (lambda v: _is_one_of(v, _OPERATION_VALUES), f"one of {sorted(_OPERATION_VALUES)}"),
    "endpoint": (lambda v: isinstance(v, str) and _ENDPOINT.fullmatch(v) is not None, "scheme://host[:port]"),
    "attempts": (lambda v: _is_count(v), f"an integer from 0 to {MAX_INTEGER}"),
}
_DETAIL_FIELDS = frozenset(_DETAIL_CHECKS)
_SELECTOR_FIELDS = frozenset({"ids", "nodelist"})
_WINDOW_FIELDS = frozenset({"start", "end"})
# Every field name and fixed value that the format defines. None is credential-like, so validation does not scan
# them, which skips most of the strings in a typical record.
_FORMAT_WORDS = frozenset(
    {
        *_REQUIRED,
        *_COMMON_OPTIONAL,
        *(field for fields in _OPTIONAL_BY_KIND.values() for field in fields),
        *_EXECUTION_FIELDS,
        *_REASON_FIELDS,
        *_DETAIL_FIELDS,
        *_SELECTOR_FIELDS,
        *_WINDOW_FIELDS,
        SCHEMA_VERSION,
        *STATUSES_BY_KIND,
        *(status for statuses in STATUSES_BY_KIND.values() for status in statuses),
        *(source for sources in SOURCES_BY_KIND.values() for source in sources),
        *_COMPONENT_VALUES,
        *_STAGE_VALUES,
        *_REASON_CODE_VALUES,
        *_OPERATION_VALUES,
    }
)
# scheme://host[:port] only: no user information, path, query or fragment.
_ENDPOINT = re.compile(r"[a-z][a-z0-9+.-]{0,15}://[A-Za-z0-9.-]{1,253}(?::[0-9]{1,5})?")
_TIMEZONE = re.compile(r"[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+){0,2}")

# Operator-chosen labels: installation, path, config, connector, destination, instance names.
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# Identifiers copied from schedulers and producers: printable ASCII, no spaces. They may be as long as any
# record string, because a Kubernetes job ID, <namespace>/<name>, can have 317 characters.
_IDENTIFIER = re.compile(rf"[!-~]{{1,{MAX_STRING}}}")
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}")
_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_ERROR_TYPE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,127}")
# Exactly millisecond precision, so timestamps sort correctly as text.
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z")
# Valid records nest at most three levels, such as record, reason, details.
_MAX_DEPTH = 4
_JSON_SCALARS = (str, int, float, bool, type(None))
_MAX_COUNTS = 32
_MAX_REDACT_INPUT = 4096
# Ends a message that redact_text cut short. It must be one character with no special meaning in a regex, inside a
# character class or outside one, because _MASKED_VALUE and _LIVE_VALUE use it in both places.
_TRUNCATION_MARKER = "…"
# What redact_text puts in place of a secret.
_MASK = "***"
# Any run of asterisks counts as a mask: redact_text's own, another tool's such as ********, or one that truncation
# cut short.
_ANY_MASK = r"\*++"
# The longest field name that a problem quotes.
_MAX_QUOTED_NAME = 64
# The longest time zone name that a record or is_timezone accepts.
_MAX_ZONE_NAME = 64
# Stands in for a field name that a problem cannot quote safely.
_REDACTED_NAME = "<redacted name>"
# Stands in for such a field name in the location that a problem names, such as counts.<name>.
_REDACTED_NAME_IN_LOCATION = "<name>"

# Every pattern below reads its input in linear time: a pattern that scans ahead from where it starts also limits
# where it can start, or stops its scan where the next possible start begins, so no stretch of text is read again for
# each position in it. Where a pattern can, it starts with literal text, which the regex engine finds quickly, and
# checks what comes before that text with a lookbehind after it.
#
# Words that end the name of a secret, such as password in DB_PASSWORD, "access_token" or sasl.password. pass and auth
# count only as a whole word or after a separator, so bypass and oauth do not. They also do not count when a colon joins
# them to more text with no space or quote between, as in an identifier such as kafka:v1:auth:42 or an image such as
# team/auth:v2.
_NOT_JOINED_BY_A_COLON = r"(?!:[^\s\"'\\])"
_SECRET_WORDS = (
    r"password|passwd|pwd|passphrase|secret|token|api[_-]?key|access[_-]?key|secret[_-]?key|account[_-]?key"
    r"|private[_-]?key|credentials?|session[_-]?id|signature|sig"
    r"|pass(?<![A-Za-z]pass)" + _NOT_JOINED_BY_A_COLON + r"|auth(?<![A-Za-z]auth)" + _NOT_JOINED_BY_A_COLON
)
# The end of a secret's name. What comes before it in the name does not matter, so it is not part of the match.
_SECRET_NAME = r"(?:" + _SECRET_WORDS + r")"
_AUTH_HEADER = r"(?<![A-Za-z0-9_-])(?:proxy-)?authorization"
# Between a name and its value: the name's closing quote, which JSON inside a JSON string escapes, then : or =.
_SEPARATOR = r"\\?[\"']?\s*[:=]\s*"
# A quoted value, which may contain escaped quotes, or whose quotes are escaped, as in JSON inside a JSON string.
_QUOTED = r"\"(?:[^\"\\]|\\.)*+\"|'(?:[^'\\]|\\.)*+'|\\\"[^\"\\]*+\\\""
# An unquoted value. A delimiter ends it only before whitespace or the end, so a password that contains , ; & or ) is
# masked at least to the next whitespace, while a passphrase with spaces runs on to the next delimiter.
_UNQUOTED = r"(?:[^,;&'\"}\])\r\n]|[,;&'\"}\])](?=\S))++"
_VALUE = r"(?:" + _QUOTED + "|" + _UNQUOTED + ")"
# A value that is a mask: asterisks, then only closing quotes and brackets, then either sentence punctuation before
# whitespace, the end or the truncation marker, or a comma before the next quoted key or element. A mask followed
# directly by other text is not a mask, because masking stopped inside a value.
_MASKED_VALUE = (
    r"\\?[\"']?" + _ANY_MASK + r"[\\\"')\]}]*+(?:,\\?[\"'{\[]|[.,:;!?&]*+(?:\s|$|" + _TRUNCATION_MARKER + "))"
)
# A value of at least two characters that is not a mask.
_LIVE_VALUE = r"(?!" + _MASKED_VALUE + r")\\?[\"']?[^\s,;&'\"}\])" + _TRUNCATION_MARKER + r"]{2,}"
# A bearer or basic credential: 8+ token characters including a digit or symbol,
# so prose such as "Basic authentication failed" is left alone.
_AUTH_TOKEN = r"(?=[A-Za-z0-9._~+/=-]*[0-9._~+/=-])[A-Za-z0-9._~+/=-]{8,}"
# A scheme starts only at the beginning of a run of scheme characters, so each run is read once.
_SCHEME = r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]*://"
# URL user info runs to the last @ of the authority, which ends at the first /, ? or #. Python's URL parser, and the
# clients built on it, read a password that contains an unencoded @ the same way.
_URL_USERINFO = r"[^\s/?#]*@"
# Masked URL user info with only the host after it, up to the end of the authority.
_MASKED_USERINFO = _ANY_MASK + r"@[^\s/?#@]*(?:[\s/?#]|$)"
# What detection reads after a scheme: up to the first @, past the authority, so an @ that a password with an
# unencoded / pushed into the path is still found. It stops at the next ://, where that scheme's own scan starts.
_AFTER_SCHEME = r"(?:[^\s@:]|:(?!//))*+@"
# The host after user:password@ without a scheme: a domain, an IPv4 address, localhost, or a name with a port.
_HOST_AFTER_AT = (
    r"(?:[A-Za-z0-9.-]+\.[A-Za-z]{2,}|[0-9]{1,3}(?:\.[0-9]{1,3}){3}|localhost\b|[A-Za-z0-9-]+:[0-9]{1,5}\b)"
)
# User info without a scheme: user:password@host. The user name starts with a letter, so a time such as 08:00:00 is
# not taken for one. The password may contain : and @, so it runs to the last @ before a host. The pattern starts only
# at the beginning of a whitespace-separated token that holds an @, and its atomic group commits to the token's first
# user name, so each token is read once however many colons it holds. Group 1 is the text before the user name.
_SCHEMELESS_USERINFO = (
    r"(?<!\S)(?=[^\s@]*+@)(?>(\S*?)(?<![\w/@:.%+-])[A-Za-z][A-Za-z0-9._%+-]*:(?!//))\S*@(?=" + _HOST_AFTER_AT + ")"
)
# User info without a scheme whose user name starts with any user-name character, such as a digit or _, and whose
# password holds neither : nor @. A time such as 08:00:00 has another colon where this needs an @. The pattern starts
# only at the beginning of a run of user-name characters, and each of its scans stops at the next : or @.
_SCHEMELESS_USERINFO_ANY_USER = r"(?<![\w/@:.%+-])[A-Za-z0-9._%+-]++:(?!//)[^\s@:]++@(?=" + _HOST_AFTER_AT + ")"
_PRIVATE_KEY = r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----"
# A key whose prefix a lowercase Kubernetes name can also start with must start a run of token characters, so its
# lookaheads read each run once, and must contain an uppercase letter, which such a name never does.
_HAS_UPPERCASE = r"(?=[A-Za-z0-9_-]*?[A-Z])"
_HAS_DIGIT = r"(?=[A-Za-z0-9_-]*?[0-9])"
_TOKEN_SHAPES = (
    r"gh[pousr]_(?<!\wgh[pousr]_)[A-Za-z0-9]{20,}",
    r"github_pat_(?<!\wgithub_pat_)[A-Za-z0-9_]{20,}",
    # A GitLab token has only 20 characters, which lack a digit about 3 times in 100, so it needs no digit.
    r"glpat-(?<![A-Za-z0-9_-]glpat-)" + _HAS_UPPERCASE + r"[A-Za-z0-9_-]{20,}",
    r"A[KS]IA(?<!\wA[KS]IA)[A-Z0-9]{16}\b",
    r"AIza(?<!\wAIza)[0-9A-Za-z_-]{30,}",
    r"hf_(?<!\whf_)[A-Za-z0-9]{20,}",
    r"npm_(?<!\wnpm_)[A-Za-z0-9]{30,}",
    r"nvapi-(?<![A-Za-z0-9_-]nvapi-)" + _HAS_UPPERCASE + _HAS_DIGIT + r"[A-Za-z0-9_-]{20,}",
    r"sk-(?<![A-Za-z0-9_-]sk-)" + _HAS_UPPERCASE + _HAS_DIGIT + r"[A-Za-z0-9_-]{20,}",
    # Some services issue sk- keys of lowercase hexadecimal digits only. They have exactly 32 or 64, which a name
    # rarely does, so a name that only starts like one is not taken for a key.
    r"sk-(?<![A-Za-z0-9_-]sk-)(?:or-v1-)?[0-9a-f]{32}(?:[0-9a-f]{32})?(?![A-Za-z0-9_-])",
    # A Slack token has a numeric ID after its prefix.
    r"xox[abprs]-(?<!\wxox[abprs]-)[0-9]+-[A-Za-z0-9-]{8,}",
    r"hooks\.slack\.com/services/[A-Za-z0-9/_-]+",
    # A JSON web token: three base64url segments, the first an encoded {".
    r"eyJ(?<![A-Za-z0-9_-]eyJ)[A-Za-z0-9_-]{5,}+\.[A-Za-z0-9_-]{5,}+\.[A-Za-z0-9_-]{5,}",
    # A base64-encoded PEM block, as in a kubeconfig: LS0tLS1CRUdJTi encodes -----BEGIN. An encoded certificate
    # matches too; no record needs one.
    r"LS0tLS1CRUdJTi[A-Za-z0-9+/=]*",
)
# Command-line arguments, alone or quoted in a list as an error that shows a command prints them: a flag that ends
# with a secret word, such as --password X or --api-key X, and -u or --user with user:password. A flag starts with a -
# that follows no letter, digit, _ or -.
_ARGUMENT_SEPARATOR = r"(?:[\"'],\s*|\s+)"
_SECRET_FLAG = r"-(?<![\w-]-)-?[A-Za-z0-9_-]*?" + _SECRET_NAME + _ARGUMENT_SEPARATOR
_USER_FLAG = r"-(?<![\w-]-)(?:u|-user)(?:" + _ARGUMENT_SEPARATOR + "|=)"
# The user name after a user flag. Its scan stops at a - where another flag could start, so in text such as
# -u=-u=... each flag reads only as far as the next one.
_FLAG_USER_NAME = r"(?:[^\s:'\"-]|(?<=[\w-])-)*+"

_CREDENTIAL_PATTERNS = (
    re.compile(_PRIVATE_KEY),
    re.compile(_SCHEME + "(?!" + _MASKED_USERINFO + ")" + _AFTER_SCHEME),
    re.compile(_SCHEMELESS_USERINFO),
    re.compile(_SCHEMELESS_USERINFO_ANY_USER),
    re.compile(r"(?i)" + _AUTH_HEADER + _SEPARATOR + _LIVE_VALUE),
    re.compile(r"(?i)\b(?:bearer|basic)\s+" + _AUTH_TOKEN),
    re.compile(r"(?i)" + _SECRET_NAME + _SEPARATOR + _LIVE_VALUE),
    re.compile(r"(?i)" + _SECRET_FLAG + _LIVE_VALUE),
    re.compile(_USER_FLAG + r"[\"']?" + _FLAG_USER_NAME + r":[^\s'\"]{2,}"),
    *(re.compile(shape) for shape in _TOKEN_SHAPES),
)
_REDACTIONS = (
    (re.compile(_PRIVATE_KEY + r".*?(?:-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----|$)", re.S), _MASK),
    (re.compile("(" + _SCHEME + ")" + _URL_USERINFO), r"\1" + _MASK + "@"),
    (re.compile(_SCHEMELESS_USERINFO), r"\1" + _MASK + "@"),
    (re.compile(_SCHEMELESS_USERINFO_ANY_USER), _MASK + "@"),
    # A query string, from the first ? of a word to the word's end or a #, when it holds an =. The pattern starts only
    # at the beginning of a word, so each word is read once.
    (re.compile(r"(?<!\S)([^\s?#]*+\?)(?=[^\s#=]*+=)[^\s#]*+"), r"\1" + _MASK),
    (re.compile(r"#[^\s#]*=[^\s#]*"), "#" + _MASK),
    (re.compile(r"(?i)(" + _AUTH_HEADER + r")" + _SEPARATOR + r"[^\r\n]*"), r"\1: " + _MASK),
    (re.compile(r"(?i)\b(bearer|basic)\s+" + _AUTH_TOKEN), r"\1 " + _MASK),
    (re.compile(r"(?i)(" + _SECRET_NAME + r")(" + _SEPARATOR + r")" + _VALUE), r"\1\2" + _MASK),
    (re.compile(r"(?i)(" + _SECRET_FLAG + r")(?:" + _QUOTED + r"|\S+)"), r"\1" + _MASK),
    (
        re.compile("(" + _USER_FLAG + r")(?:\"[^\"\s:]*:[^\"]*\"|'[^'\s:]*:[^']*'|" + _FLAG_USER_NAME + r":\S+)"),
        r"\1" + _MASK,
    ),
    *((re.compile(shape), _MASK) for shape in _TOKEN_SHAPES),
    # Validation errors quote the rejected input, which can be observation text and can contain brackets. The mask
    # runs to the last ", input_type=" on the line, or else to the end of the line.
    (re.compile(r"(input_value=)(?:.*(?=, input_type=)|.*)"), r"\1" + _MASK),
)


def utc_timestamp(moment: datetime | None = None) -> str:
    """Format a moment as an RFC 3339 UTC timestamp with exactly millisecond precision."""
    moment = datetime.now(UTC) if moment is None else moment
    # A time zone that gives no UTC offset leaves the moment naive, so it would be read as local time.
    if moment.utcoffset() is None:
        raise InvalidTimestampError("timestamps must be timezone-aware")
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_timestamp(value: object) -> datetime:
    """Parse a record timestamp. Raises InvalidTimestampError unless it is in the ``utc_timestamp`` format."""
    if not isinstance(value, str) or _TIMESTAMP.fullmatch(value) is None:
        raise InvalidTimestampError("not a YYYY-MM-DDTHH:MM:SS.mmmZ timestamp")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as error:  # the right shape, but not a calendar date, such as month 13
        raise InvalidTimestampError("not a YYYY-MM-DDTHH:MM:SS.mmmZ timestamp") from error
    # Some Python versions read an hour of 24 as the next midnight; only the canonical form is valid.
    if utc_timestamp(moment) != value:
        raise InvalidTimestampError("not a YYYY-MM-DDTHH:MM:SS.mmmZ timestamp")
    return moment


def contains_credential(text: str) -> bool:
    """Return True when ``text``, as it is or with its %-escapes decoded, looks like it holds a credential or token."""
    if any(pattern.search(text) for pattern in _CREDENTIAL_PATTERNS):
        return True
    # A credential whose separators are URL-encoded, such as password%3D..., shows once the text is decoded.
    decoded = unquote(text) if "%" in text else text
    return decoded != text and any(pattern.search(decoded) for pattern in _CREDENTIAL_PATTERNS)


def is_label(value: object) -> bool:
    """Return True for a valid label, such as an ``installation_id``, ``path``, ``config`` or ``destination``."""
    return isinstance(value, str) and _LABEL.fullmatch(value) is not None


def is_identifier(value: object) -> bool:
    """Return True for a valid identifier, such as an ``execution`` field or one of ``selectors.ids``."""
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def is_name(value: object) -> bool:
    """Return True for a valid ``evidence_source`` or count name, such as ``node_metrics``."""
    return isinstance(value, str) and _NAME.fullmatch(value) is not None


def is_version(value: object) -> bool:
    """Return True for a valid ``component_version``, such as ``1.2.3+build.7``."""
    return isinstance(value, str) and _VERSION.fullmatch(value) is not None


def is_timezone(name: object) -> bool:
    """Return True for an IANA time zone name, such as ``America/Los_Angeles``, in this system's time zone database.

    Names must match exactly, whether or not the file system ignores case.
    Records only need the form of a name (see ``validate_record``), so a
    producer with newer time zone data is never rejected.
    """
    return _is_zone_name(name) and name in _known_zones()


def redact_text(text: str) -> str:
    """Remove credentials, URL user info and query strings; flatten to one line of at most 200 characters.

    Records never carry free text; use this for a producer's own local logs.
    Only the first 4096 characters are examined, both before and after
    look-alike characters are folded, which can make text longer; this bounds
    the cost of an exception that embeds a whole response body. The last,
    possibly cut, word is dropped. If credential-like text still survives,
    such as a mask followed directly by more of a value, the whole message is
    replaced. User info without a scheme, such as ``user:password@host``, is
    recognized before a dotted host name, an IPv4 address, ``localhost`` or a
    ``host:port``, not before a bare single-label host or an IPv6 address. A
    password that holds : or @ is recognized only after a user name that
    starts with a letter. A query string is masked from the first ? of a word
    to the word's end or a #, if it holds an =. A JSON web token is recognized
    only where no letter, digit, - or _ comes right before it.
    """
    text = " ".join(_mask(_normalize(_cut(text))).split())
    # Scanned before truncation too, because a cut can remove what detection needs to recognize, such as the @ of
    # a URL-encoded user:password@host, and leave the password.
    if contains_credential(text):
        return REMOVED_MESSAGE
    if len(text) <= MAX_REDACTED_TEXT:
        return text
    # A mask cut here stays safe: detection reads asterisks before the truncation marker as a mask.
    text = text[: MAX_REDACTED_TEXT - len(_TRUNCATION_MARKER)] + _TRUNCATION_MARKER
    return REMOVED_MESSAGE if contains_credential(text) else text


def safe_reason(
    code: ReasonCode,
    error: BaseException | None = None,
    *,
    operation: Operation | None = None,
    http_status: int | None = None,
    attempts: int | None = None,
) -> Reason:
    """Build a Reason from a documented code and allowlisted details. The exception's text is never kept.

    From an exception it keeps the class name and an operating-system error
    number. From a ``requests`` exception it also keeps the response's HTTP
    status and the endpoint of its URL, reduced to scheme, host and port.
    A detail that does not fit its format is left out, so the reason always
    passes validation. Raises InvalidRecordError for an undocumented code.
    """
    if not _is_one_of(code, _REASON_CODE_VALUES):
        raise InvalidRecordError(["reason.code must be one of the documented reason codes"])
    found: dict[str, Any] = {}
    if isinstance(error, BaseException):
        found["error_type"] = type(error).__name__
        # TLS and name-resolution errors are OSErrors whose numbers are not operating-system error numbers.
        if isinstance(error, OSError) and not isinstance(error, ssl.SSLError | socket.gaierror | socket.herror):
            found["errno"] = error.errno
    if _is_requests_error(error):
        if error.response is not None:
            found["http_status"] = error.response.status_code
        found["endpoint"] = _endpoint_of(error)
    for key, value in (("http_status", http_status), ("operation", operation), ("attempts", attempts)):
        if value is not None and _DETAIL_CHECKS[key][0](value):
            found[key] = value
    details = {
        key: value
        for key, value in found.items()
        if _DETAIL_CHECKS[key][0](value) and not (isinstance(value, str) and contains_credential(value))
    }
    reason: Reason = {"code": code}
    if details:
        reason["details"] = cast(ReasonDetails, details)
    return reason


def new_record(
    kind: Kind,
    *,
    installation_id: str,
    component: Component,
    status: str,
    path: str | None = None,
    source: SignalSource = SignalSource.REPORT,
    observed_at: str | None = None,
    **fields: object,
) -> OperationalRecord:
    """Build and validate a record. Raises InvalidRecordError if it breaks the format.

    ``path`` is the optional processing-path label from the deployment's
    configuration. There is no default, so an unlabeled run is never reported
    as production. ``schema_version`` and ``record_id`` are always generated:
    passing either is an error, so two records never share an ID.
    """
    generated = [key for key in _GENERATED_FIELDS if key in fields]
    if generated:
        raise InvalidRecordError([f"field {key!r} is set by new_record" for key in generated])
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_id": uuid.uuid4().hex,
        "kind": kind,
        "installation_id": installation_id,
        "component": component,
        "source": source,
        "status": status,
        "observed_at": utc_timestamp() if observed_at is None else observed_at,
        **({} if path is None else {"path": path}),
        **fields,
    }
    problems = validate_record(record)
    if problems:
        raise InvalidRecordError(problems)
    # A copy, so that a later change to a dict the caller passed in cannot alter the validated record. validate_record
    # found no problems, so the dict has the shape of a record and holds only plain JSON values.
    return cast(OperationalRecord, copy.deepcopy(record))


def validate_record(record: object) -> list[str]:
    """Return every way ``record`` breaks the format. An empty list means it is valid.

    Problems never quote a rejected value, and quote a rejected field name only
    when it is short, printable and not credential-like. Values must be plain
    JSON: objects are dicts and arrays are lists. Never raises.
    """
    if not isinstance(record, dict):
        return ["record must be a JSON object"]
    kind = _text(record.get("kind"))
    if not _is_one_of(kind, STATUSES_BY_KIND):
        return [_KIND_PROBLEM]
    return _RecordValidator(record, cast(str, kind)).check()


class _RecordValidator:
    """Collect every way one record of a known kind breaks the format."""

    def __init__(self, record: dict[str, Any], kind: str) -> None:
        """Start without problems. ``kind`` is the record's kind, which the caller found in ``STATUSES_BY_KIND``."""
        self._record = record
        self._kind = kind
        self._problems: list[str] = []

    def check(self) -> list[str]:
        """Run every check in order, and return the problems that they found.

        Each check adds its problems to the validator's list, so a validator
        is for one call of ``check``, as ``validate_record`` makes it.
        """
        self._check_fields()
        self._check_formats()
        self._check_objects()
        self._check_strings()
        return self._problems

    def _check_fields(self) -> None:
        """Check the fields that the kind allows and requires, the schema version, and the fields with fixed values."""
        record, kind = self._record, self._kind
        allowed = _ALLOWED_BY_KIND[kind]
        self._problems += [
            f"field {_shown(key)} is not allowed for {kind} records" for key in record if not _is_one_of(key, allowed)
        ]
        for key in self._required_fields():
            if key not in record:
                self._problems.append(f"field {key!r} is required for {kind} records")

        if record.get("schema_version", SCHEMA_VERSION) != SCHEMA_VERSION:
            self._problems.append(f"schema_version must be {SCHEMA_VERSION!r}")
        self._check_choice("status", STATUSES_BY_KIND[kind], f" for {kind} records")
        self._check_choice("source", SOURCES_BY_KIND[kind], f" for {kind} records")
        self._check_choice("component", _COMPONENT_VALUES, "")
        self._check_choice("stage", _STAGE_SET, "")

    def _check_formats(self) -> None:
        """Check the formats of labels, identifiers, names, the time zone, selectors, timestamps and integers."""
        record = self._record
        for key in (
            "installation_id",
            "path",
            "environment",
            "config",
            "config_fingerprint",
            "connector",
            "destination",
            "component_instance",
        ):
            self._check_pattern(key, _LABEL)
        for key in ("record_id", "pass_id", "producer_id"):
            self._check_pattern(key, _IDENTIFIER)
        self._check_pattern("component_version", _VERSION)
        self._check_pattern("evidence_source", _NAME)
        if "timezone" in record and not _is_zone_name(record["timezone"]):
            self._problems.append("timezone must be an IANA time zone name, such as America/Los_Angeles")
        if "selectors" in record:
            self._check_selectors(record["selectors"])
        for key in ("observed_at", "collected_at"):
            if key in record and not _is_timestamp(record[key]):
                self._problems.append(f"{key} must be a YYYY-MM-DDTHH:MM:SS.mmmZ timestamp")
        for key in ("seq", "duration_ms"):
            if key in record and not _is_count(record[key]):
                self._problems.append(f"{key} must be an integer from 0 to {MAX_INTEGER}")

    def _check_objects(self) -> None:
        """Check ``execution``, ``window``, ``counts``, ``stage_ms`` and ``reason``, which hold objects."""
        record = self._record
        if "execution" in record:
            self._check_execution(record["execution"])
        if "window" in record:
            self._check_window(record["window"])
        if "counts" in record:
            self._check_counts(record["counts"], "counts", _NAME)
        if "stage_ms" in record:
            self._check_counts(record["stage_ms"], "stage_ms", None)
        if "reason" in record:
            self._check_reason(record["reason"])

    def _check_strings(self) -> None:
        """Check the JSON shape, and every string value and field name for its length and credential-like text."""
        strings, shape_problems = _scan(self._record)
        self._problems += shape_problems
        for where, text in strings:
            if len(text) > MAX_STRING:
                self._problems.append(f"{where} is longer than {MAX_STRING} characters")
            elif _looks_like_a_credential(text):
                self._problems.append(f"{where} contains credential-like text")

    def _required_fields(self) -> list[str]:
        record, kind = self._record, self._kind
        required = [*_REQUIRED, *_REQUIRED_BY_KIND[kind]]
        probe = _text(record.get("source")) == _PROBE_SOURCE
        if kind == _DELIVERY_KIND:
            # A Blueprint delivery belongs to a pass; a monitoring read-back names the attempt it checked.
            required += ["pass_id", "seq"] if not probe else ["execution"]
        if kind in _PASS_SUMMARY_KINDS and "execution" not in record and not probe:
            required.append("counts")  # a pass summary for one connector or output
        return required

    def _check_choice(self, key: str, choices: frozenset[str], suffix: str) -> None:
        record = self._record
        if key in record and not _is_one_of(record[key], choices):
            self._problems.append(f"{key} must be one of {sorted(choices)}{suffix}")

    def _check_pattern(self, key: str, pattern: re.Pattern[str]) -> None:
        record = self._record
        if key in record and (not isinstance(record[key], str) or pattern.fullmatch(record[key]) is None):
            self._problems.append(f"{key} must match {pattern.pattern}")

    def _check_execution(self, execution: object) -> None:
        if not isinstance(execution, Mapping):
            self._problems.append("execution must be an object")
            return
        self._problems += [
            f"execution.{_shown(key)} is not allowed" for key in execution if not _is_one_of(key, _EXECUTION_FIELDS)
        ]
        if "context_id" not in execution:
            self._problems.append("execution.context_id is required")
        for key in [key for key in execution if _is_one_of(key, _EXECUTION_FIELDS)]:
            value = execution[key]
            if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
                self._problems.append(
                    f"execution.{key} must be printable ASCII without spaces, at most {MAX_STRING} characters"
                )

    def _check_window(self, window: object) -> None:
        if (
            not isinstance(window, Mapping)
            or len(window) != len(_WINDOW_FIELDS)
            or not all(field in window for field in _WINDOW_FIELDS)
        ):
            self._problems.append("window must be an object with exactly start and end")
            return
        if not (_is_timestamp(window["start"]) and _is_timestamp(window["end"])):
            self._problems.append("window.start and window.end must be YYYY-MM-DDTHH:MM:SS.mmmZ timestamps")
        elif window["start"] > window["end"]:
            self._problems.append("window.start must not be after window.end")

    def _check_counts(self, counts: object, where: str, key_pattern: re.Pattern[str] | None) -> None:
        if not isinstance(counts, Mapping) or len(counts) > _MAX_COUNTS:
            self._problems.append(f"{where} must be an object with at most {_MAX_COUNTS} entries")
            return
        for key, value in counts.items():
            valid_key = (
                _is_one_of(key, _STAGE_VALUES)
                if key_pattern is None
                else isinstance(key, str) and key_pattern.fullmatch(key) is not None
            )
            if not valid_key:
                self._problems.append(f"{where} has an invalid name {_shown(key)}")
            elif not _is_count(value):
                self._problems.append(f"{where}.{_location_name(key)} must be an integer from 0 to {MAX_INTEGER}")

    def _check_reason(self, reason: object) -> None:
        if not isinstance(reason, Mapping):
            self._problems.append("reason must be an object")
            return
        self._problems += [
            f"reason.{_shown(key)} is not allowed" for key in reason if not _is_one_of(key, _REASON_FIELDS)
        ]
        if not _is_one_of(reason.get("code"), _REASON_CODE_VALUES):
            self._problems.append("reason.code must be one of the documented reason codes")
        if "details" not in reason:
            return
        details = reason["details"]
        if not isinstance(details, Mapping):
            self._problems.append("reason.details must be an object")
            return
        self._problems += [
            f"reason.details.{_shown(key)} is not allowed" for key in details if not _is_one_of(key, _DETAIL_FIELDS)
        ]
        for key, (valid, expected) in _DETAIL_CHECKS.items():
            if key in details and not valid(details[key]):
                self._problems.append(f"reason.details.{key} must be {expected}")

    def _check_selectors(self, selectors: object) -> None:
        if not isinstance(selectors, Mapping) or not selectors:
            self._problems.append("selectors must be an object with ids, nodelist or both")
            return
        self._problems += [
            f"selectors.{_shown(key)} is not allowed" for key in selectors if not _is_one_of(key, _SELECTOR_FIELDS)
        ]
        ids = selectors.get("ids")
        if "ids" in selectors and (
            not isinstance(ids, list)
            or not 0 < len(ids) <= MAX_SELECTED_IDS
            or not all(isinstance(value, str) and _IDENTIFIER.fullmatch(value) for value in ids)
        ):
            self._problems.append(f"selectors.ids must be a list of 1 to {MAX_SELECTED_IDS} identifiers")
        nodelist = selectors.get("nodelist")
        if "nodelist" in selectors and (not isinstance(nodelist, str) or _IDENTIFIER.fullmatch(nodelist) is None):
            self._problems.append(
                f"selectors.nodelist must be printable ASCII without spaces, at most {MAX_STRING} characters"
            )


def _looks_like_a_credential(text: str) -> bool:
    """Return ``contains_credential(text)``, without scanning a name or fixed value of the format."""
    return not _is_one_of(text, _FORMAT_WORDS) and contains_credential(text)


def _is_one_of(value: object, choices: Collection[str]) -> bool:
    """Return True if ``value`` is a string whose text is in ``choices``.

    The text is compared, not the value, so a str subclass with its own hash or equality is checked as the plain
    string that JSON stores for it.
    """
    text = _text(value)
    return text is not None and text in choices


def _text(value: object) -> str | None:
    """Return the text of a string as a plain ``str``, or None for any other value."""
    return str.__str__(value) if isinstance(value, str) else None


def _normalize(text: str) -> str:
    # Fold look-alike characters, drop invisible format characters such as zero-width spaces,
    # and turn other non-printable characters into spaces. Folding can make text up to 18 times
    # longer, so the folded text is cut again before the slower pass over each character.
    text = _cut(unicodedata.normalize("NFKC", text))
    return "".join(
        "" if unicodedata.category(char) == "Cf" else char if char.isprintable() or char in "\n\t" else " "
        for char in text
    )


def _cut(text: str) -> str:
    """Return ``text`` cut to its first ``_MAX_REDACT_INPUT`` characters, without the word the cut may have split."""
    if len(text) <= _MAX_REDACT_INPUT:
        return text
    cut = text[:_MAX_REDACT_INPUT]
    boundary = max(cut.rfind(" "), cut.rfind("\n"), cut.rfind("\t"))
    return cut[:boundary] if boundary > 0 else ""


def _mask(text: str) -> str:
    """Apply every masking rule to ``text``, in order."""
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def _shown(key: object) -> str:
    # Every valid name is ASCII, and only an ASCII name is quoted, so a credential in look-alike letters is not.
    if (
        isinstance(key, str)
        and len(key) <= _MAX_QUOTED_NAME
        and key.isascii()
        and key.isprintable()
        and not _looks_like_a_credential(key)
    ):
        return repr(key)
    return _REDACTED_NAME


def _location_name(key: object) -> str:
    """Return ``key`` for the location that a problem names, or a placeholder if it is not safe to quote."""
    return key if isinstance(key, str) and _shown(key) != _REDACTED_NAME else _REDACTED_NAME_IN_LOCATION


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_INTEGER


def _is_timestamp(value: object) -> bool:
    try:
        parse_timestamp(value)
    except InvalidTimestampError:
        return False
    return True


def _is_requests_error(error: BaseException | None) -> TypeGuard[requests.RequestException]:
    """Return True if the ``requests`` library raised ``error``.

    Such an error exists only once ``requests`` is imported, so this module
    looks the library up rather than importing it, and code that uses only
    the record format never loads an HTTP client.
    """
    library = sys.modules.get("requests")
    return library is not None and isinstance(error, library.RequestException)


def _endpoint_of(error: requests.RequestException) -> str | None:
    """Return scheme://host[:port] of the request that a ``requests`` exception carries, or None."""
    request, response = error.request, error.response
    for url in (request.url if request is not None else None, response.url if response is not None else None):
        if not isinstance(url, str):
            continue
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            return None
        if parts.scheme and parts.hostname:
            endpoint = f"{parts.scheme.lower()}://{parts.hostname}" + (f":{port}" if port is not None else "")
            return endpoint if _ENDPOINT.fullmatch(endpoint) else None
    return None


def _is_zone_name(value: object) -> bool:
    return isinstance(value, str) and len(value) <= _MAX_ZONE_NAME and _TIMEZONE.fullmatch(value) is not None


@functools.cache
def _known_zones() -> frozenset[str]:
    return frozenset(available_timezones())


def _scan(record: dict[str, Any]) -> tuple[list[tuple[str, str]], list[str]]:
    """Return (location, text) for every string value and field name, and problems with the record's JSON shape.

    The walk keeps its own stack and stops at ``_MAX_DEPTH``, so deeply nested
    input cannot exhaust Python's recursion limit.
    """
    strings: list[tuple[str, str]] = []
    problems: list[str] = []
    stack: list[tuple[Any, str, int]] = [(record, "", 0)]
    while stack:
        value, where, depth = stack.pop()
        if isinstance(value, str):
            strings.append((where or "record", value))
            continue
        if isinstance(value, _JSON_SCALARS):
            continue
        if not isinstance(value, dict | list):
            problems.append(f"{where or 'record'} is not a JSON value")
            continue
        if depth >= _MAX_DEPTH:
            problems.append(f"{where} is nested more than {_MAX_DEPTH} levels deep")
            continue
        children: list[tuple[Any, str, int]] = []
        if isinstance(value, dict):
            for key, item in value.items():
                name = _location_name(key)
                location = f"{where}.{name}" if where else name
                if isinstance(key, str):
                    strings.append((f"{location} (field name)", key))
                children.append((item, location, depth + 1))
        else:
            children = [(item, f"{where}[{index}]", depth + 1) for index, item in enumerate(value)]
        stack.extend(reversed(children))
    return strings, problems
