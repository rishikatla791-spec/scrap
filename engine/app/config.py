import os
from dataclasses import dataclass, field


def _int(name: str, default: int) -> int:
    return int(os.getenv(name, default))


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    sqlite_path: str = os.getenv("SQLITE_PATH", "data/scrape.db")
    engine_api_key: str = os.getenv("ENGINE_API_KEY", "")
    worker_name: str = os.getenv("WORKER_NAME", "engine-1")

    # throughput
    max_inflight: int = _int("MAX_INFLIGHT", 400)          # jobs accepted but not finished
    http_concurrency: int = _int("HTTP_CONCURRENCY", 64)   # simultaneous plain HTTP fetches
    browser_pages: int = _int("BROWSER_PAGES", 4)          # simultaneous browser tabs
    browser_enabled: bool = _bool("BROWSER_ENABLED", True)
    max_markdown_chars: int = _int("MAX_MARKDOWN_CHARS", 400_000)

    # Autopilot: the engine claims its own jobs (same claim_jobs + flags), so n8n Cloud
    # execution quota isn't spent on dispatch ticks. n8n still runs brain/extract/ingest.
    autopilot: bool = _bool("AUTOPILOT", False)
    autopilot_interval_s: int = _int("AUTOPILOT_INTERVAL_S", 20)

    # optional outbound proxy (rotating residential/datacenter gateway URL)
    proxy_url: str | None = os.getenv("PROXY_URL") or None

    # LinkedIn data providers
    linkedin_provider: str = os.getenv("LINKEDIN_PROVIDER", "brightdata")  # brightdata | apify
    brightdata_token: str = os.getenv("BRIGHTDATA_API_TOKEN", "")
    brightdata_base_url: str = os.getenv("BRIGHTDATA_BASE_URL", "https://api.brightdata.com/datasets/v3")
    apify_base_url: str = os.getenv("APIFY_BASE_URL", "https://api.apify.com/v2")
    # cap on records per discovery input (keyword job search, posts of a profile); providers bill per record
    discovery_limit: int = _int("LINKEDIN_DISCOVERY_LIMIT", 100)
    # Verify these in your Bright Data control panel -> Web Scraper API -> LinkedIn
    brightdata_datasets: dict = field(default_factory=lambda: {
        "linkedin_profile": os.getenv("BRIGHTDATA_DATASET_PROFILE", "gd_l1viktl72bvl7bjuj0"),
        "linkedin_company": os.getenv("BRIGHTDATA_DATASET_COMPANY", "gd_l1vikfnt1wgvvqz95w"),
        "linkedin_jobs": os.getenv("BRIGHTDATA_DATASET_JOBS", "gd_lpfll7v5hcqtkxl6l"),
        "linkedin_posts": os.getenv("BRIGHTDATA_DATASET_POSTS", "gd_lyy3tktm25m4avu764"),
        # ids from Bright Data's /datasets/list for this account
        "x_profile": os.getenv("BRIGHTDATA_DATASET_X_PROFILES", "gd_lwxmeb2u1cniijd7t4"),
        "x_posts": os.getenv("BRIGHTDATA_DATASET_X_POSTS", "gd_lwxkxvnf1cynvib9co"),
        "reddit_posts": os.getenv("BRIGHTDATA_DATASET_REDDIT_POSTS", "gd_lvz8ah06191smkebj4"),
        "reddit_comments": os.getenv("BRIGHTDATA_DATASET_REDDIT_COMMENTS", "gd_lvzdpsdlw09j6t702"),
    })
    apify_token: str = os.getenv("APIFY_TOKEN", "")
    # Actor ids such as "username~actor-name"; pick the actors you trust in the Apify Store
    apify_actors: dict = field(default_factory=lambda: {
        "linkedin_profile": os.getenv("APIFY_ACTOR_PROFILE", ""),
        "linkedin_company": os.getenv("APIFY_ACTOR_COMPANY", ""),
        "linkedin_jobs": os.getenv("APIFY_ACTOR_JOBS", ""),
        "linkedin_posts": os.getenv("APIFY_ACTOR_POSTS", ""),
    })
    # Name of the list field each actor expects its URLs in (actors differ)
    apify_url_field: str = os.getenv("APIFY_URL_FIELD", "urls")
    provider_chunk: int = _int("PROVIDER_CHUNK", 500)


settings = Settings()
