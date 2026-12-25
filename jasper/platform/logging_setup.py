# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The one logging bootstrap, and the one place the journal is redacted.

Every process that installs a journal handler goes through
:func:`configure_logging` and carries :class:`RedactingFilter` (non-negotiable 3;
ADR-0243 owns what "credential-shaped" means). ``tests/test_logging_setup.py``
fails on a handler installed elsewhere.
"""
from __future__ import annotations

import logging

from jasper.platform.secret_redaction import redact_secrets

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

# Set on a redacted record, so one that reaches two filtered handlers (the journal
# and the flight recorder's ring) costs one redaction pass.
_REDACTED_ATTR = "_jasper_redacted"

_EXC_FORMATTER = logging.Formatter()


class RedactingFilter(logging.Filter):
    """Redact a record in place before any handler formats it.

    Attached to *handlers*, not loggers: records from every ``jasper.*`` logger
    propagate to the root handler, and only a handler filter sees them all. The
    mutation redacts the record for every other handler that shares it.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, _REDACTED_ATTR, False):
            return True
        setattr(record, _REDACTED_ATTR, True)
        try:
            self._scrub(record)
        except Exception as exc:  # noqa: BLE001
            # Handler.handle does not guard Filterer.filter, so anything raised here
            # surfaces at the log call site. Fail closed: an unscrubbable record
            # loses its content, never its redaction.
            record.msg = (
                "<redacted: log record could not be scrubbed "
                f"({type(exc).__name__})>"
            )
            record.args = ()
            # exc_info too: Formatter.format re-derives an empty exc_text from it,
            # and the raw traceback would reach the stream.
            record.exc_info = record.exc_text = record.stack_info = None
        return True

    @staticmethod
    def _scrub(record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception as exc:  # noqa: BLE001
            # A %-format mismatch must not become an exception at the log call site.
            flattened = (
                f"{record.msg!r} % {record.args!r} "
                f"(unformattable: {type(exc).__name__})"
            )
            record.msg, record.args = redact_secrets(flattened), ()
        else:
            redacted = redact_secrets(message)
            if redacted != message:
                # The pre-redaction msg is NOT kept anywhere on the record.
                record.msg, record.args = redacted, ()
        if record.exc_info:
            # Formatter.format reuses a non-empty exc_text, so pre-formatting the
            # traceback here is what redacts it.
            record.exc_text = redact_secrets(
                record.exc_text or _EXC_FORMATTER.formatException(record.exc_info)
            )
        if record.stack_info:
            record.stack_info = redact_secrets(record.stack_info)


REDACTING_FILTER = RedactingFilter()


def configure_logging(
    *, level: int | str = logging.INFO, fmt: str = LOG_FORMAT,
) -> None:
    root = logging.getLogger()
    logging.basicConfig(level=level, format=fmt)
    # basicConfig no-ops when root already carries a handler, so one foreign handler
    # would take this process's whole journal out of redaction with no signal.
    # addFilter dedupes. The level stays basicConfig's business: this process does
    # not own a root logger that somebody else configured.
    for handler in root.handlers:
        handler.addFilter(REDACTING_FILTER)


def configure_verbose_logging(*, verbose: bool) -> None:
    configure_logging(level=logging.DEBUG if verbose else logging.WARNING)
