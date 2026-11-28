"""Deployment and authentication options for the native Codex adapter."""

import os
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class DeploymentPolicy:
    deployment: str = "local"
    codex_auth_mode: str = "app_server"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "DeploymentPolicy":
        if env is None:
            env = os.environ
        return cls(
            deployment=env.get("STUDIOLO_DEPLOYMENT") or "local",
            codex_auth_mode=env.get("STUDIOLO_CODEX_AUTH_MODE") or "app_server",
        )

    def codex_app_server_allowed(self) -> bool:
        return self.deployment in ("local", "open_source")

    def validate(self) -> None:
        if self.deployment not in ("local", "open_source", "commercial", "hosted"):
            raise ValueError("STUDIOLO_DEPLOYMENT must be local, open_source, commercial, or hosted")
        if self.codex_auth_mode not in ("app_server", "siwc", "api_key"):
            raise ValueError("STUDIOLO_CODEX_AUTH_MODE must be app_server, siwc, or api_key")
