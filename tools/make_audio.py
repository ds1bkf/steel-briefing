# -*- coding: utf-8 -*-
"""index.html의 낭독 대본을 구글 Text-to-Speech로 합성해 audio.mp3와 chapters.json을 만든다.
   단락별로 따로 합성해 길이를 재고 이어 붙이므로, 각 단락의 시작·끝 시각을 정확히 알 수 있다."""
import base64, http.client, io, json, math, os, re, socket, subprocess, sys, tempfile, time
import urllib.request, urllib.parse, urllib.error
from concurrent.futures import ThreadPoolExecutor

# 섹터별 화자 — 라디오 뉴스처럼 진행자와 리포터를 나눈다.
# 진행자(Sulafat)가 열고 닫으며 날씨·배차를 맡고, 섹터마다 리포터가 바뀐다.
VOICE_BY_GROUP = {
    "intro":    "ko-KR-Chirp3-HD-Sulafat",    # 진행자(여)
    "weather":  "ko-KR-Chirp3-HD-Sulafat",    # 진행자(여)
    "global":   "ko-KR-Chirp3-HD-Charon",     # 세계(남)
    "steel":    "ko-KR-Chirp3-HD-Leda",       # 철강(여)
    "domestic": "ko-KR-Chirp3-HD-Zubenelgenubi", # 국내(남)
    "outro":    "ko-KR-Chirp3-HD-Sulafat",    # 진행자(여) — 오프닝과 동일
}
VOICE_FALLBACK = os.environ.get("TTS_VOICE", "ko-KR-Chirp3-HD-Sulafat")
RATE = float(os.environ.get("TTS_RATE", "1.08"))
LEAD_IN = 1.0        # 도입부 무음(초)
GAP_PARA = 0.5       # 주제와 주제 사이
GAP_SECTION = 1.0    # 섹터가 바뀔 때
API = "https://texttospeech.googleapis.com/v1/text:synthesize"

# 같은 대본도 합성할 때마다 톤과 쉬는 자리가 달라진다(2026-12-24 실측: 최대 20Hz).
# 단락마다 TAKES번 합성해 기준 톤에 가깝고 불필요한 쉼이 적은 것을 고른다.
TAKES = max(1, int(os.environ.get("TTS_TAKES", "3")))
WORKERS = 4
# 섹터별 기준 음높이(Hz). 값이 없으면 그날 합성본들의 중앙값을 기준으로 삼는다.
TARGET_F0 = {"intro": 249, "weather": 227, "global": 121, "steel": 224, "domestic": 144, "outro": 231}

# 구글 API 호출이 일시적으로 끊기는 일이 있다. 재시도가 없으면 단락 하나 때문에
# 런 전체가 죽어 그날 음성이 아예 생성되지 않는다.
RETRIES = 3                  # 최초 시도 실패 후 재시도 횟수
BACKOFF = (2, 5, 10)         # 재시도 전 대기 시간(초)

# ConnectionResetError는 urllib가 URLError로 감싸 올리기도 하고 그대로 올리기도 한다.
TRANSIENT = (urllib.error.URLError, http.client.HTTPException,
             ConnectionError, socket.timeout, TimeoutError)


def transient(e) -> bool:
    """다시 시도해 볼 만한 오류인지 판정한다."""
    # HTTPError는 URLError의 하위 클래스라 먼저 걸러낸다.
    if isinstance(e, urllib.error.HTTPError):
        return e.code == 429 or 500 <= e.code < 600   # 한도 초과·서버 오류만 재시도
    return isinstance(e, TRANSIENT)


def with_retry(what: str, call):
    """call()을 최대 RETRIES회까지 다시 시도한다. 영구 오류는 즉시 올린다."""
    for i in range(RETRIES + 1):
        try:
            return call()
        except Exception as e:
            if i == RETRIES or not transient(e):
                raise
            wait = BACKOFF[min(i, len(BACKOFF) - 1)]
            print("     ! %s 실패(%s: %s) — %d초 뒤 재시도 %d/%d"
                  % (what, type(e).__name__, e, wait, i + 1, RETRIES), flush=True)
            time.sleep(wait)


def access_token(sa: dict) -> str:
    """서비스 계정 JSON으로 OAuth 액세스 토큰을 받는다(외부 라이브러리 없이 처리)."""
    import time
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    def b64(d):
        return base64.urlsafe_b64encode(d).rstrip(b"=")

    now = int(time.time())
    header = b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claim = b64(json.dumps({
        "iss": sa["client_email"],
        "scope": "https://www.googleapis.com/auth/cloud-platform",
        "aud": "https://oauth2.googleapis.com/token",
        "iat": now, "exp": now + 3600,
    }).encode())
    signing_input = header + b"." + claim
    key = serialization.load_pem_private_key(sa["private_key"].encode(), password=None)
    sig = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    jwt = (signing_input + b"." + b64(sig)).decode()

    body = urllib.parse.urlencode({
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": jwt,
    }).encode()
    def call():
        req = urllib.request.Request("https://oauth2.googleapis.com/token", data=body,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)["access_token"]

    return with_retry("토큰 발급", call)


