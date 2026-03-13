from pydantic_settings import BaseSettings
from functools import lru_cache


class Settings(BaseSettings):
    # Database
    DATABASE_URL: str = "postgresql://pickleball:pickleball@localhost:5432/pickleball_db"

    # Redis / Celery
    REDIS_URL: str = "redis://localhost:6379/0"

    # JWT / Auth
    SECRET_KEY: str = "dev-secret-key-change-in-production"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30

    # Stripe
    STRIPE_SECRET_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""

    # Nylas
    NYLAS_API_KEY: str = ""
    NYLAS_API_URI: str = "https://api.us.nylas.com"
    NYLAS_CLIENT_ID: str = ""

    # App
    APP_NAME: str = "Pickleball Court Reservation API"
    DEBUG: bool = False

    class Config:
        env_file = ".env"
        case_sensitive = True


@lru_cache()
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
