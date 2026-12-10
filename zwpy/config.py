"""Runtime configuration and filesystem paths for zwpy."""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def get_data_dir() -> Path:
    return Path(os.environ.get("ZWPY_DATA_DIR", PROJECT_ROOT / "data"))


def get_raw_data_dir() -> Path:
    return Path(
        os.environ.get(
            "ZWPY_RAW_DATA_DIR",
            PROJECT_ROOT / "raw_data",
        )
    )


def get_etl_data_dir() -> Path:
    return Path(
        os.environ.get(
            "ZWPY_ETL_DATA_DIR",
            PROJECT_ROOT / "etl_data",
        )
    )


def get_ref_db_path() -> Path:
    return get_data_dir() / "ref.db"


def get_user_db_path() -> Path:
    return get_data_dir() / "user.db"


def get_audio_cache_dir() -> Path:
    return get_data_dir() / "audio_cache"


def get_hanzi_json_dir() -> Path:
    return get_data_dir() / "hanzi_json"


def get_ref_manifest_path() -> Path:
    return get_data_dir() / "ref_manifest.json"
