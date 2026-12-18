# SPDX-License-Identifier: GPL-3.0-only
"""Lyrics translation.

The whole song goes to the translator in one piece (it needs the context) and is split back onto the lines. Several
services are asked one after another with a short delay and the first usable answer wins; a service that fails is
skipped for a while. The result always has exactly one entry per input line: lines that can't be matched are asked
again one by one and stay empty if that fails too. Translations are cached on disk.

Needs no account: Google, Microsoft Edge, Lingva, LibreTranslate, MyMemory. Any OpenAI-compatible server (Ollama,
OpenRouter, Gemini...) can be added and gives the best lyrics.
"""
import asyncio
import copy
import difflib
import hashlib
import html
import json
import re
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import httpx

# ---- languages (code -> english name), the page has the same list with native names ----
LANGS = {
    "fa": "Persian", "en": "English", "ar": "Arabic", "he": "Hebrew", "tr": "Turkish", "ur": "Urdu",
    "ckb": "Kurdish (Sorani)", "ku": "Kurdish (Kurmanji)", "az": "Azerbaijani", "ps": "Pashto",
    "hy": "Armenian", "ka": "Georgian", "ru": "Russian", "uk": "Ukrainian", "de": "German", "fr": "French",
    "es": "Spanish", "pt": "Portuguese", "it": "Italian", "nl": "Dutch", "sv": "Swedish", "no": "Norwegian",
    "da": "Danish", "fi": "Finnish", "pl": "Polish", "cs": "Czech", "sk": "Slovak", "el": "Greek",
    "ro": "Romanian", "hu": "Hungarian", "bg": "Bulgarian", "sr": "Serbian", "hr": "Croatian", "hi": "Hindi",
    "bn": "Bengali", "ta": "Tamil", "te": "Telugu", "th": "Thai", "vi": "Vietnamese", "id": "Indonesian",
    "ms": "Malay", "fil": "Filipino", "zh-CN": "Chinese (Simplified)", "zh-TW": "Chinese (Traditional)",
    "ja": "Japanese", "ko": "Korean", "sw": "Swahili", "af": "Afrikaans",
}
RTL = {"fa", "ar", "he", "ur", "ckb", "ps"}
_ALIASES = {"zh": "zh-CN", "iw": "he", "tl": "fil", "nb": "no", "nn": "no", "zh-hans": "zh-CN", "zh-hant": "zh-TW",
            "zh-cn": "zh-CN", "zh-tw": "zh-TW"}
_CANON = {k.lower(): k for k in LANGS}


def canon(code):
    """canonical code from the table above, '' if unknown"""
    c = (code or "").strip().replace("_", "-").lower()
    return _ALIASES.get(c) or _CANON.get(c) or ""


def lang_base(code):
    c = (code or "").strip().replace("_", "-").lower()
    c = {"iw": "he", "nb": "no", "nn": "no", "tl": "fil", "jw": "jv"}.get(c, c)
    return c if c == "ckb" else c.split("-")[0]


# codes differ a bit between services
def g_code(c):                                   # Google
    return {"he": "iw", "fil": "tl"}.get(c, c)


def lv_code(c):                                  # Lingva (Google's older codes)
    return {"zh-CN": "zh", "zh-TW": "zh_HANT", "he": "iw", "fil": "tl"}.get(c, c)


def ms_code(c):                                  # Microsoft
    return {"zh-CN": "zh-Hans", "zh-TW": "zh-Hant", "no": "nb", "sr": "sr-Cyrl"}.get(c, c)


MYMEMORY_OK = {"en", "fa", "ar", "he", "tr", "ur", "az", "ru", "uk", "de", "fr", "es", "pt", "it", "nl", "sv", "no",
               "da", "fi", "pl", "cs", "sk", "el", "ro", "hu", "bg", "sr", "hr", "hi", "bn", "ta", "te", "th", "vi",
               "id", "ms", "zh-CN", "zh-TW", "ja", "ko", "sw", "af", "hy", "ka", "ps"}
LIBRE_OK = {"en", "ar", "az", "bg", "bn", "cs", "da", "de", "el", "es", "fa", "fi", "fr", "he", "hi", "hu", "id",
            "it", "ja", "ko", "nl", "no", "pl", "pt", "ro", "ru", "sk", "sv", "th", "tr", "uk", "ur", "vi",
            "zh-CN", "zh-TW", "ms", "ta", "te", "sw", "af", "hr", "sr"}


YANDEX_OK = {"en", "fa", "ar", "he", "tr", "ur", "az", "hy", "ka", "ru", "uk", "de", "fr", "es", "pt", "it", "nl", "sv", "no",
             "da", "fi", "pl", "cs", "sk", "el", "ro", "hu", "bg", "sr", "hr", "hi", "bn", "ta", "te", "th", "vi", "id",
             "ms", "zh-CN", "ja", "ko", "sw", "af", "fil"}


def ya_code(c):
    return {"zh-CN": "zh", "fil": "tl"}.get(c, c)


def lt_code(c):
    return {"zh-CN": "zh", "zh-TW": "zt", "no": "nb"}.get(c, c)


# ---- cheap language guess (only for services that need a source language) ----
_STOP = {
    "en": "the and you your to of in it is that my me on for with this be not but we they love are was i'm don't",
    "es": "el la de que y en los se un las por con no una para es al lo como pero mi te yo tu su si me del",
    "fr": "le la les de des et un une que est je tu il elle nous vous pas pour dans sur avec mon ma ne qui",
    "de": "der die das und ist ich du nicht ein eine zu mit auf für den dem sie wir es von mein dich mich",
    "it": "il lo la le di che e un una per non sono mi ti con del della ma io tu si come più",
    "pt": "o a os as de que e um uma não eu você para com em se meu minha mas por do da no na",
    "nl": "de het een en ik je jij niet dat is van met op voor zijn maar mijn ons wat",
    "tr": "bir ve bu ben sen da de için ne ama çok gibi var yok mi mı değil",
    "sv": "och jag du det att en är på inte som med för men om av har",
    "pl": "i w nie to jest się na że do z ja ty ale jak mi tak co",
}
_STOPSETS = {k: set(v.split()) for k, v in _STOP.items()}


