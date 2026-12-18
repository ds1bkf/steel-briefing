# -*- coding: utf-8 -*-
"""log/<난수 이름>.json 을 갱신한다. 숫자만 기록하며 개인정보는 다루지 않는다.

출력: {"t":기록시각(초), "a":n, "b":n, "x":{"YYYY-MM-DD":n,...}, "y":{...}}
- 워크플로가 자주 깨워도 MIN_GAP 안이면 조회·커밋 없이 끝낸다.
- 단, KST 날짜가 바뀐 뒤 첫 실행은 전날 값을 확정하려고 간격과 무관하게 기록한다.
- 확정된 지난 날짜는 다시 조회하지 않는다. 조회에 실패한 값은 이전 값을 유지한다.
"""
import io, json, os, sys, time
import urllib.request, urllib.error
from datetime import datetime, timedelta, timezone

NS = "steelbrief-ds1bkf-live"
OUT = "log/ad8a78f70dfa3cae4dd28b92.json"
# 읽기 전용 주소. /hit/ 은 호출할 때마다 값이 1 올라가므로 쓰지 않는다.
GET = "https://abacus.jasoncameron.dev/get/%s/%s"

KST = timezone(timedelta(hours=9))
MIN_GAP = 3 * 3600 - 300   # 약 3시간마다 기록
DAYS = 35                  # 처음 채울 날짜 수
KEEP = 400                 # 보관할 날짜 수
TIMEOUT = 20
BACKOFF = (3, 8, 15)


def fetch(key):
    """정수 또는 None(조회 실패). 키가 없으면(404) 0."""
    for i in range(len(BACKOFF) + 1):
        try:
            req = urllib.request.Request(GET % (NS, key), headers={"User-Agent": "steel-briefing"})
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return max(0, int(json.load(r)["value"]))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return 0
        except Exception:
            pass
        if i < len(BACKOFF):
            time.sleep(BACKOFF[i])
    return None


def load():
    try:
        with io.open(OUT, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d.get("x"), dict) and isinstance(d.get("y"), dict):
            return d
    except Exception:
        pass
    return {"t": 0, "a": None, "b": None, "x": {}, "y": {}}


def main():
    now = int(time.time())
    today = datetime.fromtimestamp(now, KST).date()
    d = load()
    prev_day = datetime.fromtimestamp(d["t"], KST).date() if d["t"] else None
    if prev_day == today and now - d["t"] < MIN_GAP:
        print("간격 미달 - 생략")
        return 0

    fails = 0
    for field, key in (("a", "total"), ("b", "play-total")):
        v = fetch(key)
        if v is None:
            fails += 1
        else:
            d[field] = v
    for field, prefix in (("x", "d-"), ("y", "play-d-")):
        box = d[field]
        for i in range(DAYS):
            day = today - timedelta(days=i)
            ds = day.isoformat()
            # 직전 기록일보다 앞선 날짜는 이미 확정된 값이다
            if ds in box and prev_day is not None and day < prev_day:
                continue
            v = fetch(prefix + ds)
            if v is None:
                fails += 1
                if day != today:
                    box.pop(ds, None)      # 확정하지 못한 지난 날짜는 비워 두고 다음에 다시 받는다
            else:
                box[ds] = v
            time.sleep(0.4)
            if fails >= 6:
                print("조회 실패가 많아 중단 - 기존 파일 유지")
                return 0
        for ds in sorted(box)[:-KEEP]:
            del box[ds]
        d[field] = dict(sorted(box.items()))
    if today.isoformat() not in d["x"] or d["a"] is None:
        print("핵심 값 조회 실패 - 기존 파일 유지")
        return 0

    d["t"] = now
    with io.open(OUT, "w", encoding="utf-8", newline="") as f:
        f.write(json.dumps(d, separators=(",", ":")))
    print("기록 완료, 실패 %d건" % fails)
    return 0


if __name__ == "__main__":
    sys.exit(main())
