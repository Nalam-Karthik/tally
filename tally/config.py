from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TALLY_")

    database_url: str = "postgresql+psycopg://tally:tally@localhost:5549/tally"
    max_upload_bytes: int = 50 * 1024 * 1024
    date_window_days: int = 3
    mdr_bps: int = 236
    # Write-offs above this need a second person to approve (maker-checker), in minor units.
    write_off_approval_limit: int = 10_000_00


settings = Settings()
