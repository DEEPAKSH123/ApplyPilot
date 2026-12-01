"""ApplyPilot configuration: paths, platform detection, directories."""

import os
import platform
import shutil
from pathlib import Path

def _resolve_app_dir() -> Path:
    env_dir = os.environ.get("APPLYPILOT_DIR")
    if env_dir:
        return Path(env_dir)
    d_dir = Path(r"D:\ApplyPilot_Workspace\data")
    if d_dir.exists():
        return d_dir
    return Path.home() / ".applypilot"

# App data directory — all user-specific files live here
APP_DIR = _resolve_app_dir()

# Core paths
DB_PATH = APP_DIR / "applypilot.db"
PROFILE_PATH = APP_DIR / "profile.json"
RESUME_PATH = APP_DIR / "resume.txt"
RESUME_PDF_PATH = APP_DIR / "resume.pdf"
SEARCH_CONFIG_PATH = APP_DIR / "searches.yaml"
ENV_PATH = APP_DIR / ".env"

# Generated output
TAILORED_DIR = APP_DIR / "tailored_resumes"
COVER_LETTER_DIR = APP_DIR / "cover_letters"
LOG_DIR = APP_DIR / "logs"

# Chrome worker isolation
CHROME_WORKER_DIR = APP_DIR / "chrome-workers"
APPLY_WORKER_DIR = APP_DIR / "apply-workers"

# Isolated Playwright profile and browser lock
PLAYWRIGHT_PROFILE_DIR = Path.home() / ".applypilot" / "playwright_profile"
BROWSER_LOCK_FILE = Path.home() / ".applypilot" / "browser.lock"
LINKEDIN_COOLDOWN_FILE = Path.home() / ".applypilot" / "linkedin_cooldown.json"
LINKEDIN_COOKIES_FILE = Path.home() / ".applypilot" / "linkedin_cookies.json"
APPLYPILOT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
DEFAULT_DESKTOP_USER_AGENT = APPLYPILOT_USER_AGENT
DEFAULT_STEALTH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--force-dark-mode",
    "--no-first-run",
    "--no-default-browser-check",
]

# Package-shipped config (YAML registries)
PACKAGE_DIR = Path(__file__).parent
CONFIG_DIR = PACKAGE_DIR / "config"


def get_chrome_path() -> str:
    """Auto-detect Chrome/Chromium executable path, cross-platform.

    Override with CHROME_PATH environment variable.
    """
    env_path = os.environ.get("CHROME_PATH")
    if env_path and Path(env_path).exists():
        return env_path

    system = platform.system()

    if system == "Windows":
        candidates = [
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        ]
    elif system == "Darwin":
        candidates = [
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
        ]
    else:  # Linux
        candidates = []
        for name in ("google-chrome", "google-chrome-stable", "chromium-browser", "chromium"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))

    for c in candidates:
        if c and c.exists():
            return str(c)

    # Fall back to PATH search
    for name in ("google-chrome", "google-chrome-stable", "chromium-browser", "chromium", "chrome"):
        found = shutil.which(name)
        if found:
            return found

    raise FileNotFoundError(
        "Chrome/Chromium not found. Install Chrome or set CHROME_PATH environment variable."
    )


def get_chrome_user_data() -> Path:
    """Default Chrome directory (legacy reference, not used for automation)."""
    system = platform.system()
    if system == "Windows":
        return Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "ChromeProfile"
    elif system == "Darwin":
        return Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
    else:
        return Path.home() / ".config" / "google-chrome"


def ensure_dirs():
    """Create all required directories."""
    for d in [APP_DIR, TAILORED_DIR, COVER_LETTER_DIR, LOG_DIR, CHROME_WORKER_DIR, APPLY_WORKER_DIR]:
        d.mkdir(parents=True, exist_ok=True)


