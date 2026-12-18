"""!song: find the right song by name, download its audio and convert it to an .m4a (AAC) file for a voice message.

Accuracy: several search results are scored (title/artist words matched, official audio / Topic channels preferred,
live / cover / remix / slowed / lyric videos avoided unless you asked for them, sane length) and the best one is
downloaded. Speed: only the audio stream is fetched (parallel fragments) and an AAC m4a is copied, not re-encoded."""
import glob, os, re, subprocess, tempfile

import config
from tts import _ffmpeg, _low_priority

BAD = ("live", "cover", "remix", "karaoke", "reaction", "slowed", "sped", "speed up", "nightcore", "8d", "instrumental",
       "tutorial", "lesson", "mashup", "reverb", "bass boosted", "loop", "1 hour", "10 hours", "shorts", "teaser",
       "trailer", "interview", "remake", "bootleg", "rework", "flip", "sample", "type beat", "behind the scenes", "making of", "piano", "acoustic", "edit", "mix")
GOOD = ("official audio", "audio", "official", "topic", "provided to youtube")


def _words(s):
    return re.findall(r"[^\W_]+", (s or "").lower())


def _score(query, e):
    q = set(_words(query))
    title = (e.get("title") or "")
    chan = (e.get("channel") or e.get("uploader") or "")
    text = f"{title} {chan}".lower()
    tw = set(_words(text))
    if not q:
        return 0.0
    score = 10.0 * len(q & tw) / len(q)                       # how much of the request is in the title/artist
    low_q = query.lower()
    for w in BAD:
        if w in text and w not in low_q:
            score -= 4.0
    for w in GOOD:
        if w in text:
            score += 1.5
    if chan.lower().endswith("- topic"):
        score += 3.0                                           # auto-generated artist channel = the studio track
    if "lyric" in text and "lyric" not in low_q:
        score -= 1.0
    d = e.get("duration")
    if d:
        if d < 60:
            score -= 8.0
        elif 120 <= d <= 480:
            score += 1.0
        if d > config.SONG_MAX_SECONDS:
            score -= 100.0
    return score


def _canon(query):
    """Look the request up in a public music catalogue (Deezer, then iTunes; no key) to learn the ORIGINAL track:
    artist, title and exact length. Deezer ranks results by popularity, so "blinding lights" resolves to The Weeknd's
    original, not a cover. That makes the YouTube search precise and lets us reject remixes, covers and slowed
    versions by length. Returns {"artist", "title", "duration"} or None."""
    import requests
    q = set(_words(query))
    qlow = query.lower()
    cands = []                                   # (artist, title, album, seconds, popularity 0..1)
    try:
        for r in requests.get("https://api.deezer.com/search", params={"q": query, "limit": 12}, timeout=8).json().get("data") or []:
            cands.append((r["artist"]["name"], r["title"], (r.get("album") or {}).get("title", ""), r.get("duration") or 0,
                          min(1.0, (r.get("rank") or 0) / 1_000_000)))
    except Exception:
        pass
    if not cands:
        try:
            for i, r in enumerate(requests.get("https://itunes.apple.com/search", timeout=8, params={
                    "term": query, "media": "music", "entity": "song", "limit": 8}).json().get("results") or []):
                cands.append((r.get("artistName", ""), r.get("trackName", ""), r.get("collectionName", ""),
                              (r.get("trackTimeMillis") or 0) / 1000.0, max(0.0, 1.0 - i * 0.1)))
        except Exception:
            return None
    best, best_s = None, -99.0
    for artist, title, album, dur, pop in cands:
        text = f"{title} {artist}".lower()
        sc = 10.0 * len(q & set(_words(f"{title} {artist} {album}"))) / max(1, len(q)) + 6.0 * pop
        for w in BAD + ("dance mix", "radio edit", "version", "sped"):
            if w in text and w not in qlow:
                sc -= 4.0
        if sc > best_s:
            best, best_s = (artist, title, dur), sc
    if not best or best_s < 8.0:
        return None
    artist, title, dur = best
    title = re.sub(r"\s*[\(\[].*?[\)\]]", "", title).strip() or title
    return {"artist": re.split(r"\s*(?:&|,|\bfeat\b\.?|\bft\b\.?)\s*", artist)[0].strip(), "title": title, "duration": float(dur)}


def _search(prefix, query, n=6, min_score=-50, canon=None, strict=False):
    """Flat search (titles only, no download). Returns entries best first."""
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "socket_timeout": 15, "retries": 1}
    if config.SONG_PROXY:
        opts["proxy"] = config.SONG_PROXY
    with yt_dlp.YoutubeDL(opts) as y:
        info = y.extract_info(f"{prefix}{n}:{query}", download=False)
    es = [e for e in ((info or {}).get("entries") or []) if e and (e.get("url") or e.get("id"))]
    def sc(e):
        v = _score(query, e)
        if canon and canon["duration"] and e.get("duration"):
            diff = abs(e["duration"] - canon["duration"])
            v += 6.0 if diff <= 4 else 3.0 if diff <= 10 else 0.0
            if diff > 20:
                v -= 100.0                                   # a different length is a different recording: reject
        if strict:
            low, qlow = f"{e.get('title', '')} {e.get('channel') or e.get('uploader') or ''}".lower(), query.lower()
            if any(w in low and w not in qlow for w in BAD):
                v -= 100.0                                   # SoundCloud has no official channels: no remix/instrumental/etc.
        return v
    es.sort(key=sc, reverse=True)
    return [e for e in es if sc(e) > min_score]


