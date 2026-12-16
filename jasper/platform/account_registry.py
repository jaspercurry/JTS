# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Named per-household-member records in one JSON file, and the rules for a
record name and its file stem."""
from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict
from typing import Any, ClassVar, Generic, Protocol, Self, TypeVar

from jasper.platform.atomic_io import atomic_write_text

logger = logging.getLogger("jasper.accounts")


# `\-`, not a bare `-`: browsers compile an input's `pattern=` with the `v`
# flag, where a bare `-` is a syntax error and the pattern is silently ignored.
_ACCOUNT_NAME_CHARS = r"a-zA-Z0-9_\-"
ACCOUNT_NAME_PATTERN = f"[{_ACCOUNT_NAME_CHARS}]+"


def valid_account_name(name: str) -> bool:
    return re.fullmatch(ACCOUNT_NAME_PATTERN, name) is not None


def account_file_stem(name: str) -> str:
    """``name`` with every character a valid name cannot hold turned to ``_``,
    so no name escapes its credential directory."""
    return re.sub(f"[^{_ACCOUNT_NAME_CHARS}]", "_", name)


class _NamedRecord(Protocol):
    name: str
    __dataclass_fields__: ClassVar[dict[str, Any]]


RecordT = TypeVar("RecordT", bound=_NamedRecord)


class RecordRegistry(Generic[RecordT]):
    """Load/save/lookup half of an on-disk registry of per-household-member
    records keyed by `name`. A subclass owns its record dataclass, its
    `_record_from_dict` and its own `add_or_update`."""

    # Group read (never world): the index names household members, and every
    # reader in the compartment's group must load what the wizard wrote.
    file_mode: ClassVar[int] = 0o640
    default_path: ClassVar[str]

    def __init__(
        self,
        accounts: list[RecordT] | None = None,
        default_name: str = "",
        path: str | None = None,
    ) -> None:
        self.accounts: list[RecordT] = accounts if accounts is not None else []
        self.default_name = default_name
        self.path = path if path is not None else self.default_path

    @classmethod
    def _record_from_dict(cls, a: dict) -> RecordT:
        raise NotImplementedError

    @classmethod
    def load(cls, path: str | None = None) -> Self:
        """Load from disk, or return an empty registry if the file is
        missing. Empty is a valid state — it means no accounts have been
        configured yet (e.g., fresh install before anyone has run the
        web setup)."""
        path = path if path is not None else cls.default_path
        try:
            with open(path) as f:
                data = json.load(f)
        except FileNotFoundError:
            return cls(path=path)
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("%s %s unreadable (%s); starting empty", cls.__name__, path, e)
            return cls(path=path)
        accounts = [cls._record_from_dict(a) for a in data.get("accounts", [])]
        return cls(accounts=accounts, default_name=data.get("default", ""), path=path)

    def save(self) -> None:
        payload = {
            "version": 1,
            "default": self.default_name,
            "accounts": [asdict(a) for a in self.accounts],
        }
        atomic_write_text(self.path, json.dumps(payload, indent=2), mode=self.file_mode)

    def get(self, name: str) -> RecordT | None:
        for a in self.accounts:
            if a.name == name:
                return a
        return None

    def default(self) -> RecordT | None:
        if self.default_name:
            d = self.get(self.default_name)
            if d is not None:
                return d
        return self.accounts[0] if self.accounts else None

    def set_default(self, name: str) -> bool:
        if self.get(name) is None:
            return False
        self.default_name = name
        return True

    def remove(self, name: str) -> RecordT | None:
        record = self.get(name)
        self.accounts = [a for a in self.accounts if a.name != name]
        if self.default_name == name:
            self.default_name = self.accounts[0].name if self.accounts else ""
        return record