def guess_lang(text):
    """best guess of the language of text (a code from LANGS) or None"""
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return None
    def share(lo, hi):
        return sum(1 for c in letters if lo <= c <= hi) / len(letters)
    if share("\u0600", "\u06ff") > .4:
        if re.search(r"[پچژگ]", text):
            return "fa"
        if re.search(r"[ٹڈڑںے]", text):
            return "ur"
        return "ar"
    if share("\u0590", "\u05ff") > .4:
        return "he"
    if share("\u0400", "\u04ff") > .4:
        return "uk" if re.search(r"[іїєґ]", text.lower()) else "ru"
    if share("\u0370", "\u03ff") > .4:
        return "el"
    if share("\u0900", "\u097f") > .4:
        return "hi"
    if share("\u0e00", "\u0e7f") > .4:
        return "th"
    if share("\uac00", "\ud7af") > .3:
        return "ko"
    if share("\u3040", "\u30ff") > .2:
        return "ja"
    if share("\u4e00", "\u9fff") > .4:
        return "zh-CN"
    words = re.findall(r"[^\W\d_]+(?:'[^\W\d_]+)?", text.lower())
    scores = sorted(((sum(1 for w in words if w in s), k) for k, s in _STOPSETS.items()), reverse=True)
    if scores and scores[0][0] >= 2 and scores[0][0] >= 1.3 * max(1, scores[1][0]):
        return scores[0][1]
    return None


# ---- Line handling ----
BLANK = re.compile(r"^[\s♪♫♬♩·.\-–—…_*]*$")


def clean_in(s):
    s = re.sub(r"\s+", " ", str(s or "").replace("\u00a0", " ")).strip()
    return s[:500]


def nk(s):
    """key that ignores case, spaces and punctuation, so a repeated line shares one translation"""
    if not s or BLANK.match(s):
        return ""
    return re.sub(r"[\W_]+", "", s.casefold())


def clean_out(s):
    s = html.unescape(str(s or ""))
    s = re.sub(r"[\u200b\u2060\ufeff]", "", s)            # keep U+200C / U+200D: Persian needs them
    return re.sub(r"\s+", " ", s).strip()


_FA_MAP = str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک", **{chr(0x660 + i): chr(0x6F0 + i) for i in range(10)}})


_FA = "\u0600-\u06FF"
_FA_PREFIX = re.compile(r"(?<![" + _FA + "\u200c])(ن?می) (?=[" + _FA + "])")                       # می روم -> می‌روم
_FA_SUFFIX = re.compile(r"(?<=[" + _FA + "]) (ها|های|ام|ات|اش|ایم|اید|اند|تر|ترین)(?![" + _FA + "])")   # خانه ام -> خانه‌ام


def fa_fix(s):
    """persian letter forms and digits, half-spaces, persian punctuation"""
    s = s.translate(_FA_MAP)
    if re.search("[" + _FA + "]", s):
        s = _FA_PREFIX.sub("\\1\u200c", s)
        s = _FA_SUFFIX.sub("\u200c\\1", s)
        s = s.replace(",", "،").replace("?", "؟").replace(";", "؛")
        s = re.sub(r"\s+([،؛؟!.:])", r"\1", s)
    return s


NON_LATIN = {"fa", "ar", "he", "ur", "ckb", "ps", "ru", "uk", "bg", "sr", "el", "hy", "ka", "hi", "bn", "ta", "te", "th",
             "zh-CN", "zh-TW", "ja", "ko"}


def looks_untranslated(src, out, tl):
    """target isn't latin script but the result mostly still is: the service gave the line back as it was"""
    if tl not in NON_LATIN or len(src) < 8:
        return False
    letters = [c for c in out if c.isalpha()]
    return bool(letters) and sum(1 for c in letters if "a" <= c.lower() <= "z") / len(letters) > 0.6


def split_count(text, n):
    """split a reply on newlines. anything but exactly n pieces can't be trusted, so don't guess"""
    if n == 1:
        return [text.replace("\n", " ")]
    parts = text.split("\n")
    while parts and not parts[-1].strip():
        parts.pop()
    return parts if len(parts) == n else [None] * n


def gtx_align(texts, data):
    """match google's answer to the lines it was given. it answers with [translated, original] segments and the
        original pieces say which line each translated piece belongs to, even when it joins or splits sentences
    """
    n = len(texts)
    ws = re.compile(r"\s+")
    segs = [(s[0] or "", s[1]) for s in (data[0] or []) if isinstance(s, list) and len(s) > 1 and isinstance(s[1], str)]
    sizes = [len(ws.sub("", t)) for t in texts]
    if not segs or sum(len(ws.sub("", o)) for _, o in segs) != sum(sizes):
        return split_count("".join(t for t, _ in segs), n)        # positions unusable, fall back to counting
    ends, acc = [], 0
    for z in sizes:
        acc += z
        ends.append(acc)
    starts = [e - z for e, z in zip(ends, sizes)]

    def line_at(off):
        for i in range(n):
            if off < ends[i]:
                return i
        return n - 1

    pieces, bad, off = [[] for _ in range(n)], set(), 0
    for tr, orig in segs:
        k = len(ws.sub("", orig))
        if k == 0:
            continue
        a, b = line_at(off), line_at(off + k - 1)
        if a == b:
            pieces[a].append(tr.strip())
        else:                                          # one piece covers several lines
            parts = tr.strip("\n").split("\n")
            if off == starts[a] and off + k == ends[b] and len(parts) == b - a + 1:
                for j, p in enumerate(parts):
                    pieces[a + j].append(p.strip())
            else:
                bad.update(range(a, b + 1))
        off += k
    return [None if (i in bad or not pieces[i]) else " ".join(p for p in pieces[i] if p) or None for i in range(n)]


class ProviderError(Exception):
    pass


class Quota(ProviderError):
    """the free allowance of a service is used up (skip it until it resets)"""


def why(e):
    if isinstance(e, httpx.TimeoutException):
        return "timed out"
    if isinstance(e, httpx.ProxyError):
        return "the proxy refused the connection"
    if isinstance(e, httpx.ConnectError):
        return "could not connect"
    if isinstance(e, httpx.TransportError):
        return "network error"
    if isinstance(e, (ValueError, KeyError, IndexError, TypeError)):
        return "unreadable reply"
    if isinstance(e, ProviderError):
        return str(e) or "failed"
    return type(e).__name__


# ---- Services ----
class Provider:
    id = label = group = ""
    per_line = False          # one request per line (services that cannot take several lines)
    max_size, max_lines, concurrency = 3000, 80, 3

    def __init__(self, eng):
        self.eng = eng

    def supports(self, tl, sl):
        return True

    def weight(self, t):
        return len(quote(t, safe="")) + 3

    def chunks(self, texts):
        out, cur, size = [], [], 0
        for i, t in enumerate(texts):
            w = self.weight(t)
            if cur and (size + w > self.max_size or len(cur) >= self.max_lines):
                out.append(cur)
                cur, size = [], 0
            cur.append(i)
            size += w
        if cur:
            out.append(cur)
        return out

    async def call(self, cli, texts, sl, tl):
        raise NotImplementedError

    async def job(self, cli, texts, sl, tl, single=False, on_part=None):
        """Translate all `texts`; returns (list with None where a line could not be matched, detected language).
        on_part(results so far, detected) is called whenever another piece has arrived."""
        res, det = [None] * len(texts), None
        groups = [[i] for i in range(len(texts))] if (single or self.per_line) else self.chunks(texts)
        sem = asyncio.Semaphore(self.concurrency)

        async def one(idx):
            nonlocal det
            async with sem:
                part, d = await self.call(cli, [texts[i] for i in idx], sl, tl)
                det = det or d
                for i, t in zip(idx, part):
                    res[i] = t
                if on_part:
                    on_part(list(res), det)

        out = await asyncio.gather(*[one(g) for g in groups], return_exceptions=True)
        errs = [e for e in out if isinstance(e, Exception)]
        quota = next((e for e in errs if isinstance(e, Quota)), None)
        if quota:
            raise quota
        if errs and all(v is None for v in res):
            raise errs[0]
        return res, det