def _download(entry, tmp, extra=None):
    import yt_dlp
    url = entry.get("url") or f"https://www.youtube.com/watch?v={entry['id']}"
    opts = {"quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True,
            "format": "bestaudio[ext=m4a]/bestaudio/best", "outtmpl": os.path.join(tmp, "src.%(ext)s"),
            "socket_timeout": 15, "retries": 2, "fragment_retries": 2, "concurrent_fragment_downloads": 4}
    if config.SONG_PROXY:
        opts["proxy"] = config.SONG_PROXY
    if config.SONG_COOKIES and os.path.exists(config.SONG_COOKIES):
        opts["cookiefile"] = config.SONG_COOKIES
    opts.update(extra or {})
    with yt_dlp.YoutubeDL(opts) as y:
        y.extract_info(url, download=True)
    src = glob.glob(os.path.join(tmp, "src.*"))
    if not src:
        raise RuntimeError("download failed")
    return src[0]


def _from_ydl(prefix, query, tmp, extra=None, min_score=-50, canon=None, strict=False):
    cands = _search(prefix, canon and f"{canon['artist']} {canon['title']}" or query, min_score=min_score, canon=canon, strict=strict)
    if not cands:
        raise RuntimeError("no result")
    last = None
    for e in cands[:3]:                                        # best match, then the runner-up if it won't download
        try:
            return _download(e, tmp, extra), e.get("title") or query
        except Exception as ex:
            last = ex
            for f in glob.glob(os.path.join(tmp, "*")):
                os.remove(f)
    raise last


def _deezer_preview(query, tmp):
    """Last resort: Deezer's public search gives a 30 second preview of the song (no key, no YouTube)."""
    import requests
    r = requests.get("https://api.deezer.com/search", params={"q": query, "limit": 1}, timeout=15)
    data = (r.json().get("data") or [])
    if not data or not data[0].get("preview"):
        raise RuntimeError("no result")
    d = data[0]
    audio = requests.get(d["preview"], timeout=30)
    audio.raise_for_status()
    path = os.path.join(tmp, "src.mp3")
    with open(path, "wb") as f:
        f.write(audio.content)
    return path, f"{d['artist']['name']} - {d['title']} (30s preview)"


def fetch_song(query):
    """Return (path_to_m4a, title). Tries YouTube, then YouTube with other app clients, then SoundCloud, then a
    30 s Deezer preview. The caller deletes the file."""
    query = query.strip()
    if not query:
        raise ValueError("no song name")
    ff = _ffmpeg()
    tmp = tempfile.mkdtemp(prefix="song_")
    canon = _canon(query)                         # the original track (artist, title, length) if the catalogue knows it
    try:
        sources = [
            ("YouTube", lambda: _from_ydl("ytsearch", query, tmp, canon=canon)),
            ("YouTube (app client)", lambda: _from_ydl(
                "ytsearch", query, tmp, {"extractor_args": {"youtube": {"player_client": ["android", "ios", "tv"]}}},
                canon=canon)),
            ("SoundCloud", lambda: _from_ydl("scsearch", query, tmp, min_score=9.0, canon=canon, strict=True)),   # close match only
            ("Deezer", lambda: _deezer_preview(canon and f"{canon['artist']} {canon['title']}" or query, tmp)),
        ]
        errors, src, title = [], None, None
        for name, get in sources:
            for f in glob.glob(os.path.join(tmp, "*")):
                os.remove(f)
            try:
                src, title = get()
                break
            except Exception as e:
                errors.append(f"{name}: {str(e)[:60]}")
        if not src:
            raise RuntimeError("couldn't download that song right now (" + "; ".join(errors)[:120] + ")")
        fd, out = tempfile.mkstemp(suffix=".m4a", prefix="song_")
        os.close(fd)
        # an AAC m4a is just re-wrapped (instant); anything else is encoded to AAC
        codec = ["-c:a", "copy"] if src.endswith(".m4a") else ["-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "44100"]
        r = subprocess.run([ff, "-y", "-loglevel", "error", "-i", src, "-vn", *codec, "-movflags", "+faststart", out],
                           capture_output=True, text=True, preexec_fn=_low_priority, timeout=180)
        if (r.returncode != 0 or os.path.getsize(out) == 0) and codec[1] == "copy":     # odd stream: encode instead
            r = subprocess.run([ff, "-y", "-loglevel", "error", "-i", src, "-vn", "-c:a", "aac", "-b:a", "128k",
                                "-ac", "2", "-ar", "44100", "-movflags", "+faststart", out],
                               capture_output=True, text=True, preexec_fn=_low_priority, timeout=180)
        if r.returncode != 0 or os.path.getsize(out) == 0:
            os.remove(out)
            raise RuntimeError(f"ffmpeg failed: {r.stderr.strip()[:150]}")
        return out, title
    finally:
        for f in glob.glob(os.path.join(tmp, "*")):
            os.remove(f)
        os.rmdir(tmp)
