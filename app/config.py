from pydantic import field_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    BOT_TOKEN: str
    DATABASE_URL: str
    ESP_API_KEY: str

    # Seconds of ESP silence that count as a possible outage.
    PING_TIMEOUT: int = 60

    # Outage groups from the feed. The first one is the household the bot
    # reports on; the rest are kept for reference.
    OUTAGE_GROUPS: list[str] = ["GPV5.2"]

    SCHEDULE_URL: str = (
        "https://raw.githubusercontent.com/yaroslav2901/OE_OUTAGE_DATA"
        "/main/data/Ternopiloblenerho.json"
    )

    # The household's address in the oblenergo's own schedule service, as ids from
    # poweron.toe.com.ua. With all three set it is the main schedule source, and
    # SCHEDULE_URL serves until it first answers or after two hours without an answer.
    TOE_CITY_ID: int | None = None
    TOE_STREET_ID: int | None = None
    TOE_BUILDING: str | None = None

    model_config = {"env_file": ".env", "extra": "ignore"}

    @field_validator("TOE_CITY_ID", "TOE_STREET_ID", "TOE_BUILDING", mode="before")
    @classmethod
    def _empty_is_unset(cls, value):
        return None if isinstance(value, str) and not value.strip() else value

    @property
    def outage_group(self) -> str | None:
        return self.OUTAGE_GROUPS[0] if self.OUTAGE_GROUPS else None


settings = Settings()
