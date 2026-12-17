import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent
ATTACHMENT_LIMIT = 10 * 1024 * 1024


@dataclass(frozen=True)
class SMTPConfig:
    host: str = ""
    port: int = 587
    security: str = "starttls"
    username: str = ""
    password: str = field(default="", repr=False)
    sender: str = ""


@dataclass(frozen=True)
class TelegramConfig:
    token: str = field(default="", repr=False)
    api_base: str = "https://api.telegram.org"


@dataclass(frozen=True)
class Config:
    mode: str = "demo"
    log_file: Path = ROOT / "data" / "notifications.jsonl"
    timeout_seconds: int = 12
    smtp: SMTPConfig = field(default_factory=SMTPConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)


def load_config(path: Path) -> Config:
    if not path.exists():
        return Config(log_file=path.parent / "data" / "notifications.jsonl")
    with path.open("rb") as file:
        sections = tomllib.load(file)
    app = sections.get("app", {})
    mode = app.get("mode", "demo")
    timeout = app.get("timeout_seconds", 12)
    smtp = SMTPConfig(**sections.get("smtp", {}))
    telegram = TelegramConfig(**sections.get("telegram", {}))
    if mode not in {"demo", "live"}:
        raise ValueError("app.mode должен быть demo или live.")
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 120:
        raise ValueError("app.timeout_seconds должен быть целым числом от 1 до 120.")
    if smtp.security not in {"starttls", "ssl", "plain"}:
        raise ValueError("smtp.security должен быть starttls, ssl или plain.")
    if not isinstance(smtp.port, int) or isinstance(smtp.port, bool) or not 1 <= smtp.port <= 65535:
        raise ValueError("smtp.port должен быть целым числом от 1 до 65535.")
    endpoint = urlsplit(telegram.api_base)
    local_http = endpoint.scheme == "http" and endpoint.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        not endpoint.hostname or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment
        or (endpoint.scheme != "https" and not local_http)
    ):
        raise ValueError("telegram.api_base должен быть адресом HTTPS либо локального тестового сервера.")
    return Config(mode, path.parent / app.get("log_file", "data/notifications.jsonl"), timeout, smtp, telegram)