def synthesize(text: str, token: str, voice: str) -> bytes:
    payload = {
        "input": {"text": text},
        "voice": {"languageCode": "ko-KR", "name": voice},
        "audioConfig": {"audioEncoding": "MP3", "speakingRate": RATE},
    }
    def call():
        # 요청 객체는 시도마다 새로 만든다.
        req = urllib.request.Request(API, data=json.dumps(payload).encode(),
                                     headers={"Authorization": "Bearer " + token,
                                              "Content-Type": "application/json; charset=utf-8"})
        with urllib.request.urlopen(req, timeout=120) as r:
            return base64.b64decode(json.load(r)["audioContent"])

    return with_retry("음성 합성 요청", call)


DIGITS = "영일이삼사오육칠팔구"


def sino(n: int) -> str:
    """정수를 한자어 수사로 읽는다(11 -> 십일)."""
    if n == 0:
        return "영"
    out, big = "", 0
    while n:
        n, part = divmod(n, 10000)
        w = ""
        for i, u in enumerate(("", "십", "백", "천")):
            d = part // 10 ** i % 10
            if d:
                w = ("" if d == 1 and i else DIGITS[d]) + u + w
        if w:
            out = w + ("", "만", "억", "조", "경")[big] + out
        big += 1
    return out


def speakable(text: str) -> str:
    """소수점을 마침표로 알아듣고 끊어 읽는 것을 막는다(11.3퍼센트 -> 십일점삼퍼센트)."""
    return re.sub(r"(?<![\d.])(\d{1,12})\.(\d+)(?![\d.])",
                  lambda m: sino(int(m.group(1))) + "점" + "".join(DIGITS[int(c)] for c in m.group(2)),
                  text)


def load_analyzer():
    """음성 분석 도구를 준비한다. 실패하면 None — 첫 합성본을 그대로 쓴다."""
    try:
        try:
            import numpy, parselmouth
        except ImportError:
            subprocess.run([sys.executable, "-m", "pip", "install", "--quiet",
                            "numpy", "praat-parselmouth"], check=True, timeout=180)
            import numpy, parselmouth
        return numpy, parselmouth
    except Exception as e:
        print("     ! 음성 분석 도구 준비 실패(%s) — 첫 합성본을 사용" % type(e).__name__, flush=True)
        return None


def analyze(path: str, tools) -> dict:
    """합성본 하나의 음높이, 문장 안쪽 쉼, 속도 계산용 발화 길이, 잡음 여부를 잰다."""
    np, parselmouth = tools
    sr = 24000
    raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", path, "-f", "s16le",
                                   "-ac", "1", "-ar", str(sr), "-"])
    x = np.frombuffer(raw, dtype=np.int16).astype(np.float64) / 32768
    f = parselmouth.Sound(x, sr).to_pitch(0.01, 70, 400).selected_array["frequency"]
    f0 = float(np.median(f[f > 0]))
    n = sr // 100
    m = len(x) // n
    db = 20 * np.log10(np.sqrt((x[:m * n].reshape(m, n) ** 2).mean(axis=1)) + 1e-9)
    on = np.where(db > db.max() - 35)[0]
    gaps = (np.diff(on) - 1) * 10                      # 발화 사이 무음(ms)
    return {"f0": f0, "pauses": int((gaps >= 250).sum()), "long": int((gaps >= 900).sum()),
            "speech": (on[-1] - on[0] + 1) / 100.0,
            "broken": bool((abs(x) > 0.99).any() or (abs(np.diff(x)) > 0.6).any())}


def cost(a: dict, text: str, f0: float, cps: float) -> float:
    """낮을수록 좋다. 가라앉은 톤은 들뜬 톤보다 무겁게 친다."""
    semi = 12 * math.log(a["f0"] / f0, 2)
    ends = len(re.findall(r"[.?!](?=\s)", text))      # 문장 사이의 정상적인 쉼
    rate = len(re.sub(r"\s", "", text)) / a["speech"]
    return (abs(semi) * (1.5 if semi < 0 else 1.0) + 0.4 * max(0, a["pauses"] - ends)
            + a["long"] + 5 * abs(math.log(rate / cps)) + (100 if a["broken"] else 0))


