"""Runtime settings loaded from environment / .env. Secrets are never printed."""
import os
import re
from dataclasses import dataclass, field, fields
from pathlib import Path
from urllib.parse import unquote, urlsplit

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
MIGRATIONS_DIR = ROOT / "db" / "migrations"

SECRET_FIELDS = {"database_url", "openai_api_key", "groq_api_key", "smtp_password"}


@dataclass(frozen=True)
class Settings:
    database_url: str = ""
    openai_api_key: str = field(default="", repr=False)
    openai_model: str = "gpt-4.1-mini"
    groq_api_key: str = field(default="", repr=False)
    llm_provider: str = "groq"                 # groq (current) | openai (optional)
    llm_model: str = "openai/gpt-oss-120b"     # OpenAI GPT-OSS hosted by Groq
    llm_timeout_s: float = 60.0
    llm_max_retries: int = 6                   # SDK client honours retry-after on 429
    agent_max_turns: int = 14
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = field(default="", repr=False)
    smtp_from: str = ""
    test_inbox: str = ""
    osrm_url: str = "https://router.project-osrm.org"

    def __repr__(self) -> str:
        shown = {f.name: ("***" if f.name in SECRET_FIELDS and getattr(self, f.name) else getattr(self, f.name))
                 for f in fields(self)}
        return f"Settings({shown})"

    def require(self, *names: str) -> None:
        """Fail fast with a clear message (never the value) when a setting is missing."""
        missing = [n.upper() for n in names if not getattr(self, n)]
        if missing:
            raise RuntimeError(f"Missing settings in .env: {', '.join(missing)} (see .env.example)")


def redact(text: str, settings: "Settings | None" = None) -> str:
    """Remove secrets (DB URL and its password, API key, SMTP password/user) from any message."""
    s = settings or load_settings()
    secrets = [s.database_url, s.openai_api_key, s.groq_api_key, s.smtp_password, s.smtp_user]
    if s.database_url:
        parts = urlsplit(s.database_url)
        secrets += [parts.password or "", parts.username or "", unquote(parts.password or "")]
    for x in sorted({x for x in secrets if x and len(x) >= 4}, key=len, reverse=True):
        text = text.replace(x, "***")
    text = re.sub(r"postgres(?:ql)?://\S+", "postgresql://***", text)
    return re.sub(r"\b(gsk_|sk-)[A-Za-z0-9_\-]{8,}", r"\1***", text)   # any provider key shape


def load_settings(env_file: Path | None = ROOT / ".env") -> Settings:
    if env_file is not None:
        load_dotenv(env_file, override=False)
    env = os.environ.get
    return Settings(
        database_url=env("DATABASE_URL", ""),
        openai_api_key=env("OPENAI_API_KEY", ""),
        openai_model=env("OPENAI_MODEL", "gpt-4.1-mini"),
        groq_api_key=env("GROQ_API_KEY", ""),
        llm_provider=env("LLM_PROVIDER", "groq"),
        llm_model=env("LLM_MODEL", "openai/gpt-oss-120b" if env("LLM_PROVIDER", "groq") == "groq"
                      else env("OPENAI_MODEL", "gpt-4.1-mini")),
        llm_timeout_s=float(env("LLM_TIMEOUT_S", "60")),
        llm_max_retries=int(env("LLM_MAX_RETRIES", "6")),
        agent_max_turns=int(env("AGENT_MAX_TURNS", "14")),
        smtp_host=env("SMTP_HOST", ""),
        smtp_port=int(env("SMTP_PORT", "587")),
        smtp_user=env("SMTP_USER", ""),
        smtp_password=env("SMTP_PASSWORD", ""),
        smtp_from=env("SMTP_FROM", ""),
        test_inbox=env("TEST_INBOX", ""),
        osrm_url=env("OSRM_URL", "https://router.project-osrm.org"),
    )
