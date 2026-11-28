"""YAML reads through Hermes's parser.

Hermes ships ``hermes_yaml`` (ruamel, YAML 1.1, safe loader) and does not
ship PyYAML. Importing ``yaml`` here raised ImportError on the first tool
call after a user copied in ``config.yaml``.

The host parser's public ``safe_load`` (from the ``hermes_yaml`` module) is
on the published plugin API. Its parser-error type is not (catalog rule 9).
Parser failures are recognized by the exception class name so this module
never imports that private symbol, and never imports PyYAML either.
"""
from __future__ import annotations

from typing import Any


class YamlReadError(ValueError):
    """The host parser rejected the document. ``str(self)`` is the parser class name."""


def _is_yaml_error(exc: BaseException) -> bool:
    return any(cls.__name__ == "YAMLError" for cls in type(exc).__mro__)


def safe_load(text: str) -> Any:
    from hermes_yaml import safe_load as _load

    try:
        return _load(text)
    except Exception as exc:
        if not _is_yaml_error(exc):
            raise
        raise YamlReadError(exc.__class__.__name__) from None
