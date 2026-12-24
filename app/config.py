from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    ai_demo: bool = True
    ai_model: str = "openai:gpt-4.1-mini"
    embedding_model: str = "text-embedding-3-small"
    openai_api_key: str = ""
    ai_origins: list[str] = ["http://localhost:5173"]
    ai_database: str = "data/service.sqlite3"
    ai_max_input_chars: int = Field(4000, ge=1, le=4000)
    ai_max_output_tokens: int = Field(600, ge=100)
    ai_max_input_tokens: int = Field(5000, ge=1000)
    ai_max_total_tokens: int = 6500
    ai_max_requests_per_run: int = 1
    ai_max_tool_calls_per_run: int = 0
    ai_max_conversation_messages: int = Field(20, ge=2)
    ai_session_minutes: int = 30
    ai_session_max_minutes: int = 180
    ai_session_tokens: int = 50000
    ai_daily_tokens: int = 500000
    ai_rate_limit_per_minute: int = 5
    ai_rate_limit_per_hour: int = 30
    ai_rate_limit_per_day: int = 100
    ai_max_concurrent: int = 4
    ai_timeout_seconds: int = 25
    ai_retrieval_limit: int = Field(6, ge=1, le=12)
    ai_similarity: float = Field(.35, ge=0, le=1)
    ai_context_chars: int = 6500
    calendar_id: str = ""
    zapier_mcp_url: SecretStr = SecretStr("")
    calendar_busy_ids: list[str] = []
    google_client_id: str = ""
    google_client_secret: str = ""
    google_refresh_token: str = ""
    calendar_zone: str = "Asia/Manila"
    calendar_open_hour: int = Field(9, ge=0, le=23)
    calendar_close_hour: int = Field(17, ge=1, le=23)
    calendar_notice_hours: int = Field(24, ge=0)
    calendar_window_days: int = Field(30, ge=1, le=90)
    calendar_buffer_minutes: int = Field(15, ge=0, le=60)
    calendar_durations: dict[str, int] = {}
    turnstile_site_key: str = ""
    turnstile_secret_key: str = ""
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_username: str = ""
    smtp_password: str = ""
    inquiry_recipient: str = ""

settings = Settings()
