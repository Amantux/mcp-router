"""Process logging configuration (wave-6 E1, D4).

structlog renders stdlib records through ``structlog.stdlib.ProcessorFormatter``
on ONE root handler (stderr). ``MCPR_LOG_LEVEL`` (default INFO) sets the root
level, ``MCPR_LOG_FORMAT`` picks ``console`` (default) or ``json`` (compose).
uvicorn's loggers are routed through the same handler.

Every record passes two processors before rendering:
* redaction: configured secret VALUES (admin token, agent keys, decision/AOAI
  API keys, the database password) plus any value registered at runtime with
  ``secret_registry`` (e.g. a decrypted credential) are replaced by
  ``[REDACTED]`` anywhere in the event, its fields or a rendered traceback;
* scrubbing: CR/LF and other control characters (incl. ANSI escapes) are
  escaped, so a hostile value cannot forge log lines or drive a terminal.
  Traceback lines keep their newline but every continuation is indented.

Named ``mcprouter.logging``; absolute imports mean it never shadows the stdlib
``logging`` module. Idempotent: calling it again replaces our handler.
"""

from __future__ import annotations

import logging
import sys
import threading
from collections import OrderedDict
from collections.abc import Iterable, MutableMapping
from typing import Any, TextIO

import structlog

from mcprouter.execution.redaction import escape_controls
from mcprouter.settings import Settings

_HANDLER_MARK = "_mcpr_handler"
_UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")
_MIN_SECRET_LEN = 8  # shorter values would redact ordinary words
_MAX_REGISTERED_SECRETS = 4096  # bound: redaction cost and memory per render
REDACTED = "[REDACTED]"


class _StderrHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """Resolves sys.stderr at emit time (pytest/capsys swap it)."""

    @property
    def stream(self) -> TextIO:
        return sys.stderr

    @stream.setter
    def stream(self, _value: TextIO) -> None:
        # Deliberate no-op: StreamHandler.__init__ assigns self.stream; the
        # getter above must keep resolving sys.stderr live instead.
        pass


def secret_values(settings: Settings) -> tuple[str, ...]:
    """Every configured secret value worth redacting, longest first."""
    found: set[str] = set()
    for v in (settings.admin_token, settings.decision_api_key, settings.aoai_api_key):
        found.add(v)
    for entry in settings.agent_keys.split(","):
        found.add(entry.partition(":")[2].strip())
    try:
        from sqlalchemy.engine import make_url

        found.add(make_url(settings.database_url).password or "")
    except Exception:  # noqa: BLE001 - a malformed DSN fails elsewhere, curated
        pass
    return tuple(sorted((s for s in found if len(s) >= _MIN_SECRET_LEN), key=len, reverse=True))


class SecretRegistry:
    """Plaintext secrets learned after startup that must never be logged.

    Add-only: a retired secret stays redacted for the rest of the process.
    Bounded (oldest insertion evicted past the cap) and thread-safe; ``register``
    ignores values below `_MIN_SECRET_LEN` because replacing them would redact
    ordinary words. ``snapshot`` is longest-first so a shorter secret can never
    clobber a longer one during substring replacement.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: OrderedDict[str, None] = OrderedDict()
        self._snapshot: tuple[str, ...] | None = None

    def register(self, value: str) -> None:
        if len(value) < _MIN_SECRET_LEN:
            return
        with self._lock:
            if value in self._values:
                return
            self._values[value] = None
            while len(self._values) > _MAX_REGISTERED_SECRETS:
                self._values.popitem(last=False)
            self._snapshot = None

    def snapshot(self) -> tuple[str, ...]:
        with self._lock:
            if self._snapshot is None:
                self._snapshot = tuple(sorted(self._values, key=len, reverse=True))
            return self._snapshot


secret_registry = SecretRegistry()


def _redaction_secrets(static: tuple[str, ...], registry: SecretRegistry) -> tuple[str, ...]:
    """Longest-first union of startup secrets and runtime-registered ones.

    With an empty registry this returns `static` itself, so the scrubber's
    behaviour is byte-identical to the pre-registry implementation.
    """
    runtime = registry.snapshot()
    if not runtime:
        return static
    return tuple(sorted({*static, *runtime}, key=len, reverse=True))


def scrub(text: str, secrets: Iterable[str] = (), *, multiline: bool = False) -> str:
    """Redact `secrets`, then neutralise CR/LF/control characters with the
    shared `execution.redaction.escape_controls` class. `multiline` (rendered
    tracebacks) keeps each newline but indents every continuation line."""
    for s in secrets:
        text = text.replace(s, REDACTED)
    if multiline:
        return "\n    ".join(escape_controls(line) for line in text.split("\n"))
    return escape_controls(text)


def _make_scrubber(static: tuple[str, ...], registry: SecretRegistry) -> structlog.types.Processor:
    """Per-record scrubber over the fixed startup secrets plus the live registry."""

    def scrubber(_logger: Any, _name: str, event_dict: MutableMapping[str, Any]) -> dict[str, Any]:
        secrets = _redaction_secrets(static, registry)
        out: dict[str, Any] = {}
        for key, value in event_dict.items():
            if key == "event" and not isinstance(value, str):
                value = str(value)
            if isinstance(value, str):
                value = scrub(value, secrets, multiline=key in ("exception", "stack"))
            out[key] = value
        return out

    return scrubber


def configure_logging(settings: Settings) -> None:
    """Install the one root handler for `settings.log_level`/`log_format`."""
    level = logging.getLevelNamesMapping()[settings.log_level.upper()]
    renderer: structlog.types.Processor = (
        structlog.processors.JSONRenderer()
        if settings.log_format == "json"
        else structlog.dev.ConsoleRenderer(colors=False)
    )
    pre_chain: list[structlog.types.Processor] = [
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
    ]
    startup_secrets = secret_values(settings)  # settings are fixed at runtime
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=pre_chain,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            _make_scrubber(startup_secrets, secret_registry),
            renderer,
        ],
    )
    handler = _StderrHandler()
    setattr(handler, _HANDLER_MARK, True)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    for old in [h for h in root.handlers if getattr(h, _HANDLER_MARK, False)]:
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(level)
    for name in _UVICORN_LOGGERS:
        lg = logging.getLogger(name)
        lg.handlers.clear()
        lg.propagate = True

    structlog.configure(
        processors=[*pre_chain, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )
