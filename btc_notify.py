"""4시간봉 돈치안 돌파 전략(strategy.py)의 신호·추가 진입·손절 갱신·청산을 텔레그램으로 보낸다.

GitHub Actions가 몇 분~30분마다 실행한다. 매번 4시간봉으로 규칙을 처음부터 재현해 지금 포지션 상태를 구하고,
아직 보내지 않은 일만 보낸다. 환경변수:
  TELEGRAM_TOKEN    봇 토큰 (없으면 메시지를 보내지 않고 화면에만 출력)
  TELEGRAM_CHAT_ID  받을 채팅 id (없으면 봇에게 최근 24시간 안에 말을 건 채팅을 찾아 사용)
보낸 신호와 하루 한 번 상태 알림 기록은 state.json에 남겨 같은 알림을 두 번 보내지 않는다.
"""
import calendar
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request

import btc_signals as bs
import strategy as stg

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
KST = 9 * 3600
TF = "4H"
BAR_MS = bs.TF_MS[TF]
# 이보다 오래된 일은 처음 실행할 때 보내지 않고 기록만 (실행이 늦어져도 놓치지 않을 만큼 넉넉히)
LOOKBACK_MS = 3 * BAR_MS
HEARTBEAT_HOUR_KST = 9
# 누적 성적을 세기 시작한 날 (텔레그램 알림을 처음 켠 날, 한국 시간). 이 시각 뒤에 마감한 봉의 신호부터 센다
TRACK_FROM_MS = (calendar.timegm(time.strptime("2026-10-25", "%Y-%m-%d")) - KST) * 1000
CALENDAR_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "calendar.json")
NAMES = {1: "상승", -1: "하락", 0: "횡보"}


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"sent": [], "heartbeat": ""}


def save_state(st):
    st["sent"] = st["sent"][-500:]
    with open(STATE_FILE, "w") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


def telegram(method, **params):
    # 붙여넣을 때 섞여 들어간 빈칸·줄바꿈·"bot" 접두어는 정리
    token = "".join(os.environ["TELEGRAM_TOKEN"].split())
    if token.lower().startswith("bot") and ":" in token[3:]:
        token = token[3:]
    data = urllib.parse.urlencode(params).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/{method}", data=data, timeout=15) as r:
            d = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code in (401, 404):
            sys.exit("텔레그램 토큰이 맞지 않습니다. BotFather의 토큰(숫자:영문 형태)을 전부 복사해 "
                     "GitHub의 TELEGRAM_TOKEN을 다시 등록하세요.")
        if e.code == 400 and method == "sendMessage":
            sys.exit("텔레그램 채팅 번호가 맞지 않거나, 내 봇에서 '시작'을 누르지 않았습니다.")
        raise
    if not d.get("ok"):
        raise RuntimeError(f"텔레그램 오류: {d.get('description')}")
    return d["result"]


_chat = {}


def find_chat_id():
    # 공개 저장소에 남지 않도록 채팅 id는 state.json이나 실행 기록에 남기지 않는다
    cid = os.environ.get("TELEGRAM_CHAT_ID")
    if cid:
        return cid
    if "id" not in _chat:
        # 봇에서 '시작'을 누른 지 24시간 안이면 텔레그램이 그 대화를 알려 준다
        updates = telegram("getUpdates")
        chats = [u["message"]["chat"]["id"] for u in updates if "message" in u]
        if not chats:
            sys.exit("받을 채팅을 못 찾았습니다. 텔레그램에서 내 봇에게 아무 메시지나 보낸 뒤 다시 실행하세요.")
        _chat["id"] = chats[-1]
        # 처음 한 번은 채팅 번호를 텔레그램으로 알려 줘서 GitHub에 등록하게 한다
        telegram("sendMessage", chat_id=_chat["id"], text=(
            f"내 채팅 번호: {_chat['id']}\n"
            "이 숫자를 GitHub 저장소 Settings → Secrets and variables → Actions에 "
            "TELEGRAM_CHAT_ID라는 이름으로 등록하세요. 등록하지 않으면 24시간 뒤부터 알림이 멈춥니다."))
    return _chat["id"]


