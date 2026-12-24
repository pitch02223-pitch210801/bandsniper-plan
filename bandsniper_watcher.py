# -*- coding: utf-8 -*-
"""
밴드스나이퍼 플랜봇 v1211 — 완전체 (거미줄 독립칸 + 알림 + 달러표시 + 칸크기 + 버그수정)
v1206 대비 변경:
  ① 달러 표시 — 진입/익절 메시지에 투입증거금·가용잔고·평가잔고·실현손익(모두 $). 격리 기준.
  ② 칸별 크기 차등 — 각 rung에 "size"(가중치) 가능. 없으면 균등(하위호환).
  ③ 상태이월 버그 수정 — 레벨 크게 바뀐 플랜(포지션 없음)은 reload 시 fresh로 재arm.
     포지션 있는 플랜만 이어받되 감지상태(tagged)는 리셋 → stale 오진입 방지(v1207 44,510 버그).
v1206 유지: 구간 거미줄 독립칸, 가격알림, secrets.json, 상태보존 핫리로드, sim/live, 하트비트, 1초.
"""
import json, os, time, csv, datetime, collections, base64, threading, re
import requests

BOT_VERSION = "v1266"   # ← 코드 auto-pull 버전 비교 마커. v1266: 룬그 'qty' 고정수량 진입(지정 시 풀시드 무시, 정확히 그 수량). v1264: 텔레그램 중복억제(숫자뺀 모양 같은 메시지 180초 내 재발사 금지, 파일기반→재시작·중복실행 도배 차단). v1228: USDT.D 진입게이트(rung/plan에 usdtd_gate: falling=롱/rising=숏 → 봇이 심판 자동확인). status에 usdtd_dir 추가. v1227: 리로드 alerts 갱신버그 수정. v1226: ETH지표.
HERE = os.path.dirname(os.path.abspath(__file__))
CFG = os.path.join(HERE, "bandsniper_plan.json")
SECRETS = os.path.join(HERE, "secrets.json")
LOG = os.path.join(HERE, "bandsniper_planbot_log.csv")
SIMLOG = os.path.join(HERE, "bandsniper_sim_trades.csv")
HB  = os.path.join(HERE, "watcher_heartbeat.txt")
STATE = os.path.join(HERE, "plan_state.json")
LIVE_TRADES = os.path.join(HERE, "live_trades.jsonl")   # 라이브 청산 로그(잔고변화 기준·수수료포함) → 매매일지/승률

SECRET_KEYS = ("tg_token", "tg_chat_id", "github_token")

PRICE_URLS = [
    "https://fapi.binance.com/fapi/v1/ticker/price?symbol=BTCUSDT",
    "https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT",
]

def _load_secrets():
    try:
        with open(SECRETS, encoding="utf-8") as f: return json.load(f)
    except Exception:
        return {}

def load_cfg():
    with open(CFG, encoding="utf-8") as f:
        cfg = json.load(f)
    sec = _load_secrets()
    for k, v in sec.items():
        if not cfg.get(k): cfg[k] = v
    # ★ 로컬 라이브 스위치 (live_switch.json) — auto-pull이 못 건드림.
    #   execution_mode/seed/leverage 를 여기서 오버라이드 → 깃허브 plan.json(sim)에 안 풀림.
    try:
        sw = os.path.join(HERE, "live_switch.json")
        if os.path.exists(sw):
            with open(sw, encoding="utf-8") as f:
                s = json.load(f)
            if s.get("execution_mode"):
                cfg["execution_mode"] = s["execution_mode"]
            sim = cfg.setdefault("simulation", {"enabled": True})
            if s.get("seed_usdt") is not None:
                sim["seed_usdt"] = s["seed_usdt"]
            if s.get("leverage") is not None:
                sim["leverage"] = s["leverage"]
    except Exception as e:
        print(now_safe(), "live_switch skip", e)
    return cfg

def now_safe():
    try: return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    except Exception: return "?"

def save_cfg(c):
    out = {k: v for k, v in c.items() if k not in SECRET_KEYS}
    with open(CFG, "w", encoding="utf-8") as f: json.dump(out, f, ensure_ascii=False, indent=2)

def get_price():
    for u in PRICE_URLS:
        try:
            r = requests.get(u, timeout=8)
            if r.status_code == 200: return float(r.json()["price"])
        except Exception: pass
    return None

# USDT.D/BTC.D/ETH.D — Claude 라이브 조회용(코인게코 global). 캐시 240s. 실패해도 봇 영향 X(읽기전용).
_usdtd = {"usdt": None, "btc": None, "eth": None, "ts": 0.0}
def get_usdt_d():
    try:
        if _usdtd["usdt"] is not None and time.time() - _usdtd["ts"] < 240:
            return _usdtd["usdt"], _usdtd["btc"]
        r = requests.get("https://api.coingecko.com/api/v3/global", timeout=8)
        if r.status_code == 200:
            mcp = r.json()["data"]["market_cap_percentage"]
            _usdtd["usdt"] = round(float(mcp.get("usdt", 0)), 3)
            _usdtd["btc"] = round(float(mcp.get("btc", 0)), 3)
            _usdtd["eth"] = round(float(mcp.get("eth", 0)), 3)
            _usdtd["ts"] = time.time()
    except Exception: pass
    return _usdtd["usdt"], _usdtd["btc"]

# ETH/BTC 비율 + ETH 가격 — 상대강세 측정용(코인게코 simple/price). 캐시 240s. 실패해도 봇 영향 X.
_ethbtc = {"ratio": None, "eth": None, "ts": 0.0}
def get_eth_btc():
    try:
        if _ethbtc["ratio"] is not None and time.time() - _ethbtc["ts"] < 240:
            return _ethbtc["ratio"], _ethbtc["eth"]
        r = requests.get("https://api.coingecko.com/api/v3/simple/price?ids=ethereum,bitcoin&vs_currencies=usd", timeout=8)
        if r.status_code == 200:
            j = r.json(); ethp = float(j["ethereum"]["usd"]); btcp = float(j["bitcoin"]["usd"])
            if btcp > 0:
                _ethbtc["ratio"] = round(ethp / btcp, 5)
                _ethbtc["eth"] = round(ethp, 1)
                _ethbtc["ts"] = time.time()
    except Exception: pass
    return _ethbtc["ratio"], _ethbtc["eth"]

