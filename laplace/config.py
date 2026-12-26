"""Application settings loaded from environment variables or a local file."""

from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from laplace.accounts import account_directory, configured, current_account

_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
DEFAULT_COMPLETION_TOKENS = 2_048
MAX_COMPLETION_TOKENS = 8_192


def configured_secrets(settings: "Settings | None" = None) -> tuple[str, ...]:
    """Non-empty credential values, for log/report/page redaction."""
    s = settings or Settings()
    credentials = (
        s.gemini_api_key, s.openai_api_key, s.router9_api_key,
        s.telegram_bot_token, s.tavily_api_key,
    )
    directory = s.ai_config_dir
    if configured():
        account = current_account()
        directory = (
            account_directory("ai", account)
            if account and account.active and not account.disabled else ""
        )
    if directory:
        from laplace.settings_store import SettingsStore

        credentials += SettingsStore.for_agent(directory).llm_secrets()
    return tuple(v for v in credentials if v)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_ENV_FILE,
        env_prefix="LAPLACE_",
        extra="ignore",
    )

    app_name: str = "Laplace's Demon"
    environment: str = "development"
    log_level: str = "INFO"

    # LLM: chọn nhà cung cấp bằng cấu hình, không sửa mã nguồn (Sprint 2).
    # "mock" chạy offline không cần key; các preset thật xem laplace/llm/presets.py.
    ai_config_dir: str = ""
    chatgpt_dir: str = ""
    chatgpt_account: str = ""
    chatgpt_owner: int = 0
    chatgpt_model: str = ""
    chatgpt_scope: str = "private"
    llm_provider: str = "mock"
    # Override model chung cho mọi provider; rỗng thì dùng model mặc định của preset.
    llm_model: str = ""
    gemini_api_key: str = Field(default="", repr=False, exclude=True)
    openai_api_key: str = Field(default="", repr=False, exclude=True)
    router9_api_key: str = Field(default="", repr=False, exclude=True)

    # Lưu trữ: SQLite theo thiết kế Sprint 1; đường dẫn tương đối tính từ repo.
    database_url: str = "sqlite:///laplace.db"
    # Thư mục upload Telegram tạm; trong Docker trỏ vào volume /data (Sprint 8).
    upload_dir: str = "var/uploads"
    # 9Router chạy trên host; container dùng http://host.docker.internal:20128/v1.
    router9_base_url: str = "http://127.0.0.1:20128/v1"

    # Telegram: token lấy từ @BotFather; rỗng thì lệnh --bot báo lỗi hướng dẫn.
    telegram_bot_token: str = Field(default="", repr=False, exclude=True)

    # Context Sprint 3: ngân sách ký tự cho messages do ứng dụng dựng.
    context_max_chars: int = 12_000

    # Tool runtime Sprint 4: bounded defaults; secrets remain empty.
    tavily_api_key: str = Field(default="", repr=False, exclude=True)
    http_timeout_seconds: float = Field(default=10.0, gt=0, le=30)
    web_max_results: int = Field(default=5, ge=1, le=10)
    web_max_chunks: int = Field(default=3, ge=1, le=5)
    document_max_bytes: int = Field(default=10 * 1024 * 1024, ge=1, le=10 * 1024 * 1024)
    document_max_units: int = Field(default=200, ge=1, le=500)
    document_unit_max_chars: int = Field(default=4_000, ge=500, le=20_000)
    document_full_summary_max_chars: int = Field(default=4_000, ge=1_000, le=100_000)
    document_parse_timeout_seconds: float = Field(default=10.0, gt=0, le=30)
    document_parser_memory_mb: int = Field(default=256, ge=64, le=1_024)
    document_max_expanded_bytes: int = Field(
        default=50 * 1024 * 1024,
        ge=1024,
        le=200 * 1024 * 1024,
    )
    document_max_zip_entries: int = Field(default=1_000, ge=1, le=10_000)
    timezone: str = "Asia/Ho_Chi_Minh"
    reminder_scan_interval_seconds: int = Field(default=1, ge=1, le=60)
    reminder_misfire_grace_seconds: int = Field(default=3_600, ge=1, le=86_400)
    reminder_max_horizon_days: int = Field(default=365, ge=1, le=3_650)
    reminder_max_attempts: int = Field(default=3, ge=1, le=10)
    reminder_send_timeout_seconds: float = Field(default=10.0, gt=0, le=30)
    reminder_batch_size: int = Field(default=25, ge=1, le=100)
    reminder_max_concurrency: int = Field(default=5, ge=1, le=20)
    approval_timeout_seconds: int = Field(default=900, ge=1, le=900)

    # One cumulative execution budget, including every physical model attempt.
    max_steps: int = Field(default=5, ge=1, le=20)
    max_seconds: float = Field(default=120, ge=1, le=600, allow_inf_nan=False)
    max_cost_per_task: Decimal = Field(default=Decimal("0.10"), ge=0, le=10)
    llm_max_completion_tokens: int = Field(
        default=DEFAULT_COMPLETION_TOKENS, ge=1, le=MAX_COMPLETION_TOKENS,
    )
    llm_timeout_seconds: float = Field(default=30, ge=1, le=120, allow_inf_nan=False)
    max_repeated_errors: int = Field(default=3, ge=1, le=5)

    def for_agent(self) -> "Settings":
        """Pin one turn to the current AI-only file without changing process settings."""
        from laplace.settings_store import SettingsStore, SettingsStoreError

        if not configured():
            if not self.ai_config_dir:
                return self
            return SettingsStore.for_agent(self.ai_config_dir).agent_settings(self)

        account = current_account()
        if not account or not account.active or account.disabled:
            raise SettingsStoreError("invalid")
        try:
            directory = account_directory("ai", account)
            auth_dir = account_directory("chatgpt", account) if (
                not account.admin or self.chatgpt_dir
            ) else ""
        except (KeyError, OSError):
            raise SettingsStoreError("io") from None
        settings = SettingsStore.for_agent(directory).agent_settings(self)
        settings.ai_config_dir = directory
        settings.chatgpt_dir = auth_dir
        # 9Router targets the deployment's local gateway, never a member endpoint.
        if settings.llm_provider == "router9" and not account.admin:
            raise SettingsStoreError("invalid")
        if settings.chatgpt_account:
            from laplace.llm.chatgpt_auth import ChatGPTError, ChatGPTStore

            if settings.chatgpt_owner != account.telegram_id:
                raise SettingsStoreError("invalid")
            try:
                plans = ChatGPTStore(auth_dir).accounts()
            except ChatGPTError:
                raise SettingsStoreError("io") from None
            if not any(p["id"] == settings.chatgpt_account and p["connected"] for p in plans):
                raise SettingsStoreError("invalid")
        if settings.llm_provider in {"", "mock"}:
            if not settings.chatgpt_account:
                raise SettingsStoreError("invalid")
            # A plan-only connection has no fallback outside its authorized scope.
            settings.llm_provider = ""
        return settings

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("timezone must be a valid IANA zone") from exc
        return value
