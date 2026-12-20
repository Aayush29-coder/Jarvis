"""macOS Keychain vault adapter stub matching ``VaultAdapter``."""

from __future__ import annotations

from typing import Any

_PENDING_MSG = "macOS adapter pending"


class MacOSKeychainVaultAdapter:
    """Typed stub for macOS Keychain secret storage (Security.framework / keyring)."""

    def get_secret(self, key_name: str, default: str = "") -> str:
        raise NotImplementedError(_PENDING_MSG)

    def set_secret(self, key_name: str, value: str) -> None:
        raise NotImplementedError(_PENDING_MSG)

    def delete_secret(self, key_name: str) -> None:
        raise NotImplementedError(_PENDING_MSG)

    def has_secret(self, key_name: str) -> bool:
        raise NotImplementedError(_PENDING_MSG)

    def set_json_secret(self, key_name: str, obj: Any) -> None:
        raise NotImplementedError(_PENDING_MSG)

    def get_json_secret(self, key_name: str, default: Any = None) -> Any:
        raise NotImplementedError(_PENDING_MSG)

    def wipe_all_secrets(self) -> None:
        raise NotImplementedError(_PENDING_MSG)


__all__ = ["MacOSKeychainVaultAdapter"]