# USDT.D 방향 추적 — 진입 게이트용(v1228). 봇이 심판(USDT.D)을 스스로 확인해서
#   롱=하락중일 때만 / 숏=상승중일 때만 진입하게. 느린 심판이라 ~분 단위로 충분.
_usdtd_hist = []   # [(ts, val)] 최근 ~30분
def record_usdtd(val):
    if val is None: return
    t = time.time()
    if (not _usdtd_hist) or abs(_usdtd_hist[-1][1] - val) > 1e-6 or (t - _usdtd_hist[-1][0] >= 60):
        _usdtd_hist.append((t, val))
    cutoff = t - 1800
    while len(_usdtd_hist) > 2 and _usdtd_hist[0][0] < cutoff:
        _usdtd_hist.pop(0)

def usdtd_dir(lookback_sec=600, eps=0.015):
    # 'rising' / 'falling' / 'flat' / None(판단불가=샘플부족)
    if not _usdtd_hist: return None
    t = time.time(); cur = _usdtd_hist[-1][1]; past = None
    for ts, v in _usdtd_hist:
        if t - ts >= lookback_sec: past = v   # lookback보다 오래된 것 중 가장 최근
    if past is None:
        if t - _usdtd_hist[0][0] >= 300: past = _usdtd_hist[0][1]  # 최소 5분 span이면 가장 오래된 걸로
        else: return "flat"                                        # 아직 판단할 만큼 안 쌓임 → 게이트 보류
    if cur - past > eps: return "rising"
    if past - cur > eps: return "falling"
    return "flat"

TG_DEDUP = os.path.join(HERE, "tg_sent.json")
def tg(cfg, text, dedup_sec=180):
    tok = cfg.get("tg_token"); chat = cfg.get("tg_chat_id")
    if not tok or not chat or str(tok).startswith("<"): return False
    # v1264: 중복 억제 — 숫자(현재가·잔고 등)를 뺀 '모양'이 같은 메시지를 dedup_sec 안에 또 보내지 않는다.
    #        파일 기반이라 재시작·중복 프로세스가 같은 '시작/LIVE' 알림을 수십 번 도배하는 걸 막는다.
    try:
        key = re.sub(r"[\d.,]+", "#", text)[:200]
        t = time.time(); sent = {}
        if os.path.exists(TG_DEDUP):
            try: sent = json.load(open(TG_DEDUP, encoding="utf-8"))
            except Exception: sent = {}
        sent = {k: v for k, v in sent.items() if t - v < 3600}  # 1시간 넘은 기록은 정리
        if t - sent.get(key, 0) < dedup_sec:
            return True   # 같은 모양 최근에 보냄 → 조용히 스킵(보낸 것으로 간주)
        sent[key] = t
        try: json.dump(sent, open(TG_DEDUP, "w"))
        except Exception: pass
    except Exception: pass
    try:
        requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                      data={"chat_id": chat, "text": text}, timeout=8); return True
    except Exception: return False

def resolve_chat_id(cfg):
    tok = cfg.get("tg_token")
    if not tok or str(tok).startswith("<"): return None
    try:
        r = requests.get(f"https://api.telegram.org/bot{tok}/getUpdates", timeout=8)
        for u in reversed(r.json().get("result", [])):
            m = u.get("message") or u.get("channel_post")
            if m and m.get("chat", {}).get("id"): return m["chat"]["id"]
    except Exception: pass
    return None

def now(): return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
def logrow(path, header, *v):
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new: w.writerow(header)
        w.writerow(v)

def cross_up(last, px, lvl): return last < lvl <= px
def cross_dn(last, px, lvl): return last > lvl >= px

# ---- 상태 모니터링: status.json 을 깃허브에 push → Claude가 스샷 없이 읽음 ----
#   secrets.json 에 "github_token"(repo contents 쓰기 권한) 있을 때만 동작. 없으면 조용히 패스.
#   지갑잔고 포함(v1221, 대표님 승인 — 시드 실제값 모니터링용). 별도 스레드로 호출(매매루프 안 끊김).
def push_status(cfg, px, plans, exec_mode, bx, cum_pnl):
    tok = cfg.get("github_token")
    repo = cfg.get("github_repo", "pitch02223-pitch210801/bandsniper-plan")
    if not tok or str(tok).startswith("<"): return
    try:
        poss = []
        try:
            if exec_mode == "live" and bx:
                for p in bx.positions():
                    poss.append({"side": p.get("side"), "size": round(abs(p.get("amount", 0)), 4),
                                 "entry": round(p.get("entry", 0), 1), "mark": round(p.get("mark", 0), 1),
                                 "pnl": round(p.get("pnl", 0), 2)})
        except Exception: pass
        evs = []
        try:
            with open(LOG, encoding="utf-8") as f:
                evs = f.read().strip().splitlines()[-8:]
        except Exception: pass
        wal = None
        try:
            if exec_mode == "live" and bx:
                b = bx.balance()
                if b: wal = {"wallet": round(b.get("wallet", 0), 2), "available": round(b.get("available", 0), 2)}
        except Exception: pass
        ud = bd = None
        try: ud, bd = get_usdt_d()
        except Exception: pass
        ethbtc = ethp = None
        try: ethbtc, ethp = get_eth_btc()
        except Exception: pass
        status = {"time": now(), "price": px, "mode": exec_mode, "bot_version": BOT_VERSION,
                  "plan_version": cfg.get("_version"), "plans": [pl.get("name") for pl in plans],
                  "positions": poss, "wallet": wal, "cum_pnl_sim": round(cum_pnl, 2),
                  "usdt_d": ud, "btc_d": bd, "eth_d": _usdtd["eth"], "eth_price": ethp, "eth_btc": ethbtc,
                  "usdtd_dir": usdtd_dir(),
                  "recent_events": evs}
        body = json.dumps(status, ensure_ascii=False, indent=2)
        url = f"https://api.github.com/repos/{repo}/contents/status.json"
        hdr = {"Authorization": f"token {tok}", "Accept": "application/vnd.github+json"}
        sha = None
        try:
            g = requests.get(url, headers=hdr, timeout=8)
            if g.status_code == 200: sha = g.json().get("sha")
        except Exception: pass
        payload = {"message": f"status {now()}", "content": base64.b64encode(body.encode("utf-8")).decode("ascii")}
        if sha: payload["sha"] = sha
        requests.put(url, headers=hdr, json=payload, timeout=12)
    except Exception as e:
        print(now(), "push_status skip", e)

