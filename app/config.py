from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Значения, которые нельзя использовать в продакшене.
INSECURE_PASSWORDS = {"admin", "admin123", "password", "1234", "12345", "qwerty", "pay1234", "changeme"}
MIN_PASSWORD_LENGTH = 8


class Settings(BaseSettings):
    DATABASE_URL: str
    BOT_TOKEN: str = ""
    ADMIN_TELEGRAM_IDS: str = ""
    RTU_PASSWORD: str = "1234"
    RTU_PHONE: str = "+79990000000"
    WORKER_API_TOKEN: str
    ADMIN_WEB_PASSWORD: str
    PAYMENT_ADMIN_PASSWORD: str
    WEBAPP_URL: str = ""
    BOT_PROXY: str = ""
    # Строгий режим проверки секретов. Отключите только для локальной разработки.
    ENFORCE_SECURE_CONFIG: bool = True
    # Публичный адрес сайта — используется для return_url платёжных провайдеров.
    PUBLIC_BASE_URL: str = ""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8-sig", extra="ignore")

    @field_validator("ADMIN_WEB_PASSWORD", "PAYMENT_ADMIN_PASSWORD", "WORKER_API_TOKEN")
    @classmethod
    def _check_secret(cls, value: str, info) -> str:
        value = (value or "").strip()
        if not value:
            raise ValueError(f"{info.field_name} не задан")
        if len(value) < MIN_PASSWORD_LENGTH:
            raise ValueError(f"{info.field_name} должен содержать минимум {MIN_PASSWORD_LENGTH} символов")
        if value.lower() in INSECURE_PASSWORDS:
            raise ValueError(f"{info.field_name} содержит небезопасное значение по умолчанию")
        return value

    @field_validator("RTU_PASSWORD")
    @classmethod
    def _check_rtu_password(cls, value: str) -> str:
        value = (value or "").strip()
        if not value.isdigit():
            raise ValueError("RTU_PASSWORD должен состоять только из цифр (пароль SMS-команд RTU5024)")
        return value

    @model_validator(mode="after")
    def _check_passwords_differ(self):
        if self.ADMIN_WEB_PASSWORD == self.PAYMENT_ADMIN_PASSWORD:
            raise ValueError("ADMIN_WEB_PASSWORD и PAYMENT_ADMIN_PASSWORD не должны совпадать")
        if self.ENFORCE_SECURE_CONFIG and self.RTU_PASSWORD == "1234":
            raise ValueError("Смените заводской пароль RTU_PASSWORD=1234 на собственный")
        return self

    @property
    def admin_ids(self) -> list[int]:
        if not self.ADMIN_TELEGRAM_IDS:
            return []
        return [int(x.strip()) for x in self.ADMIN_TELEGRAM_IDS.split(",") if x.strip().isdigit()]

    @property
    def public_base_url(self) -> str:
        if self.PUBLIC_BASE_URL.strip():
            return self.PUBLIC_BASE_URL.strip().rstrip("/")
        if self.WEBAPP_URL.strip().startswith("https://"):
            return self.WEBAPP_URL.strip().rstrip("/")
        return ""


settings = Settings()
