"""!tts: turn text into a voice note file (AAC in an .m4a container, which is what Instagram voice messages need)."""
import functools, os, shutil, subprocess, tempfile

import config


def _low_priority():
    """Run ffmpeg at low CPU priority so conversions never slow down the bot's running tasks."""
    try:
        os.nice(10)
    except Exception:
        pass


@functools.lru_cache(maxsize=1)
def _ffmpeg():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:                                   # pip package that ships its own ffmpeg binary (no system install needed)
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        raise RuntimeError("ffmpeg is not installed (pip install imageio-ffmpeg, or install ffmpeg)")


def make_voice(text):
    """Return the path of an .m4a voice note that says exactly `text`. The caller deletes the file."""
    from gtts import gTTS
    text = text.strip()
    if not text:
        raise ValueError("no text")
    ff = _ffmpeg()
    fd, mp3 = tempfile.mkstemp(suffix=".mp3", prefix="tts_")
    os.close(fd)
    m4a = mp3[:-4] + ".m4a"
    try:
        gTTS(text=text, lang=config.TTS_LANG).save(mp3)
        r = subprocess.run([ff, "-y", "-loglevel", "error", "-i", mp3, "-vn", "-ac", "1", "-ar", "44100",
                            "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", m4a],
                           capture_output=True, text=True, preexec_fn=_low_priority, timeout=60)
        if r.returncode != 0 or not os.path.exists(m4a):
            raise RuntimeError(f"ffmpeg failed: {r.stderr.strip()[:150]}")
        return m4a
    except Exception:
        if os.path.exists(m4a):
            os.remove(m4a)
        raise
    finally:
        if os.path.exists(mp3):
            os.remove(mp3)
