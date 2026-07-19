from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


APP_NAME = "waiting-on"


def _expand(value: str) -> Path:
    return Path(value).expanduser().resolve()


DEFAULT_DOMAIN = "default"


@dataclass(frozen=True)
class WaitingOnPaths:
    config_path: Path
    state_dir: Path
    db_path: Path
    report_dir: Path
    export_dir: Path

    def ensure_private_dirs(self) -> None:
        for directory in (self.config_path.parent, self.state_dir, self.report_dir, self.export_dir):
            directory.mkdir(parents=True, exist_ok=True)
            try:
                directory.chmod(0o700)
            except PermissionError:
                pass

    @property
    def domains_dir(self) -> Path:
        return self.state_dir / "domains"

    def domain_db_path(self, domain: str) -> Path:
        """Per-domain database path. The default domain keeps the legacy single DB
        so existing state and single-domain setups keep working unchanged."""
        if domain == DEFAULT_DOMAIN:
            return self.db_path
        return self.domains_dir / f"{domain}.sqlite"


def default_paths() -> WaitingOnPaths:
    config_path = _expand(
        os.environ.get("WAITING_ON_CONFIG", f"~/.config/{APP_NAME}/config.toml")
    )
    state_dir = _expand(
        os.environ.get("WAITING_ON_STATE_DIR", f"~/.local/state/{APP_NAME}")
    )
    report_dir = _expand(
        os.environ.get("WAITING_ON_REPORT_DIR", f"~/.local/share/{APP_NAME}/reports")
    )
    export_dir = report_dir.parent / "exports"
    return WaitingOnPaths(
        config_path=config_path,
        state_dir=state_dir,
        db_path=state_dir / f"{APP_NAME}.sqlite",
        report_dir=report_dir,
        export_dir=export_dir,
    )