def median(v):
    v = sorted(v)
    return v[len(v) // 2] if len(v) % 2 else (v[len(v) // 2 - 1] + v[len(v) // 2]) / 2.0


def choose(takes: list, segs: list, texts: list) -> list:
    """단락별 합성본 목록에서 쓸 파일 하나씩을 고른다. 분석이 안 되면 첫 합성본."""
    first = [t[0] for t in takes]
    tools = load_analyzer() if TAKES > 1 else None
    if not tools:
        return first
    try:
        info = [[analyze(p, tools) for p in t] for t in takes]
        by = {}
        for seg, text, t in zip(segs, texts, info):
            g = by.setdefault(seg.get("group", ""), {"f0": [], "cps": []})
            for a in t:
                g["f0"].append(a["f0"])
                g["cps"].append(len(re.sub(r"\s", "", text)) / a["speech"])
        out = []
        for seg, text, t, files in zip(segs, texts, info, takes):
            g = seg.get("group", "")
            f0 = TARGET_F0.get(g) or median(by[g]["f0"])
            c = [cost(a, text, f0, median(by[g]["cps"])) for a in t]
            k = c.index(min(c))
            out.append(files[k])
            print("     %-20s 기준 %3.0fHz | %s | %d번 선택" % (seg.get("label", "")[:20], f0,
                  " / ".join("%.0fHz 쉼%d%s" % (a["f0"], a["pauses"], " 잡음" if a["broken"] else "")
                             for a in t), k + 1), flush=True)
        return out
    except Exception as e:
        print("     ! 음성 분석 실패(%s: %s) — 첫 합성본을 사용" % (type(e).__name__, e), flush=True)
        return first


def duration(path: str) -> float:
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", path])
    return float(out.strip())


def main():
    html = io.open("index.html", encoding="utf-8").read()
    m = re.search(r'<script type="application/json" id="tts-script">(.*?)</script>', html, re.S)
    if not m:
        print("대본 블록을 찾지 못했습니다."); sys.exit(1)
    segs = json.loads(m.group(1))
    if not segs:
        print("대본이 비어 있습니다."); sys.exit(1)

    sa = json.loads(os.environ["GCP_TTS_KEY"])
    token = access_token(sa)
    print("속도 %.2f / 단락 %d개 / 화자 %d명" % (RATE, len(segs), len(set(VOICE_BY_GROUP.values()))))
    for g, v in VOICE_BY_GROUP.items():
        print("   %-9s %s" % (g, v))

    tmp = tempfile.mkdtemp()
    parts, chapters, t = [], [], LEAD_IN   # 앞 무음만큼 밀려서 시작한다
    total_chars = 0

    texts = [speakable(seg["text"].strip()) for seg in segs]
    voices = [seg.get("voice") or VOICE_BY_GROUP.get(seg.get("group"), VOICE_FALLBACK) for seg in segs]

    def make(job):
        i, k = job
        p = os.path.join(tmp, "%02d_%d.mp3" % (i, k))
        try:
            data = synthesize(texts[i], token, voices[i])
        except Exception as e:
            if k == 0:
                raise                      # 첫 합성본은 반드시 있어야 한다
            print("     ! %d번 단락 추가 합성 실패(%s) — 건너뜀" % (i + 1, type(e).__name__), flush=True)
            return None
        with open(p, "wb") as f:
            f.write(data)
        return p

    jobs = [(i, k) for k in range(TAKES) for i in range(len(segs))]
    with ThreadPoolExecutor(WORKERS) as ex:
        made = dict(zip(jobs, ex.map(make, jobs)))
    takes = [[made[i, k] for k in range(TAKES) if made[i, k]] for i in range(len(segs))]
    picked = choose(takes, segs, texts)

    for i, seg in enumerate(segs):
        total_chars += len(texts[i]) * len(takes[i])
        voice, p = voices[i], picked[i]
        d = duration(p)
        nxt = segs[i + 1] if i + 1 < len(segs) else None
        gap = GAP_SECTION if (nxt and nxt.get("group") != seg.get("group")) else GAP_PARA
        chapters.append({"group": seg.get("group", ""), "label": seg.get("label", ""),
                         "start": round(t, 2), "end": round(t + d, 2)})
        t += d + gap
        parts.append((p, gap))
        print("  %2d. %-22s %6.1f초  %s" % (i + 1, seg.get("label", "")[:22], d, voice.split("-")[-1]))

    # 단락 사이에 무음을 끼워 이어 붙인다
    silence = os.path.join(tmp, "sil.mp3")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-t", "1.0",
                    "-i", "anullsrc=r=24000:cl=mono", silence], check=True)
    listfile = os.path.join(tmp, "list.txt")
    with io.open(listfile, "w", encoding="utf-8") as f:
        # 맨 앞 1초 무음: 재생을 누른 직후 오디오 장치가 깨어나며 첫 음절이 잘리는 것을 막는다
        f.write("file '%s'\noutpoint %.2f\n" % (silence, LEAD_IN))
        for idx, (p, gap) in enumerate(parts):
            f.write("file '%s'\n" % p)
            if idx < len(parts) - 1:
                f.write("file '%s'\noutpoint %.2f\n" % (silence, gap))
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
                    "-i", listfile, "-c:a", "libmp3lame", "-b:a", "64k", "-ac", "1",
                    "audio.mp3"], check=True)

    io.open("chapters.json", "w", encoding="utf-8").write(
        json.dumps(chapters, ensure_ascii=False, indent=0))

    size = os.path.getsize("audio.mp3") / 1048576.0
    print("\n생성 완료: audio.mp3 %.1fMB / 총 %.1f분 / 합성 %d자" % (size, t / 60, total_chars))
    print("chapters.json %d개 구간" % len(chapters))


if __name__ == "__main__":
    main()