def fresh_state(n):
    return [{"phase": "idle", "idx": 0, "tagged": False, "break_since": None,
             "fired": [], "sim_open": False, "sim_qty": 0.0, "sim_cost": 0.0,
             "orig_qty": 0.0, "live_stop_set": False, "live_stop_id": None, "tp_done": 0,
             "stop_price": None, "be_moved": False,
             "rungs_fired": [], "rung_state": {}} for _ in range(n)]

def merge_state(old_plans, old_state, new_plans):
    """상태보존 핫리로드 (v1211 버그수정):
       - 열린 포지션 있는 플랜: 포지션/익절진행은 이어받되, 칸 감지상태(tagged/since)는 리셋
         → 레벨 바뀌었을 때 stale tagged로 인한 오진입 방지 (v1207 44,510 버그 수정).
       - 포지션 없는 플랜: 완전 초기화(fresh) → 새 레벨로 arm부터 다시.
    """
    old_by_name = {p.get("name"): s for p, s in zip(old_plans, old_state)}
    fresh = fresh_state(len(new_plans))
    out = []; kept = []
    for i, p in enumerate(new_plans):
        prev = old_by_name.get(p.get("name"))
        has_pos = bool(prev and (prev.get("sim_open") or prev.get("rungs_fired")
                                 or prev.get("idx", 0) > 0 or prev.get("fired")))
        if prev is not None and has_pos:
            prev.setdefault("rungs_fired", [])
            prev["rung_state"] = {}          # 감지상태 리셋 (stale tagged 제거)
            prev["break_since"] = None; prev["tagged"] = False
            out.append(prev); kept.append(p.get("name"))
        else:
            out.append(fresh[i])             # 포지션 없으면 새 레벨로 처음부터
    return out, kept

