import copy, itertools, json, random, os, re, shutil, threading, time, traceback
from datetime import datetime, timezone

from igcompat import Client
from instagrapi.exceptions import (TwoFactorRequired, LoginRequired, ClientForbiddenError, ClientThrottledError,
                                   RateLimitError, PleaseWaitFewMinutes, FeedbackRequired, ClientNotFoundError)
from instagrapi.types import DirectMessage

import config
import logs
import proxies
import signup
import beef
import ai
import realtime
import song
import tts
from menu import IG_MENU, SEP
from webapi import WebClient, IosClient, BLOCK, extract_direct_thread, ACTION_DESC


class State:
    """Persistent settings (delay, attack texts, admins)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.data = {"delay": config.DEFAULT_DELAY, "attacks": [], "tg_admins": [], "ig_admins": [], "tg_access": [], "chat_delays": {}, "deep_cool": [], "workers": config.SEND_WORKERS}
        if os.path.exists(config.STATE_FILE):
            try:
                self.data.update(json.load(open(config.STATE_FILE)))
            except Exception as ex:
                # never silently start empty (that would wipe every /access grant): keep the broken file
                print(f"WARNING: could not read {config.STATE_FILE}: {ex}")
                try:
                    shutil.copy(config.STATE_FILE, config.STATE_FILE + ".broken")
                except Exception:
                    pass

    def save(self):
        with self.lock:
            tmp = config.STATE_FILE + ".tmp"
            with open(tmp, "w") as f:           # write then rename, so a kill mid-write can't corrupt it
                json.dump(self.data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, config.STATE_FILE)

    def __getitem__(self, k):
        return self.data[k]

    def __setitem__(self, k, v):
        self.data[k] = v
        self.save()

    def set_delay(self, val):
        try:
            d = float(val)
            if d < config.MIN_DELAY:
                raise ValueError
        except ValueError:
            return "usage: setdelay <seconds> e.g. 0.1"
        self["delay"] = d
        return f"delay set to {d}s"

    def set_admin(self, key, user, add):
        u = norm(user)
        if add and (not u or u == "username"):
            return "give a real username, e.g. !add @someone"
        lst = [a for a in self.data.get(key, []) if norm(a) != u]
        if add:
            lst.append(u)
        self[key] = lst
        return f"@{u} is {'now' if add else 'no longer'} an admin"


def norm(u):
    return (u or "").strip().lstrip("@").lower()


ALL_ENGINES = []              # every live hosted account (used by !join)
HOSTED_PKS = set()             # Instagram ids of every account this bot hosts (any user)
HOST_CREATED = None            # set by main: host_created(tg_owner, username, sid) -> Engine


def fmt_ms(ms):
    """Latency with a traffic light: green under 300 ms, yellow under 800, red above, warning if no answer."""
    if ms is None:
        return "⚠️ no response"
    return f"{'🟢' if ms < 300 else '🟡' if ms < 800 else '🔴'} {ms} ms"


IG_COMMANDS = ("menu", "ping", "status", "stopall", "setdelay", "add", "dis", "admin", "swipe", "swipe1", "swipe2", "autobeef", "autobeef1", "autobeef2", "autobeef3",
               "sreact", "react", "nclock", "nopfp", "nc", "attack", "kick", "addbots", "follow", "addmem", "kickbanned", "setworkers", "approve", "stopbot", "startbot", "create", "cancel", "theme", "pfp", "unfollow", "tts", "song", "ai")
DENIED = "⚠️ Access denied. You can't use this bot or its commands, you're not superior enough to vion."
LIMIT_ERRORS = (ClientThrottledError, RateLimitError, PleaseWaitFewMinutes, FeedbackRequired, ClientForbiddenError)
DENIED_COOLDOWN = float(os.getenv("DENIED_COOLDOWN", "30"))   # tell the same person "access denied" once per 30 s (per hosted account)
_CLAIM_LOCK = threading.Lock()
_DENIED_AT = {}               # (account, thread_id, user_pk) -> last denial time
_ADDING = set()               # chats where !addbots is running right now
_MENU_CLAIMED = {}            # (thread_id, message_id) -> time; first account to claim answers the !menu


_SUB = str.maketrans("0123456789", "₀₁₂₃₄₅₆₇₈₉")


class Tally:
    """Counts messages sent by one swipe/attack so each one ends with a small number (₁ ₂ ... ₁₁₂)."""
    def __init__(self):
        self.n = 0
        self.lock = threading.Lock()

    def take(self):
        with self.lock:
            self.n += 1
            return "₍" + str(self.n).translate(_SUB) + "₎"

    def undo(self):
        with self.lock:
            self.n = max(0, self.n - 1)


def apply_workers(state, val):
    """Set the number of parallel senders for every hosted account (1-30, default 10)."""
    try:
        n = int(val)
    except (TypeError, ValueError):
        return f"workers: {state.data.get('workers', config.SEND_WORKERS)}. usage: setworkers <1-30>"
    if not 1 <= n <= 30:
        return "workers must be between 1 and 30"
    state["workers"] = n
    for e in list(ALL_ENGINES):
        if e.cl:
            e.set_workers(n)
    return f"workers set to {n} for every hosted account"


def claim_menu(tid, mid):
    """True for exactly one hosted account per !menu message, so a group with several accounts gets one menu."""
    now = time.time()
    with _CLAIM_LOCK:
        for k in [k for k, t in _MENU_CLAIMED.items() if now - t > 300]:
            del _MENU_CLAIMED[k]
        if (tid, mid) in _MENU_CLAIMED:
            return False
        _MENU_CLAIMED[(tid, mid)] = now
        return True

def _warm_imports():
    for name in ("gtts", "yt_dlp", "imageio_ffmpeg", "requests"):
        try:
            __import__(name)
        except Exception:
            pass
    try:
        tts._ffmpeg()
    except Exception:
        pass


threading.Thread(target=_warm_imports, daemon=True).start()     # first !tts / !song would otherwise import these
MEDIA_JOBS = threading.Semaphore(2)     # at most 2 downloads/conversions (!song, !tts) at once, so they never starve tasks
STOP_KINDS = ("swipe", "swipe1", "swipe2", "autobeef", "autobeef1", "autobeef2", "autobeef3", "attack", "nclock", "nopfp", "nc", "theme", "sreact", "react", "create", "unfollow")
NC_HEARTS = ("🤍", "🩷", "🩶", "🖤")
# Instagram has no public theme call in the Instagram library; these are the app's private endpoints (tried in order,
# the first one that works is remembered) and the theme ids !theme cycles through.
THEME_ENDPOINTS = ("direct_v2/threads/{tid}/set_thread_theme/", "direct_v2/threads/{tid}/update_thread_theme/",
                   "direct_v2/threads/{tid}/set_theme/", "direct_v2/threads/{tid}/update_theme/",
                   "direct_v2/threads/{tid}/change_theme/", "direct_v2/threads/set_thread_theme/",
                   "direct_v2/threads/update_thread_theme/")
_IG_PHOTO_DOWN_UNTIL = [0.0]          # !pfp skips the Instagram upload until this time after a failed upload
NC_MIN_DELAY = 0.25                  # gap between two renames in a chat (workers are spaced this far apart)
THEME_MIN_DELAY, THEME_MAX_DELAY = 1.0, 2.0      # !theme waits between 1 and 2 s per change (theme only)
# Current theme ids, captured live from Instagram's realtime pushes (Football, Sky Garden, Love, Foliage, Loops,
# Googly Eyes, Lo-Fi, Pickleball). The older ids that were here are no longer used by the app.
THEME_IDS = ("194982117007866", "1270018811678277", "741311439775765", "1633544640877832", "976389323536938",
             "1135895321099254", "1060619084701625", "375805881509551")


class ThemeUnsupported(Exception):
    pass


class PacedEvent(threading.Event):
    """Stop flag whose wait() keeps each worker on a fixed time grid.
    A worker's next wake-up is the previous wake-up plus the delay, not "now plus the delay", so the time a
    request takes never shifts that worker. Workers start 1/n of a delay apart (see Engine._start), so
    they stay evenly spread for as long as the task runs."""
    def __init__(self):
        super().__init__()
        self._tl = threading.local()

    def anchor(self):
        """Call once when a worker starts: its grid begins at this moment, not after its first request."""
        self._tl.next = time.monotonic()

    def wait(self, timeout=None):
        if timeout is None or timeout <= 0 or self.is_set():
            return super().wait(timeout)
        now = time.monotonic()
        nxt = getattr(self._tl, "next", None)
        if nxt is None or nxt < now - timeout:        # first call, or fell far behind: re-sync to now
            nxt = now
        nxt += timeout
        self._tl.next = nxt
        return super().wait(max(0.0, nxt - now))


def is_1404006(e):
    """True for Instagram's transient 'ClientForbiddenError 1404006' (status 403) on thread edits."""
    if not isinstance(e, ClientForbiddenError):
        return False
    jd = getattr(e, "json_data", None) or {}
    resp = getattr(e, "response", None)
    code = str(jd.get("status_code") or getattr(resp, "status_code", "") or "")
    return code == "403" or "1404006" in str(e) or str(jd.get("error_code", "")) == "1404006"


def retry_on_1404006(max_retries=5, label=""):
    """Decorator: retry a call that hit 1404006 with 2s, 4s, 8s, 16s, 30s backoff, then re-raise.
    Any other error is raised at once."""
    def deco(func):
        def wrapper(*args, **kwargs):
            for attempt in range(max_retries + 1):
                try:
                    return func(*args, **kwargs)
                except ClientForbiddenError as e:
                    if not is_1404006(e) or attempt >= max_retries:
                        raise
                    wait = min(2 ** (attempt + 1), 30)
                    logs.log(f"{label or func.__name__}: hit 1404006, retry {attempt + 1}/{max_retries} in {wait}s", icon="⚠️")
                    time.sleep(wait)
        wrapper.__name__ = getattr(func, "__name__", "wrapped")
        return wrapper
    return deco


