"""Configuration loaded from environment / .env file."""
import os
import sys
from pathlib import Path

from .dotenv import parse_dotenv
from .quality import runtime_quality_preset

PROJECT_ROOT = Path(os.environ.get("HOOKY_PROJECT_ROOT") or Path(__file__).resolve().parent.parent)
ENV_FILE = PROJECT_ROOT / ".env"

DOTENV_KEYS: set[str] = set()


def _load_dotenv() -> None:
    if os.environ.get("HOOKY_SETTINGS_SNAPSHOT") == "1" or not ENV_FILE.exists():
        return
    try:
        values = parse_dotenv(ENV_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        # Keep setup, doctor, and Studio usable so they can report the problem.
        print(f"[hooky] {ENV_FILE} was not loaded: {exc} "
              "Fix that line by hand or delete the file, then run `hooky setup`.",
              file=sys.stderr)
        return
    for key, value in values.items():
        if key not in os.environ:
            os.environ[key] = value
            DOTENV_KEYS.add(key)


_load_dotenv()


def _env_int(key: str, default: int) -> int:
    try:
        return int(os.environ.get(key, default))
    except ValueError:
        return int(default)


def _env_float(key: str, default: float) -> float:
    try:
        return float(os.environ.get(key, default))
    except ValueError:
        return float(default)

# --- Gemini ---------------------------------------------------------------
# NOTE on free-tier limits: Google no longer publishes fixed RPM/RPD tables —
# live numbers are per project and visible in AI Studio. Quotas reset at
# midnight Pacific time. What IS stable: limits are PER MODEL, so rotation
# below gives each model its own fresh bucket.
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "").strip() or "gemini-3.8-flash"

# Runtime model rotation: free-tier limits are PER MODEL, so when the primary
# model hits 429/quota (or 503 overload) mid-run, gemini.py switches to the
# next model here and continues (sticky for the rest of the run). Models
# retired by Google (404) are skipped automatically.
#
# Default chain verified live against the API:
#   gemini-3.8-flash      primary — newest Flash; free tier, busiest at peaks
#   gemini-3.1-flash-lite working, lite tier (roomiest limits)
#   gemini-flash-latest   alias -> newest Flash; tracks future releases
# (gemini-2.0-flash and gemini-2.5-flash were retired by Google — do not put them back.)
# Empty = no rotation.
GEMINI_FALLBACK_MODELS = [
    m.strip() for m in os.environ.get(
        "GEMINI_MODEL_FALLBACKS",
        "gemini-3.1-flash-lite,gemini-flash-latest").split(",")
    if m.strip() and m.strip().lower() != GEMINI_MODEL.lower()
]
try:
    GEMINI_MIN_INTERVAL = max(0.0, float(os.environ.get("GEMINI_MIN_INTERVAL_SECONDS", "20")))
except ValueError:
    GEMINI_MIN_INTERVAL = 20.0
try:
    GEMINI_SELECTION_CHUNK_CHARS = max(
        4000, int(os.environ.get("GEMINI_SELECTION_CHUNK_CHARS", "18000")))
except ValueError:
    GEMINI_SELECTION_CHUNK_CHARS = 18000

# --- Local analysis budget --------------------------------------------------
# Visual fallback analysis is intentionally sparse. Keeping this bounded makes
# a retry cheap on small machines while still giving Gemini useful coverage.
try:
    ANALYSIS_MAX_FRAMES = max(4, min(32, int(
        os.environ.get("ANALYSIS_MAX_FRAMES", "12"))))
except ValueError:
    ANALYSIS_MAX_FRAMES = 12

# --- Instagram ------------------------------------------------------------
IG_USERNAME = os.environ.get("IG_USERNAME", "")
IG_PASSWORD = os.environ.get("IG_PASSWORD", "")
IG_2FA_CODE = os.environ.get("IG_2FA_CODE", "")

# --- Output ---------------------------------------------------------------
def _resolve_path(raw: str, default: Path) -> Path:
    val = raw.strip()
    if not val:
        return default
    p = Path(val)
    return p if p.is_absolute() else (PROJECT_ROOT / p)

OUTPUT_DIR = _resolve_path(os.environ.get("OUTPUT_DIR", ""), PROJECT_ROOT / "output")
SESSION_FILE = _resolve_path(
    os.environ.get("IG_SESSION_FILE", ""), PROJECT_ROOT / ".ig_session")