def main():
    cfg = load_cfg()
    poll = cfg.get("poll_seconds", 1)
    vg = cfg.get("velocity_guard", {"window_sec": 180, "max_pct": 1.0})
    plans = cfg.get("plans", [])
    sim_cfg = cfg.get("simulation", {"enabled": True, "seed_usdt": 1000, "leverage": 10, "max_trades": 6})
    seed = sim_cfg.get("seed_usdt", 1000); lev = sim_cfg.get("leverage", 10)
    max_trades = sim_cfg.get("max_trades", 6)
    exec_mode = cfg.get("execution_mode", "sim")

    bx = None
    if exec_mode == "live":
        try:
            import binance_exec
            bx = binance_exec.Binance()
            bal = bx.balance()
            tg(cfg, f"🔴 LIVE 모드 — 바이낸스 연결됨 ({bx.mode})\nUSDT avail={bal['available'] if bal else '?'}\n⚠️ 실제 주문이 나갑니다.")
            try: bx.set_leverage(lev)
            except Exception: pass
        except Exception as e:
            exec_mode = "sim"
            tg(cfg, f"⚠️ LIVE 연결 실패 → sim으로 전환.\n({e})")

    hist = collections.deque()
    def velocity(px):
        tcut = time.time() - vg["window_sec"]
        while hist and hist[0][0] < tcut: hist.popleft()
        if not hist: return 0.0
        p0 = hist[0][1]
        return (px / p0 - 1) * 100 if p0 else 0.0

    pstate = fresh_state(len(plans))
    sim_trades = 0; sim_total_pnl = 0.0
    last_wallet = None   # 직전 지갑잔고(라이브 실현손익을 잔고변화로 계산 — 수수료 포함)
    alert_last = {}   # 가격알림: id -> 마지막 발사 시각(쿨다운용)
    recovered_names = []
    last_cmd_id = None
    # ---- 재시작 복구: 저장된 상태가 있으면 열린 포지션/누적손익 이어받기 (코드 재배포·재부팅 대비) ----
    try:
        if os.path.exists(STATE):
            with open(STATE, encoding="utf-8") as f: saved = json.load(f)
            if isinstance(saved, list):   # 구버전 포맷(순수 리스트) 호환
                saved = {"pstate": saved, "plan_names": [p.get("name") for p in plans]}
            if isinstance(saved, dict) and saved.get("pstate"):
                # ★ 모드가드: 저장상태의 모드가 지금과 다르면(sim↔live) 복구 안 함 → fresh.
                #   가짜(sim) 포지션이 실제(live)로, 또는 그 반대로 혼입되는 걸 원천 차단.
                if saved.get("mode") and saved.get("mode") != exec_mode:
                    print(now(), f"mode changed {saved.get('mode')}->{exec_mode}, fresh start (no recover)")
                else:
                    sv_names = saved.get("plan_names") or [p.get("name") for p in plans]
                    sv_plans = [{"name": n} for n in sv_names]
                    pstate, recovered_names = merge_state(sv_plans, saved["pstate"], plans)
                    sim_trades = int(saved.get("sim_trades", 0))
                    sim_total_pnl = float(saved.get("sim_total_pnl", 0.0))
                last_cmd_id = saved.get("last_cmd_id")   # 이미 처리한 명령 재실행 방지
                last_wallet = saved.get("last_wallet")   # 잔고 기준점 복구(재시작시 실현손익 연속)
    except Exception as e:
        print(now(), "state recover skip", e)
    if exec_mode == "live" and last_wallet is None and bx:
        try: last_wallet = float((bx.balance() or {}).get("wallet"))   # 시작 잔고 기준점
        except Exception: pass

    def account(px):
        """현재 계좌 상태(격리): (사용증거금, 가용잔고, 평가잔고, 미실현) 달러."""
        used = unreal = 0.0
        for p, s in zip(plans, pstate):
            if s.get("sim_open") and s.get("sim_qty", 0) > 1e-9:
                used += s["sim_cost"] / lev
                avg = s["sim_cost"] / s["sim_qty"]
                unreal += (px - avg) * s["sim_qty"] if p["side"] == "long" else (avg - px) * s["sim_qty"]
        return used, seed + sim_total_pnl - used, seed + sim_total_pnl + unreal, unreal

    def cur_seed():
        """시드 = 사이징 기준 자본. LIVE면 실시간 지갑잔고(상수 아님), 아니면 설정값 fallback.
           (v1223: 상수 seed(=200) 고정 → 실지갑 추종으로 수정. 13% 사이징이 실제 계좌 기준이 되게.
            지갑조회 실패 시에만 설정 seed로 폴백.)"""
        if exec_mode == "live" and bx:
            try:
                b = bx.balance() or {}
                w = b.get("wallet") or b.get("available")
                if w and float(w) > 0: return float(w)
            except Exception: pass
        return seed

    def plan_full_seed_risk(plan):
        """이 플랜을 풀시드로 넣고 손절 맞으면 시드의 몇 %가 빠지나(모든 칸 체결 가정, 가중평균).
           경우2: 이 값이 13% 근처가 되도록 '진입을 손절 가까이' 잡는 게 세팅(Claude)의 몫.
           멀면(>14%) 봇은 크기를 줄이는 게 아니라 경고만 쏜다."""
        try:
            stop = plan["stop"]["price"]; ld = plan["ladder"]
            tw = sum(r.get("size", 1.0) for r in ld) or 1.0
            lossfrac = 0.0
            for r in ld:
                w = r.get("size", 1.0) / tw
                lf = (r["price"] - stop) / r["price"] if plan["side"] == "long" else (stop - r["price"]) / r["price"]
                lossfrac += w * max(lf, 0.0)
            return lev * lossfrac * plan.get("seed_frac", 1.0)
        except Exception:
            return 0.0

    def plan_total_notional(plan):
        """★★ 경우2 사이징 (v1224) — 봇은 크기를 절대 줄이지 않는다.
           항상 '풀시드(seed×lev)'를 사다리에 배분한다. 복리는 풀시드에서만 나온다.
           리스크 13%는 크기가 아니라 '진입을 손절 가까이 잡아서'(세팅=Claude) 맞춘다.
           (구) risk_pct로 크기를 줄이던 로직 폐기 — 그게 복리를 죽이던 원인(대표님 반복 지적).
           손절이 멀면 세팅이 2분할(1:1) 대신 3분할(1:1:1)로 손절 쪽으로 사다리.
           seed_frac(기본 1.0)=풀시드 비율(비상 축소용). 시드=cur_seed()=LIVE 실지갑."""
        return cur_seed() * lev * plan.get("seed_frac", 1.0)

    p0 = get_price()
    logrow(LOG, ["time","price","event","detail"], now(), p0, "START", f"{len(plans)} plans / mode {exec_mode} / seed {seed} lev {lev}")
    # ★ 경우2 리스크 점검(v1224): 풀시드 진입 시 손절까지 리스크가 목표(기본 13%) 넘으면 경고만(크기는 안 줄임).
    for _pl in plans:
        _thr = _pl.get("risk_pct", 0.13); _rk = plan_full_seed_risk(_pl)
        if _rk > _thr * 1.15:
            _m = f"⚠️ [사이징 경고] '{_pl['name']}' 풀시드 진입 시 손절까지 리스크 {_rk*100:.0f}% (목표 {_thr*100:.0f}%). 진입이 손절에서 멀다 — 자리 재검토 필요(크기는 안 줄이고 풀시드 유지)."
            tg(cfg, _m); logrow(LOG, ["time","price","event","detail"], now(), p0, "RISK_WARN", _m)
    last = p0 if p0 else 0
    startup = False; lastres = 0; status_last = 0
    try: cfg_mtime = os.path.getmtime(CFG)
    except OSError: cfg_mtime = 0

    def fire(name, label, msg, px, extra=""):
        tg(cfg, f"{msg}{extra}"); logrow(LOG, ["time","price","event","detail"], now(), px, label, f"{msg}{extra}"); print(now(), label, msg)

    def sim_enter(stt, plan, price, size_mult=None, fixed_qty=None):
        if size_mult is None: size_mult = 1.0 / max(1, len(plan["ladder"]))
        if fixed_qty is not None:   # v1266: 룬그 qty 지정 시 그 수량 고정(풀시드 무시)
            qty = float(fixed_qty); notional = qty * price
        else:
            notional = plan_total_notional(plan) * size_mult; qty = notional / price
        margin = notional / lev
        stt["sim_qty"] += qty; stt["sim_cost"] += price * qty; stt["sim_open"] = True
        stt["orig_qty"] += qty
        avg = stt["sim_cost"] / stt["sim_qty"]
        used, free, equity, unreal = account(price)
        pos_margin = stt["sim_cost"] / lev
        tg(cfg, f"🧪[모의] {plan['name']} 진입 @{price:.1f}\n"
                f"💵 투입증거금 ${margin:,.0f} (명목 ${notional:,.0f}·{lev}x 격리)\n"
                f"📊 가용잔고 ${free:,.0f} · 평가잔고 ${equity:,.0f} · 누적손익 ${sim_total_pnl:+,.0f}\n"
                f"(수량 {qty:.4f} · 포지션 증거금 ${pos_margin:,.0f} · 평단 {avg:.1f})")
        logrow(SIMLOG, ["time","plan","action","price","qty","avg","pnl_usdt","pnl_pct"], now(), plan["name"], "ENTRY", f"{price:.1f}", f"{qty:.4f}", f"{avg:.1f}", "", "")

    def sim_partial(stt, plan, price, reason, close_pct):
        nonlocal sim_trades, sim_total_pnl
        if not stt["sim_open"] or stt["sim_qty"] <= 1e-9: return
        avg = stt["sim_cost"] / stt["sim_qty"]
        close_qty = min(stt["orig_qty"] * close_pct, stt["sim_qty"])
        if close_qty <= 1e-9: return
        pnl = (price - avg) * close_qty if plan["side"] == "long" else (avg - price) * close_qty
        margin_closed = avg * close_qty / lev
        pct = pnl / margin_closed * 100 if margin_closed > 1e-9 else 0.0   # 증거금 대비 수익률(레버 반영)
        sim_total_pnl += pnl
        orig = stt["orig_qty"] if stt["orig_qty"] > 1e-9 else (close_qty + stt["sim_qty"])
        stt["sim_qty"] -= close_qty; stt["sim_cost"] -= avg * close_qty
        icon = "✅" if pnl >= 0 else "🛑"
        remain = stt["sim_qty"]; full = remain <= 1e-9
        if full: stt["sim_open"] = False; stt["sim_qty"] = 0.0; stt["sim_cost"] = 0.0; sim_trades += 1
        used, free, equity, unreal = account(price)
        remain_txt = "전량청산" if full else f"잔여 {remain/orig*100:.0f}%"
        tg(cfg, f"🧪[모의] {plan['name']} {reason} @{price:.1f} ({close_pct*100:.0f}%)\n"
                f"{icon} 실현손익 ${pnl:+,.0f} ({pct:+.1f}%)\n"
                f"📊 평가잔고 ${equity:,.0f} · 누적손익 ${sim_total_pnl:+,.0f} · 가용 ${free:,.0f} · {remain_txt}")
        logrow(SIMLOG, ["time","plan","action","price","qty","avg","pnl_usdt","pnl_pct"], now(), plan["name"], reason, f"{price:.1f}", f"{close_qty:.4f}", f"{avg:.1f}", f"{pnl:.2f}", f"{pct:.2f}")
        if full and sim_trades >= max_trades:
            tg(cfg, f"🏁[모의] {max_trades}건 완료. 총손익 ${sim_total_pnl:+,.0f} USDT. 결과 보고 실거래 결정.")

    def _ps_of(plan):   # 헤지 positionSide: long플랜=LONG, short플랜=SHORT (진입이든 청산이든 동일)
        return "LONG" if plan["side"] == "long" else "SHORT"

    def _mypos(plan):   # 이 플랜 방향의 실제 포지션만 선택 (헤지는 양방향 공존하므로)
        ps = _ps_of(plan)
        return [p for p in bx.positions() if (not bx.hedge()) or p.get("positionSide") == ps]

    def live_enter(stt, plan, price, size_mult=None, fixed_qty=None):
        if not bx: return
        if size_mult is None: size_mult = 1.0 / max(1, len(plan["ladder"]))
        ps = _ps_of(plan)
        side = "SELL" if plan["side"] == "short" else "BUY"
        if fixed_qty is not None:   # v1266: 룬그 qty 지정 시 그 수량 고정(풀시드 무시)
            qty = float(fixed_qty); notional = qty * price
        else:
            notional = plan_total_notional(plan) * size_mult; qty = notional / price
        margin = notional / lev
        try:
            bx.place_limit(side, qty, price, position_side=ps)
            tg(cfg, f"🔴[LIVE] {plan['name']} 진입 {side}/{ps} @{price:.1f}\n💵 증거금 ${margin:,.0f} (명목 ${notional:,.0f}·{lev}x) 수량 {qty:.4f}")
        except Exception as e:
            tg(cfg, f"❌[LIVE] 진입주문 실패 {plan['name']}: {e}")
        if not stt["live_stop_set"]:
            close = "BUY" if plan["side"] == "short" else "SELL"
            stt["live_stop_set"] = True
            try:   # 거래소 손절 best-effort (이 계정은 -4120으로 거부될 수 있음)
                r = bx.place_stop_market(close, plan["stop"]["price"], position_side=ps, close_position=True)
                stt["live_stop_id"] = (r or {}).get("orderId")
                tg(cfg, f"🔴[LIVE] {plan['name']} 거래소 손절 세팅 @{plan['stop']['price']}")
            except Exception as e:
                print(now(), "hw stop skip", e)
                tg(cfg, f"🛡️[LIVE] {plan['name']} 봇 감시 손절 가동 @{plan['stop']['price']} (거래소 손절 미지원 → 봇이 직접 지킴)")

    def live_partial(stt, plan, tprice, close_pct):
        if not bx: return
        ps = _ps_of(plan)
        close = "BUY" if plan["side"] == "short" else "SELL"
        try:
            pos = _mypos(plan)
            amt = abs(pos[0]["amount"]) if pos else 0
            if amt > 0:
                part = amt * close_pct
                bx.place_market(close, part, position_side=ps)   # 헤지: reduceOnly 대신 positionSide
                stt["tp_done"] += 1
                tg(cfg, f"🔴[LIVE] {plan['name']} 부분익절 {part:.4f} @~{tprice}")
                try: live_report(plan, "부분익절", close_pct)
                except Exception: pass
        except Exception as e:
            tg(cfg, f"❌[LIVE] 익절 실패: {e}")

    def live_move_stop_breakeven(stt, plan):
        # 소프트웨어 손절선(stop_price)은 호출 전 이미 본절로 이동됨. 여기선 거래소 손절만 best-effort 갱신.
        if not bx: return
        ps = _ps_of(plan)
        try:
            pos = _mypos(plan)
            avg = pos[0]["entry"] if pos else None
            if avg and stt.get("live_stop_id"):
                close = "BUY" if plan["side"] == "short" else "SELL"
                try: bx.cancel_order(stt["live_stop_id"])
                except Exception: pass
                try:
                    r = bx.place_stop_market(close, round(avg, 1), position_side=ps, close_position=True)
                    stt["live_stop_id"] = (r or {}).get("orderId")
                except Exception as e:
                    print(now(), "hw be-stop skip", e)
        except Exception as e:
            print(now(), "be move skip", e)

    def live_close_all(stt, plan):
        """소프트웨어 손절: 봇이 가격 감시로 손절선 닿으면 시장가 전량 청산 (거래소 손절 대체)."""
        if not bx: return
        ps = _ps_of(plan)
        close = "BUY" if plan["side"] == "short" else "SELL"
        try:
            pos = _mypos(plan)
            if pos and abs(pos[0]["amount"]) > 1e-9:
                amt = abs(pos[0]["amount"])
                bx.place_market(close, amt, position_side=ps)
                tg(cfg, f"🛑[LIVE] {plan['name']} 손절 청산(시장가) {amt:.4f}")
                try: live_report(plan, "손절", 1.0, final=True)
                except Exception: pass
            if stt.get("live_stop_id"):
                try: bx.cancel_order(stt["live_stop_id"])
                except Exception: pass
        except Exception as e:
            tg(cfg, f"❌[LIVE] 손절 청산 실패: {e}")

    def live_close_manual(stt, plan, pct):
        """수동 명령 청산: 현재 포지션의 pct 비율을 시장가로 청산 (대표님 '정리해' → Claude가 명령 push)."""
        if not bx: return
        ps = _ps_of(plan); close = "BUY" if plan["side"] == "short" else "SELL"
        try:
            pos = _mypos(plan)
            if pos and abs(pos[0]["amount"]) > 1e-9:
                amt = abs(pos[0]["amount"]) * pct
                bx.place_market(close, amt, position_side=ps)
                tg(cfg, f"🛑[LIVE] {plan['name']} 수동청산 {int(pct*100)}% ({amt:.4f})")
                try: live_report(plan, "수동청산", pct, final=(pct >= 0.999))
                except Exception: pass
                if pct >= 0.999 and stt.get("live_stop_id"):
                    try: bx.cancel_order(stt["live_stop_id"])
                    except Exception: pass
        except Exception as e:
            tg(cfg, f"❌[LIVE] 수동청산 실패: {e}")

    def _live_winrate():
        """live_trades.jsonl에서 승/패/누적(청산 기준) 집계. 작은 파일이라 매번 읽어도 무방."""
        w = l = 0; tot = 0.0
        try:
            with open(LIVE_TRADES, encoding="utf-8") as f:
                for line in f:
                    try: d = json.loads(line)
                    except Exception: continue
                    p = d.get("pnl")
                    if p is None: continue
                    tot += p
                    if p >= 0: w += 1
                    else: l += 1
        except FileNotFoundError: pass
        except Exception: pass
        return w, l, tot

    def live_report(plan, reason, close_pct, final=False):
        """라이브 청산 '후' 호출: 지갑잔고 읽어 실현손익(잔고변화=수수료 포함) 계산·기록·보고.
           ★ 반드시 실제 청산주문 뒤에, try/except로 감싸 호출 — 보고 실패해도 거래엔 영향 없음."""
        nonlocal last_wallet
        if not bx: return
        wallet = avail = None; pnl = None
        try:
            bal = bx.balance() or {}
            wallet = float(bal.get("wallet")); avail = float(bal.get("available"))
        except Exception: pass
        if wallet is not None:
            if last_wallet is not None: pnl = wallet - last_wallet
            last_wallet = wallet
        try: exit_px = bx.price()
        except Exception: exit_px = None
        rec = {"time": now(), "plan": plan["name"], "side": plan["side"], "reason": reason,
               "exit": round(exit_px, 1) if exit_px else None, "pct": round(close_pct, 3),
               "pnl": round(pnl, 4) if pnl is not None else None,
               "wallet": round(wallet, 4) if wallet is not None else None, "final": bool(final)}
        try:
            with open(LIVE_TRADES, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception: pass
        try:
            w, l, tot = _live_winrate()
            wr = (w / (w + l) * 100) if (w + l) > 0 else 0
            icon = "✅" if (pnl is None or pnl >= 0) else "🛑"
            pnls = f"${pnl:+,.2f}" if pnl is not None else "기준설정(첫 기록)"
            wtxt = f"\n💰 지갑 ${wallet:,.2f} · 가용 ${avail:,.2f}" if wallet is not None else ""
            tg(cfg, f"{icon} 실현손익(잔고변화·수수료포함) {pnls}{wtxt}\n"
                    f"📊 승률 {wr:.0f}% ({w}승 {l}패, 청산 기준) · 누적 ${tot:+,.2f}")
        except Exception as e:
            print(now(), "live_report skip", e)

    while True:
        px = get_price()
        if px is None: time.sleep(poll); continue
        try: open(HB, "w").write(now() + f"  {px:.1f}  [{exec_mode}] sim {sim_trades}/{max_trades} pnl{sim_total_pnl:+.1f}  " + " | ".join(f"{p['name'][:8]}:{s['phase']}" for p, s in zip(plans, pstate)))
        except Exception: pass
        hist.append((time.time(), px)); v = velocity(px)
        try: _ud, _ = get_usdt_d(); record_usdtd(_ud)   # v1228: USDT.D 방향추적(진입 게이트용). 캐시라 매틱 호출 OK
        except Exception: pass

        # ---- 핫리로드 (상태보존) ----
        try: m = os.path.getmtime(CFG)
        except OSError: m = cfg_mtime
        if m != cfg_mtime:
            try:
                newcfg = load_cfg()
                newplans = newcfg.get("plans", [])
                pstate, kept = merge_state(plans, pstate, newplans)
                plans = newplans
                vg = newcfg.get("velocity_guard", vg)
                poll = newcfg.get("poll_seconds", poll)
                for k in SECRET_KEYS:
                    if newcfg.get(k): cfg[k] = newcfg[k]
                cfg["command"] = newcfg.get("command")   # 수동 명령(플랜파일에 실려옴)
                cfg["_version"] = newcfg.get("_version")  # v1221: 핫리로드 시 버전표시 갱신(status.json plan_version 정확히)
                cfg["alerts"] = newcfg.get("alerts", [])  # v1227: 리로드 시 알림도 갱신(안 하면 옛 플랜 알림이 메모리에 남아 계속 발사되는 버그)
                alert_last.clear()                        # v1227: 쿨다운 상태도 초기화(새 플랜 알림이 쿨다운에 막히지 않게)
                last = px; cfg_mtime = m
                nm = " / ".join(p["name"] for p in plans) if plans else "없음"
                keptmsg = f"\n유지된 포지션: {', '.join(kept)}" if kept else ""
                tg(cfg, f"🔄 플랜 갱신 반영 ({len(plans)}개) — 현재가 {px:.1f}\n플랜: {nm}{keptmsg}")
                logrow(LOG, ["time","price","event","detail"], now(), px, "RELOAD", f"{len(plans)} plans / kept {kept}")
            except Exception as e:
                print(now(), "reload skip", e)

        # ---- 수동 명령 (close_all / close) — 대표님이 Claude 통해 즉흥 청산. 바이낸스 직접 안 건드림 ----
        cmd = cfg.get("command") or {}
        if cmd.get("id") and cmd.get("id") != last_cmd_id:
            last_cmd_id = cmd["id"]
            act = cmd.get("action"); tgt = cmd.get("plan");
            try: pct = float(cmd.get("pct", 1.0))
            except Exception: pct = 1.0
            done = []
            if act in ("close", "close_all"):
                for plan, stt in zip(plans, pstate):
                    if act == "close" and tgt and plan["name"] != tgt: continue
                    opened = stt.get("idx", 0) >= 1 and "stop" not in stt.get("fired", [])
                    if not opened: continue
                    if exec_mode == "live": live_close_manual(stt, plan, pct)
                    elif stt.get("sim_open"): sim_partial(stt, plan, px, "수동청산", pct)
                    if pct >= 0.999:
                        stt.setdefault("fired", []).append("stop"); stt["phase"] = "done"
                    done.append(plan["name"])
            m2 = f"🛑 [수동명령] {act}{(' '+tgt) if tgt else ''} {int(pct*100)}% — {', '.join(done) if done else '열린 포지션 없음'} (현재가 {px:.1f})"
            tg(cfg, m2); logrow(LOG, ["time","price","event","detail"], now(), px, "CMD", m2)

        if not cfg.get("tg_chat_id") and time.time() - lastres > 10:
            lastres = time.time(); cid = resolve_chat_id(cfg)
            if cid: cfg["tg_chat_id"] = cid; save_cfg(cfg)
        if cfg.get("tg_chat_id") and not startup:
            names = " / ".join(p["name"] for p in plans) if plans else "없음"
            tag = "🔴 LIVE(실주문)" if exec_mode == "live" else "🧪 모의(실주문 없음)"
            recmsg = f"\n♻️ 복구된 포지션: {', '.join(recovered_names)} (누적손익 ${sim_total_pnl:+,.0f})" if recovered_names else ""
            seed_disp = cur_seed(); seed_tag = " (실지갑)" if exec_mode == "live" else ""
            if tg(cfg, f"🟢 플랜봇 시작 [{tag}] {BOT_VERSION} 완전체(거미줄+터치+알림+달러+복구)\n현재가 {px:.1f}\n시드 ${seed_disp:,.2f}{seed_tag} · 레버 {lev}x 격리 · 검증 {max_trades}건\n플랜: {names}{recmsg}"):
                startup = True; logrow(LOG, ["time","price","event","detail"], now(), px, "TG_CONNECTED", exec_mode)

        for plan, stt in zip(plans, pstate):
            side = plan["side"]; up = (side == "short")
            arm = plan["arm_at"]; ladder = plan["ladder"]; stop = plan["stop"]; targets = plan["targets"]

            # ---- adopt(v1222): 수동으로 이미 열린 포지션을 봇이 인수 → 손절/익절/러너 자동관리 ----
            #   대표님이 바낸에서 직접 들어간 포지션도 봇이 넘겨받아 51k 반익·손절·러너 처리. 진입은 안 함.
            if exec_mode == "live" and plan.get("adopt") and stt["phase"] == "idle" and not stt.get("adopted") and bx:
                try:
                    pos = [p for p in _mypos(plan) if abs(p.get("amount", 0)) > 1e-9]
                    if pos:
                        aqty = abs(pos[0]["amount"]); aavg = pos[0].get("entry", px) or px
                        stt["phase"] = "laddering"; stt["idx"] = 1
                        stt["rungs_fired"] = list(range(len(ladder)))
                        stt["sim_qty"] = aqty; stt["sim_cost"] = aavg * aqty; stt["orig_qty"] = aqty
                        stt["live_stop_set"] = True   # 진입 안 했으니 거래소손절 생략; 소프트손절이 지킴
                        stt["adopted"] = True
                        fire(plan["name"], "ADOPT", f"🤝 [{plan['name']}] 기존 {('숏' if up else '롱')} 포지션 인수 {aqty:.4f} @{aavg:.1f} — 봇이 손절({stop['price']})·익절·러너 관리 시작.", px)
                except Exception as e:
                    print(now(), "adopt skip", e)

            if stt["phase"] == "idle":
                arm_dir = arm.get("dir") or ("up" if up else "down")
                armhit = cross_up(last, px, arm["price"]) if arm_dir == "up" else cross_dn(last, px, arm["price"])
                if armhit:
                    warn = "\n⚠️ 급등/급락 속도 — 확인 전 보류" if abs(v) >= vg["max_pct"] else ""
                    fire(plan["name"], "ARM", arm["msg"], px, warn); stt["phase"] = "laddering"

            elif stt["phase"] == "laddering":
                # 구조 호환 + 구버전 idx 마이그레이션
                stt.setdefault("rungs_fired", [])
                stt.setdefault("rung_state", {})
                if stt["idx"] > 0 and not stt["rungs_fired"]:
                    stt["rungs_fired"] = list(range(stt["idx"]))

                # ---- 구간 거미줄: 각 칸 "독립" 진입 (exit 터지기 전까지) ----
                if not stt["fired"]:
                    for ri, rung in enumerate(ladder):
                        if ri in stt["rungs_fired"]: continue
                        rs = stt["rung_state"].setdefault(str(ri), {"tagged": False, "since": None})
                        mode = rung.get("mode") or rung.get("confirm") or "break"
                        buf = rung.get("buffer", 0); hold = rung.get("hold_sec", 0)
                        filled = False; fill_px = rung["price"]
                        if mode == "break":
                            beyond = (px <= rung["price"] - buf) if up else (px >= rung["price"] + buf)
                            if beyond:
                                if rs["since"] is None: rs["since"] = time.time()
                                if time.time() - rs["since"] >= hold: filled = True; fill_px = px
                            else:
                                rs["since"] = None
                        elif mode == "reject":
                            if px >= rung["price"]: rs["tagged"] = True; rs["since"] = None
                            if rs["tagged"]:
                                if px < rung["price"] - buf:
                                    if rs["since"] is None: rs["since"] = time.time()
                                    if time.time() - rs["since"] >= hold: filled = True; fill_px = px
                                else:
                                    rs["since"] = None
                        elif mode == "reclaim":
                            if px <= rung["price"]: rs["tagged"] = True; rs["since"] = None
                            if rs["tagged"]:
                                if px > rung["price"] + buf:
                                    if rs["since"] is None: rs["since"] = time.time()
                                    if time.time() - rs["since"] >= hold: filled = True; fill_px = px
                                else:
                                    rs["since"] = None
                        elif mode == "touch":
                            # 지정가(터치): 레벨 도달 즉시 체결 — hold/재탈환 대기 없음. 빠른 V 바닥 와이어.
                            if (px >= rung["price"]) if up else (px <= rung["price"]):
                                filled = True; fill_px = rung["price"]
                        elif mode == "retest":
                            # 돌파 후 눌림 재확인(추격 방지): 레벨 돌파→레벨로 눌림→레벨 유지 시 진입.
                            # 레벨 다시 잃으면 가짜돌파로 보고 리셋(안 들어감).
                            broke = (px >= rung["price"] + buf) if not up else (px <= rung["price"] - buf)
                            if broke: rs["broken"] = True
                            if rs.get("broken"):
                                held = (px >= rung["price"]) if not up else (px <= rung["price"])     # 레벨 사수
                                pulled = (px <= rung["price"] + buf) if not up else (px >= rung["price"] - buf)  # 눌림(레벨 근처 복귀)
                                if not held:
                                    rs["broken"] = False; rs["since"] = None                          # 가짜돌파 — 리셋
                                elif pulled:
                                    if rs["since"] is None: rs["since"] = time.time()
                                    if time.time() - rs["since"] >= hold: filled = True; fill_px = px
                                else:
                                    rs["since"] = None                                                # 아직 눌림 안 옴 — 대기
                        # v1228: USDT.D 진입 게이트 — 가격 닿아도 심판(USDT.D) 방향 안 맞으면 보류
                        if filled:
                            gate = rung.get("usdtd_gate") or plan.get("usdtd_gate")
                            if gate:
                                dirn = usdtd_dir()
                                if dirn != gate:
                                    filled = False
                                    if not rs.get("gate_notified"):
                                        tg(cfg, f"🟡 [{plan['name']}] {rung['price']:.0f} 가격 도달 — USDT.D 게이트({gate}) 대기(현재 {dirn}). 맞으면 자동 진입.")
                                        rs["gate_notified"] = True
                        if filled:
                            warn = "" if mode == "touch" else ("\n⚠️ (직전 급등/급락 — 신중)" if abs(v) >= vg["max_pct"] else "")
                            fire(plan["name"], rung["id"], rung["msg"], px, warn)
                            total_w = sum(r.get("size", 1.0) for r in ladder) or 1.0
                            smult = rung.get("size", 1.0) / total_w
                            if exec_mode == "sim" and sim_cfg.get("enabled", True) and sim_trades < max_trades:
                                sim_enter(stt, plan, fill_px, smult, fixed_qty=rung.get("qty"))
                            elif exec_mode == "live":
                                live_enter(stt, plan, fill_px, smult, fixed_qty=rung.get("qty"))
                            stt["rungs_fired"].append(ri); stt["idx"] += 1

                # ---- 진입 1회 이상이면 손절/익절 관리(블렌디드 포지션) ----
                if stt["idx"] >= 1:
                    eff_stop = stt["stop_price"] if stt["stop_price"] is not None else stop["price"]
                    s_hit = (px >= eff_stop) if up else (px <= eff_stop)   # 절대레벨 손절(갭·재시작도 커버)
                    if "stop" not in stt["fired"] and s_hit:
                        lab = "본절" if stt["be_moved"] else "손절"
                        fire(plan["name"], "STOP", stop["msg"] if not stt["be_moved"] else f"🟡 [{plan['name']}] 본절 스탑 터치 @{eff_stop} — 남은 물량 정리.", px)
                        stt["fired"].append("stop")
                        if exec_mode == "sim": sim_partial(stt, plan, eff_stop, lab, 1.0)
                        elif exec_mode == "live": live_close_all(stt, plan)   # 소프트웨어 손절 청산
                        stt["phase"] = "done"
                    for t in targets:
                        if t["id"] in stt["fired"]: continue
                        t_hit = cross_dn(last, px, t["price"]) if up else cross_up(last, px, t["price"])
                        if t_hit:
                            fire(plan["name"], t["id"], t["msg"], px); stt["fired"].append(t["id"])
                            cp = t.get("close_pct", 1.0)
                            if exec_mode == "sim" and stt["sim_open"]:
                                sim_partial(stt, plan, t["price"], "부분익절", cp)
                            elif exec_mode == "live":
                                live_partial(stt, plan, t["price"], cp)
                            if t.get("breakeven") and not stt["be_moved"] and stt["sim_qty"] > 1e-9:
                                avg = stt["sim_cost"] / stt["sim_qty"] if stt["sim_qty"] > 1e-9 else None
                                if avg:
                                    stt["stop_price"] = round(avg, 1); stt["be_moved"] = True
                                    tg(cfg, f"🟡 [{plan['name']}] 1차 익절 완료 → 손절을 본절(평단 {avg:.1f})로 이동. 이제 공짜 포지션.")
                                if exec_mode == "live": live_move_stop_breakeven(stt, plan)

        # ---- 가격 알림 (레벨 크로스 시 텔레그램, 플랜과 독립) ----
        for al in cfg.get("alerts", []):
            try:
                lvl = float(al["price"]); d = al.get("dir", "up")
                aid = al.get("id") or f"{lvl}:{d}"
                hit = cross_up(last, px, lvl) if d == "up" else cross_dn(last, px, lvl)
                if hit:
                    cd = al.get("cooldown_sec", 300)
                    if time.time() - alert_last.get(aid, 0) >= cd:
                        arrow = "상향" if d == "up" else "하향"
                        msg = al.get("msg") or f"🔔 {lvl:.0f} {arrow} 도달 — 현재 {px:.1f}"
                        tg(cfg, msg)
                        logrow(LOG, ["time","price","event","detail"], now(), px, "ALERT", f"{aid} / {msg}")
                        alert_last[aid] = time.time()
            except Exception as e:
                print(now(), "alert skip", e)

        last = px
        try: open(STATE, "w").write(json.dumps({"plan_names": [p.get("name") for p in plans],
                                                 "pstate": pstate, "sim_trades": sim_trades,
                                                 "sim_total_pnl": sim_total_pnl, "mode": exec_mode,
                                                 "last_cmd_id": last_cmd_id, "last_wallet": last_wallet}, ensure_ascii=False))
        except Exception: pass
        try:
            if time.time() - status_last >= 300:
                status_last = time.time()
                threading.Thread(target=push_status, args=(cfg, px, list(plans), exec_mode, bx, sim_total_pnl), daemon=True).start()
        except Exception: pass
        time.sleep(poll)

if __name__ == "__main__":
    main()