class Engine:
    def __init__(self, notify, state):
        self._notify = notify         # notify(text) -> sends a Telegram message to the owner
        self.state = state            # shared settings (delay, attack texts, admins)
        self.dir = None               # this account's folder (session + creds)
        self.cl = None
        self.sid = None               # sessionid, kept for the web surface
        self.web = None               # web-surface client, built on demand
        self.surface = "app"          # "app" (Android) or "web"; see webapi.py
        self.proxy = None             # optional proxy URL for this account (both surfaces)
        self._surf_lock = threading.Lock()
        self._web_since = 0.0
        self.backoff = 0.0            # current pause between inbox checks while limited
        self.limit_at = 0.0           # when the last limit happened
        self.username = None
        self.owner_pk = None
        self.tg_owner = config.OWNER_ID   # Telegram user id that hosts/controls this account
        self.on_dead = None           # callback(engine) when Instagram logs the session out
        self.api = threading.RLock()  # Instagram client is not thread-safe
        self.tasks = {}               # key -> Event
        self.unfollow_ev = None       # Event of the running !unfollow job (one per account)
        self.unfollow_stats = None    # {'done','failed','started'} of the running / last !unfollow job
        self.task_defs = {}           # key -> (fn, workers, tid): lets a paused task be started again
        self.paused = None            # snapshot taken by /stop, restored by /start
        self._lock_at = {}
        self.nclocks = {}             # thread_id -> title
        self._fast_n = {}             # command message id -> how many things the instant-stop already stopped
        self._lock_fails = {}         # thread_id -> consecutive failed !nclock renames
        self.create_drafts = {}       # "ig:owner:chat:user" -> {"step", "fields"} for the guided !create
        self.create_prompts = {}      # same key -> ids of OUR question messages (only replies to these count)
        self.pfplocks = {}            # thread_id -> {"path": saved photo file, "ts": last restore time}
        self.tallies = {}             # (kind, thread_id[, user_pk]) -> Tally for swipe1/swipe2 replies
        self.swipe1 = {}              # (thread_id, user_pk) -> text
        self.denied_at = {}           # (thread_id, user_pk) -> last time we told them no
        self.beef1 = {}               # (thread_id, user_pk) -> True (autobeef1: one line per new message from that person)
        self.beef3 = {}               # (thread_id, user_pk) -> True (autobeef3: like autobeef1 but long lines)
        self.beef2 = {}               # thread_id -> True (autobeef2: answer every new message with a fresh line)
        self.swipe2 = {}              # thread_id -> text (reply to every new message from anyone)
        self.sreact = {}              # thread_id -> emoji (react to every new message sent by this account)
        self.react = {}               # (thread_id, user_pk) -> emoji (react to every new message from that person)
        self.latest = {}              # (thread_id, user_pk) -> newest DirectMessage
        self.seen = set()
        self.start_ts = time.time()
        self.poller = None
        self.last_rtt = 0
        self.started = time.time()
        self.poll_gen = 0
        self._gap_lock = threading.Lock()
        self._next_poll = 0.0
        self.last_activity = 0.0              # last time a new message arrived (keeps polling fast for a while)
        self.rt = None                        # realtime (push) listener, see realtime.py
        self._poke = threading.Event()        # set by a realtime push: check the inbox now
        self._last_req = 0.0
        self._rt_miss = 0                     # messages the poll found that no push announced
        self._rt_bad_until = 0.0              # realtime not trusted until then (polls at the normal rate)
        self._seq = None
        self._rt_threads = {}                 # thread id -> raw thread data kept for push handling
        self._proc_lock = threading.RLock()   # one inbox snapshot is processed at a time (several lanes poll)

    def notify(self, text):
        self._notify(f"@{self.username}: {text}" if self.username else text)
        self.log(text, "⚠️")

    def log(self, text, icon="ℹ️"):
        """Send to the log bot: the owner always, plus the Telegram user who hosts this account."""
        logs.log(f"📡 @{self.username or '?'}\n{text}", self.tg_owner, icon)

    # ------------------------------------------------------------ surfaces
    def _cl(self):
        return self.web if self.surface == "web" else self.cl

    def _web_ok(self):
        return config.WEB_SURFACE and bool(self.sid)

    def _switch_surface(self, to=None, err=None):
        """Move between the app and the web surface. Both are blocked only in the worst case."""
        if to is None and self.surface == "web" and getattr(self.web, "KIND", "web") == "web" and config.IOS_SURFACE and self.sid:
            to = "ios"                       # the web surface is blocked too: try the iPhone identity before going back
        target = to or ("app" if self.surface == "web" else "web")
        if target in ("web", "ios") and not self._web_ok():
            return
        with self._surf_lock:
            if target == "ios":
                self.surface = "web"
                self.web = IosClient(self.sid, self.owner_pk, proxy=self.proxy)
                self._web_since = time.time()
            else:
                if self.surface == target:
                    return
                self.surface = target
                self._web_since = time.time() if target == "web" else 0.0
                if target == "web" and (self.web is None or getattr(self.web, "KIND", "web") != "web"):
                    self.web = WebClient(self.sid, self.owner_pk, proxy=self.proxy)
        why = type(err).__name__ if err else "1404006"
        if target == "web":
            self.notify(f"🔀 Instagram blocked the app server ({why}). "
                        f"Switched to the web server and carrying on. Use /cool @{self.username} if you want to put it to sleep, or leave it running.")
        elif target == "ios":
            self.notify(f"🔀 The web server is blocked too ({why}). Switched to the iPhone server and carrying on. "
                        f"Use /cool @{self.username} if you want to put it to sleep, or leave it running.")
        else:
            self.notify("🔀 App server works again. Switched back from the web/iPhone server.")

    def _pr(self, endpoint, **kw):
        """private_request on the current surface, switching surfaces once on a DM block."""
        if self.surface == "web":
            return self.web.private_request(endpoint, **kw)
        try:
            with self.api:
                return self.cl.private_request(endpoint, **kw)
        except BLOCK as e:
            self._note_limit(e)
            if not self._web_ok():
                raise
            self._switch_surface("web", e)
            return self.web.private_request(endpoint, **kw)

    # ------------------------------------------------------------ limits
    RESTRICTION_TEXT = {
        "ClientForbiddenError": "Instagram is blocking this account's requests (1404006 / action block). DMs and renames may fail.",
        "ClientThrottledError": "Instagram is rate limiting this account (too many requests).",
        "RateLimitError": "Instagram is rate limiting this account.",
        "PleaseWaitFewMinutes": "Instagram says: please wait a few minutes (temporary restriction).",
        "FeedbackRequired": "Instagram flagged this account's activity (feedback required / action blocked).",
        "LoginRequired": "Instagram says the login is invalid or was logged out.",
        "ChallengeRequired": "Instagram wants a security check (challenge) on this account.",
    }

    def _restriction_alert(self, err, cooldown=600):
        """Tell the owner on Telegram that this account hit a restriction (once per kind per 10 minutes)."""
        try:
            kind = type(err).__name__
            now = time.time()
            seen = self.__dict__.setdefault("_alerted", {})
            if now - seen.get(kind, 0) < cooldown:
                return
            seen[kind] = now
            why = self.RESTRICTION_TEXT.get(kind, f"Instagram restricted this account ({kind}).")
            self._notify(f"🚨 @{self.username or '?'}: {why}\n{str(err)[:160]}")
        except Exception:
            pass

    def _note_send_limit(self, err):
        """A SEND hit a limit: tell the owner and log it, but do NOT widen the inbox polling interval,
        otherwise a stop command typed while spam is running is read up to 15 s late."""
        self._restriction_alert(err)
        self.limit_at = time.time()

    def _note_limit(self, err):
        """A limit happened: never stop, just widen the pause between inbox checks and log it."""
        self.limit_at = time.time()
        self._restriction_alert(err)
        if getattr(self, "proxy", None) and isinstance(err, ClientThrottledError):
            proxies.mark_failed(self.proxy)        # 429 through this proxy: new accounts skip it for 5 minutes
        self.backoff = min(max(self.backoff * 2, 2.0), config.MAX_BACKOFF)
        self.log(f"Instagram limited a request ({type(err).__name__}); still working, "
                 f"next inbox check in {self.backoff:.0f}s", "⚠️")

    def _gap(self):
        """Minimum time between two inbox requests of this account (all pollers together)."""
        hot = bool(self.tasks or self.swipe1 or self.swipe2 or self.nclocks) \
            or time.time() - self.last_activity < config.POLL_HOT_SECS
        if self._rt_healthy():          # pushes tell us when something happens: the poll is only a safety net
            return max(config.RT_GAP_HOT if hot else config.RT_GAP_IDLE, self.backoff)
        return max(config.POLL_GAP_HOT if hot else config.POLL_GAP_IDLE, self.backoff)

    def _rt_healthy(self):
        rt = self.rt
        return bool(rt and rt.connected and rt.subscribed)

    def _rt_only(self):
        """Pushes are live and polling is switched off: the inbox is not asked for anything."""
        return self._rt_healthy() and config.RT_GAP_IDLE <= 0

    def _rt_seq(self):
        """Start point for the push subscription. The pending inbox gives one without touching the (blockable)
        main inbox; after the first connect the last pushed seq_id is used so a reconnect replays what was missed."""
        if not self._seq:
            with self.api:
                r = self.cl.private_request("direct_v2/pending_inbox/", params={"limit": 1})
            self._seq = (r.get("seq_id"), r.get("snapshot_at_ms") or int(time.time() * 1000))
        return self._seq

    _RT_ITEM = re.compile(r"^/direct_v2/threads/(\d+)/items/(\d+)$")
    _RT_TITLE = re.compile(r"^/direct_v2/threads/(\d+)/title$")
    _RT_PEOPLE = re.compile(r"^/direct_v2/threads/(\d+)/(?:participants|users|admin_user_ids)(?:/|$)")

    def _rt_thread_raw(self, tid, force=False):
        """The group's details (members, title ...), fetched once per chat and then kept up to date from pushes."""
        raw = self._rt_threads.get(tid)
        if raw is None or force:
            with self.api:
                raw = self.cl.private_request(f"direct_v2/threads/{tid}/",
                                              params={"visual_message_return_type": "unseen", "limit": 1})["thread"]
            raw["items"] = []
            self._rt_threads[tid] = raw
        return raw

    def _rt_event(self, events):
        """A push from Instagram (list of events). New messages go straight into the normal handler, so nothing
        has to ask the inbox for them."""
        if not isinstance(events, list):
            return
        self.last_activity = time.time()
        items, titles, stale = {}, {}, set()
        for ev in events:
            if not isinstance(ev, dict):
                continue
            if ev.get("seq_id") and self._seq:
                self._seq = (max(int(ev["seq_id"]), int(self._seq[0] or 0)), self._seq[1])
            for d in ev.get("data") or []:
                path, op = d.get("path", ""), d.get("op")
                m = self._RT_ITEM.match(path)
                if m and op == "add":
                    try:
                        items.setdefault(m.group(1), []).append(json.loads(d["value"]))
                    except Exception:
                        pass
                    continue
                m = self._RT_TITLE.match(path)
                if m and op in ("replace", "add"):
                    v = d.get("value")
                    try:
                        v = json.loads(v) if isinstance(v, str) and v[:1] in "\"{[" else v
                    except Exception:
                        pass
                    titles[m.group(1)] = v if isinstance(v, str) else (v or {}).get("title", "")
                    continue
                m = self._RT_PEOPLE.match(path)
                if m:
                    stale.add(m.group(1))
        for tid in set(items) | set(titles) | stale:
            threading.Thread(target=self._rt_process, args=(tid, items.get(tid, []), titles.get(tid), tid in stale),
                             daemon=True).start()

    def _rt_process(self, tid, items, title, stale):
        try:
            raw = self._rt_thread_raw(tid, force=stale)
            if title is not None:
                raw["thread_title"] = title
            th = extract_direct_thread(copy.deepcopy(dict(raw, items=sorted(items, key=lambda i: i.get("timestamp", 0), reverse=True))))
            with self._proc_lock:
                self._thread(th)
        except Exception as ex:
            self.log(f"realtime push could not be handled ({type(ex).__name__}: {str(ex)[:120]})", "⚠️")

    def _rt_start(self, cl):
        self._rt_stop()
        if not config.REALTIME:
            return
        try:
            self.rt = realtime.Realtime(cl, self._rt_event, self._rt_seq, self.log, self.proxy)
            self.rt.start()
        except Exception as e:
            self.rt = None
            self.log(f"realtime not started: {type(e).__name__}: {e}")

    def _rt_stop(self):
        if self.rt:
            self.rt.stop()
            self.rt = None

    def _poll_wait(self):
        """Request governor shared by the main poller and the extra lanes: however many pollers run, the account
        makes at most one inbox request per _gap(). Fast (hot) while something is running or chats are active,
        slow (idle) otherwise. Instagram blocks DMs on accounts that poll at machine speed."""
        while True:
            with self._gap_lock:
                now = time.time()
                poked = self._poke.is_set() and self._rt_healthy()
                ready = max(now, self._last_req + config.RT_MIN_GAP) if poked else max(now, self._next_poll)
                if ready <= now:
                    self._poke.clear()
                    self._last_req = now
                    self._next_poll = now + self._gap()
                    return
            if poked:
                time.sleep(ready - now)
            else:
                self._poke.wait(min(ready - now, 1.0) if self._rt_healthy() else ready - now)

    # ------------------------------------------------------------ login
    @property
    def logged_in(self):
        return self.cl is not None and self.owner_pk is not None

    def _session_client(self, sessionid, settings=None):
        """Build a client from the sessionid cookie without the library's fragile profile lookup."""
        sid = sessionid.strip().strip('"\'')
        m = re.match(r"^\d+", sid)
        if len(sid) < 30 or not m:
            raise RuntimeError("That doesn't look like a sessionid (it starts with digits then %3A).")
        cl = Client(proxy=self.proxy)
        if settings:
            cl.load_settings(settings)
        cl.settings["cookies"] = {"sessionid": sid}
        cl.init()
        pk = m.group()
        cl.authorization_data = {"ds_user_id": pk, "sessionid": sid, "should_use_header_over_cookies": True}
        cl.prime()
        blocked = False
        try:                      # prove the session works (this is the call the bot depends on)
            cl.direct_threads(amount=1, thread_message_limit=1)
        except ClientForbiddenError:
            # Session is valid but the DM inbox is action-blocked: keep the login and run on the
            # web surface, which is metered separately.
            blocked = True
        except LoginRequired:
            raise RuntimeError("Instagram says this session is not valid (expired, logged out, or "
                               "revoked). In the browser, log in again and copy a fresh sessionid.")
        try:
            cl.username = cl.user_info_v1(int(pk)).username
        except Exception:
            cl.username = f"id{pk}"
        return cl, sid, blocked

    def _save(self, cl, sid):
        self.dir = os.path.join(config.ACCOUNTS_DIR, str(cl.user_id))
        os.makedirs(self.dir, exist_ok=True)
        cl.dump_settings(os.path.join(self.dir, "session.json"))
        creds = os.path.join(self.dir, "creds.json")
        json.dump({"username": cl.username, "sessionid": sid, "tg_owner": self.tg_owner,
                   "proxy": self.proxy}, open(creds, "w"))
        os.chmod(creds, 0o600)

    def login_session(self, sessionid):
        cl, sid, blocked = self._session_client(sessionid)
        self._save(cl, sid)
        self._attach(cl, cl.username, sid)
        if blocked:
            self._restriction_alert(ClientForbiddenError("DM inbox blocked at login (1404006)"))
            self._switch_surface("web", ClientForbiddenError("1404006 at login"))
            self._probe_web()

    def _probe_web(self):
        """After a login that had to start on the web surface, check the web surface really works and say so."""
        try:
            self.web.inbox(limit=1, msgs=1)
            self.notify("✅ Web server check passed: this account can read and send DMs on the web server.")
        except Exception as ex:
            self.notify(f"❌ Web server check failed too ({type(ex).__name__}: {str(ex)[:120]}). "
                        f"Instagram is limiting this account/IP on both servers. Fixes: use a residential proxy "
                        f"(proxies.txt), log in again with a fresh sessionid from a browser session, or wait a few hours.")

    def restore(self, path):
        """Re-login on restart from an account folder (creds.json + session.json)."""
        creds = json.load(open(os.path.join(path, "creds.json")))
        self.tg_owner = creds.get("tg_owner", config.OWNER_ID)
        self.proxy = creds.get("proxy")
        sess = os.path.join(path, "session.json")
        cl, sid, blocked = self._session_client(creds["sessionid"], sess if os.path.exists(sess) else None)
        self._save(cl, sid)
        self._attach(cl, cl.username, sid)
        if blocked:
            self._restriction_alert(ClientForbiddenError("DM inbox blocked at startup (1404006)"))
            self._switch_surface("web", ClientForbiddenError("1404006 at restore"))

    @staticmethod
    def _clone(cl):
        c2 = Client(settings=cl.get_settings(), proxy=cl.proxy)
        c2.request_timeout = 0
        c2.authorization_data = dict(cl.authorization_data)
        c2.prime()
        c2.username = cl.username
        return c2

    def _attach(self, cl, username, sid=None):
        self.stopall()
        # Separate connections: one for polling/admin calls, several for sending, so a slow
        # inbox poll never blocks a send and sends run in parallel.
        self.cl, self.username = self._clone(cl), username
        self.sid = sid or self.sid
        self._base = cl
        self.senders = [(self._clone(cl), threading.Lock()) for _ in range(self.state.data.get("workers", config.SEND_WORKERS))]
        self._rr = itertools.count()
        self._wk = threading.local()          # which task worker the current thread is (own sender each)
        # Utility commands (!ping, !menu, !tts, !song, !pfp ...) use their own two connections, so they never wait
        # on, or hold up, the senders that running tasks (!swipe, !attack, !nc ...) and swipe replies are using.
        self.cmd_senders = [(self._clone(cl), threading.Lock()) for _ in range(2)]
        self.ping_cl = self._clone(cl)       # dedicated connection so ping never queues behind polling/sending
        self.ping_lock = threading.Lock()
        self.owner_pk = str(cl.user_id)
        self.web = None
        self.surface = "app"
        self._web_since = 0.0
        self.backoff = 0.0
        self._rt_miss, self._rt_bad_until = 0, 0.0
        HOSTED_PKS.add(self.owner_pk)
        if self not in ALL_ENGINES:
            ALL_ENGINES.append(self)
        self.seen.clear()
        self.start_ts = time.time()
        self.started = time.time()
        self.poll_gen += 1
        self.poller = threading.Thread(target=self._poll, args=(self.poll_gen,), daemon=True)
        self.poller.start()
        threading.Thread(target=self._keepalive, args=(self.poll_gen,), daemon=True).start()
        self._rt_start(cl)
        # Extra inbox checkers, each on its own connection and staggered, so a new message is seen after about
        # (one request time / lanes) instead of a whole request time. See _poll_lane.
        lanes = max(1, config.POLL_LANES)
        for i in range(1, lanes):
            threading.Thread(target=self._poll_lane,
                             args=(self.poll_gen, self._clone(cl), i * config.POLL_GAP_HOT / lanes),
                             daemon=True).start()

    def logout(self):
        self.stopall()
        self._rt_stop()
        self.poll_gen += 1
        if self.dir and os.path.isdir(self.dir):
            shutil.rmtree(self.dir, ignore_errors=True)
        HOSTED_PKS.discard(self.owner_pk)
        if self in ALL_ENGINES:
            ALL_ENGINES.remove(self)
        self.cl = self.owner_pk = None
        self.web = None

    # ------------------------------------------------------------ helpers
    def delay(self, tid=None):
        """Reply delay: this chat's own setting (from !setdelay) if any, else the global default."""
        per = self.state.data.get("chat_delays", {}).get(f"{self.owner_pk}:{tid}")
        return float(per if per is not None else self.state["delay"])

    def set_chat_delay(self, tid, val):
        key = f"{self.owner_pk}:{tid}"
        cd = dict(self.state.data.get("chat_delays", {}))
        if str(val).lower() in ("reset", "default"):
            cd.pop(key, None)
            self.state["chat_delays"] = cd
            return f"this chat now uses the default delay ({self.state['delay']}s)"
        try:
            d = float(val)
            if d < config.MIN_DELAY:
                raise ValueError
        except ValueError:
            return "usage: !setdelay <seconds> (this chat only) or !setdelay reset"
        cd[key] = d
        self.state["chat_delays"] = cd
        return f"delay for this chat set to {d}s"

    def fast_threads(self, limit=4, msgs=5, cl=None):
        """Small inbox request (the library's default asks for 20 threads and takes ~4s)."""
        cl = cl or self.cl
        params = {
            **cl._direct_request_tracking_params(),
            "visual_message_return_type": "unseen",
            "thread_message_limit": msgs,
            "persistentBadging": "true",
            "limit": limit,
            "is_prefetching": "false",
            "fetch_reason": "initial_snapshot",
            "include_old_mrs": "false",
            "no_pending_badge": "true",
            "push_disabled": cl._bool_to_ig_string(cl.push_disabled),
        }
        res = cl.private_request("direct_v2/inbox/", params=params)
        if res.get("seq_id") is not None:
            self._seq = (res.get("seq_id"), res.get("snapshot_at_ms") or int(time.time() * 1000))
        return [extract_direct_thread(t) for t in res.get("inbox", {}).get("threads", [])]

    def ping(self):
        """Real ping: one fresh request to Instagram on the dedicated, already-open ping connection; the number is the
        network round trip of that request."""
        if not self.logged_in:
            return None
        if self.surface == "web":
            return self.web.ping()
        with self.ping_lock:                 # own client: independent of the poller's lock and connection
            t = time.perf_counter()
            self.ping_cl.private_request("direct_v2/get_presence/")
            wall = round((time.perf_counter() - t) * 1000)
            # The network round trip itself: from the request leaving to Instagram's reply arriving (requests'
            # own timer). The wall clock above also counts this bot's Python work (building the request, parsing
            # the answer, waiting for the interpreter while other threads run), which is not Instagram's latency.
            try:
                net = round(self.ping_cl.last_response.elapsed.total_seconds() * 1000)
                return net if 0 < net <= wall else wall
            except Exception:
                return wall

    def _keepalive(self, gen):
        """Keeps the ping connection open (no handshake inside the measured ping). Not part of any number."""
        while gen == self.poll_gen:
            time.sleep(8)
            if self.surface == "web" or self.deep_cooled:
                continue
            if self.ping_lock.acquire(blocking=False):
                try:
                    self.ping_cl.private_request("direct_v2/get_presence/")
                except Exception:
                    pass
                finally:
                    self.ping_lock.release()

    @staticmethod
    def _chunks(text, limit=900):
        sep = SEP if SEP in text else "\n\n"
        out, cur = [], ""
        for block in text.split(sep):
            if cur and len(cur) + len(block) + len(sep) > limit:
                out.append(cur)
                cur = block
            else:
                cur = f"{cur}{sep}{block}" if cur else block
            while len(cur) > limit:
                out.append(cur[:limit])
                cur = cur[limit:]
        if cur:
            out.append(cur)
        return out

    # ------------------------------------------------------------ deep sleep (manual only)
    @property
    def cooling(self):
        return self.deep_cooled

    @property
    def deep_cooled(self):
        """Manual deep sleep (/cool): no polling, no sending, until /dcool. Survives restarts."""
        return str(self.owner_pk) in self.state.data.get("deep_cool", [])

    def set_deep_cool(self, on):
        pk = str(self.owner_pk)
        cur = [x for x in self.state.data.get("deep_cool", []) if x != pk]
        if on:
            cur.append(pk)
        self.state["deep_cool"] = cur
        if on:
            self.stopall()
            self.stop_unfollow()      # deep sleep means nothing runs, /stopall alone leaves unfollow going
        else:
            self.backoff = 0.0

    def send(self, thread_id, text, reply_to=None, cancelled=None, tally=None, autodelete=0, cmd=False):
        """cancelled() is checked again right before the request goes out (after waiting for a free
        connection), so a stop command drops everything still queued instead of letting it send.
        autodelete=N removes the sent message again after N seconds (used for command answers)."""
        sent = None
        for part in (self._chunks(text) if len(text) > 900 else [text]):
            if part[:1] in ("!", "-"):
                # The account's own messages are read back by the poller. A message that starts with
                # ! or - (menu pieces like "!add @username") would be run as a command, so put an
                # invisible character in front.
                part = "\u200b" + part
            if cancelled and cancelled() or self.deep_cooled:
                return sent
            cl, lk = self._pick_cmd() if cmd else self._pick_free()
            with lk:
                if cancelled and cancelled():
                    return sent
                tag = tally.take() if tally else None
                try:
                    sent = self._send_once(part + (tag or ""), thread_id, reply_to, cl, cancelled)
                except LIMIT_ERRORS as e:
                    if tally:
                        tally.undo()
                    self._note_send_limit(e)
                    return sent
                except Exception:
                    if tally:
                        tally.undo()
                    raise
            if autodelete and sent is not None and getattr(sent, "id", None):
                self.delete_later(thread_id, sent.id, autodelete)
        return sent

    def _send_once(self, text, thread_id, reply_to, cl=None, cancelled=None):
        """Send on the current surface; on a block hop to the other surface and retry a few times.
        Raises the last limit error only when every try failed."""
        last = None
        for attempt in range(config.SEND_RETRIES):
            if attempt:
                end = time.time() + min(2 ** attempt, 8)
                while time.time() < end:                  # cancel-aware wait: a stop command ends it at once
                    if cancelled and cancelled():
                        raise last
                    time.sleep(0.1)
            if cancelled and cancelled():
                if last:
                    raise last
                return None
            try:
                if self.surface == "web":
                    return self.web.direct_send(text, thread_ids=[int(thread_id)], reply_to_message=reply_to)
                try:
                    return (cl or self.cl).direct_send(text, thread_ids=[int(thread_id)], reply_to_message=reply_to)
                except BLOCK as e:
                    self._note_send_limit(e)
                    if not self._web_ok():
                        raise
                    self._switch_surface("web", e)
                    return self.web.direct_send(text, thread_ids=[int(thread_id)], reply_to_message=reply_to)
            except BLOCK as e:
                last = e
                self._note_send_limit(e)
                self._switch_surface()
        raise last

    def delete_later(self, thread_id, message_id, secs):
        """Auto-delete is disabled: messages (commands and answers) are never removed by the bot."""
        return
        def go():
            time.sleep(secs)
            if self.deep_cooled:
                return
            try:
                if self.surface == "web":
                    self.web.direct_message_delete(int(thread_id), message_id)
                else:
                    snd = self.senders
                    cl, lk = snd[next(self._rr) % len(snd)]
                    with lk:
                        cl.direct_message_delete(int(thread_id), message_id)
            except Exception as e:
                self.log(f"auto-delete failed: {type(e).__name__}: {str(e)[:120]}", "⚠️")
        threading.Thread(target=go, daemon=True).start()

    def ping_text(self):
        try:
            ms = self.ping()
        except Exception as ex:
            ms = None
            why = f" ({type(ex).__name__}: {str(ex)[:80]})"
        else:
            why = ""
        return f"『 🏓 𝗣𝗢𝗡𝗚 』\n━━━━━━━━━━━━\n➤ 📡 @{self.username}: {fmt_ms(ms)}{why}"

    def task_counts(self, tid=None):
        """What is running, as (label, count) pairs. tid=None counts every chat, otherwise just that chat."""
        def here(k):
            return tid is None or k == tid
        c = {
            "swipe": sum(1 for k in self.tasks if k[0] == "swipe" and here(k[1])),
            "attack": sum(1 for k in self.tasks if k[0] == "attack" and here(k[1])),
            "swipe1": sum(1 for k in self.swipe1 if here(k[0])),
            "swipe2": sum(1 for k in self.swipe2 if here(k)),
            "sreact": sum(1 for k in self.sreact if here(k)),
            "react": sum(1 for k in self.react if here(k[0])),
            "nclock": sum(1 for k in self.nclocks if here(k)),
            "nopfp": sum(1 for k in self.pfplocks if here(k)),
            "nc": sum(1 for k in self.tasks if k[0] == "nc" and here(k[1])),
            "theme": sum(1 for k in self.tasks if k[0] == "theme" and here(k[1])),
        }
        return [(n, v) for n, v in c.items() if v]

    def tasks_line(self, tid=None):
        t = self.task_counts(tid)
        return ", ".join(f"{n} ×{v}" for n, v in t) if t else "none running"

    def uptime_text(self):
        h, r = divmod(int(time.time() - self.started), 3600)
        return f"{h}h {r // 60}m"

    def status_text(self, tid=None, ms=...):
        """Block for one hosted account: ping, uptime, delay and what is running (this chat and overall)."""
        if not self.logged_in:
            return f"➤ 📡 @{self.username}: not logged in"
        if ms is ...:
            try:
                ms = self.ping()
            except Exception:
                ms = None
        if self.deep_cooled:
            ms = None
        out = (f"➤ 📡 @{self.username}: " + ("🧊 deep sleep (/dcool to wake)" if self.deep_cooled else fmt_ms(ms)) + "\n"
               f"    ⏱ Uptime {self.uptime_text()} · Delay {self.delay(tid)}s"
               + (" · 🔀 web surface" if self.surface == "web" else "")
               + (f" · ⏳ slowed to {self.backoff:.0f}s" if self.backoff else ""))
        if tid is not None:
            out += f"\n    ▸ This chat: {self.tasks_line(tid)}"
        out += f"\n    ▸ All chats: {self.tasks_line()}"
        if self.paused:
            out += f"\n    ⏸ Paused ({self._snap_count(self.paused)}): !startbot or /startbot @{self.username} resumes"
        return out

    def running(self):
        return {
            "tasks": [k for k in self.tasks],
            "nclocks": len(self.nclocks),
            "pfplocks": len(self.pfplocks),
            "swipe1": len(self.swipe1),
            "swipe2": len(self.swipe2),
        }

    STATE_DICTS = ("nclocks", "pfplocks", "swipe1", "swipe2", "beef1", "beef2", "beef3", "sreact", "react")

    def _snapshot(self):
        snap = {"defs": dict(self.task_defs)}
        for name in self.STATE_DICTS:
            snap[name] = dict(getattr(self, name))
        return snap

    @staticmethod
    def _snap_count(snap):
        return len(snap["defs"]) + sum(len(snap[n]) for n in Engine.STATE_DICTS)

    def pause(self):
        """/stop: stop this account's tasks but remember them, so /start can run the same ones again."""
        snap = self._snapshot()
        if self.paused:                                   # pausing twice keeps what was already paused
            snap["defs"] = {**self.paused["defs"], **snap["defs"]}
            for name in self.STATE_DICTS:
                snap[name] = {**self.paused[name], **snap[name]}
        self.stopall(forget=False)
        self.paused = snap if self._snap_count(snap) else None
        return self._snap_count(snap)

    def resume(self, attr="paused"):
        snap = getattr(self, attr)
        setattr(self, attr, None)
        if not snap or self.deep_cooled:
            return 0
        for name in self.STATE_DICTS:
            getattr(self, name).update(snap[name])
        for key, (fn, workers, tid) in snap["defs"].items():
            self._start(key, fn, workers, tid)
        return self._snap_count(snap)

    def stopall(self, forget=True):
        n = len(self.tasks) + len(self.nclocks) + len(self.pfplocks) + len(self.swipe1) + len(self.swipe2) + len(self.beef1) + len(self.beef3) + len(self.beef2) + len(self.sreact) + len(self.react)
        if forget:                                        # an explicit stop also drops anything /start could bring back
            self.paused = None
        if self.tasks:
            self.log(f"stopall: stopping {', '.join(str(k[0]) for k in self.tasks)} (called from {traceback.extract_stack()[-2].name})", "🛑")
        for ev in list(self.tasks.values()):
            ev.set()
        self.tasks.clear()
        self.task_defs.clear()
        self.nclocks.clear()
        self.pfplocks.clear()
        self.swipe1.clear()
        self.swipe2.clear()
        self.beef1.clear()
        self.beef3.clear()
        self.beef2.clear()
        self.sreact.clear()
        self.react.clear()
        return n

    def stopchat(self, tid, kind=None, uid=None):
        """Stop running commands in ONE chat only. kind: swipe/swipe1/attack/nclock (None = all of them)."""
        n = 0
        if kind == "unfollow":
            return 1 if self.stop_unfollow() else 0
        for key in list(self.tasks):
            k, ktid = key[0], key[1]
            if ktid != tid or kind not in (None, k):
                continue
            if uid is not None and not (k in ("attack", "swipe1") and key[2] == uid):
                continue
            self.tasks.pop(key).set()
            self.task_defs.pop(key, None)
            self.log(f"stopped {k} in chat {str(tid)[-6:]} by a stop command", "🛑")
            n += 1
        if kind in (None, "swipe1"):
            for key in list(self.swipe1):
                if key[0] == tid and uid in (None, key[1]):
                    del self.swipe1[key]
                    n += 1
        if kind in (None, "react"):
            for key in list(self.react):
                if key[0] == tid and uid in (None, key[1]):
                    del self.react[key]
                    n += 1
        if kind in (None, "sreact") and uid is None and self.sreact.pop(tid, None) is not None:
            n += 1
        if kind in (None, "swipe2") and uid is None and self.swipe2.pop(tid, None) is not None:
            n += 1
        if kind in (None, "autobeef1"):
            for key in list(self.beef1):
                if key[0] == tid and uid in (None, key[1]):
                    del self.beef1[key]
                    n += 1
        if kind in (None, "autobeef3"):
            for key in list(self.beef3):
                if key[0] == tid and uid in (None, key[1]):
                    del self.beef3[key]
                    n += 1
        if kind in (None, "autobeef2") and uid is None and self.beef2.pop(tid, None) is not None:
            n += 1
        if kind in (None, "nclock") and uid is None and self.nclocks.pop(tid, None) is not None:
            n += 1
        if kind in (None, "nopfp") and uid is None and self.pfplocks.pop(tid, None) is not None:
            n += 1
        return n

    def _start(self, key, fn, workers=None, tid=None):
        if key in self.tasks:
            self.tasks[key].set()
        ev = PacedEvent()
        self.tasks[key] = ev
        self.task_defs[key] = (fn, workers, tid)
        n = workers or max(1, min(30, int(self.state.data.get("workers", config.SEND_WORKERS))))   # follows /setworkers
        alive = [n]

        def run(i):
            self._wk.idx = i
            try:
                fn(ev)
            except Exception as e:
                if not ev.is_set():
                    self.notify(f"Task {key} stopped on error: {e}")
                self.log(f"task {key[0]} worker {i} died: {type(e).__name__}: {str(e)[:200]}", "❌")
                ev.set()
            finally:
                alive[0] -= 1
                if alive[0] == 0 and self.tasks.get(key) is ev:
                    self.tasks.pop(key, None)
                    self.task_defs.pop(key, None)
        # All workers of a task fire together (messages don't bother Instagram). Only !nc spaces its renames.
        base = self.account_offset()          # several hosted accounts: each starts ACCOUNT_GAP after the previous one
        for i in range(n):
            off = base                    # all workers of a task start together (only !nc spaces its renames, via its own gate)
            threading.Thread(target=lambda off=off, i=i: (threading.Event.wait(ev, off), ev.anchor(), run(i)), daemon=True).start()

    # ------------------------------------------------------------ polling
    def _inbox(self):
        """Inbox on the current surface, hopping to the web surface if the app one is blocked."""
        if self.surface == "web":
            try:
                return self.web.inbox()
            except BLOCK as e:
                self._note_limit(e)
                self._switch_surface(None, e)         # web -> iPhone, or back to the app
                if self.surface == "web":
                    return self.web.inbox()
                with self.api:
                    return self.fast_threads()
        try:
            with self.api:
                return self.fast_threads()
        except BLOCK as e:
            self._note_limit(e)
            if not self._web_ok():
                raise
            self._switch_surface("web", e)
            return self.web.inbox()

    def _poll_lane(self, gen, cl, offset):
        """Extra, lightweight inbox checker (app surface only). Errors and limits are left to the main poller;
        a lane just slows down with the shared backoff. Messages are de-duplicated by _thread via self.seen."""
        time.sleep(offset)
        while gen == self.poll_gen:
            try:
                if self.surface != "app" or self.deep_cooled or self.backoff > 0.5 or self._rt_healthy():
                    time.sleep(1.0)
                    continue
                self._poll_wait()
                threads = self.fast_threads(cl=cl)
                with self._proc_lock:
                    for th in threads:
                        self._thread(th)
            except (ClientThrottledError, RateLimitError, PleaseWaitFewMinutes, ClientForbiddenError) as e:
                self._note_limit(e)
            except Exception:
                time.sleep(2)

    def _poll(self, gen):
        bad = 0
        # Spread accounts out so they don't all hit the CPU/network at the same instant.
        time.sleep(random.uniform(0, 0.3))
        while gen == self.poll_gen:
            if self.deep_cooled:
                time.sleep(2)
                continue
            if self._rt_only():                 # push mode: the inbox is not requested at all
                time.sleep(1)
                continue
            self._poll_wait()
            try:
                # while on the web surface, quietly retry the app surface now and then and go back if it works
                if self.surface == "web" and time.time() - self._web_since > config.WEB_PROBE_SECS:
                    try:
                        with self.api:
                            self.fast_threads()
                        self._switch_surface("app")
                    except Exception:
                        self._web_since = time.time()
                t0 = time.perf_counter()
                threads = self._inbox()
                self.last_rtt = round((time.perf_counter() - t0) * 1000)
                bad = 0
                self.backoff = max(0.0, self.backoff * 0.6)     # limits easing off
                with self._proc_lock:
                    for th in threads:
                        self._thread(th)
            except (ClientThrottledError, RateLimitError, PleaseWaitFewMinutes, ClientForbiddenError) as e:
                if gen == self.poll_gen:
                    self._note_limit(e)                          # no sleep-and-stop: just poll slower
            except LoginRequired as e:
                self._restriction_alert(e)
                bad += 1
                if bad >= 3 and gen == self.poll_gen:   # session really logged out by Instagram
                    name = self.username
                    self.logout()                       # stops tasks, deletes saved session files
                    self.notify(f"@{name} was logged out by Instagram. It has been removed; use /login to add it again.")
                    if self.on_dead:
                        self.on_dead(self)
                    return
                time.sleep(5)
            except Exception as e:
                if type(e).__name__ in self.RESTRICTION_TEXT:
                    self._restriction_alert(e)
                traceback.print_exc()
                self.log(f"poll error: {type(e).__name__}: {e}", "❌")
                time.sleep(5)

    def _thread(self, th):
        tid = th.id
        msgs = sorted(th.messages, key=lambda m: m.timestamp.timestamp())
        users = {str(u.pk): u.username for u in th.users}
        for m in msgs:
            if m.user_id:
                self.latest[(tid, str(m.user_id))] = m
        new = [m for m in msgs if m.id not in self.seen]
        if new and any(m.timestamp.timestamp() >= self.start_ts - 2 for m in new):
            self.last_activity = time.time()
            # a fresh message the poll found with no push shortly before it: realtime is not delivering
            if self._rt_healthy() and time.time() - self.rt.last_event > 4:
                self._rt_miss += 1
                if self._rt_miss >= 2:
                    self._rt_bad_until = time.time() + 600
                    self._rt_miss = 0
                    self.log("realtime missed messages: back to normal polling for 10 minutes", "⚠️")
        for m in msgs:
            self.seen.add(m.id)
        # name lock: react to changes only
        want = self.nclocks.get(tid)
        if want is not None and th.thread_title != want and time.time() - self._lock_at.get(tid, 0) >= NC_MIN_DELAY:
            self._lock_at[tid] = time.time()          # !nclock retries at most once per second per chat
            try:
                self._lock_rename(tid, want)
                self._lock_fails[tid] = 0
            except Exception as e:
                n = self._lock_fails[tid] = self._lock_fails.get(tid, 0) + 1
                # no back-off: retry on the next check (NC_MIN_DELAY)
                if n == 1 or n % 10 == 0:                              # log, don't spam
                    self.log(f"Name lock rename failed ({n} in a row), retrying: {type(e).__name__}: {str(e)[:120]}", "⚠️")
        # Fast path: cancel running tasks the instant a stop command is seen, before any reply/lookup that could
        # wait behind busy sender connections. The normal handler below then reports and cleans up.
        for m in new:
            try:
                if m.timestamp.timestamp() < self.start_ts - 2:
                    continue
                t = (m.text or "").strip().lower()
                parts = t.split()
                if not parts or len(parts) > 2:
                    continue
                if parts[0] == "!stopall" and len(parts) == 1:
                    kind = None
                elif parts[0].startswith("-") and parts[0][1:] in STOP_KINDS:
                    kind = parts[0][1:]
                else:
                    continue
                suid = str(m.user_id)
                sname = users.get(suid) or (self.username if suid == self.owner_pk else "")
                if not (suid == self.owner_pk or m.is_sent_by_viewer or self._is_ig_admin(sname)):
                    continue
                fuid = None
                if len(parts) == 2:                       # -attack @user / -swipe1 @user / -react @user
                    if kind not in ("swipe1", "attack", "react", "autobeef1", "autobeef3"):
                        continue
                    fuid = self._uid_of(users, parts[1])
                    if not fuid:
                        continue
                if kind == "react" and fuid is None:
                    continue                              # bare -react works on a replied-to message: normal handler
                if kind == "create":
                    continue
                # Stop everything of that kind right now (tasks, swipe1/2, react, locks); the normal handler
                # below only reports the result using this count.
                self._fast_n[str(m.id)] = self.stopchat(tid, kind, fuid)
            except Exception:
                pass
        def _is_stop(m):
            t = (m.text or "").strip().lower()
            return t.startswith("!stopall") or t.startswith("!stopbot") or (
                t.startswith("-") and t[1:].split(" ")[0] in STOP_KINDS)
        new.sort(key=lambda m: 0 if _is_stop(m) else 1)     # stop commands are handled before anything else (stable sort)
        for m in new:
            if m.timestamp.timestamp() < self.start_ts - 2:
                continue
            if tid in self.pfplocks and (str(m.id) in ACTION_DESC or self._is_photo_change(m)):
                hit = self._is_photo_change(m)
                self.log(f"nopfp saw event in chat {tid}: type={m.item_type} text={ACTION_DESC.get(str(m.id))!r} "
                         f"-> {'photo change' if hit else 'ignored'}", "🖼")
                if hit:
                    self._remove_photo(tid)
            txt = (m.text or "").lstrip()
            if txt[:1] in ("!", "-"):
                # Commands run in their own thread: a slow reply (ping, menu, status) no longer stalls the inbox
                # poller, so the next message is picked up right away.
                threading.Thread(target=self._message_safe, args=(th, m, users), daemon=True).start()
            else:
                self._message(th, m, users)

    def _message_safe(self, th, m, users):
        try:
            self._message(th, m, users)
        except Exception as e:
            self.log(f"message handler failed: {type(e).__name__}: {e}", "❌")

    NON_MESSAGE_TYPES = ("action_log", "reaction", "reactions", "reaction_log", "thread_title_updated",
                         "thread_image", "video_call_event", "live_viewer_invite", "folder")

    PHOTO_WORDS = ("photo", "picture", "pic ", "image", "icon", "avatar")

    @staticmethod
    def _is_photo_change(m):
        """True when this system event says someone changed the group photo."""
        t = (getattr(m, "item_type", None) or "").lower()
        if "thread_image" in t or "photo" in t or "avatar" in t:
            return True
        desc = (ACTION_DESC.get(str(m.id)) or "").lower() + " "
        return any(w in desc for w in Engine.PHOTO_WORDS)

    @staticmethod
    def _find_image_url(obj):
        """Look through the raw thread data for the group photo URL (key names are a best guess)."""
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in ("thread_image", "image", "image_url", "group_image") or k.endswith("_image_url"):
                    if isinstance(v, str) and v.startswith("http"):
                        return v
                    if isinstance(v, dict):
                        u = v.get("url") or (v.get("image_versions2", {}).get("candidates") or [{}])[0].get("url")
                        if u:
                            return u
                u = Engine._find_image_url(v)
                if u:
                    return u
        elif isinstance(obj, list):
            for v in obj:
                u = Engine._find_image_url(v)
                if u:
                    return u
        return None

    REMOVE_ENDPOINTS = ("remove_thread_image", "remove_image", "update_thread_image")

    def _remove_photo(self, tid, force=False):
        """Take the group photo off again (!nopfp). Tries the known endpoints and remembers the one that works.
        Returns (True, "") or (False, why)."""
        info = self.pfplocks.get(tid)
        if not info or (not force and time.time() - info["ts"] < 5):        # ignore the event our own removal causes
            return False, "skipped"
        info["ts"] = time.time()
        order = list(self.REMOVE_ENDPOINTS)
        if getattr(self, "_rm_ep", None) in order:
            order.remove(self._rm_ep)
            order.insert(0, self._rm_ep)
        errs = []
        for ep in order:
            try:
                data = {"_uuid": self.cl.uuid}
                if ep == "update_thread_image":
                    data["upload_id"] = ""
                res = self._pr(f"direct_v2/threads/{tid}/{ep}/", data=data)
                if res.get("status") == "ok":
                    self._rm_ep = ep
                    self.log(f"group photo removed in chat {tid}", "🖼")
                    return True, ""
                errs.append(f"{ep}: {str(res)[:80]}")
            except Exception as e:
                errs.append(f"{ep}: {type(e).__name__} {str(e)[:80]}")
        self.log(f"nopfp could not remove the photo in chat {tid}\n" + "\n".join(errs), "❌")
        return False, "; ".join(errs)

    @classmethod
    def _is_event(cls, m):
        """True for system events (someone reacted, left, was added, renamed the chat), not real messages."""
        t = (getattr(m, "item_type", None) or "").lower()
        if t in cls.NON_MESSAGE_TYPES or t.endswith("_log") or "reaction" in t:
            return True
        return bool(getattr(m, "action_log", None))

    def account_offset(self):
        """This account's place among the hosted accounts, as a small delay, so accounts never fire together."""
        try:
            return ALL_ENGINES.index(self) * config.ACCOUNT_GAP
        except ValueError:
            return 0.0

    def _pick(self):
        """The sender connection for this thread. A task worker always gets the same one (worker i -> sender i),
        so workers never wait on each other's connection lock and never bunch up; other threads rotate."""
        snd = self.senders
        i = getattr(self._wk, "idx", None)
        return snd[(next(self._rr) if i is None else i) % len(snd)]

    def _pick_cmd(self):
        """A connection reserved for utility commands (never shared with running tasks)."""
        for cl, lk in self.cmd_senders:
            if not lk.locked():
                return cl, lk
        return self.cmd_senders[next(self._rr) % len(self.cmd_senders)]

    def _pick_free(self):
        """A sender whose lock is free right now (so a reply never waits behind a busy rename/spam worker);
        task workers keep their own sender, everything else takes the first idle one, else rotates."""
        if getattr(self._wk, "idx", None) is not None:
            return self._pick()
        snd = self.senders
        for cl, lk in snd:
            if not lk.locked():
                return cl, lk
        return snd[next(self._rr) % len(snd)]

    def set_workers(self, n):
        """Resize this account's pool of parallel senders (applies immediately)."""
        cur = self.senders
        if n <= len(cur):
            self.senders = cur[:n]
        else:
            self.senders = cur + [(self._clone(self._base), threading.Lock()) for _ in range(n - len(cur))]

    def _title(self, tid, title, cl=None):
        """Rename a group. cl = the sender connection to use (its own, so parallel renames really run in
        parallel instead of all queueing on the shared polling client); on a block, hop to the web surface."""
        if self.surface == "web":
            return self.web.direct_thread_update_title(int(tid), title)
        if cl is None:
            with self.api:
                return self.cl.direct_thread_update_title(int(tid), title)
        # A failed rename must NOT move the whole account to another surface: Instagram rejects renames
        # much more often than messages, and the web/iPhone surfaces can be broken, which then stops the
        # account from reading its inbox (commands stop working). The nc loop just retries.
        return cl.direct_thread_update_title(int(tid), title)

    def _lock_rename(self, tid, title):
        """!nclock rename: try the polling connection, then each sender connection, until one is accepted.
        Instagram's generic 'item_ack fail' 403 often hits one connection only, so a single failure is not final."""
        last = None
        tries = [None] + list(range(min(3, len(self.senders))))
        for i in tries:
            try:
                if i is None:
                    return self._title(tid, title)
                cl, lk = self.senders[i]
                with lk:
                    return cl.direct_thread_update_title(int(tid), title)
            except Exception as e:
                last = e
        raise last

    def _theme(self, tid, theme_id, cl=None):
        """Set a group's theme through Instagram's private thread endpoints. Instagram's real call is not public
        (the app changes themes over its realtime connection), so several likely endpoints are tried; the first
        that answers is remembered. If none works, the error names every endpoint with what Instagram said."""
        order = list(THEME_ENDPOINTS)
        good = getattr(self, "_theme_ep", None)
        if good in order:
            order = [good]                      # a working one is kept; the others are not tried again
        errs = []
        for ep in order:
            path = ep.format(tid=int(tid))
            data = {"theme_id": theme_id, "thread_theme_id": theme_id, "thread_id": str(tid),
                    "use_unified_inbox": "true", "_uuid": self.owner_pk or ""}
            try:
                if self.surface == "web":
                    r = self.web.private_request(path, data=data)
                else:
                    r = (cl or self.cl).private_request(path, data=data)
                self._theme_ep = ep
                return r
            except BLOCK:
                raise
            except Exception as e:
                errs.append(f"{ep.split('/')[-2]}: {type(e).__name__} {str(e)[:60]}")
                if not isinstance(e, ClientNotFoundError):
                    raise                        # a real answer from Instagram (not "no such endpoint"): report it as is
        raise ThemeUnsupported("Instagram has no HTTP endpoint for changing a group theme (every route answered 404). "
                               "The app does it over its realtime connection, which this bot does not speak.")

    # ------------------------------------------------------------ !unfollow
    def unfollow_running(self):
        return self.unfollow_ev is not None and not self.unfollow_ev.is_set()

    def stop_unfollow(self):
        """Stop the running unfollow job. True if there was one."""
        if self.unfollow_running():
            self.unfollow_ev.set()
            return True
        return False

    def unfollow_status(self):
        st = self.unfollow_stats
        if not st:
            return f"@{self.username}: no unfollow job."
        left = "running" if self.unfollow_running() else "stopped/finished"
        mins = max(1, int((time.time() - st["started"]) / 60))
        return f"@{self.username}: unfollow {left}, {st['done']} unfollowed, {st['failed']} failed, {mins} min."

    def start_unfollow(self, report):
        """Slowly unfollow everyone this account follows, UNFOLLOW_PER_HOUR per hour (with random spacing so it is
        not a fixed beat). report(text) is called with progress. Returns a one-line answer."""
        if not self.cl or self.deep_cooled:
            return f"@{self.username}: account is not active."
        if self.unfollow_running():
            return f"@{self.username}: already unfollowing ({self.unfollow_stats['done']} done)."
        ev = threading.Event()
        self.unfollow_ev = ev
        self.unfollow_stats = {"done": 0, "failed": 0, "started": time.time()}
        threading.Thread(target=self._unfollow_loop, args=(ev, report), daemon=True).start()
        per = max(1, config.UNFOLLOW_PER_HOUR)
        return f"@{self.username}: unfollowing started, about {per}/hour. Stop with -unfollow or /stopunfollow @{self.username}."

    def _unfollow_next_batch(self, skip):
        """Up to 100 accounts still followed (never the ones that failed before). Unfollowed ones vanish from the
        list, so the first page is always fresh; failed ones are skipped by paging on."""
        max_id = ""
        for _ in range(5):
            with self.api:
                users, max_id = self.cl.user_following_v1_chunk(self.owner_pk, 100, max_id)
            fresh = [u for u in users if str(u.pk) not in skip]
            if fresh or not max_id:
                return fresh
        return []

    def _unfollow_loop(self, ev, report):
        st = self.unfollow_stats
        gap = 3600.0 / max(1, config.UNFOLLOW_PER_HOUR)
        skip, streak = set(), 0
        self.log(f"unfollow started at ~{config.UNFOLLOW_PER_HOUR}/h", "➖")
        try:
            while not ev.is_set():
                try:
                    batch = self._unfollow_next_batch(skip)
                except LIMIT_ERRORS as e:
                    report(f"@{self.username}: Instagram is limiting the account ({type(e).__name__}). "
                           f"Resting {config.UNFOLLOW_LIMIT_PAUSE // 60} min, then carrying on.")
                    if ev.wait(config.UNFOLLOW_LIMIT_PAUSE):
                        break
                    continue
                if not batch:
                    report(f"@{self.username}: unfollow finished. {st['done']} unfollowed, {st['failed']} failed.")
                    break
                for u in batch:
                    if ev.is_set():
                        break
                    try:
                        with self.api:
                            ok = self.cl.user_unfollow(u.pk)
                        if not ok:
                            raise RuntimeError("Instagram refused")
                        st["done"] += 1
                        streak = 0
                        if st["done"] % 50 == 0:
                            report(f"@{self.username}: {st['done']} unfollowed so far.")
                    except LoginRequired:
                        report(f"@{self.username}: unfollow stopped, the session is logged out.")
                        ev.set()
                        break
                    except LIMIT_ERRORS as e:
                        report(f"@{self.username}: Instagram is limiting the account ({type(e).__name__}). "
                               f"Resting {config.UNFOLLOW_LIMIT_PAUSE // 60} min, then carrying on.")
                        if ev.wait(config.UNFOLLOW_LIMIT_PAUSE):
                            break
                        continue
                    except Exception as e:
                        skip.add(str(u.pk))
                        st["failed"] += 1
                        streak += 1
                        self.log(f"unfollow @{u.username} failed: {type(e).__name__}: {str(e)[:100]}", "⚠️")
                        if streak >= 10:
                            report(f"@{self.username}: unfollow stopped after 10 failures in a row "
                                   f"({type(e).__name__}: {str(e)[:100]}). {st['done']} done.")
                            ev.set()
                            break
                    ev.wait(gap * random.uniform(0.75, 1.25))
        except Exception as e:
            report(f"@{self.username}: unfollow stopped on error: {type(e).__name__}: {str(e)[:120]}")
            self.log(f"unfollow died: {traceback.format_exc()[-300:]}", "❌")
        finally:
            ev.set()

    def follow_user(self, username):
        if self.surface == "web":
            pk = self.web.user_id_from_username(username)
            if not self.web.user_follow(pk):
                raise RuntimeError("Instagram refused the follow")
            return
        with self.api:
            pk = self.cl.user_id_from_username(username)
            if not self.cl.user_follow(pk):
                raise RuntimeError("Instagram refused the follow")

    def _react_async(self, tid, m, emoji, still_on):
        def go():
            try:
                if not still_on():
                    return
                snd = self.senders
                cl, lk = snd[next(self._rr) % len(snd)]
                with lk:
                    if not still_on():
                        return
                    if self.surface == "web":
                        self.web.direct_send_reaction(int(tid), m.id, emoji)
                    else:
                        cl.direct_send_reaction(int(tid), m.id, emoji)
            except Exception as e:
                self.notify(f"react failed: {e}")
        threading.Thread(target=go, daemon=True).start()

    def fetch_pfp(self, uname):
        """Full-size profile picture of @uname as bytes (kept in memory, never written to disk)."""
        import requests
        uname = uname.lstrip("@")
        with self.api:
            pk = self.cl.user_id_from_username(uname)
            info = self.cl.private_request(f"users/{pk}/info/").get("user", {})
        urls = [u for u in ((info.get("hd_profile_pic_url_info") or {}).get("url"), info.get("profile_pic_url")) if u]
        if not urls:
            raise RuntimeError("no profile picture found")
        for attempt in range(6):                 # Instagram's image storage times out now and then (500/502): keep trying
            for url in urls:                     # full size first, then the standard one
                try:
                    r = requests.get(url, timeout=20)
                    if r.status_code == 200 and r.content:
                        return r.content
                except requests.RequestException:
                    pass
            time.sleep(2)
        raise RuntimeError("Instagram's image storage is timing out for this picture, try again in a minute")

    def _tg_document(self, chat_id, data, name, caption):
        import requests
        r = requests.post(f"https://api.telegram.org/bot{config.BOT_TOKEN}/sendDocument",
                          data={"chat_id": chat_id, "caption": caption},
                          files={"document": (name, data, "image/jpeg")}, timeout=60).json()
        if not r.get("ok"):
            raise RuntimeError(f"Telegram refused the picture: {r.get('description', '?')}")

    def send_pfp_telegram(self, uname, chat_id):
        """Download @uname's profile picture and send it to a Telegram chat with the main bot."""
        uname = uname.lstrip("@")
        self._tg_document(chat_id, self.fetch_pfp(uname), f"{uname}.jpg", f"@{uname}")

    @staticmethod
    def _post_reply(s, endpoint, data, reply_to):
        """Broadcast an attachment (voice / photo) as a reply to `reply_to`. The library's own calls have no reply
        option, so these are the same requests with the reply fields added; if Instagram refuses the reply form
        the attachment goes out as a plain message instead."""
        from instagrapi.extractors import extract_direct_message
        rid = getattr(reply_to, "id", None)
        if rid:
            data = dict(data, replied_to_action_source="swipe", replied_to_item_id=str(rid),
                        replied_to_client_context=getattr(reply_to, "client_context", None) or "")
        try:
            res = s.private_request(endpoint, data=s.with_default_data(data), with_signature=False)
        except Exception:
            if not rid:
                raise
            for k in ("replied_to_action_source", "replied_to_item_id", "replied_to_client_context"):
                data.pop(k, None)
            res = s.private_request(endpoint, data=s.with_default_data(data), with_signature=False)
        return extract_direct_message(res["payload"])

    def _send_voice(self, tid, path, reply_to=None):
        """Send an .m4a as a voice message, as a reply to `reply_to`."""
        import random
        from json import dumps
        from pathlib import Path
        cl, lk = self._pick_cmd()
        with lk:
            audio = Path(path).read_bytes()
            upload_id = str(int(time.time() * 1000))
            media_id = cl._voice_rupload(audio, upload_id, random.randint(-(2 ** 31), 2 ** 31 - 1))
            token = cl.generate_mutation_token()
            data = {
                "action": "send_item", "thread_ids": dumps([int(tid)]), "send_attribution": "inbox",
                "client_context": token, "attachment_fbid": str(media_id), "device_id": cl.android_device_id,
                "mutation_token": token, "_uuid": cl.uuid,
                "waveform": dumps([round(random.uniform(0.2, 0.95), 3) for _ in range(70)]),
                "waveform_sampling_frequency_hz": "10", "upload_id": upload_id, "offline_threading_id": token,
            }
            return self._post_reply(cl, "direct_v2/threads/broadcast/voice_attachment/", data, reply_to)

    def _send_photo(self, tid, path, reply_to=None):
        """Send an image file as a photo message, as a reply to `reply_to`."""
        from json import dumps
        from instagrapi.image_util import prepare_image
        cl, lk = self._pick_cmd()
        with lk:
            photo_bytes, _ = prepare_image(str(path), max_side=1080)
            media_id = cl._photo_rupload(photo_bytes, f"fb_uploader_{int(time.time() * 1000)}")
            token = cl.generate_mutation_token()
            data = {
                "action": "send_item", "is_x_transport_forward": "false", "is_shh_mode": "0",
                "thread_ids": dumps([int(tid)]), "send_attribution": "inbox", "client_context": token,
                "attachment_fbid": str(media_id), "device_id": cl.android_device_id, "mutation_token": token,
                "_uuid": cl.uuid, "allow_full_aspect_ratio": "true", "btt_dual_send": "false",
                "is_ae_dual_send": "false", "offline_threading_id": token,
            }
            return self._post_reply(cl, "direct_v2/threads/broadcast/photo_attachment/", data, reply_to)

    def _send_ai(self, tid, question, context, reply_to):
        """!ai <question>: ask Claude, reply with the answer (split into several messages if it is long)."""
        try:
            answer = ai.ask(question, context)
            self.log(f"!ai {question[:80]!r} -> {len(answer)} chars", "🤖")
            self.send(tid, answer, reply_to=reply_to, cmd=True)
        except Exception as e:
            self.log(f"!ai failed: {type(e).__name__}: {str(e)[:200]}", "❌")
            self.send(tid, f"ai failed: {str(e)[:120]}", reply_to=reply_to, cmd=True)

    def _send_tts(self, tid, text, reply_to):
        """!tts <text>: say exactly that text as a voice note, as a reply to the command."""
        path = None
        try:
            with MEDIA_JOBS:
                path = tts.make_voice(text)
            self._send_voice(tid, path, reply_to)
        except Exception as e:
            self.log(f"!tts failed: {type(e).__name__}: {str(e)[:200]}", "❌")
            self.send(tid, f"tts failed: {str(e)[:100]}", reply_to=reply_to, autodelete=config.AUTODELETE_SECS, cmd=True)
        finally:
            if path and os.path.exists(path):
                os.remove(path)

    def _send_song(self, tid, query, reply_to):
        """!song <name>: reply "searching", find the best match, then send the audio as a reply to the command."""
        path = None
        def hint():
            try:
                self.send(tid, f"🔎 searching: {query[:60]} ...", reply_to=reply_to, cmd=True)
            except Exception:
                pass
        threading.Thread(target=hint, daemon=True).start()          # goes out while the search is already running
        try:
            with MEDIA_JOBS:
                path, title = song.fetch_song(query)
            self.log(f"!song {query!r} -> {title}", "🎵")
            self._send_voice(tid, path, reply_to)
        except Exception as e:
            self.log(f"!song failed: {type(e).__name__}: {str(e)[:200]}", "❌")
            self.send(tid, f"song failed: {str(e)[:100]}", reply_to=reply_to, autodelete=config.AUTODELETE_SECS, cmd=True)
        finally:
            if path and os.path.exists(path):
                os.remove(path)

    def _send_pfp(self, tid, uname, reply_to):
        """!pfp @user: send their full-size profile picture to the Instagram chat AND to the Telegram chat of whoever
        hosts this account. The temp file used for the Instagram upload is deleted right after."""
        import tempfile
        from pathlib import Path
        uname = uname.lstrip("@")
        try:
            data = self.fetch_pfp(uname)
        except Exception as e:
            self.log(f"!pfp @{uname} failed: {type(e).__name__}: {str(e)[:200]}", "❌")
            return self.send(tid, f"could not get @{uname}'s pfp: {str(e)[:100]}", reply_to=reply_to, autodelete=20, cmd=True)
        done, bad = [], []
        try:
            self._tg_document(self.tg_owner, data, f"{uname}.jpg", f"@{uname}")
            done.append("Telegram")
        except Exception as e:
            bad.append(f"Telegram: {str(e)[:80]}")
        path = None
        try:
            if time.time() < _IG_PHOTO_DOWN_UNTIL[0]:
                raise RuntimeError("Instagram photo upload is down, skipped")
            fd, name = tempfile.mkstemp(suffix=".jpg", prefix="pfp_")
            path = Path(name)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            self._send_photo(tid, path, reply_to)          # as a reply to the !pfp message
            done.append("Instagram")
            _IG_PHOTO_DOWN_UNTIL[0] = 0.0
        except Exception as e:
            if "skipped" not in str(e):
                _IG_PHOTO_DOWN_UNTIL[0] = time.time() + 600     # Instagram photo uploads failing: skip them for 10 minutes
            bad.append(f"Instagram: {type(e).__name__} {str(e)[:80]}")
        finally:
            if path is not None:
                try:
                    path.unlink()          # nothing stays on the server
                except OSError:
                    pass
        if bad:
            self.log(f"!pfp @{uname}: sent to {', '.join(done) or 'nowhere'}; failed: {'; '.join(bad)}", "⚠️")
            self.send(tid, f"@{uname}'s pfp sent to {', '.join(done) or 'nowhere'}. Failed: {'; '.join(bad)}",
                      reply_to=reply_to, autodelete=20, cmd=True)

    def _deny(self, tid, uid, m, word, sender=""):
        """Tell a non-admin who tried a real command that they can't (not for random '!text')."""
        if word != "stop" and word not in IG_COMMANDS:
            return
        now = time.time()
        key = (self.owner_pk, tid, uid)           # per hosted account: every account in the chat replies on its own
        with _CLAIM_LOCK:
            if now - _DENIED_AT.get(key, 0) < DENIED_COOLDOWN:
                return
            _DENIED_AT[key] = now
        self.log(f"blocked !{word} from non-admin {uid} (resolved name: {sender or 'unknown'}) in chat {tid}", "🚫")
        threading.Thread(target=lambda: self._safe_send(tid, DENIED, m), daemon=True).start()

    def _safe_send(self, tid, text, reply_to):
        """Send the 'access denied' answer on the reserved command connection (never queued behind a running task),
        and if replying to that message is refused, post it as a plain message instead."""
        try:
            self.send(tid, text, reply_to=reply_to, cmd=True)
        except Exception as e:
            try:
                self.send(tid, text, cmd=True)
            except Exception as e2:
                self.log(f"could not send access denied: {type(e2).__name__}: {str(e2)[:120]}", "❌")

    def _is_ig_admin(self, sender):
        admins = self.state.data.get(f"ig_admins:{self.owner_pk}", []) \
            + self.state.data.get(f"ig_admins_tg:{self.tg_owner}", [])      # set with /add in Telegram: also covers accounts hosted later
        return norm(sender) in [norm(a) for a in admins]

    def _is_tg_admin(self, sender):
        """Admins added from Telegram with /add: the only ones (besides the account itself) who may pause/resume it."""
        return norm(sender) in [norm(a) for a in self.state.data.get(f"ig_admins_tg:{self.tg_owner}", [])]

    def _message(self, th, m, users):
        tid, uid = th.id, str(m.user_id)
        text = (m.text or "").strip()
        sender = users.get(uid) or (self.username if uid == self.owner_pk else "")
        is_owner = uid == self.owner_pk or bool(m.is_sent_by_viewer)
        if text.startswith("!"):
            if is_owner or self._is_ig_admin(sender):
                self.log(f"{text[:200]}\nby @{sender or uid} in chat {tid}", "▶️")
                try:
                    self._command(th, m, text, users, is_owner)
                except Exception as e:
                    self.log(f"command failed: {text[:100]}\n{type(e).__name__}: {e}", "❌")
                    self.send(tid, f"error: {str(e)[:80]}", reply_to=m, autodelete=config.AUTODELETE_SECS)
                name = text[1:].split()[0].lower() if text[1:].split() else ""
                if is_owner and name not in ("menu", "ping", "status", "create"):
                    self.delete_later(tid, m.id, config.AUTODELETE_SECS)   # our own command goes too
            else:
                self._deny(tid, uid, m, text[1:].split(" ")[0].lower(), sender)
            return
        if text.startswith("-") and text[1:].split(" ")[0].lower() in STOP_KINDS:
            if is_owner or self._is_ig_admin(sender):
                self.log(f"{text[:100]}\nby @{sender or uid} in chat {tid}", "⏹")
                try:
                    self._stop_command(th, text, users, m)
                except Exception as e:
                    self.log(f"command failed: {text[:100]}\n{type(e).__name__}: {e}", "❌")
                    self.send(tid, f"error: {str(e)[:80]}", reply_to=m, autodelete=config.AUTODELETE_SECS)
                if is_owner and text[1:].split()[:1] != ["create"]:
                    self.delete_later(tid, m.id, config.AUTODELETE_SECS)
            else:
                self._deny(tid, uid, m, "stop")
            return
        # a creation is waiting for the email code: this message may be it
        ckey = f"ig:{self.owner_pk}:{tid}:{uid}"
        reply_id = str(getattr(m.reply, "id", "") or "") if getattr(m, "reply", None) else ""
        asked = self.create_prompts.get(ckey, ())
        if ckey in self.create_drafts and reply_id in asked and text and text[:1] not in ("!", "-") \
                and (is_owner or self._is_ig_admin(sender)):
            self._create_step(th, m, text, ckey)           # an answer to one of our questions
            return
        cjob = signup.pending(ckey)
        if cjob and cjob.state == "code" and reply_id in asked and (is_owner or self._is_ig_admin(sender)):
            if signup.looks_like_code(text) and signup.deliver_code(ckey, text):     # only a 6-digit reply to our message counts
                self.send(tid, "code received, finishing the account ...", reply_to=self._find_message(th, m.id) or m)
                return
        if self._is_event(m):       # reactions, joins/leaves, name changes etc. are not messages: never auto-respond
            return
        if is_owner and tid in self.sreact:
            self._react_async(tid, m, self.sreact[tid], lambda: tid in self.sreact)
        elif (tid, uid) in self.react and not is_owner:
            self._react_async(tid, m, self.react[(tid, uid)], lambda: (tid, uid) in self.react)
        handle = (sender or "").lstrip("@")
        mention = f"@{handle} " if handle else ""          # mention the person we are replying to
        if tid in self.swipe2 and not is_owner and uid not in HOSTED_PKS:   # never answer our own other accounts: no reply loops
            def go2(text=self.swipe2[tid], m=m):
                try:
                    time.sleep(self.account_offset())
                    self.send(tid, text, reply_to=m, cancelled=lambda: tid not in self.swipe2,
                              tally=self.tallies.setdefault(("swipe2", tid), Tally()))
                except Exception as e:
                    self.notify(f"swipe2 failed: {e}")
            threading.Thread(target=go2, daemon=True).start()
        if tid in self.beef2 and not is_owner and uid not in HOSTED_PKS:
            def gob(m=m, ctx=text):
                try:
                    time.sleep(self.account_offset())
                    line = beef.pick(("b2", tid, uid), ctx)
                    if line:
                        self.send(tid, line, reply_to=m, cancelled=lambda: tid not in self.beef2,
                                  tally=self.tallies.setdefault(("autobeef2", tid), Tally()))
                except Exception as e:
                    self.notify(f"autobeef2 failed: {e}")
            threading.Thread(target=gob, daemon=True).start()
        if (tid, uid) in self.beef1 and not is_owner and uid not in HOSTED_PKS:
            def gob1(m=m, ctx=text, mention=mention):
                try:
                    time.sleep(self.account_offset())
                    line = beef.pick(("b1", tid, uid), ctx)
                    if line:
                        self.send(tid, mention + line, reply_to=m, cancelled=lambda: (tid, uid) not in self.beef1,
                                  tally=self.tallies.setdefault(("autobeef1", tid, uid), Tally()))
                except Exception as e:
                    self.notify(f"autobeef1 failed: {e}")
            threading.Thread(target=gob1, daemon=True).start()
        if (tid, uid) in self.beef3 and not is_owner and uid not in HOSTED_PKS:
            def gob3(m=m, ctx=text, mention=mention):
                try:
                    time.sleep(self.account_offset())
                    line = beef.pick(("b3", tid, uid), ctx, "long")
                    if line:
                        self.send(tid, mention + line, reply_to=m, cancelled=lambda: (tid, uid) not in self.beef3,
                                  tally=self.tallies.setdefault(("autobeef3", tid, uid), Tally()))
                except Exception as ex:
                    self.notify(f"autobeef3 failed: {ex}")
            threading.Thread(target=gob3, daemon=True).start()
        if (tid, uid) in self.swipe1 and not is_owner and uid not in HOSTED_PKS:    # one reply per new message
            def go1(text=mention + self.swipe1[(tid, uid)], m=m):
                try:
                    time.sleep(self.account_offset())
                    self.send(tid, text, reply_to=m, cancelled=lambda: (tid, uid) not in self.swipe1,
                              tally=self.tallies.setdefault(("swipe1", tid, uid), Tally()))
                except Exception as e:
                    self.notify(f"swipe1 failed: {e}")
            threading.Thread(target=go1, daemon=True).start()

    def _find_message(self, th, msg_id):
        """Full message object (with the client_context Instagram needs to thread a reply)."""
        for x in th.messages:
            if x.id == msg_id:
                return x
        try:
            for x in self._cl().direct_messages(int(th.id), amount=40):
                if x.id == msg_id:
                    return x
        except Exception:
            pass
        return self._ref(msg_id)

    @staticmethod
    def _ref(msg_id):
        return DirectMessage(id=str(msg_id), timestamp=datetime.now(timezone.utc))

    def _uid_of(self, users, name):
        n = norm(name)
        for pk, un in users.items():
            if norm(un) == n:
                return pk
        return None

    # ------------------------------------------------------------ commands
    def _command(self, th, m, text, users, is_owner):
        tid = th.id
        parts = text.split()
        cmd = parts[0][1:].lower()
        args = parts[1:]
        rest = text[len(parts[0]):].strip()

        cmd_msg = self._find_message(th, m.id)      # answer as a reply to the command message

        keep = cmd in ("menu", "ping", "status", "create", "cancel")       # these answers stay; every other answer self-deletes

        def say(t):
            self.send(tid, t, reply_to=cmd_msg, autodelete=0 if keep else config.AUTODELETE_SECS, cmd=True)

        if cmd == "menu":
            if claim_menu(tid, m.id):
                say(IG_MENU)
        elif cmd == "ping":
            say(self.ping_text())
        elif cmd == "tts":
            if not rest:
                return say("usage: !tts <text>")
            self._send_tts(tid, rest[:1000], cmd_msg)
        elif cmd == "ai":
            if not rest:
                return say("usage: !ai <question>")
            ctx = (getattr(m.reply, "text", None) or None) if getattr(m, "reply", None) else None
            threading.Thread(target=self._send_ai, args=(tid, rest[:2000], ctx, cmd_msg), daemon=True).start()
        elif cmd == "song":
            if not rest:
                return say("usage: !song <song name>")
            self._send_song(tid, rest[:150], cmd_msg)
        elif cmd == "status":
            say("『 📊 𝗦𝗧𝗔𝗧𝗨𝗦 』\n━━━━━━━━━━━━\n" + self.status_text(tid))
        elif cmd == "stopall":
            n = self._fast_n.pop(str(m.id), None)
            if n is None:
                n = self.stopchat(tid)          # only this chat; Telegram /stopall stops everything
            say(f"stopped everything in this chat ({n})")
        elif cmd in ("stopbot", "startbot"):
            sender = users.get(str(m.user_id)) or ""
            if not (is_owner or self._is_tg_admin(sender)):
                return say("only the account itself or an admin added with /add in Telegram can do this")
            if args and args[0].lstrip("@").lower() != (self.username or "").lower():
                return                                   # addressed to another hosted account: it answers
            if cmd == "stopbot":
                n = self.pause()
                say(f"⏸ @{self.username}: paused {n} task(s). !startbot resumes them" if n else f"@{self.username}: nothing running")
            else:
                n = self.resume()
                say(f"▶️ @{self.username}: resumed {n} task(s)" if n else
                    f"@{self.username}: nothing paused" + (" (in deep sleep)" if self.deep_cooled else ""))
        elif cmd == "setworkers":
            say(apply_workers(self.state, args[0] if args else ""))
        elif cmd == "setdelay":
            say(self.set_chat_delay(tid, args[0] if args else ""))
        elif cmd in ("add", "dis", "admin"):
            sender = users.get(str(m.user_id)) or ""
            if not (is_owner or self._is_tg_admin(sender)):
                return say("only the hosted account or an admin added from Telegram can use this")
            if not args:
                return say(f"usage: !{cmd} @username")
            if cmd == "admin":
                if not th.is_group:
                    return say("!admin works in group chats")
                u = norm(args[0])
                pk = next((p for p, n in users.items() if norm(n) == u), None)
                if pk is None:
                    try:
                        with self.api:
                            pk = str(self.cl.user_id_from_username(u))
                    except Exception as e:
                        return say(f"could not find @{u}: {str(e)[:60]}")
                res = self._pr(f"direct_v2/threads/{tid}/add_admins/",
                               data={"_uuid": self.cl.uuid, "user_ids": json.dumps([pk])}, with_signature=False)
                return say(f"@{u} is now a group admin" if res.get("status") == "ok"
                           else f"could not make @{u} admin (is this account a group admin?)")
            say(self.set_admin(f"ig_admins:{self.owner_pk}", args[0], cmd == "add"))
        elif cmd == "create":
            key = f"ig:{self.owner_pk}:{tid}:{str(m.user_id)}"
            if signup.pending(key):
                return say("a creation is already running here. Send -create to stop it")
            if not HOST_CREATED:
                return say("creation is not available right now")
            if not rest:                      # guided: one question at a time, answer by replying to each
                self.create_drafts[key] = {"step": 0, "fields": {}}
                self.create_prompts[key] = set()
                return self._ask(tid, key, self.CREATE_Q[0][1], cmd_msg)
            try:
                fields = signup.parse_line(rest)
            except ValueError as e:
                return say(str(e))
            self._begin_create(tid, key, fields, cmd_msg)
        elif cmd == "cancel":
            ck = f"ig:{self.owner_pk}:{tid}:{str(m.user_id)}"
            job = signup.pending(ck)
            if job:
                signup.cancel(job)
            job = self.create_drafts.pop(ck, None) or job
            say("cancelled" if job else "nothing to cancel")
        elif cmd == "kick":
            if not args:
                return say("usage: !kick @username")
            uid = self._uid_of(users, args[0])
            if not uid:
                return say("user not found in this chat")
            if uid == self.owner_pk or uid in HOSTED_PKS:
                return say("can't kick a hosted account")
            res = self._pr(f"direct_v2/threads/{tid}/remove_users/",
                           data={"_uuid": self.cl.uuid, "user_ids": json.dumps([uid])}, with_signature=False)
            say(f"kicked {args[0]}" if res.get("status") == "ok" else f"could not kick {args[0]}")
        elif cmd == "approve":
            res = self._pr(f"direct_v2/threads/{tid}/participant_requests/", params={"page_size": 100})
            pending = [str(u.get("pk") or u.get("id")) for u in (res.get("users") or [])]
            pending = [p for p in pending if p and p != "None"]
            if not pending:
                return say("no pending requests in this chat")
            res = self._pr(f"direct_v2/threads/{tid}/approve_participant_requests/",
                           data={"_uuid": self.cl.uuid, "user_ids": json.dumps(pending)}, with_signature=False)
            say(f"approved {len(pending)} pending member(s)" if res.get("status") == "ok"
                else "could not approve (is this account an admin of the group?)")
        elif cmd == "kickbanned":
            targets = [(pk, un) for pk, un in users.items() if pk != self.owner_pk and pk not in HOSTED_PKS]
            self.send(tid, f"checking {len(targets)} member(s) for banned/deactivated accounts...", reply_to=cmd_msg)   # kept

            def run_kb():
                gone, err = [], None
                for i, (pk, un) in enumerate(targets):
                    if i:
                        time.sleep(random.uniform(1, 2))
                    try:
                        res = self._pr(f"users/{pk}/info/")
                        if not (res.get("user") or {}).get("username"):
                            gone.append((pk, un))
                    except LIMIT_ERRORS as ex:
                        err = f"stopped early, Instagram limited the lookups ({type(ex).__name__})"
                        break
                    except Exception as ex:
                        if "NotFound" in type(ex).__name__ or "not found" in str(ex).lower() or "404" in str(ex):
                            gone.append((pk, un))
                if gone:
                    kicked, failed = [], []
                    for pk, un in gone:          # one at a time: a single bad id fails a whole batch
                        try:
                            r2 = self._pr(f"direct_v2/threads/{tid}/remove_users/",
                                          data={"_uuid": self.cl.uuid, "user_ids": json.dumps([pk])},
                                          with_signature=False)
                            (kicked if r2.get("status") == "ok" else failed).append(un or pk)
                        except Exception as ex:
                            failed.append(un or pk)
                            self.log(f"kickbanned could not remove {un or pk}: {type(ex).__name__}: {str(ex)[:200]}", "❌")
                        time.sleep(random.uniform(1, 2))
                    msg = f"found {len(gone)} banned/deactivated: kicked {len(kicked)}" + (f", failed {len(failed)}: " + ", ".join(failed) if failed else "")
                else:
                    msg = "no banned or deactivated accounts found"
                self.send(tid, msg + (f"\n{err}" if err else ""), reply_to=cmd_msg)   # kept: it lists the accounts that could not be kicked
            threading.Thread(target=run_kb, daemon=True).start()
        elif cmd == "addbots":
            # Every hosted account in this chat sees the command; exactly one of them (and only one run per chat
            # at a time) does the adding, so accounts never add each other at the same moment.
            if not claim_menu(tid, ("addbots", m.id)):
                return
            with _CLAIM_LOCK:
                if tid in _ADDING:
                    return say("already adding accounts to this chat, wait for it to finish")
                _ADDING.add(tid)
            have = set(users) | {self.owner_pk}
            todo = [e for e in list(ALL_ENGINES)
                    if e.tg_owner == self.tg_owner and e.cl and e.owner_pk not in have]
            if not todo:
                with _CLAIM_LOCK:
                    _ADDING.discard(tid)
                return say("all your hosted accounts are already in this chat")
            say(f"adding {len(todo)} hosted account(s)...")

            def run_ab():
                ok, bad = [], []
                for i, e in enumerate(todo):
                    if i:
                        time.sleep(random.uniform(2, 4))
                    try:
                        res = self._pr(f"direct_v2/threads/{tid}/add_user/",
                                       data={"_uuid": self.cl.uuid, "user_ids": json.dumps([str(e.owner_pk)])},
                                       with_signature=False)
                        (ok if res.get("status") == "ok" else bad).append("@" + e.username)
                    except Exception as ex:
                        bad.append("@" + e.username)
                        self.log(f"addbots could not add @{e.username}: {type(ex).__name__}: {str(ex)[:200]}", "❌")
                with _CLAIM_LOCK:
                    _ADDING.discard(tid)
                self.send(tid, "added: " + (", ".join(ok) or "none") + ("\nfailed: " + ", ".join(bad) if bad else ""),
                          reply_to=cmd_msg, autodelete=config.AUTODELETE_SECS)
            threading.Thread(target=run_ab, daemon=True).start()
        elif cmd == "pfp":
            uname = (args[0] if args else "").lstrip("@")
            if not uname:
                return say("usage: !pfp @username")
            threading.Thread(target=self._send_pfp, args=(tid, uname, cmd_msg), daemon=True).start()
        elif cmd == "follow":
            uname = (args[0] if args else "").lstrip("@")
            only = (args[1] if len(args) > 1 else "").lstrip("@")
            if not uname:
                return say("usage: !follow <username>  (all accounts)  or  !follow <username> <bot username>  (one account)")
            if not claim_menu(tid, ("follow", m.id)):      # one account runs it for the whole group
                return
            live = [e for e in list(ALL_ENGINES) if e.cl and not e.deep_cooled]      # global: every hosted account, in this chat or not
            if only:
                group = [e for e in live if norm(e.username) == norm(only)]
                if not group:
                    return say(f"no active hosted account @{only}")
            else:
                group = live
            say(f"following @{uname} with {len(group)} account(s)...")

            def run_follow():
                ok, bad = [], []
                for i, e in enumerate(group):
                    if i:
                        time.sleep(random.uniform(3, 6))      # spread follows out
                    try:
                        e.follow_user(uname)
                        ok.append("@" + e.username)
                    except Exception as ex:
                        bad.append(f"@{e.username} ({type(ex).__name__}: {str(ex)[:80]})")
                self.send(tid, "followed: " + (", ".join(ok) or "none") + ("\nfailed: " + "; ".join(bad) if bad else ""),
                          reply_to=cmd_msg, autodelete=config.AUTODELETE_SECS)
            threading.Thread(target=run_follow, daemon=True).start()
        elif cmd == "unfollow":
            only = (args[0] if args else "").lstrip("@") or self.username
            if not claim_menu(tid, ("unfollow", m.id)):
                return
            group = [e for e in list(ALL_ENGINES) if e.cl and norm(e.username) == norm(only)]
            if not group:
                return say(f"no active hosted account @{only}")
            e = group[0]
            if len(args) > 1 and args[1].lower() == "status":
                return say(e.unfollow_status())
            say(e.start_unfollow(lambda t: self._safe_send(tid, t, cmd_msg)))
        elif cmd == "addmem":
            uname = (args[0] if args else "").lstrip("@")
            if not uname:
                return say("usage: !addmem <username>")
            try:
                pk = self._cl().user_id_from_username(uname)
                res = self._pr(f"direct_v2/threads/{tid}/add_user/",
                               data={"_uuid": self.cl.uuid, "user_ids": json.dumps([str(pk)])},
                               with_signature=False)
                ok = res.get("status") == "ok"
            except Exception as ex:
                ok = False
                self.log(f"addmem @{uname} failed: {type(ex).__name__}: {str(ex)[:300]}", "❌")
            say(f"added @{uname}" if ok else f"couldn't add @{uname} (their privacy settings may not allow it)")
        elif cmd == "swipe":
            if not rest:
                return say("usage: !swipe <text> (as a reply to a message)")
            if not m.reply:
                return say("reply to a message with !swipe <text>")
            target = self._find_message(th, m.reply.id)

            tally = Tally()

            def loop(ev):
                while not ev.is_set():
                    self.send(tid, rest, reply_to=target, cancelled=ev.is_set, tally=tally)
                    ev.wait(self.delay(tid))
            self._start(("swipe", tid), loop, tid=tid)
        elif cmd == "autobeef":
            if not m.reply:
                return say("reply to someone's message with !autobeef")
            if not beef.lines():
                return say("beef_lines.txt is missing")
            target = self._find_message(th, m.reply.id)
            tuid = str(getattr(target, "user_id", "") or "")
            tally = Tally()

            def loop(ev):
                while not ev.is_set():
                    seen = self.latest.get((tid, tuid)) or target
                    line = beef.pick(("b0", tid, tuid), getattr(seen, "text", "") or "")
                    self.send(tid, line, reply_to=target, cancelled=ev.is_set, tally=tally)
                    ev.wait(self.delay(tid))
            self._start(("autobeef", tid), loop, tid=tid)
            say("autobeef running. Stop with -autobeef or !stopall")
        elif cmd == "autobeef1":
            if not args:
                return say("usage: !autobeef1 @username")
            uid = self._uid_of(users, args[0])
            if not uid:
                return say("user not found in this chat")
            if not beef.lines():
                return say("beef_lines.txt is missing")
            # one reply per NEW message from that person (not a loop), mentioning them, a fresh line each time
            self.beef1[(tid, uid)] = True
            self.tallies[("autobeef1", tid, uid)] = Tally()
            say(f"autobeef1: replying to every new message from {args[0]}. Stop with -autobeef1 {args[0]} or !stopall")
        elif cmd == "autobeef3":
            if not args:
                return say("usage: !autobeef3 @username")
            uid = self._uid_of(users, args[0])
            if not uid:
                return say("user not found in this chat")
            if not beef.lines():
                return say("beef_lines.txt is missing")
            self.beef3[(tid, uid)] = True
            self.tallies[("autobeef3", tid, uid)] = Tally()
            say(f"autobeef3: replying to every new message from {args[0]} with big lines. Stop with -autobeef3 {args[0]} or !stopall")
        elif cmd == "autobeef2":
            if not beef.lines():
                return say("beef_lines.txt is missing")
            self.beef2[tid] = True
            self.tallies[("autobeef2", tid)] = Tally()
            say("autobeef2: replying to every new message in this chat. Stop with -autobeef2 or !stopall")
        elif cmd == "swipe1":
            if len(args) < 2:
                return say("usage: !swipe1 @username <text>")
            uid = self._uid_of(users, args[0])
            if not uid:
                return say("user not found in this chat")
            # one reply per NEW message from that person (not a loop), mentioning them
            self.swipe1[(tid, uid)] = text.split(None, 2)[2]
            self.tallies[("swipe1", tid, uid)] = Tally()
            say(f"replying once to every new message from {args[0]}. Stop with -swipe1 {args[0]} or !stopall")
        elif cmd == "swipe2":
            if not rest:
                return say("usage: !swipe2 <text>")
            self.swipe2[tid] = rest
            self.tallies[("swipe2", tid)] = Tally()
            say("replying to every new message in this chat. Stop with -swipe2 or !stopall")
        elif cmd == "sreact":
            if not args:
                return say("usage: !sreact <emoji>")
            self.sreact[tid] = args[0]
            say(f"reacting {args[0]} to every new message sent from this account in this chat. Stop with -sreact")
        elif cmd == "react":
            if not args:
                return say("usage: !react <emoji> (as a reply to the person's message)")
            if not m.reply:
                return say("reply to that person's message with !react <emoji>")
            target = self._find_message(th, m.reply.id)
            uid = str(getattr(target, "user_id", "") or getattr(m.reply, "user_id", "") or "")
            if not uid or uid == "None":
                return say("could not tell who that message is from")
            self.react[(tid, uid)] = args[0]
            say(f"reacting {args[0]} to every new message from {users.get(uid, 'them')}. Stop with -react")
        elif cmd == "nclock":
            if not rest:
                return say("usage: !nclock <text>")
            if not th.is_group:
                return say("name lock works in group chats")
            if ("nc", tid) in self.tasks:            # a rename loop would fight the lock
                self.tasks.pop(("nc", tid)).set()
            self.nclocks[tid] = rest
            self._lock_fails[tid] = 0
            if th.thread_title != rest:
                try:
                    self._lock_rename(tid, rest)
                except Exception as e:                # the lock stays on and keeps retrying
                    self._lock_at[tid] = time.time()
                    self.log(f"!nclock first rename failed, will keep retrying: {type(e).__name__}: {str(e)[:120]}", "⚠️")
            say(f"name locked to: {rest}. Stop with -nclock")
        elif cmd == "nopfp":
            if not th.is_group:
                return say("nopfp works in group chats")
            self.pfplocks[tid] = {"ts": 0}
            ok, why = self._remove_photo(tid, force=True)        # also a live test of the removal call
            say("nopfp on: the group photo is removed every time someone changes it. Stop with -nopfp"
                + ("\nremoved the current photo." if ok else f"\ncould not remove the photo right now: {why[:200]}"))
        elif cmd == "nc":
            if not rest:
                return say("usage: !nc <text>")
            if not th.is_group:
                return say("name changer works in group chats")
            self.nclocks.pop(tid, None)               # the lock would fight the loop
            name_hearts = itertools.cycle(NC_HEARTS)
            heart_lock = threading.Lock()
            gate = {"next": 0.0}                      # one rename per NC_MIN_DELAY for the whole chat, whatever the worker count

            def loop(ev):
                # Same loop as the old bot: each worker renames on its own connection, then waits the chat delay.
                # It never stops on its own: a failure (1404006, a limit, anything) only costs a short pause.
                # Stop it with -nc / !stopall (the stop is instant: the wait below ends the moment the flag is set).
                fails, last_log = 0, 0.0
                while not ev.is_set():
                    try:
                        cl, lk = self._pick()
                        with heart_lock:
                            now = time.monotonic()
                            slot = max(now, gate["next"])
                            gate["next"] = slot + max(NC_MIN_DELAY, self.delay(tid))
                            heart = next(name_hearts)
                        if slot > now and ev.wait(slot - now):
                            return
                        with lk:
                            if ev.is_set():
                                return
                            cl.direct_thread_update_title(int(tid), f"{rest} {heart}")
                        fails = 0
                    except Exception as e:
                        if ev.is_set():
                            return
                        fails += 1
                        if not is_1404006(e):                    # 1404006 on a rename is transient: log only, no alert
                            self._restriction_alert(e)
                        if time.time() - last_log > 15:          # log at most every 15 s
                            last_log = time.time()
                            try:
                                self.log(f"rename failed ({fails} in a row), still trying: {type(e).__name__}: {str(e)[:120]}", "⚠️")
                            except Exception:
                                pass
                        continue                                 # no extra wait after a failure: the 0.25 s gate paces the retry
            self._start(("nc", tid), loop, tid=tid)      # every worker renames on its own connection
            say("changing the group name in a loop. Stop with -nc or !stopall")
        elif cmd == "theme":
            if not th.is_group:
                return say("theme changer works in group chats")
            pick_lock = threading.Lock()
            last_theme = [None]

            def loop(ev):
                # Same behaviour as !nc: never stops on its own, a failure only costs a short pause.
                fails, last_log = 0, 0.0
                while not ev.is_set():
                    cl, lk = self._pick()
                    wait = min(max(self.delay(tid), THEME_MIN_DELAY), THEME_MAX_DELAY)
                    with lk:
                        if ev.is_set():
                            return
                        try:
                            with pick_lock:                  # random theme, never the same one twice in a row
                                theme_id = random.choice([t for t in THEME_IDS if t != last_theme[0]])
                                last_theme[0] = theme_id
                            self._theme(tid, theme_id, cl)
                            fails = 0
                        except ThemeUnsupported as e:        # 404 everywhere: stop instead of hammering the account
                            self.log(str(e), "⚠️")
                            ev.set()
                            return
                        except Exception as e:
                            fails += 1
                            if time.time() - last_log > 15:
                                last_log = time.time()
                                self.log(f"theme change failed ({fails} in a row), retrying: {type(e).__name__}: {str(e)[:400]}", "⚠️")
                            wait = max(wait, min(0.25 * fails, THEME_MAX_DELAY))
                    ev.wait(wait)
            self._start(("theme", tid), loop, tid=tid)
            say("changing the group theme in a loop. Stop with -theme or !stopall")
        elif cmd == "attack":
            if not args:
                return say("usage: !attack @username")
            uid = self._uid_of(users, args[0])
            if not uid:
                return say("user not found in this chat")
            if not self.state["attacks"]:
                return say("no attack texts saved. Use /add attack <text> in Telegram")

            counter = itertools.count()
            tally = Tally()
            handle = (users.get(uid) or args[0]).lstrip("@")

            def loop(ev):
                while not ev.is_set():
                    texts = self.state["attacks"]
                    if not texts:
                        return
                    tgt = self.latest.get((tid, uid))
                    if tgt:
                        self.send(tid, f"@{handle} {texts[next(counter) % len(texts)]}", reply_to=tgt, cancelled=ev.is_set, tally=tally)
                    ev.wait(self.delay(tid))
            self._start(("attack", tid, uid), loop, tid=tid)
        else:
            say("unknown command. Try !menu")

    CREATE_Q = [("name", "Send the first and last name for the account."),
                ("username", "Send the username you want (letters, digits, dots, underscores; 3-30 characters)."),
                ("email", "Send the email address for the account. It must not be used on Instagram yet.")]

    def _ask(self, tid, key, text, reply_to):
        """Send a question and remember its id: only replies to it are taken as the answer."""
        sent = self.send(tid, text + "\n\n(reply to this message)", reply_to=reply_to)
        if sent is not None and getattr(sent, "id", None):
            self.create_prompts.setdefault(key, set()).add(str(sent.id))

    def _create_step(self, th, m, text, key):
        tid = th.id
        d = self.create_drafts[key]
        field, prompt = self.CREATE_Q[d["step"]]
        err = {"name": signup.name_error, "username": signup.username_error, "email": signup.email_error}[field](text.strip())
        reply = self._find_message(th, m.id) or m
        if err:
            return self._ask(tid, key, f"{err}. Try again. {prompt}", reply)
        d["fields"][field] = text.strip()
        d["step"] += 1
        if d["step"] < len(self.CREATE_Q):
            return self._ask(tid, key, self.CREATE_Q[d["step"]][1], reply)
        self.create_drafts.pop(key, None)
        self._begin_create(tid, key, d["fields"], reply)

    def _begin_create(self, tid, key, fields, reply_to):
        try:
            job = signup.start(key, fields, self._notify, self.tg_owner)
        except ValueError as e:
            return self.send(tid, str(e), reply_to=reply_to)
        job.on_done = lambda u, s, j: self._created(u, s, j, tid)
        self.create_prompts[key] = set()
        self._ask(tid, key, f"creating @{job.username} ... Instagram will email a 6-digit code to {job.email}. "
                            f"Reply to this message with the code.", reply_to)

    def _created(self, username, sid, job, tid):
        """A !create finished: host it and report in the chat it was started from."""
        try:
            HOST_CREATED(job.tg_owner, username, sid, job.password)
            self.send(tid, f"created and hosted @{username}. password: {job.password}\nsession + password were sent to the session bot")
        except Exception as e:
            self.log(f"created @{username} but hosting failed: {type(e).__name__}: {str(e)[:200]}", "❌")
            self.send(tid, f"created @{username} but hosting failed: {str(e)[:120]}\nthe session was saved, try /host @{username}")

    def _stop_command(self, th, text, users, m=None):
        """-swipe / -swipe1 [@user] / -attack [@user] / -nclock: stop one kind of command in this chat."""
        tid = th.id
        reply = self._find_message(th, m.id) if m is not None else None     # answer as a reply to the command
        parts = text.split()
        kind = parts[0][1:].lower()
        if kind == "create":
            key = f"ig:{self.owner_pk}:{tid}:{str(m.user_id) if m is not None else ''}"
            job = signup.pending(key)
            if job:
                signup.cancel(job)
            job = self.create_drafts.pop(key, None) or job
            return self.send(tid, "creation cancelled" if job else "no creation running here", reply_to=reply,
                             autodelete=0)
        uid = None
        if kind == "react" and len(parts) == 1 and m is not None and m.reply:
            t = self._find_message(th, m.reply.id)
            uid = str(getattr(t, "user_id", "") or "") or None
        elif len(parts) > 1 and kind in ("swipe1", "attack", "react", "autobeef1", "autobeef3"):
            uid = self._uid_of(users, parts[1])
            if not uid:
                return self.send(tid, "user not found in this chat", reply_to=reply, autodelete=config.AUTODELETE_SECS)
        n = self._fast_n.pop(str(m.id), None) if m is not None else None
        if n is None:
            n = self.stopchat(tid, kind, uid)
        self.send(tid, f"stopped {kind}" + (" for that person" if uid else "") if n else f"no {kind} running in this chat", reply_to=reply, autodelete=config.AUTODELETE_SECS)

    def set_delay(self, val):
        return self.state.set_delay(val)

    def set_admin(self, key, user, add):
        return self.state.set_admin(key, user, add)