class Gtx(Provider):
    group = "google"

    def __init__(self, eng, host, pid, label):
        super().__init__(eng)
        self.host, self.id, self.label = host, pid, label

    async def call(self, cli, texts, sl, tl):
        r = await cli.get(f"https://{self.host}/translate_a/single",
                          params={"client": "gtx", "sl": "auto" if sl == "auto" else g_code(sl), "tl": g_code(tl),
                                  "dt": "t", "q": "\n".join(texts)})
        if r.status_code != 200:
            raise ProviderError(f"HTTP {r.status_code}")
        data = r.json()
        det = data[2] if len(data) > 2 and isinstance(data[2], str) else None
        return gtx_align(texts, data), det


class MsEdge(Provider):
    id, label, group = "microsoft", "Microsoft Translator", "microsoft"
    max_size, max_lines = 4500, 100

    def weight(self, t):
        return len(t)

    async def token(self, cli, fresh=False):
        e = self.eng
        if not fresh and e.ms_token and time.time() < e.ms_exp:
            return e.ms_token
        r = await cli.get("https://edge.microsoft.com/translate/auth")
        if r.status_code != 200 or not r.text.strip():
            raise ProviderError(f"sign-in HTTP {r.status_code}")
        e.ms_token, e.ms_exp = r.text.strip(), time.time() + 480
        return e.ms_token

    async def call(self, cli, texts, sl, tl):
        r = None
        for attempt in (0, 1):
            tok = await self.token(cli, fresh=bool(attempt))
            params = {"api-version": "3.0", "to": ms_code(tl), "includeSentenceLength": "true"}
            if sl != "auto":
                params["from"] = ms_code(sl)
            r = await cli.post("https://api-edge.cognitive.microsofttranslator.com/translate", params=params,
                               json=[{"Text": t} for t in texts], headers={"Authorization": "Bearer " + tok})
            if r.status_code != 401:
                break
        if r.status_code != 200:
            raise ProviderError(f"HTTP {r.status_code}")
        data = r.json()
        if not isinstance(data, list) or len(data) != len(texts):
            raise ProviderError("unexpected reply")
        out, det = [], None
        for it in data:
            tr = it.get("translations") or []
            out.append(tr[0].get("text") if tr else None)
            if not det and isinstance(it.get("detectedLanguage"), dict):
                det = it["detectedLanguage"].get("language")
        return out, det


class Lingva(Provider):
    group = "lingva"
    max_size = 1800

    def __init__(self, eng, base):
        super().__init__(eng)
        self.base = base.rstrip("/")
        host = re.sub(r"^https?://", "", self.base)
        self.id, self.label = "lingva:" + host, f"Lingva ({host})"

    def supports(self, tl, sl):
        return True

    async def call(self, cli, texts, sl, tl):
        q = "\n".join(texts)
        src = "auto" if sl == "auto" else lv_code(sl)
        r = await cli.get(f"{self.base}/api/v1/{src}/{lv_code(tl)}/{quote(q, safe='')}")
        if r.status_code != 200:
            raise ProviderError(f"HTTP {r.status_code}")
        data = r.json()
        text = data.get("translation") if isinstance(data, dict) else None
        if not isinstance(text, str):
            raise ProviderError((data.get("error") if isinstance(data, dict) else None) or "unexpected reply")
        return split_count(text, len(texts)), None


class Libre(Provider):
    group = "libre"
    max_size, max_lines = 4000, 60

    def __init__(self, eng, base, key=""):
        super().__init__(eng)
        self.base, self.key = base.rstrip("/"), key
        host = re.sub(r"^https?://", "", self.base)
        self.id, self.label = "libre:" + host, f"LibreTranslate ({host})"

    def weight(self, t):
        return len(t)

    def supports(self, tl, sl):
        return tl in LIBRE_OK and (sl == "auto" or sl in LIBRE_OK)

    async def call(self, cli, texts, sl, tl):
        body = {"q": texts, "source": "auto" if sl == "auto" else lt_code(sl), "target": lt_code(tl), "format": "text"}
        if self.key:
            body["api_key"] = self.key
        r = await cli.post(self.base + "/translate", json=body)
        if r.status_code == 400 and len(texts) > 1:            # older servers only take one text
            r = await cli.post(self.base + "/translate", json={**body, "q": "\n".join(texts)})
        if r.status_code != 200:
            try:
                msg = r.json().get("error")
            except Exception:
                msg = None
            raise ProviderError(msg or f"HTTP {r.status_code}")
        data = r.json()
        tt = data.get("translatedText")
        det = data.get("detectedLanguage")
        if isinstance(det, list):
            det = det[0] if det else None
        det = det.get("language") if isinstance(det, dict) else None
        if isinstance(tt, list) and len(tt) == len(texts):
            return [x if isinstance(x, str) else None for x in tt], det
        if isinstance(tt, str):
            return split_count(tt, len(texts)), det
        raise ProviderError("unexpected reply")


class Yandex(Provider):
    """yandex's free translate endpoint (the one its android app uses), often reachable where google isn't"""
    id, label, group = "yandex", "Yandex Translate", "yandex"
    max_size, max_lines = 3000, 60

    def supports(self, tl, sl):
        return tl in YANDEX_OK and (sl == "auto" or sl in YANDEX_OK)

    async def call(self, cli, texts, sl, tl):
        lang = ya_code(tl) if sl == "auto" else f"{ya_code(sl)}-{ya_code(tl)}"
        params = [("id", f"{self.eng.ya_ucid}-0-0"), ("srv", "android"), ("lang", lang), ("format", "text")]
        params += [("text", t) for t in texts]
        r = await cli.get("https://translate.yandex.net/api/v1/tr.json/translate", params=params)
        if r.status_code != 200:
            raise ProviderError(f"HTTP {r.status_code}")
        data = r.json()
        if data.get("code") not in (None, 200):
            raise ProviderError(str(data.get("message") or f"error {data.get('code')}")[:80])
        out = data.get("text")
        if not isinstance(out, list) or len(out) != len(texts):
            raise ProviderError("unexpected reply")
        det = data.get("lang") if isinstance(data.get("lang"), str) else None
        return [x if isinstance(x, str) else None for x in out], (det.split("-")[0] if det else None)


