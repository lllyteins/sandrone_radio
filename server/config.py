from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class RadioConfig:
    channel_id: str
    timezone: str
    music_dir: Path
    state_dir: Path
    work_dir: Path
    broadcast_dir: Path
    exchange_dir: Path
    static_dist_dir: Path
    assets_dir: Path | None = None

    @property
    def db_path(self) -> Path:
        return self.state_dir / "radio.sqlite3"

    @property
    def resolved_assets_dir(self) -> Path:
        return self.assets_dir if self.assets_dir is not None else (self.state_dir / "assets")

    def ensure_dirs(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.broadcast_dir.mkdir(parents=True, exist_ok=True)
        self.exchange_dir.mkdir(parents=True, exist_ok=True)


def load_config(base_runtime: Path | None = None) -> RadioConfig:
    project_root = Path(__file__).resolve().parent.parent
    runtime_root = base_runtime or Path(os.environ.get("RADIO_RUNTIME_DIR", str(project_root / "runtime")))
    assets_env = os.environ.get("RADIO_ASSETS_DIR")
    return RadioConfig(
        channel_id=os.environ.get("RADIO_CHANNEL_ID", "CH0713"),
        timezone=os.environ.get("RADIO_TIMEZONE", "Asia/Shanghai"),
        music_dir=Path(os.environ.get("RADIO_MUSIC_DIR", str(runtime_root / "music"))),
        state_dir=Path(os.environ.get("RADIO_STATE_DIR", str(runtime_root / "state"))),
        work_dir=Path(os.environ.get("RADIO_WORK_DIR", str(runtime_root / "work"))),
        broadcast_dir=Path(os.environ.get("RADIO_BROADCAST_DIR", str(runtime_root / "broadcast"))),
        exchange_dir=Path(os.environ.get("RADIO_EXCHANGE_DIR", str(runtime_root / "exchange"))),
        static_dist_dir=Path(os.environ.get("RADIO_STATIC_DIST_DIR", str(project_root / "dist"))),
        assets_dir=Path(assets_env) if assets_env else (runtime_root / "assets"),
    )