def ensure_menu_button(st):
    """내 봇 대화방 왼쪽 아래에 '신호판' 버튼(텔레그램 안에서 대시보드 열기)을 한 번 설정한다."""
    url = os.environ.get("DASHBOARD_URL")
    if not url or not os.environ.get("TELEGRAM_TOKEN") or st.get("menu") == url:
        return
    telegram("setChatMenuButton", chat_id=find_chat_id(),
             menu_button=json.dumps({"type": "web_app", "text": "신호판", "web_app": {"url": url}}))
    st["menu"] = url


def send(st, text):
    if not os.environ.get("TELEGRAM_TOKEN"):
        print("[미리보기]\n" + text + "\n")
        return
    telegram("sendMessage", chat_id=find_chat_id(), text=text)


def kst(ts_ms, fmt="%m/%d %H:%M"):
    return time.strftime(fmt, time.gmtime(ts_ms / 1000 + KST))


DIR = {1: "롱", -1: "숏"}


def fmt(x):
    return f"{x:,.0f}"


def usd(x, sign=False):
    return f"{'-' if x < 0 else '+' if sign else ''}${abs(x):,.2f}"


_fx = {}


def usdt_krw():
    """업비트 USDT 원화 시세 (실패하면 1,400원). 한 번 실행에 한 번만 조회."""
    if "v" not in _fx:
        try:
            with urllib.request.urlopen("https://api.upbit.com/v1/ticker?markets=KRW-USDT", timeout=10) as r:
                _fx["v"] = float(json.load(r)[0]["trade_price"])
        except Exception:
            _fx["v"] = 1400.0
    return _fx["v"]


def settings():
    """매번 진입할 때 쓰는 시드(달러)·기준 위험(%)·배율. GitHub 저장소 변수에서 읽음.
    SEED_USD가 있으면 달러 그대로, 없으면 SEED_KRW(원)를 업비트 USDT 시세로 바꿔 쓴다."""
    if os.environ.get("SEED_USD"):
        seed = float(os.environ["SEED_USD"])
        seed_krw = seed * usdt_krw()
    else:
        seed_krw = float(os.environ.get("SEED_KRW") or 200000)
        seed = seed_krw / usdt_krw()
    return (seed, float(os.environ.get("RISK_PCT") or 5) / 100,
            float(os.environ.get("LEVERAGE") or 30), seed_krw)


def max_safe_leverage(stop_pct):
    """격리 마진에서 손절보다 강제 청산이 먼저 오지 않는 최대 배율 (여유 20%)."""
    return max(1, int(0.8 / (stop_pct + 0.004)))


QTY_HOW = ("(수량 칸 단위를 USDT로 바꿔서 넣기 · 앱이 '주문 가치'와 '비용(증거금)' 중 고르게 하면 "
           "주문 가치에는 주문 금액을, 비용에는 증거금을 넣으면 같은 크기예요)")
SL_HOW = "(손절 바꾸는 곳: 포지션 목록의 TP/SL(익절/손절) 버튼 → 손절 가격 수정 · 앱 버전마다 이름이 조금 다를 수 있어요)"


def plan(entry, risk):
    """계획 물량 = 손절폭(risk)만큼 움직이면 시드의 RISK_PCT%를 잃는 크기. 1차 40%, 추가 60%.
    배율은 LEVERAGE(기본 10배). 손절 전에 강제 청산될 만큼 높으면 낮추고,
    넣을 돈(증거금) 합계가 시드를 넘으면 안전한 범위 안에서 배율을 올린다. 그래도 넘으면 물량을 줄인다(scaled)."""
    seed, rk, lev, seed_krw = settings()
    stop_pct = risk / entry
    notional = seed * rk / stop_pct
    safe = max_safe_leverage(stop_pct)
    use_lev = min(lev, safe)
    if notional / use_lev > seed:
        use_lev = min(safe, math.ceil(notional / seed - 1e-9))
    scaled = notional / use_lev > seed
    if scaled:
        notional = seed * use_lev
    first, add = notional * stg.FIRST, notional * (1 - stg.FIRST)
    return dict(seed=seed, seed_krw=seed_krw, lev=lev, use_lev=use_lev, scaled=scaled, first=first, add=add,
                m1=first / use_lev, m2=add / use_lev, max_loss=seed * rk)


