"""Windows DPAPI vault adapter delegating to ``jarvis.security.secrets_manager``."""

from __future__ import annotations

from typing import Any


class DPAPIVaultAdapter:
    """Thin ``VaultAdapter`` backed by Windows DPAPI (``DATA_DIR / vault.bin``)."""

    def get_secret(self, key_name: str, default: str = "") -> str:
        from jarvis.security import secrets_manager

        return secrets_manager.get_secret(key_name, default=default)

    def set_secret(self, key_name: str, value: str) -> None:
        from jarvis.security import secrets_manager

        secrets_manager.set_secret(key_name, value)

    def delete_secret(self, key_name: str) -> None:
        from jarvis.security import secrets_manager

        secrets_manager.delete_secret(key_name)

    def has_secret(self, key_name: str) -> bool:
        from jarvis.security import secrets_manager

        return secrets_manager.has_secret(key_name)

    def set_json_secret(self, key_name: str, obj: Any) -> None:
        from jarvis.security import secrets_manager

        secrets_manager.set_json_secret(key_name, obj)

    def get_json_secret(self, key_name: str, default: Any = None) -> Any:
        from jarvis.security import secrets_manager

        return secrets_manager.get_json_secret(key_name, default=default)

    def wipe_all_secrets(self) -> None:
        from jarvis.security import secrets_manager

        secrets_manager.wipe_all_secrets()


__all__ = ["DPAPIVaultAdapter"]
