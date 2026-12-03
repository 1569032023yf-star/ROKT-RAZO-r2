"""
Roktandrazo Outreach - Environment Loader
从 .env 文件加载配置，不硬编码任何敏感信息
"""

import os
from pathlib import Path

if __package__:
    from .mail_account import PASSWORD_KEYS, file_settings, mail_settings
else:
    from mail_account import PASSWORD_KEYS, file_settings, mail_settings

ENV_PATH = Path(__file__).with_name('.env')

def _load_env():
    """Load .env file from project root"""
    if not ENV_PATH.is_file():
        raise FileNotFoundError(f".env file not found at {ENV_PATH}")
    for key, value in file_settings(ENV_PATH).items():
        if key not in PASSWORD_KEYS:
            os.environ.setdefault(key, value)

_load_env()


def get_env(key: str, default: str = "") -> str:
    return os.environ.get(key, default)


def get_smtp_config() -> dict:
    return {
        "host": get_env("BD_SMTP_HOST", "smtp.exmail.qq.com"),
        "port": int(get_env("BD_SMTP_PORT", "465")),
        "use_ssl": get_env("BD_SMTP_SSL", "true").lower() == "true",
        "user": get_env("BD_SMTP_USER"),
        "password": mail_settings(ENV_PATH).get("BD_SMTP_PASS", ""),
    }


def get_sender_info() -> dict:
    return {
        "name": get_env("BD_FROM_NAME", "Ian"),
        "email": get_env("BD_FROM_EMAIL"),
    }


def get_imap_config() -> dict:
    return {
        "host": get_env("BD_IMAP_HOST", "imap.exmail.qq.com"),
        "port": int(get_env("BD_IMAP_PORT", "993")),
        "use_ssl": get_env("BD_IMAP_SSL", "true").lower() == "true",
        "user": get_env("BD_IMAP_USER"),
        "password": mail_settings(ENV_PATH).get("BD_IMAP_PASS", ""),
    }


def get_sending_limits() -> dict:
    return {
        "max_per_batch": int(get_env("BD_MAX_PER_BATCH", "5")),
        "max_per_day": int(get_env("BD_MAX_PER_DAY", "30")),
        "delay_seconds": int(get_env("BD_DELAY_SECONDS", "60")),
    }


def get_test_config() -> dict:
    return {
        "test_mode": get_env("BD_TEST_MODE", "true").lower() == "true",
        "test_email": get_env("BD_TEST_EMAIL"),
    }


def is_configured() -> bool:
    """Check if minimum required config is set"""
    cfg = get_smtp_config()
    sender = get_sender_info()
    return bool(cfg["user"] and cfg["password"] and sender["email"])


def mask(value: str) -> str:
    """Mask sensitive value for safe display"""
    if not value or len(value) < 4:
        return "***"
    return value[:2] + "***" + value[-2:]