class MyMemory(Provider):
    id, label, group = "mymemory", "MyMemory", "mymemory"
    per_line, concurrency = True, 5

    def supports(self, tl, sl):
        return tl in MYMEMORY_OK and (sl == "auto" or sl in MYMEMORY_OK)

    async def job(self, cli, texts, sl, tl, single=False, on_part=None):
        if sl == "auto":                                  # this service needs a source language
            sl = guess_lang(" ".join(texts)) or "Autodetect"
        return await super().job(cli, texts, sl, tl, single, on_part)

    async def call(self, cli, texts, sl, tl):
        t = texts[0]
        if len(t.encode("utf-8")) > 480:
            return [None], None
        params = {"q": t, "langpair": f"{sl}|{tl}"}
        if self.eng.cfg.get("email"):
            params["de"] = self.eng.cfg["email"]
        r = await cli.get("https://api.mymemory.translated.net/get", params=params)
        if r.status_code == 429:
            raise Quota("daily limit reached")
        data = r.json()
        txt = (data.get("responseData") or {}).get("translatedText")
        status = str(data.get("responseStatus", r.status_code))
        if isinstance(txt, str) and "MYMEMORY WARNING" in txt.upper():
            raise Quota("daily limit reached")
        if data.get("quotaFinished"):
            raise Quota("daily limit reached")
        if status != "200" or not isinstance(txt, str):
            raise ProviderError(str(data.get("responseDetails") or f"HTTP {status}")[:80])
        return [txt], None


# ---- AI (any OpenAI-compatible chat endpoint) ----
AI_SYSTEM = (
    "You are an award-winning lyrics translator. Translate song lyrics so they read the way a native speaker of the "
    "target language would write and feel them: carry over the meaning, the emotion and the imagery, turn idioms and "
    "metaphors into the natural expression of the target language, and never translate word by word or sound like a "
    "dictionary or a formal document. Use a warm, natural register that fits the mood of the song. Use the whole song "
    "as context (who is speaking, to whom, the story). Keep exactly one output line per input line: never merge, split, "
    "skip or reorder lines. Interjections and vocal sounds (oh, yeah, la la) may stay or be replaced by a natural "
    "equivalent. Keep proper names. Do not add notes, explanations or advertising. Reply with JSON only.")
STYLE_HINTS = {
    "fa": ("Write fluent, natural, emotional Persian, like a native Persian lyricist or a good subtitle translator: "
           "flowing spoken-literary register, no stiff bookish phrasing and no calques from English. Use the half-space "
           "(ZWNJ, U+200C) correctly in words like می‌روم and خانه‌ی. Tone examples (do not copy them): "
           "\"I'm falling apart\" -> «دارم از هم می‌پاشم» (not «من در حال از هم پاشیدن هستم»); "
           "\"Don't let me go\" -> «رهایم نکن»; \"I miss you\" -> «دلم برایت تنگ شده»."),
    "ar": "Write natural, fluent Arabic that sounds like a song, not a news report; prefer simple, expressive wording.",
    "he": "Write natural, fluent Hebrew that sounds like a song, not a formal text.",
    "tr": "Write natural, fluent Turkish, like a native songwriter would.",
}


def parse_ai(text, ids):
    """model json -> ({id: translation}, detected language). copes with code fences and thinking tags"""
    s = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()
    s = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", s).strip()
    a, b = s.find("{"), s.find("[")
    if a < 0 or (0 <= b < a):                          # a bare list comes first
        i, j = b, s.rfind("]")
    else:
        i, j = a, s.rfind("}")
    if i < 0 or j <= i:
        raise ValueError("no JSON")
    data = json.loads(s[i:j + 1])
    det = data.get("source") if isinstance(data, dict) and isinstance(data.get("source"), str) else None
    lines = data.get("lines", data) if isinstance(data, dict) else data
    out = {}
    if isinstance(lines, dict):
        for k, v in lines.items():
            if str(k).strip().isdigit() and isinstance(v, str):
                out[int(str(k).strip())] = v
    elif isinstance(lines, list):
        if lines and all(isinstance(x, dict) for x in lines):
            for x in lines:
                k, v = x.get("id"), x.get("t", x.get("text", x.get("translation")))
                if str(k).strip().isdigit() and isinstance(v, str):
                    out[int(str(k).strip())] = v
        elif all(isinstance(x, str) for x in lines) and len(lines) == len(ids):
            out = dict(zip(sorted(ids), lines))
    return out, det


_PAIR = re.compile(r'"(\d+)"\s*:\s*"((?:[^"\\]|\\.)*)"')


def ai_prompt(items, need, tl, sl, title, artist):
    src = "detect it from the lyrics" if sl == "auto" else LANGS.get(sl, sl)
    listing = "\n".join(f"{i}: {t}" for i, t in items)
    ask = ""
    if len(need) < len(items):
        ask = (f"\nOnly translate these ids: {', '.join(str(i) for i in sorted(need))}. "
               "The other lines are context and must not be returned.")
    hint = STYLE_HINTS.get(tl, "")
    return (f"Song: {title or 'unknown'}{' - ' + artist if artist else ''}\n"
            f"Target language: {LANGS.get(tl, tl)}\nSource language: {src}\n"
            f"{('Style: ' + hint + chr(10)) if hint else ''}\nLyrics (id: text):\n{listing}\n"
            f"{ask}\nReturn a JSON object {{\"source\": \"<ISO 639-1 code of the original language>\", "
            f"\"lines\": {{\"<id>\": \"<translation>\"}}}} with the requested ids, one entry per line, in order.")


def _api_error(r_json, status):
    try:
        m = r_json.get("error")
        m = m.get("message") if isinstance(m, dict) else m
    except Exception:
        m = None
    err = ProviderError(str(m or f"HTTP {status}")[:90])
    err.status = status                                     # retry depends on the status code, not on the wording
    return err


