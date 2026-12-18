"""Text bank for !autobeef / !autobeef1 / !autobeef2 (lines live in beef_lines.txt, already censored).

pick(key, context): a random line that has not been used yet for this key (key = chat + person). When the
context (the other person's message) shares words with some lines, those are preferred. When every line has been
used for that key the deck is reshuffled, so repeats only happen after the whole bank is gone through."""
import os, random, re, threading

_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "beef_lines.txt")
_STOP = set("the a an and or but to of in on at is are was were be i you u me my your ur yo ya it its that this "
            "with for from as so do dont just like im he she they we what how why who not no yes boy bro".split())
_LOCK = threading.Lock()
_USED = {}          # key -> set of line indexes already sent
_LINES = None


def lines():
    global _LINES
    if _LINES is None:
        try:
            _LINES = [l.strip() for l in open(_FILE, encoding="utf-8") if l.strip()]
        except OSError:
            _LINES = []
    return _LINES


def _words(s):
    return {w for w in re.findall(r"[a-z]{3,}", (s or "").lower()) if w not in _STOP}


LONG_MAX = 900       # longer than this the engine would split it into two messages, so it is never picked
SHORT_MAX = 150      # characters: up to this is a "small" line, above it a "big" one (lines are never cut)


def pick(key, context="", size="short"):
    """size: "short" (whole lines of SHORT_MAX characters or less) or "long" (whole lines above that)."""
    bank = lines()
    pool = [i for i, l in enumerate(bank) if len(l) <= LONG_MAX and (len(l) <= SHORT_MAX) == (size != "long")] or list(range(len(bank)))
    if not pool:
        return ""
    key = (key, size)
    with _LOCK:
        used = _USED.setdefault(key, set())
        if all(i in used for i in pool):
            used.clear()
        free = [i for i in pool if i not in used]
        ctx = _words(context)
        choice = None
        if ctx:
            scored = [(len(ctx & _words(bank[i])), i) for i in free]
            best = max(s for s, _ in scored)
            if best > 0:
                choice = random.choice([i for s, i in scored if s == best])
        if choice is None:
            choice = random.choice(free)
        used.add(choice)
        if len(_USED) > 500:
            _USED.pop(next(iter(_USED)))
        return bank[choice]


def forget(prefix):
    with _LOCK:
        for k in [k for k in _USED if str(k).startswith(prefix)]:
            _USED.pop(k, None)
