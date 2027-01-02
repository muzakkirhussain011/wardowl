"""Reads the configuration file of the `wardowl` command, and refuses whatever it is not sure of.

A setting that is missing, misspelt or of the wrong type is an error that names it. Nothing falls back to
a default that matters for who may read what, and no message repeats the value of a secret.
"""

from __future__ import annotations

import difflib
import re
import tomllib
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal, TypeVar
from urllib.parse import urlsplit

__all__ = ["ConfigError", "Settings", "Table"]

T = TypeVar("T")

_LOCAL = frozenset({"localhost", "127.0.0.1", "::1"})
_VARIABLE = re.compile(r"[A-Z_][A-Z0-9_]*")


class ConfigError(ValueError):
    """The configuration cannot be used as it is. The message says what to change."""


class _Required:
    """Marks a setting without a default."""


_REQUIRED = _Required()


def _nearest(name: str, known: Sequence[str]) -> str:
    close = difflib.get_close_matches(name, known, n=1)
    return f" Did you mean {close[0]}?" if close else f" Known here: {', '.join(sorted(known))}."


class Table:
    """One table of the file. Each setting is read once by name; `finish` refuses the ones nobody read."""

    def __init__(self, name: str, values: Mapping[str, Any], environ: Mapping[str, str]) -> None:
        self.name = name
        self._values = values
        self._environ = environ
        self._known: list[str] = []

    def error(self, key: str, problem: str) -> ConfigError:
        return ConfigError(f"[{self.name}] {key}: {problem}")

    def _read(self, key: str, default: T | _Required, kind: str, accepts: Callable[[Any], bool]) -> Any:
        self._known.append(key)
        if key not in self._values:
            if isinstance(default, _Required):
                raise self.error(key, f"is missing; it must be {kind}")
            return default
        value = self._values[key]
        if isinstance(value, dict):
            value = self._from_environment(key, value)
        if not accepts(value):
            raise self.error(key, f"must be {kind}")
        return value

    def _from_environment(self, key: str, reference: Mapping[str, Any]) -> str:
        name = reference.get("env")
        if set(reference) != {"env"} or not isinstance(name, str) or not name:
            raise self.error(key, 'must be a value or { env = "NAME" }')
        if not _VARIABLE.fullmatch(name):  # perhaps the secret itself, so it is not repeated
            raise self.error(key, "env takes the name of an environment variable, in capitals, digits and _")
        value = self._environ.get(name)
        if not value:
            raise self.error(key, f"the environment variable {name} is not set, or is empty")
        return value

    def text(self, key: str, default: str | _Required | None = _REQUIRED) -> Any:
        """A text that is not empty, written in the file or taken from the environment."""
        return self._read(key, default, "a text that is not empty", lambda v: isinstance(v, str) and bool(v.strip()))

    def secret(self, key: str, default: _Required | None = _REQUIRED) -> Any:
        """A text that may only come from the environment: a file is copied, shared and committed."""
        if key in self._values and not isinstance(self._values[key], dict):
            self._known.append(key)
            raise self.error(key, 'holds a secret; take it from the environment with { env = "NAME" }')
        return self.text(key, default)

    def url(
        self, key: str, default: str | _Required | None = _REQUIRED, *, http: Literal["never", "here", "asked"] = "here"
    ) -> Any:
        """An https address. http is accepted `never`, for this machine only (`here`), or also for
        another one when the table says `allow_insecure = true` (`asked`)."""
        trusted = self.flag("allow_insecure", False) if http == "asked" else False
        value = self.text(key, default)
        if value is None:
            return None
        try:
            parts = urlsplit(value)
            host = parts.hostname
        except ValueError:
            parts, host = None, None
        if parts is None or parts.scheme not in ("http", "https") or not host:
            raise self.error(key, "must be an address that starts with https:// or http://")
        if parts.username is not None or parts.password is not None:
            raise self.error(key, "must not hold a user name or a password")
        if "?" in value or "#" in value:  # the clients would leave these parts out without a word
            raise self.error(key, "must not have a part that starts with ? or #")
        if parts.scheme == "http" and not trusted and (http == "never" or host not in _LOCAL):
            hint = ", or allow_insecure = true if you trust the network in between" if http == "asked" else ""
            raise self.error(key, f"must use https{hint}")
        return value

    def choice(self, key: str, options: Sequence[str], default: str | _Required = _REQUIRED) -> str:
        value: str = self.text(key, default)
        if value not in options:
            raise self.error(key, f"is not one of {', '.join(options)}." + _nearest(value, options))
        return value

    def integer(self, key: str, default: int | _Required | None = _REQUIRED, *, least: int = 1) -> Any:
        return self._read(
            key,
            default,
            f"a whole number of at least {least}",
            lambda v: isinstance(v, int) and not isinstance(v, bool) and v >= least,
        )

    def seconds(self, key: str, default: float | _Required | None = _REQUIRED) -> Any:
        return self._read(
            key,
            default,
            "a number of seconds above 0",
            lambda v: isinstance(v, int | float) and not isinstance(v, bool) and 0 < v < float("inf"),
        )

    def flag(self, key: str, default: bool | _Required = _REQUIRED) -> bool:
        value: bool = self._read(key, default, "true or false", lambda v: isinstance(v, bool))
        return value

    def texts(self, key: str, default: Sequence[str] | _Required = _REQUIRED) -> list[str]:
        value = self._read(
            key,
            default,
            "a list of texts, none of them empty",
            lambda v: isinstance(v, list) and all(isinstance(x, str) and x.strip() for x in v),
        )
        return list(value)

    def skip(self, *keys: str) -> None:
        """Settings that another command reads from this table."""
        self._known += keys

    def finish(self) -> None:
        """Refuse a setting that nothing read: it may be a misspelt one that the writer relies on."""
        for key in self._values:
            if key not in self._known:
                raise self.error(key, "is not a setting here." + _nearest(key, self._known))


class Settings:
    """The whole file, as tables."""

    def __init__(self, text: str, environ: Mapping[str, str], tables: Sequence[str]) -> None:
        try:
            self._values = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            # Its message gives the line and the column, and not what is written there.
            raise ConfigError(f"the file is not valid TOML: {exc}") from None
        self._environ = environ
        for name, value in self._values.items():
            if name not in tables:
                raise ConfigError(f"[{name}] is not a table of this file." + _nearest(name, tables))
            if not isinstance(value, dict):
                raise ConfigError(f"{name} must be a table, written [{name}]")

    def has(self, name: str) -> bool:
        return name in self._values

    def table(self, name: str, *, optional: bool = False) -> Table:
        if name not in self._values and not optional:
            raise ConfigError(f"[{name}] is missing")
        return Table(name, self._values.get(name, {}), self._environ)