LINKS_FILE = _resolve_path(os.environ.get("LINKS_FILE", ""), PROJECT_ROOT / "links.txt")
CHANNELS_FILE = _resolve_path(os.environ.get("CHANNELS_FILE", ""), PROJECT_ROOT / "channels.txt")
CHANNEL_BACKLOG_MAX = _env_int("CHANNEL_BACKLOG_MAX", 20)
CHANNEL_SCAN_MAX = _env_int("CHANNEL_SCAN_MAX", 0)

# --- Reels constraints (Instagram limits) ---------------------------------
REELS_MAX_DURATION = 90          # seconds
CLIP_WIDTH = 1080
CLIP_HEIGHT = 1920
TARGET_FPS = 30

# --- Source quality (adaptive) ----------------------------------------------
# Clips are ALWAYS rendered at 1080x1920. These caps control the quality of
# the downloaded master before the vertical crop. A landscape 1080p source
# only contributes about 608 horizontal pixels to a 9:16 crop, so the default
# highest profile keeps more source detail: 1440p for long videos and up to
# 2160p for short ones. Set SOURCE_MAX_HEIGHT to pin one cap for everything.
_QUALITY_PRESET = runtime_quality_preset(
    os.environ.get("QUALITY", "").strip().lower() or "highest")
SOURCE_LONG_THRESHOLD_MINUTES = _env_float("SOURCE_LONG_THRESHOLD_MINUTES", 10)
SOURCE_MAX_HEIGHT_LONG = _env_int("SOURCE_MAX_HEIGHT_LONG", _QUALITY_PRESET.source_max_height_long)
SOURCE_MAX_HEIGHT_SHORT = _env_int("SOURCE_MAX_HEIGHT_SHORT", _QUALITY_PRESET.source_max_height_short)
if os.environ.get("SOURCE_MAX_HEIGHT", "").strip():
    # An unparseable pin is ignored, leaving the per-length caps above.
    SOURCE_MAX_HEIGHT_LONG = _env_int("SOURCE_MAX_HEIGHT", SOURCE_MAX_HEIGHT_LONG)
    SOURCE_MAX_HEIGHT_SHORT = _env_int("SOURCE_MAX_HEIGHT", SOURCE_MAX_HEIGHT_SHORT)
SOURCE_LONG_SECONDS = SOURCE_LONG_THRESHOLD_MINUTES * 60.0

# --- Posting window ----------------------------------------------------------
# Only post between these local hours. Default 17-0 = 5pm-midnight IST: every
# India-audience study puts the peak at 6-10pm, 7-9pm sharpest. Overnight
# ranges wrap ("22-2"). Empty string = post any time.
POST_HOURS = os.environ.get("POST_HOURS", "17-0")

# --- Instagram posting queue (links.txt -> scheduled posting) -------------
def _env_minutes(key: str, default_minutes: float) -> float:
    try:
        return float(os.environ.get(key, default_minutes)) * 60
    except ValueError:
        return default_minutes * 60


QUEUE_MIN_GAP = _env_minutes("QUEUE_MIN_GAP_MINUTES", 60)    # min seconds between posts
QUEUE_MAX_GAP = _env_minutes("QUEUE_MAX_GAP_MINUTES", 120)   # upper bound (randomized)
QUEUE_MAX_ATTEMPTS = _env_int("QUEUE_MAX_ATTEMPTS", 3)


def _env_bool(key: str, default: bool) -> bool:
    value = os.environ.get(key)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


# --- Lean output and cleanup -------------------------------------------------
# Source captions are used whenever available; Whisper remains the fallback
# for sources without a usable timestamped caption track.
SUBTITLE_SOURCE = os.environ.get("SUBTITLE_SOURCE", "auto").strip().lower() or "auto"
SUB_STYLE = os.environ.get("SUB_STYLE", "hormozi").strip().lower() or "hormozi"
SUB_LANG = os.environ.get("SUB_LANG", "").strip() or None
MAKE_COVERS = _env_bool("MAKE_COVERS", False)
AUDIO_NORMALIZATION = _env_bool("AUDIO_NORMALIZATION", True)
AUTO_CLIP_MODE = os.environ.get("AUTO_CLIP_MODE", "content").strip().lower() or "content"

# Off by default; when enabled, only confirmed media files are removed.
# Queue history and manifests are always kept.
DELETE_SOURCE_AFTER_CLIP = _env_bool("DELETE_SOURCE_AFTER_CLIP", False)
DELETE_POSTED_CLIPS = _env_bool("DELETE_POSTED_CLIPS", False)

