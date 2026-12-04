"""Central configuration: paths, environment variables, Flask config."""
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BASE_DIR, ".env"))
except ImportError:
    pass

# download directory used by all operations; always placed next to this file
DOWNLOADS_DIR = os.path.join(BASE_DIR, "downloads")
# fonts directory: drop .ttf/.otf files here and the editor will expose them
FONTS_DIR = os.path.join(BASE_DIR, "fonts")
TEMPLATE_ASSETS_DIR = os.path.join(BASE_DIR, "template_assets")

CACHE_DB = os.path.join(BASE_DIR, "cache.db")
TEMPLATES_DB = os.path.join(BASE_DIR, "templates.db")
JOBS_DB = os.path.join(BASE_DIR, "jobs.db")
JOBS_FILE = os.path.join(BASE_DIR, "jobs.json")

MAX_CONCURRENT_JOBS = max(1, int(os.getenv("MAX_CONCURRENT_JOBS", "2")))

SECRET_KEY = os.getenv("SECRET_KEY", "")
ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASS", "")

# Token for the REST API (/api/v1). If empty the API answers 503.
API_TOKEN = os.getenv("API_TOKEN", "")

for _d in (DOWNLOADS_DIR, FONTS_DIR, TEMPLATE_ASSETS_DIR):
    os.makedirs(_d, exist_ok=True)


def validate_security_config():
    """Raise RuntimeError if SECRET_KEY or ADMIN_PASS are unset or SECRET_KEY is 'dev_key'."""
    weak_secret = not SECRET_KEY or SECRET_KEY == "dev_key"
    missing_pass = not ADMIN_PASS
    if weak_secret or missing_pass:
        missing = []
        if weak_secret:
            missing.append("SECRET_KEY (must be set and not 'dev_key')")
        if missing_pass:
            missing.append("ADMIN_PASS (must be set)")
        raise RuntimeError(
            "Refusing to start with unset credentials: "
            + ", ".join(missing)
            + ". Set them in the environment or a .env file."
        )
    if ADMIN_PASS == "password":
        print("WARNING: ADMIN_PASS is set to 'password'. Consider using a stronger password.")


class Config:
    SCHEDULER_API_ENABLED = True
    SCHEDULER_TIMEZONE = "Europe/Bucharest"
    SCHEDULER_EXECUTORS = {'default': {'type': 'threadpool', 'max_workers': 5}}
    SCHEDULER_JOB_DEFAULTS = {'coalesce': False, 'max_instances': 3}
