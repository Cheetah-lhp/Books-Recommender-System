import os
from pathlib import Path
from urllib.parse import quote_plus
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent.parent
PROJECT_DIR = BASE_DIR.parent.parent

def _running_in_docker() -> bool:
    return Path("/.dockerenv").exists() or os.getenv("RUNNING_IN_DOCKER") == "1"

class Settings(BaseSettings):
    DB_HOST: str = "127.0.0.1"
    DB_PORT: int = 3306
    DB_USER: str = "root"
    DB_PASSWORD: str = "change-me"
    DB_NAME: str = "goodreads_web"
    # SSL cho MySQL cloud (Aiven). Rong = khong bat SSL. REQUIRED = ma hoa, khong verify cert.
    # VERIFY_CA / VERIFY_IDENTITY can DB_SSL_CA tro toi file ca.pem.
    DB_SSL_MODE: str = ""
    DB_SSL_CA: str = ""
    # Chi fallback sang SQLite khi MySQL loi neu bat co nay (mac dinh tat).
    DB_ALLOW_SQLITE_FALLBACK: bool = False
    MYSQL_POOL_SIZE: int = 10
    MYSQL_POOL_TIMEOUT_SECONDS: int = 5
    TRENDING_CACHE_TTL_SECONDS: int = 60
    SQLITE_PATH: Path = BASE_DIR / "books.db"

    JWT_SECRET: str = "change-me-jwt-secret-in-production"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    REFRESH_TOKEN_EXPIRE_DAYS: int = 14

    REDIS_URL: str = "redis://redis:6379/0"
    REDIS_ENABLED: bool = True
    RECOMMENDATION_CACHE_TTL_SECONDS: int = 600
    # Stale-while-revalidate: serve entries older than the soft window
    # immediately and refresh them in the background (hard cap = TTL above).
    RECOMMENDATION_SWR_SOFT_SECONDS: int = 120
    SESSION_SWR_SOFT_SECONDS: int = 60
    BOOK_DETAIL_CACHE_TTL_SECONDS: int = 86400
    BOOK_SIMILAR_CACHE_TTL_SECONDS: int = 86400
    BOOK_SIMILAR_SWR_SOFT_SECONDS: int = 3600
    AMAZON_CACHE_TTL_SECONDS: int = 86400
    AMAZON_SWR_SOFT_SECONDS: int = 3600
    CATEGORIES_CACHE_TTL_SECONDS: int = 300
    STATS_CACHE_TTL_SECONDS: int = 120

    CORS_ORIGINS: str = "http://127.0.0.1:8090,http://localhost:8090,http://127.0.0.1:3000,http://localhost:3000"
    RATE_LIMIT_AUTH_PER_MIN: int = 30
    RATE_LIMIT_RECOMMEND_PER_MIN: int = 60

    ML_RECOMMENDER_URL: str = "http://recommender:8001"
    ML_API_KEY: str = ""
    ML_RECOMMEND_TIMEOUT_SECONDS: float = 3.0

    # Session recommender (Co-visitation + SASRec, RRF). SESSION_GAP_HOURS must equal the
    # model bundle's `session_gap_hours` (the model /health exposes it; mismatch is logged).
    SESSION_GAP_HOURS: float = 168.0
    SESSION_MAX_EVENTS: int = 30
    SESSION_EVENT_RETENTION_DAYS: int = 30
    SESSION_RECOMMENDATION_CACHE_TTL_SECONDS: int = 300
    ML_SESSION_TIMEOUT_SECONDS: float = 2.5

    # Book cover fallback (Open Library -> Goodreads -> Google Books). Hot-links CDN,
    # never downloads images; graceful degrade to DB cover_url / placeholder.
    COVER_FALLBACK_ENABLED: bool = True
    COVER_FETCH_TIMEOUT_SECONDS: float = 5.0
    COVER_CHECK_TIMEOUT_SECONDS: float = 5.0
    COVER_POSITIVE_TTL_SECONDS: int = 604800  # 7 days
    COVER_NEGATIVE_TTL_SECONDS: int = 86400  # 24h
    GOOGLE_BOOKS_API_KEY: str = ""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_DIR / ".env"),
        extra="ignore",
    )

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]

    @property
    def sqlalchemy_url(self) -> str:
        return (
            f"mysql+pymysql://{quote_plus(self.DB_USER)}:{quote_plus(self.DB_PASSWORD)}"
            f"@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}?charset=utf8mb4"
        )

    @property
    def mysql_ssl_args(self) -> dict | None:
        """Tham so `ssl` cho pymysql; None neu khong bat SSL."""
        mode = self.DB_SSL_MODE.strip().upper()
        if mode in ("", "DISABLED", "DISABLE", "OFF"):
            return None
        if self.DB_SSL_CA.strip():
            return {
                "ca": self.DB_SSL_CA.strip(),
                "check_hostname": mode == "VERIFY_IDENTITY",
            }
        return {}

settings = Settings()
if settings.DB_HOST == "mysql" and not _running_in_docker():
    settings.DB_HOST = "127.0.0.1"
