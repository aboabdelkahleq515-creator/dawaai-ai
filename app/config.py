"""
Configuration module for Dawaa'i AI backend.
Loads and manages environment variables, database paths, and third-party API configurations.
"""
import os
from pydantic import BaseModel
from dotenv import load_dotenv

load_dotenv()

def resolve_database_path() -> str:
    """
    Intelligently resolves the active database path.
    On Vercel and serverless environments where /var/task is read-only,
    writable database storage is routed to /tmp/dawaai.db.
    """
    # 1. Serverless environment detection (Vercel / AWS Lambda)
    if os.getenv("VERCEL") == "1" or os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
        import tempfile
        tmp_dir = "/tmp" if os.path.exists("/tmp") else tempfile.gettempdir()
        return os.path.join(tmp_dir, "dawaai.db")

    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    env_path = os.getenv("DATABASE_PATH")
    
    if env_path:
        full_env_path = os.path.abspath(os.path.join(base_dir, env_path)) if not os.path.isabs(env_path) else env_path
        if os.path.exists(full_env_path) and os.path.getsize(full_env_path) > 1024:
            return full_env_path

    # Primary candidate: dawaai.db
    dawaai_path = os.path.join(base_dir, "dawaai.db")
    if os.path.exists(dawaai_path) and os.path.getsize(dawaai_path) > 1024:
        return dawaai_path

    # Secondary candidate: medicines.db
    medicines_path = os.path.join(base_dir, "medicines.db")
    if os.path.exists(medicines_path) and os.path.getsize(medicines_path) > 1024:
        return medicines_path

    # Backups fallback
    for b_name in ["dawaai.backup_20261103_121447.db", "medicines.backup.db", "dawaai.backup.db"]:
        b_path = os.path.join(base_dir, b_name)
        if os.path.exists(b_path) and os.path.getsize(b_path) > 1024:
            return b_path

    # Check if local directory is writable; if not (e.g. read-only container), fall back to /tmp
    try:
        test_probe = os.path.join(base_dir, ".probe_write")
        with open(test_probe, "w") as f:
            f.write("1")
        os.remove(test_probe)
    except (OSError, PermissionError):
        return "/tmp/dawaai.db"

    return dawaai_path

class Settings(BaseModel):
    PROJECT_NAME: str = "Dawaa'i AI"
    ARABIC_NAME: str = "دوائي"
    VERSION: str = "1.0.0"
    API_PREFIX: str = "/api"
    
    # Security & JWT
    JWT_SECRET: str = os.getenv("JWT_SECRET", "dawaai-super-secret-jwt-key-2026-production-teal")
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7 days
    APP_BASE_URL: str = os.getenv("APP_BASE_URL", "")

    # Google OAuth
    GOOGLE_CLIENT_ID: str = os.getenv("GOOGLE_CLIENT_ID", "")
    GOOGLE_CLIENT_SECRET: str = os.getenv("GOOGLE_CLIENT_SECRET", "")
    GOOGLE_REDIRECT_URI: str = os.getenv("GOOGLE_REDIRECT_URI", "")

    # SMTP / Transactional Email Delivery
    SMTP_HOST: str = os.getenv("SMTP_HOST", "")
    SMTP_PORT: int = int(os.getenv("SMTP_PORT") or "587")
    SMTP_USERNAME: str = os.getenv("SMTP_USERNAME", os.getenv("SMTP_USER", ""))
    SMTP_PASSWORD: str = os.getenv("SMTP_PASSWORD", "")
    EMAIL_FROM: str = os.getenv("EMAIL_FROM", os.getenv("SMTP_FROM", ""))
    RESEND_API_KEY: str = os.getenv("RESEND_API_KEY", "")

    # Persistent External Auth Database (PostgreSQL URL for Vercel serverless)
    AUTH_DATABASE_URL: str = os.getenv(
        "AUTH_DATABASE_URL",
        os.getenv("POSTGRES_URL", "")
    )
    
    # Gemini AI API Configuration
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")
    GEMINI_MODEL_TEXT: str = os.getenv("GEMINI_MODEL_TEXT", "gemini-3.5-flash-lite")
    GEMINI_MODEL_VISION: str = os.getenv("GEMINI_MODEL_VISION", "gemini-3.5-flash-lite")
    AI_TIMEOUT_SECONDS: float = float(os.getenv("AI_TIMEOUT_SECONDS", "10.0"))
    
    # Database
    DATABASE_PATH: str = resolve_database_path()
    
    # Environment
    ENVIRONMENT: str = os.getenv("ENVIRONMENT", "development")

settings = Settings()
