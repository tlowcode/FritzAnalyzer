import os
from dataclasses import dataclass


def _bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on", "ja")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


@dataclass
class Settings:
    fritz_host: str = os.getenv("FRITZ_HOST", "192.168.178.1")
    fritz_user: str = os.getenv("FRITZ_USER", "")
    fritz_password: str = os.getenv("FRITZ_PASSWORD", "")
    tr064_port: int = _int("FRITZ_TR064_PORT", 49000)
    web_port: int = _int("FRITZ_WEB_PORT", 80)
    use_datalua: bool = _bool("FRITZ_USE_DATALUA", True)
    request_timeout: int = _int("FRITZ_TIMEOUT", 10)
    # auto: erkennt Modem-/Bridge-Betrieb (Einwahl macht z. B. die UDM) und überspringt dann PPP/IP-Dienste
    modem_only: str = os.getenv("MODEM_ONLY", "auto").strip().lower()
    # DSL gilt erst nach so vielen aufeinanderfolgenden "down"-Abfragen als verloren
    dsl_down_confirm: int = max(1, _int("DSL_DOWN_CONFIRM", 2))

    poll_interval: int = _int("POLL_INTERVAL", 30)
    db_path: str = os.getenv("DB_PATH", "/data/fritz-analyze.db")
    retention_days: int = _int("RETENTION_DAYS", 400)

    webhook_token: str = os.getenv("WEBHOOK_TOKEN", "")
    window_before_min: int = _int("OUTAGE_WINDOW_BEFORE_MIN", 60)
    window_after_min: int = _int("OUTAGE_WINDOW_AFTER_MIN", 30)
    webhook_merge_sec: int = _int("WEBHOOK_MERGE_SEC", 120)

    mock: bool = _bool("FRITZ_MOCK", False)
    mock_port: int = _int("MOCK_PORT", 49999)
    mock_seed_hours: int = _int("MOCK_SEED_HOURS", 48)
    mock_resync_per_day: float = float(os.getenv("MOCK_RESYNC_PER_DAY", "3"))

    listen_port: int = _int("LISTEN_PORT", 8000)
    line_label: str = os.getenv("LINE_LABEL", "")

    def __post_init__(self) -> None:
        if self.mock:
            self.fritz_host = "127.0.0.1"
            self.tr064_port = self.mock_port
            self.web_port = self.mock_port
            self.fritz_user = self.fritz_user or "mock"
            self.fritz_password = self.fritz_password or "mock"


settings = Settings()