def pnl(entry, add_px, d, risk, px, added):
    """px에서 끝났을 때 손익(달러, 수수료 포함). added면 추가 진입분까지."""
    p = plan(entry, risk)
    legs = [(p["first"], entry)] + ([(p["add"], add_px)] if added else [])
    return sum(n * ((px - q) * d / q - (stg.FEE_IN + stg.FEE_OUT)) for n, q in legs)


def money_at(t, px):
    """거래 t가 px에서 끝났을 때 손익(달러). 30% 익절로 이미 확정된 몫까지 포함."""
    seed, rk, _, _ = settings()
    return stg.r_at(t, px) * seed * rk


def pct_of(money, seed):
    return f"시드의 {money / seed * 100:+.1f}%"


def why_lines(ind, k, d):
    lvl = max(ind["h"][k - stg.BREAK_N:k]) if d == 1 else min(ind["l"][k - stg.BREAK_N:k])
    if d == 1:
        return [f"• 최근 80시간(4시간봉 20개) 중 가장 높은 가격({fmt(lvl)}) 위로 올라갔어요 → 오르는 힘이 강해요",
                f"• 큰 흐름 선(EMA200 = 최근 200개 봉 평균가 {fmt(ind['e200'][k])})보다 위예요 → 큰 흐름도 오름"]
    return [f"• 최근 80시간(4시간봉 20개) 중 가장 낮은 가격({fmt(lvl)}) 아래로 내려갔어요 → 떨어지는 힘이 강해요",
            f"• 큰 흐름 선(EMA200 = 최근 200개 봉 평균가 {fmt(ind['e200'][k])})보다 아래예요 → 큰 흐름도 내림"]


def order_summary(e, d, risk, atr):
    """메시지 맨 아래: 비트겟 주문 화면에 넣을 값 (진입 → 추가 → 30% 익절 → 나머지) + 손절."""
    p = plan(e, risk)
    seed, stop, add = p["seed"], e - d * risk, e + d * risk
    go = "오르면" if d == 1 else "내려가면"
    back = "내려가면" if d == 1 else "오르면"
    side = "롱" if d == 1 else "숏"
    button = "초록색 「롱/매수」" if d == 1 else "빨간색 「숏/매도」"
    loss1, loss2 = pnl(e, add, d, risk, stop, False), pnl(e, add, d, risk, e, True)
    lines = [
        f"━━ 비트겟 주문 화면에 이렇게 넣기 (시드 {usd(seed)} ≈ {p['seed_krw']:,.0f}원 · 손절 1번 최대 {usd(p['max_loss'])}) ━━",
        f"1️⃣ 지금 {side}({'오를 쪽' if d == 1 else '내릴 쪽'}에 거는 것) 진입",
        "   ① 마진 모드: 격리(이 거래에 넣은 돈만 위험)",
        f"   ② 배율: {p['use_lev']:g}배(넣은 돈의 몇 배로 거래)",
        "   ③ 주문 종류: 시장가(지금 가격에 바로 체결)",
        f"   ④ 넣을 돈(증거금): {usd(p['m1'])} → 주문 금액(배율 곱한 크기) {usd(p['first'])}",
        f"   ⑤ TP/SL(익절/손절) 칸을 켜고 손절(SL)에 {fmt(stop)} 입력 ← 꼭 같이 걸기",
        f"   ⑥ {button} 버튼 누르기",
        f"2️⃣ {fmt(add)}까지 {go} (돈 버는 중 · 알림이 가요)",
        f"   같은 방법으로 시장가 {side} 증거금 {usd(p['m2'])} 추가 (주문 금액 {usd(p['add'])})",
        f"   → 넣은 돈 합계 {usd(p['m1'] + p['m2'])} / {usd(seed)}",
        f"   → 포지션 손절(SL)을 {fmt(e)}(처음 진입가)로 수정",
        f"3️⃣ RSI(오르내림 힘을 0~100으로 나타낸 점수)가 {'70 위' if d == 1 else '30 밑'}으로 마감하면 (알림이 가요)",
        "   들고 있는 수량의 30%를 시장가로 정리해서 수익 챙기기",
        "   (가격이 아니라 RSI로 정해져서 2️⃣보다 먼저 올 수도 있어요)",
        "4️⃣ 나머지는 '손절 옮기기' 알림이 올 때마다 포지션 손절(SL) 가격만 수정 → 닿으면 자동으로 끝",
        "",
        f"❌ 반대로 {fmt(stop)}까지 {back} 자동 손절 → {usd(loss1)} ({pct_of(loss1, seed)})",
        f"    2️⃣까지 한 뒤라면 {fmt(e)}에서 손절 → {usd(loss2)} ({pct_of(loss2, seed)})",
        "",
        f"💰 참고 (목표가 아님): 2️⃣까지 하고 가격이 여기까지 {go}",
    ]
    lines.append("    " + " · ".join(f"{fmt(e + d * k * risk)} → {usd(pnl(e, add, d, risk, e + d * k * risk, True), True)}" for k in (2, 3, 5)))
    lines.append(f"(손절폭 = ATR(최근 4시간 평균 움직임 폭) {fmt(atr)}달러의 2배)")
    lines.append(QTY_HOW)
    lines.append(SL_HOW)
    if p["use_lev"] < p["lev"]:
        lines.append(f"⚠ 이번엔 손절폭이 넓어서 {p['lev']:g}배면 손절 전에 강제 청산(넣은 돈이 바닥나 거래소가 강제로 정리)될 수 있어 {p['use_lev']:g}배로 계산했어요")
    elif p["use_lev"] > p["lev"]:
        lines.append(f"⚠ 이번엔 손절폭이 좁아서, 넣을 돈이 시드를 넘지 않게 {p['use_lev']:g}배로 계산했어요")
    if p["scaled"]:
        lines.append(f"⚠ 이번엔 손절폭이 아주 좁아서, 더 높은 배율이면 손절 전에 강제 청산(넣은 돈이 바닥나 거래소가 강제로 정리)될 수 있어요. "
                     f"{p['use_lev']:g}배로 낮추고 물량을 줄였어요 (손절 시 손해도 그만큼 작아요)")
    return lines