def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge override dict into base dict."""
    merged = dict(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = val
    return merged


def load_profile(track_id: str | None = None) -> dict:
    """Load user profile from ~/.applypilot/profile.json, optionally merged with a track override."""
    import json
    if not PROFILE_PATH.exists():
        raise FileNotFoundError(
            f"Profile not found at {PROFILE_PATH}. Run `applypilot init` first."
        )
    base = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
    if track_id:
        override_path = APP_DIR / "profiles" / f"{track_id}.json"
        if override_path.exists():
            override = json.loads(override_path.read_text(encoding="utf-8"))
            return _deep_merge(base, override)
    return base


def get_resume_paths(track_id: str | None = None) -> tuple[Path, Path]:
    """Return (tex_path, pdf_path) for the given track, falling back to default resume."""
    default_tex = APP_DIR / "resume.tex"
    default_pdf = RESUME_PDF_PATH
    if not track_id:
        return default_tex, default_pdf
    profile = load_profile(track_id)
    tex_raw = profile.get("resume_tex_path")
    pdf_raw = profile.get("resume_pdf_path")
    tex_path = Path(tex_raw) if tex_raw else default_tex
    pdf_path = Path(pdf_raw) if pdf_raw else default_pdf
    if not tex_path.exists():
        tex_path = default_tex
    if not pdf_path.exists():
        pdf_path = default_pdf
    return tex_path, pdf_path


def load_search_config() -> dict:
    """Load search configuration from ~/.applypilot/searches.yaml."""
    import yaml
    if not SEARCH_CONFIG_PATH.exists():
        # Fall back to package-shipped example
        example = CONFIG_DIR / "searches.example.yaml"
        if example.exists():
            return yaml.safe_load(example.read_text(encoding="utf-8"))
        return {}
    return yaml.safe_load(SEARCH_CONFIG_PATH.read_text(encoding="utf-8"))


def load_sites_config() -> dict:
    """Load sites.yaml configuration (sites list, manual_ats, blocked, etc.)."""
    import yaml
    path = CONFIG_DIR / "sites.yaml"
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def is_manual_ats(url: str | None) -> bool:
    """Check if a URL routes through an ATS that requires manual application."""
    if not url:
        return False
    sites_cfg = load_sites_config()
    domains = sites_cfg.get("manual_ats", [])
    url_lower = url.lower()
    return any(domain in url_lower for domain in domains)


def load_blocked_sites() -> tuple[set[str], list[str]]:
    """Load blocked sites and URL patterns from sites.yaml.

    Returns:
        (blocked_site_names, blocked_url_patterns)
    """
    cfg = load_sites_config()
    blocked = cfg.get("blocked", {})
    sites = set(blocked.get("sites", []))
    patterns = blocked.get("url_patterns", [])
    return sites, patterns


def load_blocked_sso() -> list[str]:
    """Load blocked SSO domains from sites.yaml."""
    cfg = load_sites_config()
    return cfg.get("blocked_sso", [])


def load_base_urls() -> dict[str, str | None]:
    """Load site base URLs for URL resolution from sites.yaml."""
    cfg = load_sites_config()
    return cfg.get("base_urls", {})


# ---------------------------------------------------------------------------
# Default values — referenced across modules instead of magic numbers
# ---------------------------------------------------------------------------

DEFAULTS = {
    "min_score": 7,
    "max_apply_attempts": 3,
    "max_tailor_attempts": 5,
    "poll_interval": 60,
    "apply_timeout": 300,
    "viewport": "1280x900",
}

# ---------------------------------------------------------------------------
# Tier-1 & Email Configuration (Referral Tracking & Two-Email Guardrail)
# ---------------------------------------------------------------------------

DEFAULT_PRIMARY_EMAIL = "deepakshkarkala@gmail.com"
DEFAULT_SECONDARY_EMAIL = "deepaksh.apply@gmail.com"

def get_primary_email() -> str:
    load_env()
    return os.environ.get("PRIMARY_EMAIL", "").strip() or DEFAULT_PRIMARY_EMAIL

def get_secondary_email() -> str:
    load_env()
    return os.environ.get("SECONDARY_EMAIL", "").strip() or DEFAULT_SECONDARY_EMAIL

def get_referral_hold_hours() -> int:
    load_env()
    try:
        return int(os.environ.get("REFERRAL_HOLD_HOURS", 48))
    except (ValueError, TypeError):
        return 48

def load_employers_config() -> dict:
    """Load employers.yaml configuration."""
    import yaml
    path = CONFIG_DIR / "employers.yaml"
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}

def get_tier_1_companies() -> list[str]:
    """Load Tier-1 companies list from employers.yaml."""
    cfg = load_employers_config()
    return cfg.get("tier_1", [])

def is_tier_1_employer(company: str) -> bool:
    """Case-insensitive substring/exact match against tier_1_companies."""
    if not company:
        return False
    tier1_list = get_tier_1_companies()
    clean_target = company.strip().lower()
    for t in tier1_list:
        clean_t = t.strip().lower()
        if clean_t and (clean_t == clean_target or clean_t in clean_target or clean_target in clean_t):
            return True
    return False


def load_env():
    """Load environment variables from ~/.applypilot/.env if it exists."""
    from dotenv import load_dotenv
    if ENV_PATH.exists():
        load_dotenv(ENV_PATH)
    # Also try CWD .env as fallback
    load_dotenv()


# ---------------------------------------------------------------------------
# Tier system — feature gating by installed dependencies
# ---------------------------------------------------------------------------

TIER_LABELS = {
    1: "Discovery",
    2: "AI Scoring & Tailoring",
    3: "Full Auto-Apply",
}

TIER_COMMANDS: dict[int, list[str]] = {
    1: ["init", "run discover", "run enrich", "status", "dashboard"],
    2: ["run score", "run tailor", "run cover", "run pdf", "run"],
    3: ["apply"],
}


def get_tier() -> int:
    """Detect the current tier based on available dependencies.

    Tier 1 (Discovery):            Python + pip
    Tier 2 (AI Scoring & Tailoring): + LLM API key
    Tier 3 (Full Auto-Apply):       + Claude Code CLI + Chrome
    """
    load_env()

    has_llm = any(os.environ.get(k) for k in ("GEMINI_API_KEY", "OPENAI_API_KEY", "LLM_URL"))
    if not has_llm:
        return 1

    has_claude = shutil.which("claude") is not None
    try:
        get_chrome_path()
        has_chrome = True
    except FileNotFoundError:
        has_chrome = False

    if has_claude and has_chrome:
        return 3

    return 2


def check_tier(required: int, feature: str) -> None:
    """Raise SystemExit with a clear message if the current tier is too low.

    Args:
        required: Minimum tier needed (1, 2, or 3).
        feature: Human-readable description of the feature being gated.
    """
    current = get_tier()
    if current >= required:
        return

    from rich.console import Console
    _console = Console(stderr=True)

    missing: list[str] = []
    if required >= 2 and not any(os.environ.get(k) for k in ("GEMINI_API_KEY", "OPENAI_API_KEY", "LLM_URL")):
        missing.append("LLM API key — run [bold]applypilot init[/bold] or set GEMINI_API_KEY")
    if required >= 3:
        if not shutil.which("claude"):
            missing.append("Claude Code CLI — install from [bold]https://claude.ai/code[/bold]")
        try:
            get_chrome_path()
        except FileNotFoundError:
            missing.append("Chrome/Chromium — install or set CHROME_PATH")

    _console.print(
        f"\n[red]'{feature}' requires {TIER_LABELS.get(required, f'Tier {required}')} (Tier {required}).[/red]\n"
        f"Current tier: {TIER_LABELS.get(current, f'Tier {current}')} (Tier {current})."
    )
    if missing:
        _console.print("\n[yellow]Missing:[/yellow]")
        for m in missing:
            _console.print(f"  - {m}")
    _console.print()
    raise SystemExit(1)