async def ai_call(ai, cli, items, need, tl, sl, title, artist, timeout, on_part=None):
    """items: [(id, text)] for the whole song, need: ids that must be translated, ai: base/model/key.
        with on_part the answer is streamed and each finished line is reported as it comes: on_part({id: text})
    """
    base = ai["base"].rstrip("/")
    url = base if base.endswith("/chat/completions") else base + "/chat/completions"
    headers = {"Authorization": "Bearer " + ai["key"]} if ai.get("key") else {}
    to = httpx.Timeout(timeout, connect=5.0)
    payload = {"model": ai["model"], "temperature": 0.5,
               "messages": [{"role": "system", "content": AI_SYSTEM},
                            {"role": "user", "content": ai_prompt(items, need, tl, sl, title, artist)}]}
    ids = [i for i, _ in items]
    if on_part:
        try:
            return await _ai_stream(url, headers, to, payload, cli, ids, need, on_part)
        except ProviderError as e:
            if getattr(e, "status", None) not in (400, 422):
                raise                                           # a server that can't stream is asked again without
    r = await cli.post(url, headers=headers, timeout=to, json={**payload, "stream": False})
    if r.status_code != 200:
        try:
            body = r.json()
        except Exception:
            body = {}
        raise _api_error(body, r.status_code)
    content = r.json()["choices"][0]["message"]["content"]
    got, det = parse_ai(content, ids)
    return {i: v for i, v in got.items() if i in need}, det


async def _ai_stream(url, headers, to, payload, cli, ids, need, on_part):
    buf, raw, seen = "", "", {}
    async with cli.stream("POST", url, headers=headers, timeout=to, json={**payload, "stream": True}) as r:
        if r.status_code != 200:
            body = await r.aread()
            try:
                j = json.loads(body)
            except Exception:
                j = {}
            raise _api_error(j, r.status_code)
        async for line in r.aiter_lines():
            line = line.strip()
            if line.startswith("data:"):
                line = line[5:].strip()
            if not line or line == "[DONE]":
                continue
            try:
                d = json.loads(line)
            except ValueError:
                raw += line + "\n"                              # not a stream after all: a plain JSON body
                continue
            ch = (d.get("choices") or [{}])[0] if isinstance(d, dict) else {}
            delta = ((ch.get("delta") or ch.get("message") or {}).get("content")) or ""
            if not delta:
                continue
            buf += delta
            fresh = {}
            for m in _PAIR.finditer(buf):                       # only lines that are complete (closing quote seen)
                i = int(m.group(1))
                if i in need and i not in seen:
                    try:
                        seen[i] = fresh[i] = json.loads('"' + m.group(2) + '"')
                    except ValueError:
                        pass
            if fresh:
                on_part(dict(fresh))
    if not buf and raw:
        try:
            buf = json.loads(raw)["choices"][0]["message"]["content"]
        except Exception:
            buf = raw
    if not buf:
        raise ProviderError("no usable answer")
    got, det = parse_ai(buf, ids)
    return {i: v for i, v in {**seen, **got}.items() if i in need}, det


# ---- Engine ----
STAGGER = 0.25           # next service starts this long after the previous one (right away if that one fails)
MAX_PARALLEL = 6         # at most this many services at the same moment
JOB_DEADLINE = 28.0
AI_TIMEOUT = 60.0
BASIC = {"MyMemory"}      # services whose translations are only basic (word for word, no context)
MIN_COVER = 0.8          # a service that translated at least this share of the lines wins the race
LINGVA_DEFAULT = ["https://lingva.ml", "https://translate.plausibility.cloud", "https://lingva.lunar.icu",
                  "https://lingva.garudalinux.org", "https://translate.igna.wtf"]
LIBRE_DEFAULT = ["https://translate.terraprint.co", "https://lt.vern.cc", "https://libretranslate.de",
                 "https://translate.argosopentech.com"]
GROUPS = ("google", "microsoft", "yandex", "lingva", "libre", "mymemory", "freeai")
# free ai service, no account needed (openai-compatible). used when you haven't set up your own
FREE_AI = {"base": "https://text.pollinations.ai/openai", "model": "openai", "key": "", "label": "Pollinations AI", "timeout": 45.0}
URL_RE = re.compile(r"^https?://[^\s|]+$", re.I)


def default_cfg():
    return {"enabled": {g: True for g in GROUPS}, "lingva": [], "libre": [], "email": "", "free_model": "",
            "ai": {"on": False, "base": "", "model": "", "key": ""}}