def briefing_notes(now_ms, hours=24):
    """아침 브리핑(briefings/latest.json)에서 앞으로 hours시간 안의 중요 일정과 위험 요인."""
    try:
        b = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "briefings", "latest.json")))
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    from datetime import datetime
    out = []
    for ev in b.get("events", []):
        try:
            t = datetime.fromisoformat(ev["time_kst"]).timestamp() * 1000
        except (KeyError, ValueError):
            continue
        if 0 <= t - now_ms <= hours * 3.6e6 and ev.get("importance") in ("high", "중요", None):
            out.append(f"• {kst(t)} {ev['name']} — 발표 전후 크게 흔들릴 수 있어요")
    out += [f"• {r}" for r in b.get("risks", [])[:2]]
    v = b.get("crypto_view") or {}
    if v.get("bias"):
        out.append(f"• 아침 브리핑 단기 견해: {v['bias']} ({v.get('reason', '')})")
    return (["", "📰 오늘 아침 브리핑 참고"] + out) if out else []


def calendar_notes(now_ms, hours=24):
    """calendar.json의 큰 일정(금리 결정·물가·고용·대형 옵션 만기) 중 앞으로 hours시간 안의 것."""
    try:
        evs = json.load(open(CALENDAR_FILE)).get("events", [])
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    from datetime import datetime
    out = []
    for ev in evs:
        try:
            t = datetime.fromisoformat(ev["time_kst"]).timestamp() * 1000
        except (KeyError, ValueError):
            continue
        if 0 <= t - now_ms <= hours * 3.6e6:
            out.append(f"⚠ {kst(t)} {ev['name']}")
    if not out:
        return []
    return ["", f"⚠ {hours}시간 안에 큰 일정이 있어요"] + out + ["→ 발표 전후로 크게 흔들릴 수 있어요. 손절은 꼭 같이 걸어 두기"]


def record_line(ind, trades, upto_k):
    """알림을 켠 뒤(TRACK_FROM_MS) 끝난 거래들의 누적 성적 한 줄. upto_k 봉까지 끝난 거래만 센다."""
    seed, rk, _, _ = settings()
    done = [t for t in trades if t.get("state") == "closed" and t["exit_k"] <= upto_k
            and ind["ts"][t["sig_k"]] + BAR_MS > TRACK_FROM_MS]
    if not done:
        return ""
    money = [t["r"] * seed * rk for t in done]
    win = sum(m > 0 for m in money)
    total = sum(money)
    return (f"📊 지금까지 성적 ({kst(TRACK_FROM_MS, '%m/%d')} 알림 시작 이후 {len(done)}번): "
            f"수익 {win}번 · 손절 {len(done) - win}번 · 합계 {usd(total, True)} ({pct_of(total, seed)})")


