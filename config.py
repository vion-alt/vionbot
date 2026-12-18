import os

# ---- Credentials: environment variables first, then local_secrets.py (never commit that file) ----
try:
    import local_secrets as _s
except ImportError:
    _s = None


def _secret(name, default=""):
    return os.getenv(name) or str(getattr(_s, name, default) or default)


OWNER_ID = int(_secret("OWNER_ID", "0"))
BOT_TOKEN = _secret("BOT_TOKEN")
# Log bot: a second bot that posts events/errors to the owner and to users with /access
LOG_BOT_TOKEN = _secret("LOG_BOT_TOKEN")
# Session bot: a third bot that sends each user their own saved Instagram session IDs (create it in BotFather)
SESSION_BOT_TOKEN = _secret("SESSION_BOT_TOKEN")
if not BOT_TOKEN or not OWNER_ID:
    raise SystemExit("Set BOT_TOKEN and OWNER_ID (environment variables, or in local_secrets.py).")

# Language of !tts voice notes (gTTS code: en, hi, es, ...)
TTS_LANG = os.getenv("TTS_LANG", "en")

# !song: longest song allowed (seconds) and an optional proxy for the download (YouTube often blocks server IPs)
SONG_MAX_SECONDS = int(os.getenv("SONG_MAX_SECONDS", "600"))
SONG_PROXY = os.getenv("SONG_PROXY", "").strip()
# Optional cookies.txt (Netscape format, exported from a logged-in browser): fixes YouTube "confirm you're not a bot"
SONG_COOKIES = os.getenv("SONG_COOKIES", os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt"))

# !ai: free AIs first (Gemini, Groq, OpenRouter), paid Claude last; set at least one key (see ai.py)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "meta-llama/llama-3.3-70b-instruct:free")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
AI_MODEL = os.getenv("AI_MODEL", "claude-sonnet-5-5")        # the Claude model, used only if ANTHROPIC_API_KEY is set
AI_MAX_TOKENS = int(os.getenv("AI_MAX_TOKENS", "700"))
AI_TIMEOUT = 60

# ---- Behaviour ----
AUTODELETE_SECS = 5      # command answers are deleted after this many seconds (not !menu / !ping / !status)
DEFAULT_DELAY = 0.05     # seconds between replies
MIN_DELAY = 0.0
WORKER_GAP = 0.015       # seconds between one worker's start and the next
ACCOUNT_GAP = 0.015      # seconds between hosted accounts when several run the same task / reply to the same message
SEND_WORKERS = 10        # parallel senders for !swipe / !attack (higher = faster, riskier)

# ---- !unfollow / /unfollow: slowly unfollow everyone an account follows ----
UNFOLLOW_PER_HOUR = int(os.getenv("UNFOLLOW_PER_HOUR", "250"))   # target speed (200-300 is the range asked for)
UNFOLLOW_LIMIT_PAUSE = 1800     # seconds to rest when Instagram limits the account, then it carries on

# ---- Polling and limits (no auto-sleep: the bot slows down instead of stopping) ----
# One inbox request per gap for the whole account, however many pollers run (see Engine._poll_wait).
# Hot = something is running or a message arrived in the last POLL_HOT_SECS. Faster than this gets DMs blocked.
POLL_GAP_HOT = float(os.getenv("POLL_GAP_HOT", "1.0"))     # seconds between inbox requests while active (5 per second)
POLL_GAP_IDLE = float(os.getenv("POLL_GAP_IDLE", "3.0"))   # seconds between inbox requests while quiet
POLL_HOT_SECS = 60
POLL_LANES = 1           # pollers per account; they only hide the request time, the gap above caps the rate
# Realtime (push) mode, see realtime.py: Instagram tells us about new DMs, so the inbox is only checked when pushed
# and once in a while as a safety net. Falls back to the polling above by itself if pushes do not arrive.
REALTIME = os.getenv("REALTIME", "1") != "0"
RT_GAP_IDLE = float(os.getenv("RT_GAP_IDLE", "0"))     # 0 = no inbox polling at all while pushes are live (> 0: safety-net check every N s)
RT_GAP_HOT = float(os.getenv("RT_GAP_HOT", "3"))       # safety-net check while active
RT_MIN_GAP = float(os.getenv("RT_MIN_GAP", "0.25"))    # fastest reaction to a push (at most 4 inbox requests a second)
MAX_BACKOFF = 15.0       # longest pause between inbox checks while Instagram is limiting
SEND_RETRIES = 4         # tries per message, spread over both surfaces, before giving up on that message

# ---- Surface failover ----
# Instagram meters the Android app surface and the web surface separately, so a DM block on one
# usually leaves the other working. On a block the bot switches surface instead of sleeping.
WEB_SURFACE = False     # never switch away from the main (app) connection
WEB_APP_ID = "936619743392459"
WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
IOS_SURFACE = False      # third fallback: talk as the iPhone app when the web surface is blocked too
IOS_APP_ID = "124024574287414"
IOS_UA = ("Instagram 330.0.0.38.88 (iPhone15,2; iOS 17_5; en_US; en-US; scale=3.00; 1179x2556; 593426788) "
          "AppleWebKit/420+")
WEB_PROBE_SECS = 30      # try the app surface again this often while running on the web surface

# ---- Proxies (optional: leave proxies.txt absent to run from the host IP) ----
PROXY_FILE = os.getenv("PROXY_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "proxies.txt"))

# ---- Account creation (/create, !create) ----
SIGNUP_PASSWORD_LEN = 14     # length of a generated password
SIGNUP_CODE_TIMEOUT = 300    # seconds to wait for the email code before giving up
# Proxy used ONLY while creating an account (everything else keeps using the server IP). Residential/mobile works best.
SIGNUP_PROXY = os.getenv("SIGNUP_PROXY", "").strip()
SIGNUP_ATTEMPTS = 10         # how often the library re-asks for the code
SIGNUP_WAIT_SECONDS = 2      # pause between those re-asks

# Where state/session live. On visihost/Railway/Docker point this at a persistent volume.
DATA_DIR = os.getenv("DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
os.makedirs(DATA_DIR, exist_ok=True)
STATE_FILE = os.path.join(DATA_DIR, "state.json")
ACCOUNTS_DIR = os.path.join(DATA_DIR, "accounts")
os.makedirs(ACCOUNTS_DIR, exist_ok=True)

# Shown to users whose timed access expired, so they know who to ask. Without it the bot looks the owner up itself.
OWNER_USERNAME = os.getenv("OWNER_USERNAME", "iclvion")