class Translator:
    def __init__(self, cache_dir, client_factory, proxy_active=lambda: False):
        self.dir = Path(cache_dir)
        self.client_factory = client_factory           # client_factory(direct: bool) -> httpx.AsyncClient
        self.proxy_active = proxy_active
        self.cfg_file, self.cache_file = self.dir / "translate.json", self.dir / "translations.json"
        self.cfg = default_cfg()
        try:
            c = json.loads(self.cfg_file.read_text("utf-8"))
            for k in ("enabled", "ai"):
                if isinstance(c.get(k), dict):
                    self.cfg[k].update(c[k])
            for k in ("lingva", "libre"):
                if isinstance(c.get(k), list):
                    self.cfg[k] = c[k]
            self.cfg["email"] = c.get("email") or ""
            self.cfg["free_model"] = c.get("free_model") or ""
        except Exception:
            pass
        try:
            self.songs = json.loads(self.cache_file.read_text("utf-8")).get("songs", {})
        except Exception:
            self.songs = {}
        self.mem = {}                                  # (language, line key) -> translation, this session
        self.health = {}                               # service id -> {"fails", "until"} (this session)
        self.stats_file = self.dir / "translate_stats.json"
        try:                                           # which services worked last time, and how fast
            self.stats = json.loads(self.stats_file.read_text("utf-8"))
        except Exception:
            self.stats = {}
        self._stats_dirty = False
        self.ms_token, self.ms_exp = None, 0.0
        self.ya_ucid = uuid.uuid4().hex
        self.ai_down_until = 0.0                       # the free ai answered badly or not at all, leave it alone for a while

    # ---- settings ----
    def _save_cfg(self):
        try:
            tmp = self.cfg_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.cfg, ensure_ascii=False), "utf-8")
            tmp.replace(self.cfg_file)
        except OSError:
            pass

    def public_config(self):
        ai = self.cfg["ai"]
        return {"enabled": dict(self.cfg["enabled"]),
                "lingva": "\n".join(self.cfg["lingva"]),
                "libre": "\n".join(f"{x['url']}|{x['key']}" if x.get("key") else x["url"] for x in self.cfg["libre"]),
                "email": self.cfg["email"], "free_model": self.cfg.get("free_model") or "", "free_model_default": FREE_AI["model"],
                "ai": {"on": bool(ai["on"]), "base": ai["base"], "model": ai["model"], "has_key": bool(ai.get("key"))},
                "defaults": {"lingva": LINGVA_DEFAULT, "libre": LIBRE_DEFAULT}}

    def update_config(self, body):
        """partial update. returns an error text or None (nothing changes on error)"""
        c = copy.deepcopy(self.cfg)
        en = body.get("enabled")
        if isinstance(en, dict):
            for g in GROUPS:
                if g in en:
                    c["enabled"][g] = bool(en[g])
        if isinstance(body.get("lingva"), str):
            urls = [u.strip().rstrip("/") for u in body["lingva"].splitlines() if u.strip()]
            if any(not URL_RE.match(u) for u in urls):
                return "Server addresses must start with http:// or https:// (one per line)."
            c["lingva"] = list(dict.fromkeys(urls))[:10]
        if isinstance(body.get("libre"), str):
            out = []
            for line in body["libre"].splitlines():
                line = line.strip()
                if not line:
                    continue
                url, _, key = line.partition("|")
                url = url.strip().rstrip("/")
                if not URL_RE.match(url):
                    return "Server addresses must start with http:// or https:// (one per line, optional |apikey)."
                out.append({"url": url, "key": key.strip()})
            c["libre"] = out[:10]
        if isinstance(body.get("email"), str):
            e = body["email"].strip()
            if e and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", e):
                return "That doesn't look like an email address."
            c["email"] = e
        if isinstance(body.get("free_model"), str):
            m = body["free_model"].strip()
            if m and not re.match(r"^[A-Za-z0-9._:/\-]{1,60}$", m):
                return "That model name has characters a model name does not have."
            c["free_model"] = m
        ai = c["ai"]
        if isinstance(body.get("ai_base"), str):
            b = body["ai_base"].strip()
            if b and not re.match(r"^https?://\S+$", b, re.I):
                return "The AI server address must start with http:// or https://"
            ai["base"] = b
        if isinstance(body.get("ai_model"), str):
            ai["model"] = body["ai_model"].strip()[:120]
        if isinstance(body.get("ai_key"), str) and body["ai_key"].strip():
            ai["key"] = body["ai_key"].strip()
        if body.get("ai_key_clear"):
            ai["key"] = ""
        if "ai_on" in body:
            ai["on"] = bool(body["ai_on"])
        if ai["on"] and not (ai["base"] and ai["model"]):
            return "Fill in the AI server address and model first."
        self.cfg = c
        self._save_cfg()
        self.ms_token = None
        return None

    # ---- services ----
    def providers(self):
        en, c = self.cfg["enabled"], self.cfg
        out = []
        if en.get("google", True):
            out += [Gtx(self, "translate.googleapis.com", "google", "Google Translate"),
                    Gtx(self, "translate.google.com", "google-alt", "Google Translate (alternate address)")]
        if en.get("microsoft", True):
            out.append(MsEdge(self))
        if en.get("yandex", True):
            out.append(Yandex(self))
        if en.get("lingva", True):
            out += [Lingva(self, u) for u in dict.fromkeys(c["lingva"] + LINGVA_DEFAULT)]
        if en.get("libre", True):
            keyed = {x["url"]: x.get("key", "") for x in c["libre"]}
            out += [Libre(self, u, keyed.get(u, "")) for u in dict.fromkeys(list(keyed) + LIBRE_DEFAULT)]
        if en.get("mymemory", True):
            out.append(MyMemory(self))
        return out

    def _cooling(self, pid):
        return self.health.get(pid, {}).get("until", 0) > time.time()

    def _rank(self, p):
        """services that worked recently (fastest first), then unknown ones, then the ones that failed last time"""
        if self._cooling(p.id):
            return 3, 0
        st, now = self.stats.get(p.id) or {}, time.time()
        ok, bad = st.get("ok", 0), st.get("fail", 0)
        if ok and ok >= bad and now - ok < 14 * 86400:
            return 0, st.get("ms", 3000)
        if bad and bad > ok and now - bad < 86400:
            return 2, 0
        return 1, 0

    def _ordered(self, provs, tl, sl, force):
        ranked = sorted((p for p in provs if p.supports(tl, sl)), key=self._rank)      # stable: ties keep the built-in order
        if force and len(ranked) > 1 and self._rank(ranked[0])[0] < 2:               # "translate again" asks a different service first
            top = ranked.pop(0)
            ranked.insert(next((k for k, p in enumerate(ranked) if self._rank(p)[0] >= 2), len(ranked)), top)
        return ranked

    def _note(self, pid, ok, quota=False, ms=None, cool=True):
        h, st, now = self.health.setdefault(pid, {"fails": 0, "until": 0}), self.stats.setdefault(pid, {}), time.time()
        if ok:
            h["fails"], h["until"] = 0, 0
            st["ok"] = now
            if ms is not None:
                st["ms"] = round((st["ms"] + ms) / 2) if st.get("ms") else ms
        else:
            st["fail"] = now
            if cool and quota:
                h["until"] = now + 6 * 3600
            elif cool:
                h["fails"] += 1
                if h["fails"] >= 2:
                    h["until"] = now + 300
        self._stats_dirty = True

    def _save_stats(self):
        if not self._stats_dirty:
            return
        self._stats_dirty = False
        try:
            tmp = self.stats_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.stats), "utf-8")
            tmp.replace(self.stats_file)
        except OSError:
            pass

    async def _attempt(self, p, texts, sl, tl, single, on_part=None):
        """one service through the proxy from settings; a dead proxy falls back to a direct connection"""
        retry_direct = False
        async with self.client_factory(False) as cli:
            try:
                return await p.job(cli, texts, sl, tl, single, on_part)
            except (httpx.ProxyError, httpx.ConnectError, httpx.ConnectTimeout) as e:
                if not self.proxy_active():
                    raise
                retry_direct = True
        if retry_direct:
            async with self.client_factory(True) as cli:
                return await p.job(cli, texts, sl, tl, single, on_part)

    async def _race(self, texts, sl, tl, provs, single=False, deadline=None, on_progress=None):
        """staggered race. returns (found {index: text}, detected, first answering service, notes).
                on_progress(found, detected, label) is called whenever a service brings new lines
        """
        loop = asyncio.get_running_loop()
        end = loop.time() + (deadline or JOB_DEADLINE)
        queue, running, notes = list(provs), {}, []
        found, det, win = {}, None, None
        n = len(texts)

        def part_progress(p, res, d):                    # lines of a slow service appear as they arrive
            nonlocal det
            new = {i: clean_out(x) for i, x in enumerate(res) if x and clean_out(x) and i not in found}
            if not new:
                return
            found.update(new)
            det = det or d
            if on_progress:
                on_progress(dict(found), det, p.label)

        def launch():
            p = queue.pop(0)
            running[asyncio.ensure_future(self._attempt(p, texts, sl, tl, single, lambda r, d, p=p: part_progress(p, r, d)))] = (p, loop.time())

        if not queue:
            return found, det, win, ["no translation service is switched on"]
        launch()
        nxt = loop.time() + STAGGER
        try:
            while running or queue:
                if loop.time() >= end:
                    notes.append("the time limit passed")
                    break
                if not running:
                    launch()
                    nxt = loop.time() + STAGGER
                wait = min(end, nxt if queue else end) - loop.time()
                done, _ = await asyncio.wait(list(running), timeout=max(0.02, wait), return_when=asyncio.FIRST_COMPLETED)
                failed = False
                for t in done:
                    p, t0 = running.pop(t)
                    try:
                        res, d = t.result()
                    except Exception as e:
                        self._note(p.id, False, quota=isinstance(e, Quota))
                        notes.append(f"{p.label}: {why(e)}")
                        failed = True
                        continue
                    got = {i: clean_out(x) for i, x in enumerate(res) if x and clean_out(x)}
                    for i, x in got.items():
                        found.setdefault(i, x)
                    det = det or d
                    if got:
                        self._note(p.id, True, ms=round((loop.time() - t0) * 1000))
                        win = win or p.label
                        if on_progress:
                            on_progress(dict(found), det, p.label)
                    else:
                        self._note(p.id, False)
                        notes.append(f"{p.label}: no usable answer")
                        failed = True
                    if len(found) >= MIN_COVER * n:
                        return found, det, win, notes
                if queue and (failed or (not done and loop.time() >= nxt)):
                    if failed or len(running) < MAX_PARALLEL:
                        launch()
                    nxt = loop.time() + STAGGER
        finally:
            for t in running:
                t.cancel()
            await asyncio.gather(*running, return_exceptions=True)
        return found, det, win, notes

    def ai_source(self):
        """your own ai if it is set up, otherwise the free one (unless it's switched off)"""
        ai = self.cfg["ai"]
        if ai["on"] and ai["base"] and ai["model"]:
            return {"base": ai["base"], "model": ai["model"], "key": ai.get("key", ""), "label": f"AI ({ai['model']})",
                    "timeout": AI_TIMEOUT, "own": True}
        if self.cfg["enabled"].get("freeai", True) and time.time() >= self.ai_down_until:
            return {**FREE_AI, "model": self.cfg.get("free_model") or FREE_AI["model"], "own": False}
        return None

    async def _ai(self, src, items, need, tl, sl, title, artist, on_part=None):
        got, det, note = {}, None, None
        try:
            retry_direct = False
            async with self.client_factory(False) as cli:
                try:
                    got, det = await ai_call(src, cli, items, need, tl, sl, title, artist, src["timeout"], on_part)
                except (httpx.ProxyError, httpx.ConnectError, httpx.ConnectTimeout):
                    if not self.proxy_active():
                        raise
                    retry_direct = True
            if retry_direct:
                async with self.client_factory(True) as cli:
                    got, det = await ai_call(src, cli, items, need, tl, sl, title, artist, src["timeout"], on_part)
            if not got:
                raise ProviderError("no usable answer")
        except Exception as e:
            note = f"{src['label']}: {why(e)}"
            if not src.get("own"):
                self.ai_down_until = time.time() + 600
        return {i: clean_out(v) for i, v in got.items() if clean_out(v)}, det, note

    # ---- cache ----
    def _save_cache(self):
        if len(self.songs) > 300:
            for k in sorted(self.songs, key=lambda k: self.songs[k].get("ts", 0))[:len(self.songs) - 300]:
                del self.songs[k]
        try:
            tmp = self.cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"v": 1, "songs": self.songs}, ensure_ascii=False), "utf-8")
            tmp.replace(self.cache_file)
        except OSError:
            pass

    def clear_cache(self):
        n = len(self.songs)
        self.songs, self.mem = {}, {}
        self._save_cache()
        return n

    # ---- main entry ----
    async def translate(self, lines, tl, sl="auto", title="", artist="", force=False):
        """the finished translation in one go (the page uses translate_iter to show it while it arrives)"""
        last = None
        async for ev in self.translate_iter(lines, tl, sl, title, artist, force):
            last = ev
        return last

    async def translate_iter(self, lines, tl, sl="auto", title="", artist="", force=False):
        """yields the best translation so far, again and again as it improves; the last one has final=True.
                saved lines first, then the first service that answers, then better results (ai) and re-asked lines.
                closing the generator stops every request
        """
        tl = canon(tl)
        sl = "auto" if (sl or "auto") == "auto" else canon(sl) or "auto"
        if not tl:
            yield {"error": "That language isn't supported.", "final": True}
            return
        cleaned = [clean_in(x) for x in lines]
        keys = [nk(c) for c in cleaned]
        order, first = [], {}
        for i, k in enumerate(keys):
            if k and k not in first:
                first[k] = i
                order.append(k)
        if not order:
            yield {"lines": [""] * len(lines), "src": None, "provider": None, "cached": True, "same": False,
                   "partial": 0, "notes": [], "final": True}
            return
        async for ev in self._work_iter(cleaned, keys, order, first, tl, sl, title, artist, force):
            yield ev

    def _song_key(self, tl, sl, title, artist, order):
        base = f"{tl}|{sl}|"
        if title.strip():
            return base + nk(artist) + "|" + nk(title)
        return base + "#" + hashlib.sha1("\n".join(order).encode("utf-8")).hexdigest()[:16]

    @staticmethod
    async def _stop(tasks):
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _work_iter(self, cleaned, keys, order, first, tl, sl, title, artist, force):
        ckey = self._song_key(tl, sl, title, artist, order)
        entry = self.songs.get(ckey)
        known = {}
        if not force:
            have = (entry or {}).get("lines", {})
            for k in order:
                t = have.get(k) or self.mem.get((tl, k))
                if t:
                    known[k] = t
            for k in order:                                           # same song from another lyrics source: near-identical lines
                if k in known or not have:
                    continue
                for hk, ht in have.items():
                    if abs(len(hk) - len(k)) <= max(3, len(k) // 5):
                        m = difflib.SequenceMatcher(None, k, hk)
                        if m.real_quick_ratio() >= 0.9 and m.quick_ratio() >= 0.9 and m.ratio() >= 0.9:
                            known[k] = ht
                            break
        unknown = [k for k in order if k not in known]
        src = (entry or {}).get("src")
        cached_provider = (entry or {}).get("provider")
        notes = []
        fix = fa_fix if tl == "fa" else (lambda t: t)
        ai_src = self.ai_source()
        # a saved translation from a basic service gets improved by the ai if there is one
        upgrade = bool(not unknown and not force and entry and cached_provider in BASIC and ai_src)

        def compose(got, provider, src_, final, cached=False):
            merged = {**known, **got}
            return {"lines": [merged.get(k, "") if k else "" for k in keys], "src": src_, "provider": provider,
                    "cached": cached, "same": bool(src_) and lang_base(src_) == lang_base(tl),
                    "partial": sum(1 for k in keys if k and k not in merged), "notes": list(notes), "final": final,
                    "basic": (provider or "") in BASIC}

        if (not unknown and not upgrade) or (entry and entry.get("same") and not force):
            if entry is not None:
                entry["ts"] = time.time()
            yield compose({}, cached_provider, src, True, cached=True)
            return
        if known:
            yield compose({}, cached_provider, src, False, cached=upgrade)   # what is already saved appears at once

        texts_all = [cleaned[first[k]] for k in order]
        pos = {k: i for i, k in enumerate(order)}
        ai_keys = list(order) if upgrade else list(unknown)
        mt, ai, st = {}, {}, {"src": src, "mt": None}
        changed = asyncio.Event()
        mt_task = None

        def progress(left):
            def cb(found, det, label_):
                for i, t in found.items():
                    mt[left[i]] = fix(t)
                st["mt"] = st["mt"] or label_
                st["src"] = st["src"] or det
                changed.set()
            return cb

        async def run_mt():
            left = list(unknown)
            provs = self._ordered(self.providers(), tl, sl, force)
            _f, _d, _w, n2 = await self._race([cleaned[first[k]] for k in left], sl, tl, provs, on_progress=progress(left))
            notes.extend(n2)
            left2 = [k for k in left if k not in mt]
            if left2 and mt:                                           # rescue: unmatched lines, one request per line
                await self._race([cleaned[first[k]] for k in left2], sl, tl, provs, single=True, deadline=15,
                                 on_progress=progress(left2))

        key_of = {pos[k] + 1: k for k in order}

        def take_ai(part):                                             # AI lines as they are written (or all at the end)
            for i, t in part.items():
                k = key_of.get(i)
                t = fix(clean_out(t))
                if k and t and not looks_untranslated(cleaned[first[k]], t, tl):    # a line left in English is not a translation
                    ai[k] = t
            changed.set()

        async def run_ai():
            res, det, note = await self._ai(ai_src, [(pos[k] + 1, texts_all[pos[k]]) for k in order],
                                            {pos[k] + 1 for k in ai_keys}, tl, sl, title, artist, on_part=take_ai)
            if note:
                notes.append(note)
            take_ai(res)
            st["src"] = st["src"] or (det if ai else None)
            if len(ai) >= len(ai_keys) and mt_task is not None:
                mt_task.cancel()                                       # the AI covered everything: nothing left to add
            changed.set()

        def label():
            if ai and len(ai) * 2 >= len(set(ai) | set(mt)):
                return ai_src["label"]
            return st["mt"] or cached_provider

        def persist(got, write):
            if not got:
                return
            ent = self.songs.setdefault(ckey, {"tl": tl, "lines": {}, "ts": 0})
            ent["lines"].update(got)
            ent.update({"src": st["src"], "provider": label(), "ts": time.time()})
            if st["src"] and lang_base(st["src"]) == lang_base(tl):
                ent["same"] = True
            for k, v in got.items():
                self.mem[(tl, k)] = v
            if len(self.mem) > 6000:
                for k in list(self.mem)[:1500]:
                    del self.mem[k]
            if write and len(ent["lines"]) >= 0.9 * len(order):
                self._save_cache()

        tasks = []
        if unknown:
            mt_task = asyncio.ensure_future(run_mt())
            tasks.append(mt_task)
        if ai_src:
            tasks.append(asyncio.ensure_future(run_ai()))
        for t in tasks:
            t.add_done_callback(lambda _t: changed.set())
        last, saved = None, False
        try:
            while True:
                await changed.wait()
                changed.clear()
                finished = all(t.done() for t in tasks)
                got = {**mt, **ai}                                     # AI wins where both have a line
                ev = compose(got, label(), st["src"], False)
                if got:
                    persist(got, write=not saved)
                    saved = saved or len(got) + len(known) >= 0.9 * len(order)
                    sig = (tuple(ev["lines"]), ev["same"])
                    if sig != last:
                        last = sig
                        yield ev                                       # best translation so far, shown immediately
                        if not all(t.done() for t in tasks):
                            await asyncio.sleep(0.3)                   # lines arriving one by one are shown in batches
                if (ev["same"] and got) or finished:
                    break
            await self._stop(tasks)
            got = {**mt, **ai}
            if not got:
                if known:
                    yield compose({}, cached_provider, src, True, cached=True)
                else:
                    yield {"error": "No translation service answered. " + ("; ".join(dict.fromkeys(notes)) or "no answer"),
                           "notes": notes, "final": True}
                return
            persist(got, write=True)
            yield compose(got, label(), st["src"], True)
        finally:
            await self._stop(tasks)
            self._save_stats()

    # ---- "Test services" ----
    async def test(self, tl="fa"):
        tl = canon(tl) or "fa"
        if tl == "en":
            tl = "fa"                                   # the sample sentences are English
        sample = ["Hello, how are you?", "I miss you"]
        provs = [p for p in self.providers() if p.supports(tl, "en")]

        async def one(p):
            t0 = time.time()
            try:
                res, _ = await asyncio.wait_for(self._attempt(p, sample, "en", tl, False), 9)
                ok = all(x and clean_out(x) for x in res)
                ms = round((time.time() - t0) * 1000)
                self._note(p.id, ok, ms=ms if ok else None, cool=False)
                return {"id": p.id, "label": p.label, "ok": ok, "ms": ms, "error": None if ok else "unusable answer"}
            except Exception as e:
                self._note(p.id, False, cool=False)
                return {"id": p.id, "label": p.label, "ok": False, "ms": None, "error": why(e)}

        async def ai_one(aid, a):
            t0 = time.time()
            try:
                async with self.client_factory(False) as cli:
                    got, _ = await asyncio.wait_for(
                        ai_call(a, cli, [(1, sample[0]), (2, sample[1])], {1, 2}, tl, "en", "", "", a["timeout"]), a["timeout"] + 2)
                ok = len(got) == 2
                if ok and aid == "freeai":
                    self.ai_down_until = 0.0
                return {"id": aid, "label": a["label"], "ok": ok, "ms": round((time.time() - t0) * 1000),
                        "error": None if ok else "unusable answer"}
            except Exception as e:
                return {"id": aid, "label": a["label"], "ok": False, "ms": None, "error": why(e)}

        jobs = [one(p) for p in provs]
        ai = self.cfg["ai"]
        if ai["base"] and ai["model"]:
            jobs.append(ai_one("ai", {"base": ai["base"], "model": ai["model"], "key": ai.get("key", ""),
                                      "label": f"AI ({ai['model']})", "timeout": AI_TIMEOUT}))
        if self.cfg["enabled"].get("freeai", True):
            jobs.append(ai_one("freeai", FREE_AI))
        out = await asyncio.gather(*jobs)
        self._save_stats()
        return out