def signal_message(ind, t):
    k, d, e = t["sig_k"], t["d"], t["entry"]
    a = ind["atr"][k]
    return "\n".join([
        f"{'🟢' if d == 1 else '🔴'} 1️⃣ {'롱' if d == 1 else '숏'} 진입 신호 · 4시간봉",
        "",
        "왜?",
        *why_lines(ind, k, d),
        "",
        *order_summary(e, d, stg.STOP_ATR * a, a),
        *calendar_notes(time.time() * 1000),
        *briefing_notes(time.time() * 1000),
        "※ 참고용이에요. 주문은 직접 판단하세요.",
    ])


def event_message(ind, t, kind, m, px, trades=()):
    d, e, risk = t["d"], t["entry"], t["risk"]
    side = "롱" if d == 1 else "숏"
    p = plan(e, risk)
    seed = p["seed"]
    if kind == "add":
        return "\n".join([
            f"📈 {side} 2️⃣ 추가 진입 · {fmt(px)} 도달 (돈 버는 중)",
            f"① 시장가 {side} 증거금 {usd(p['m2'])} 추가 ({p['use_lev']:g}배 · 격리 · 주문 금액 {usd(p['add'])})",
            f"② 포지션 손절(SL)을 {fmt(e)}(처음 진입가)로 수정 → 그 뒤 손절되면 {usd(pnl(e, t['add_px'], d, risk, e, True))} (추가분만 손해)",
            SL_HOW,
        ])
    if kind == "tp":
        rsi = ind["rsi"][m]
        got = t["realized"] * settings()[0] * settings()[1]
        held = p["first"] / e + (p["add"] / t["add_px"] if t.get("added") else 0)  # 들고 있는 BTC
        return "\n".join([
            f"💵 {side} 3️⃣ 30% 익절 · {fmt(px)}",
            f"RSI(오르내림 힘 점수 0~100) {rsi:.0f} ({'과열' if d == 1 else '너무 빠짐'})",
            f"① 포지션에서 지금 가격 기준 {usd(held * 0.3 * px)}어치(들고 있는 것의 30%)만 시장가로 정리 → 약 {usd(got, True)} 확정",
            "   (정리 창에서 30%를 고르거나, 단위를 USDT로 바꿔 위 금액 입력)",
            f"② 손절(SL)은 {fmt(e)}(처음 진입가)보다 {'아래로' if d == 1 else '위로'} 두지 않기 · 나머지 70%는 손절선이 따라가요",
        ])
    if kind == "trail":
        money = money_at(t, px)
        return "\n".join([
            f"🔒 {side} 손절 옮기기 → 포지션 손절(SL)을 {fmt(px)}로 수정",
            f"여기서 끝나도 {usd(money, True)} ({pct_of(money, seed)})",
            SL_HOW,
        ])
    if kind == "exit":
        money = money_at(t, px)
        lines = [
            f"{'✅' if money > 0 else '❌'} 4️⃣ {side} 끝 · {fmt(px)}에서 손절선에 닿아 정리",
            f"결과 {usd(money, True)} ({pct_of(money, seed)}) · {'추가 진입 포함' if t.get('added') else '①만 진입'}{' · 30% 익절 포함' if t.get('tp') else ''} · 4시간봉 {m - t['entry_k'] + 1}개 동안",
            "포지션 목록에서 다 정리됐는지 확인 · 남아 있으면 시장가로 전부 정리",
        ]
        rec = record_line(ind, trades, m)
        if rec:
            lines += ["", rec]
            if money <= 0:
                lines.append("손절은 이 전략에서 자주 나와요. 가끔 크게 먹는 판이 메워 주니 다음 신호도 그대로 따라가기")
        return "\n".join(lines)
    return ""


