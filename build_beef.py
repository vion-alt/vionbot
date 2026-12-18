"""Builds beef_lines.txt from a cloned text pack: drops slurs / sexual / self-harm / personal lines, censors profanity.
usage: python tools/build_beef.py /path/to/pack /app/beef_lines.txt"""
import glob, re, sys, os, random

src, out = sys.argv[1], sys.argv[2]
DROP = re.compile(
    r"nigg|nigr|\bfag|faggot|retard|\btrann|chink|\bspic\b|\bkikes?\b|\bcoons?\b|cripple|autis|\bdowns\b|mongoloid|"
    r"pedo|\brap(e|es|ed|ing|ist)\b|molest|underage|\bchild(ren)?\b|\bloli|incest|\bkys\b|kill yourself|\bsuicide\b|"
    r"hang yourself|\bcancer\b|\baids\b|\bdox|home address|phone number|discord|https?:|www\.|\.com\b|#\d{3,4}\b|@|"
    r"\bjews?\b|\bjewish\b|muslim|\bisis\b|\bnazi|hitler|\bgay\b|\bhomos?\b|\bdykes?\b|lesbian|shemale", re.I)
# One letter swapped, the word stays readable: ass -> a$s, shit -> sh1t, fuck -> f*ck ...
CENSOR = [(r"fuck", "f*ck"), (r"shit", "sh1t"), (r"bitch", "b1tch"), (r"asshole", "a$shole"),
          (r"\b(dumb|jack|bad|fat|smart|lame|ugly|dirty|weird|stupid|big|face|punk|hard)?ass(es|y)?\b", r"\1a$s\2"),
          (r"damn", "d@mn"), (r"piss", "p1ss"), (r"crap", "cr@p"), (r"bastard", "b@stard"), (r"hoe(s)?\b", r"h0e\1"),
          (r"dick", "d1ck"), (r"pussy", "pu$sy"), (r"cock", "c0ck"), (r"\bcum\b", "c*m"), (r"whore", "wh0re"),
          (r"slut", "sl*t"), (r"penis", "p3nis"), (r"vagina", "v@gina"), (r"nipple", "n1pple"), (r"tit(s|ty|ties)?\b", r"t1t\1"),
          (r"sex\b", "s3x"), (r"porn", "p0rn")]

def censor(s):
    for pat, rep in CENSOR:
        s = re.sub(pat, lambda m, r=rep, pat=pat: m.expand(r), s, flags=re.I)
    return s

seen = {}
lines = set()
for f in glob.glob(os.path.join(src, "*.txt")):
    raw = open(f, encoding="utf-8", errors="ignore").read().replace("\r", "")
    chunks = []
    if len(re.findall(r"^\s*-", raw, re.M)) > 20:       # bullet files: one line each
        chunks = [l.lstrip(" -•\t") for l in raw.split("\n")]
    else:                                                # paragraph files
        chunks = [re.sub(r"\s*\n\s*", " ", p) for p in re.split(r"\n\s*\n", raw)]
    for c in chunks:
        c = re.sub(r"\s+", " ", c).strip()
        c = re.sub(r"^[\d\s.)`*_>#-]+", "", c)
        c = re.sub(r"\bnigg(a|uh)s\b", "bros", c, flags=re.I)      # the slur is swapped out, the line stays
        c = re.sub(r"\bnigg(a|uh)\b", "bro", c, flags=re.I)
        c = c.replace("“", '"').replace("”", '"').replace("’", "'")
        if not 12 <= len(c) <= 1200 or DROP.search(c):
            continue
        if sum(ch.isalpha() for ch in c) < len(c) * 0.6:
            continue
        c = censor(c)
        k = re.sub(r"[^a-z0-9]+", "", c.lower())
        if k not in seen:                 # duplicate check: same text ignoring case/punctuation
            seen[k] = c
            lines.add(c)
lines = sorted(lines)
random.Random(1).shuffle(lines)
open(out, "w", encoding="utf-8").write("\n".join(lines) + "\n")
print(len(lines), "lines")