def status_line(ind, trades):
    t = trades[-1] if trades else None
    if not t or t["state"] == "closed":
        k = len(ind["c"]) - 2
        hi, lo = max(ind["h"][k - stg.BREAK_N + 1:k + 1]), min(ind["l"][k - stg.BREAK_N + 1:k + 1])
        return f"지금: 기다리는 중 · {fmt(hi)} 위로 마감하면 롱, {fmt(lo)} 아래로 마감하면 숏 후보"
    side = "롱" if t["d"] == 1 else "숏"
    if t["state"] == "pending":
        return f"지금: {side} 신호 · 다음 봉에서 진입"
    money = money_at(t, ind["c"][-1])
    return f"지금: {side} 진행 중 · 진입 {fmt(t['entry'])} · 손절 {fmt(t['stop'])} · 현재 {usd(money, True)}"


def main():
    if os.environ.get("GITHUB_ACTIONS") and not os.environ.get("TELEGRAM_TOKEN"):
        # 토큰 등록 전에는 아무것도 기록하지 않는다 (안 보낸 알림을 보냈다고 남기지 않도록)
        print("TELEGRAM_TOKEN이 아직 등록되지 않아 건너뜁니다.")
        return
    st = load_state()
    st.setdefault("trail_sent", {})
    now_ms = time.time() * 1000
    cs = bs.candles(TF, 1200)
    ind = bs.indicators(cs)
    ind["ts"] = [r[0] for r in cs]
    trades = stg.replay(ind, live=True)

    if os.environ.get("TEST_MESSAGE") == "true":
        st.pop("menu", None)  # 수동 실행 때는 신호판 버튼도 다시 설정
    ensure_menu_button(st)

    if os.environ.get("TEST_MESSAGE") == "true":
        # 가장 최근 거래의 신호를 지금 형식으로 다시 보내 본다
        t = next((x for x in reversed(trades) if x.get("events")), None)
        send(st, f"🔔 테스트 알림 · {kst(now_ms)}\n" + (
            "아래는 최근 신호를 지금 형식으로 다시 보낸 예시예요.\n\n" + signal_message(ind, t) + "\n\n" + status_line(ind, trades)
            if t else "이 메시지가 보이면 알림 설정이 끝난 것입니다."))
        return  # 테스트는 메시지만 보내고 끝 (5분 확인 실행과 겹쳐 같은 알림을 두 번 보내지 않게)

    sent_any = False
    for t in trades[-3:]:
        sig_ts = ind["ts"][t["sig_k"]]
        tkey = str(sig_ts)
        for kind, m, px in t["events"]:
            if kind == "entry":
                continue
            bar_ts = ind["ts"][m]
            key = f"{kind}|{sig_ts}|{bar_ts}"
            if key in st["sent"]:
                continue
            # 봉이 끝나는 시각(진행 중인 봉이면 지금) 기준으로 오래된 일은 기록만
            when = min(bar_ts + BAR_MS, now_ms)
            if now_ms - when > LOOKBACK_MS:
                st["sent"].append(key)
                if kind == "trail":
                    st["trail_sent"][tkey] = px
                continue
            if kind == "trail":
                # 손절가는 마감된 봉마다 조금씩 움직이므로, 처음 손절폭의 1/4 이상 움직였을 때만 알림
                last = st["trail_sent"].get(tkey, t["entry"] - t["d"] * t["risk"])
                if abs(px - last) < 0.25 * t["risk"]:
                    st["sent"].append(key)
                    continue
                st["trail_sent"][tkey] = px
            text = signal_message(ind, t) if kind == "signal" else event_message(ind, t, kind, m, px, trades)
            send(st, text)
            st["sent"].append(key)
            sent_any = True

    today = kst(now_ms, "%Y-%m-%d")
    if st.get("heartbeat") != today and int(kst(now_ms, "%H")) >= HEARTBEAT_HOUR_KST:
        lines = [f"✅ 알림 정상 작동 · {kst(now_ms)}", f"현재가 {fmt(cs[-1][4])}", status_line(ind, trades)]
        rec = record_line(ind, trades, len(ind["c"]) - 1)
        if rec:
            lines.append(rec)
        lines += calendar_notes(now_ms)
        if os.environ.get("DASHBOARD_URL"):
            lines.append(f"신호판: {os.environ['DASHBOARD_URL']}")
        send(st, "\n".join(lines))
        st["heartbeat"] = today
        sent_any = True

    st["trail_sent"] = dict(list(st["trail_sent"].items())[-20:])
    save_state(st)
    print(f"{kst(now_ms)} 확인 완료 · 새 알림 {'있음' if sent_any else '없음'} · {status_line(ind, trades)}")


if __name__ == "__main__":
    main()
