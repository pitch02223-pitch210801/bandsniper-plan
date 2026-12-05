#!/bin/bash
set -e
cd /opt/bandsniper-exec
echo "=== 백업 ==="
cp -f binance_exec.py "binance_exec.py.bak_$(date +%s)" 2>/dev/null && echo "binance_exec 백업 OK" || echo "백업 생략"
echo "=== binance_exec v2 배포 ==="
cat > binance_exec.py <<'PYEOF_BINX'
# -*- coding: utf-8 -*-
"""
밴드스나이퍼 — 바이낸스 USDⓢ-M 선물 연결 모듈 (binance_exec) v2 (헤지모드 대응)
- 테스트넷/메인넷 겸용. 기본 테스트넷.
- 키는 binance_keys.json 에서만 읽음(코드 하드코딩 없음).
- 실주문 이중 안전장치: 메인넷 주문은 mode="mainnet" AND live_orders_enabled=true 둘 다여야 함.
- ★ v2 변경: 포지션 모드 자동감지(헤지/원웨이). 헤지모드면 모든 주문에 positionSide 부착,
  reduceOnly 미사용(헤지는 positionSide로 방향 구분). 손절 closePosition도 positionSide 부착.
- 주문 정밀도(tick/step/minNotional) 자동 처리. 주문ID 반환(개별 취소용).
- 의존성: requests + 표준라이브러리.
"""
import json, os, time, hmac, hashlib, math
from urllib.parse import urlencode
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
KEYS = os.path.join(HERE, "binance_keys.json")
BASE = {"testnet": "https://testnet.binancefuture.com", "mainnet": "https://fapi.binance.com"}

class Binance:
    def __init__(self, keyfile=KEYS):
        with open(keyfile, encoding="utf-8") as f:
            k = json.load(f)
        self.mode = k.get("mode", "testnet")
        self.api_key = k.get("api_key", "")
        self.api_secret = k.get("api_secret", "")
        self.live_orders_enabled = bool(k.get("live_orders_enabled", False))
        self.base = BASE[self.mode]
        self.symbol = k.get("symbol", "BTCUSDT")
        self._filters = {}
        self._hedge = None   # 지연 감지 (None=미확인)

    def _keys_ok(self):
        return self.api_key and self.api_secret and not str(self.api_key).startswith("<")

    # ---------- public ----------
    def price(self, symbol=None):
        s = symbol or self.symbol
        r = requests.get(self.base + "/fapi/v1/ticker/price", params={"symbol": s}, timeout=10)
        r.raise_for_status(); return float(r.json()["price"])

    def get_filters(self, symbol=None):
        s = symbol or self.symbol
        if self._filters.get(s): return self._filters[s]
        r = requests.get(self.base + "/fapi/v1/exchangeInfo", timeout=10); r.raise_for_status()
        f = {"tick": 0.1, "step": 0.001, "minNotional": 5.0}
        for sym in r.json().get("symbols", []):
            if sym["symbol"] == s:
                for flt in sym.get("filters", []):
                    if flt["filterType"] == "PRICE_FILTER": f["tick"] = float(flt["tickSize"])
                    elif flt["filterType"] == "LOT_SIZE": f["step"] = float(flt["stepSize"])
                    elif flt["filterType"] in ("MIN_NOTIONAL", "NOTIONAL"):
                        f["minNotional"] = float(flt.get("notional") or flt.get("minNotional") or 5)
        self._filters[s] = f; return f

    def round_price(self, p, symbol=None):
        tick = self.get_filters(symbol)["tick"]; return round(round(p / tick) * tick, 8)
    def round_qty(self, q, symbol=None):
        step = self.get_filters(symbol)["step"]; return round(math.floor(q / step) * step, 8)

    # ---------- signed ----------
    def _signed(self, method, path, params=None):
        if not self._keys_ok():
            raise RuntimeError("binance_keys.json 에 API 키가 아직 없습니다.")
        params = dict(params or {})
        params["timestamp"] = int(time.time() * 1000); params["recvWindow"] = 5000
        query = urlencode(params)
        sig = hmac.new(self.api_secret.encode(), query.encode(), hashlib.sha256).hexdigest()
        url = f"{self.base}{path}?{query}&signature={sig}"
        r = requests.request(method, url, headers={"X-MBX-APIKEY": self.api_key}, timeout=10)
        try: data = r.json()
        except Exception: r.raise_for_status(); raise
        if isinstance(data, dict) and data.get("code") and int(data.get("code", 0)) < 0:
            raise RuntimeError(f"Binance error {data.get('code')}: {data.get('msg')}")
        return data

    # ---------- 포지션 모드 (헤지/원웨이) ----------
    def hedge(self):
        """계정 포지션 모드 자동감지(캐시). True=헤지(양방향), False=원웨이."""
        if self._hedge is None:
            try:
                r = self._signed("GET", "/fapi/v1/positionSide/dual")
                self._hedge = bool(r.get("dualSidePosition"))
            except Exception:
                self._hedge = False   # 감지 실패 시 보수적으로 원웨이 가정
        return self._hedge

    def _ps(self, position_side):
        """헤지모드면 {'positionSide': 'LONG'/'SHORT'} 반환, 원웨이면 {}."""
        if self.hedge() and position_side in ("LONG", "SHORT"):
            return {"positionSide": position_side}
        return {}

    def balance(self):
        for b in self._signed("GET", "/fapi/v2/balance"):
            if b["asset"] == "USDT":
                return {"wallet": float(b["balance"]), "available": float(b["availableBalance"])}
        return None

    def positions(self, symbol=None):
        s = symbol or self.symbol; out = []
        for p in self._signed("GET", "/fapi/v2/positionRisk", {"symbol": s}):
            amt = float(p["positionAmt"])
            if amt != 0:
                out.append({"symbol": p["symbol"], "side": "LONG" if amt > 0 else "SHORT",
                            "amount": amt, "entry": float(p["entryPrice"]),
                            "mark": float(p["markPrice"]), "pnl": float(p["unRealizedProfit"]),
                            "positionSide": p.get("positionSide", "BOTH")})
        return out

    def open_orders(self, symbol=None):
        return self._signed("GET", "/fapi/v1/openOrders", {"symbol": symbol or self.symbol})

    # ---------- orders ----------
    def _order_guard(self):
        if self.mode == "mainnet" and not self.live_orders_enabled:
            raise RuntimeError("메인넷 실주문 차단 (live_orders_enabled=false).")

    def set_leverage(self, lev, symbol=None):
        return self._signed("POST", "/fapi/v1/leverage", {"symbol": symbol or self.symbol, "leverage": int(lev)})

    def place_limit(self, side, qty, price, position_side=None, symbol=None, reduce_only=False):
        self._order_guard(); s = symbol or self.symbol
        p = {"symbol": s, "side": side, "type": "LIMIT", "timeInForce": "GTC",
             "quantity": self.round_qty(qty, s), "price": self.round_price(price, s)}
        if self.hedge():
            p.update(self._ps(position_side))         # 헤지: positionSide, reduceOnly 금지
        else:
            p["reduceOnly"] = str(reduce_only).lower()  # 원웨이: reduceOnly 허용
        return self._signed("POST", "/fapi/v1/order", p)

    def place_market(self, side, qty, position_side=None, symbol=None, reduce_only=False):
        self._order_guard(); s = symbol or self.symbol
        p = {"symbol": s, "side": side, "type": "MARKET", "quantity": self.round_qty(qty, s)}
        if self.hedge():
            p.update(self._ps(position_side))
        else:
            p["reduceOnly"] = str(reduce_only).lower()
        return self._signed("POST", "/fapi/v1/order", p)

    def place_stop_market(self, side, stop_price, position_side=None, symbol=None, close_position=True):
        self._order_guard(); s = symbol or self.symbol
        p = {"symbol": s, "side": side, "type": "STOP_MARKET",
             "stopPrice": self.round_price(stop_price, s)}
        if close_position:
            p["closePosition"] = "true"               # 전량 손절(해당 포지션 방향)
        if self.hedge():
            p.update(self._ps(position_side))
        elif not close_position:
            p["reduceOnly"] = "true"
        return self._signed("POST", "/fapi/v1/order", p)

    def place_tp_limit(self, side, qty, price, position_side=None, symbol=None):
        self._order_guard(); s = symbol or self.symbol
        p = {"symbol": s, "side": side, "type": "LIMIT", "timeInForce": "GTC",
             "quantity": self.round_qty(qty, s), "price": self.round_price(price, s)}
        if self.hedge():
            p.update(self._ps(position_side))
        else:
            p["reduceOnly"] = "true"
        return self._signed("POST", "/fapi/v1/order", p)

    def cancel_order(self, order_id, symbol=None):
        """개별 주문 취소(주문ID). 손절 본절이동 시 기존 손절만 취소용."""
        return self._signed("DELETE", "/fapi/v1/order", {"symbol": symbol or self.symbol, "orderId": int(order_id)})

    def cancel_all(self, symbol=None):
        return self._signed("DELETE", "/fapi/v1/allOpenOrders", {"symbol": symbol or self.symbol})


if __name__ == "__main__":
    print("=" * 50)
    try: bx = Binance()
    except FileNotFoundError:
        print("❌ binance_keys.json 이 없습니다."); raise SystemExit(1)
    print(f"모드: {bx.mode}  base: {bx.base}  실주문허용: {bx.live_orders_enabled}")
    try: print(f"✅ 공개 시세 {bx.symbol}: {bx.price()}")
    except Exception as e: print(f"❌ 시세 실패: {e}")
    try:
        f = bx.get_filters(); print(f"✅ 거래규칙: 틱 {f['tick']}, 최소수량 {f['step']}, 최소금액 {f['minNotional']} USDT")
    except Exception as e: print(f"❌ 거래규칙 실패: {e}")
    if bx._keys_ok():
        try:
            bal = bx.balance(); print(f"✅ 인증 성공! USDT: wallet={bal['wallet']} avail={bal['available']}")
            print(f"✅ 포지션 모드: {'헤지(양방향)' if bx.hedge() else '원웨이'}")
            print(f"✅ 포지션: {bx.positions() or '없음'}")
        except Exception as e:
            print(f"❌ 인증 실패: {e}  → 키 맞는지 확인")
    else:
        print("ℹ️  아직 키 없음 — binance_keys.json 에 키 넣으면 인증 테스트됨")
    print("=" * 50)
PYEOF_BINX
echo "=== 검증 스크립트 배포 ==="
cat > test_live_order.py <<'PYEOF_TEST'
# -*- coding: utf-8 -*-
"""라이브 배관 검증 — 최소수량 1회 진입→손절세팅→손절취소→즉시청산.
헤지 positionSide 전 경로 확인. finally로 무조건 포지션 정리(안전)."""
import binance_exec, time, math, sys

LEV = 10
print("=" * 54)
bx = binance_exec.Binance()
print(f"모드: {bx.mode} | 실주문허용: {bx.live_orders_enabled}")
if bx.mode != "mainnet" or not bx.live_orders_enabled:
    print("❌ mainnet + live_orders_enabled 아님 → 검증 중단 (안전)"); sys.exit(1)

f = bx.get_filters(); hedge = bx.hedge(); px = bx.price()
print(f"포지션모드: {'헤지(양방향)' if hedge else '원웨이'}")
print(f"거래규칙: 최소금액 {f['minNotional']} USDT · 최소수량 {f['step']} · 틱 {f['tick']}")
print(f"현재가: {px}")
bal = bx.balance()
print(f"잔고: wallet={bal['wallet']} USDT · 가용={bal['available']} USDT")

try:
    bx.set_leverage(LEV); print(f"레버리지 {LEV}x 설정 OK")
except Exception as e:
    print(f"⚠️ 레버리지 설정 실패: {e}")

# 최소금액 +3% 여유, step 올림
qty = round(math.ceil(f['minNotional'] * 1.03 / px / f['step']) * f['step'], 8)
notional = qty * px
print(f"\n▶ 테스트 주문: {qty} BTC = {notional:.1f} USDT 명목 (증거금 ~{notional/LEV:.2f} USDT)")
print("-" * 54)

ps = "LONG"
def mypos():
    return [p for p in bx.positions() if (not hedge) or p.get("positionSide") == ps]

ok = {"진입": False, "포지션확인": False, "손절세팅": False, "손절취소": False, "청산": False, "FLAT": False}
try:
    r = bx.place_market("BUY", qty, position_side=ps)
    ok["진입"] = True; print(f"① 진입(BUY/{ps}) OK — orderId {r.get('orderId')}")
    time.sleep(1.5)
    pos = mypos()
    if pos and abs(pos[0]["amount"]) > 0:
        ok["포지션확인"] = True
        print(f"② 포지션 확인 OK — {pos[0]['amount']} BTC @ {pos[0]['entry']}")
    else:
        print("② ❌ 포지션 안 열림")
    stop_px = bx.round_price(px * 0.95)   # 5% 아래(테스트용, 안 닿음)
    sr = bx.place_stop_market("SELL", stop_px, position_side=ps, close_position=True)
    sid = sr.get("orderId"); ok["손절세팅"] = True
    print(f"③ 손절 세팅 OK @ {stop_px} — orderId {sid}")
    time.sleep(0.5)
    bx.cancel_order(sid); ok["손절취소"] = True
    print(f"④ 손절 취소 OK (본절이동 배관 확인)")
except Exception as e:
    print(f"❌ 에러: {e}")
finally:
    time.sleep(0.7)
    pos = mypos()
    if pos and abs(pos[0]["amount"]) > 1e-9:
        amt = abs(pos[0]["amount"])
        try:
            bx.place_market("SELL", amt, position_side=ps)
            ok["청산"] = True; print(f"⑤ 청산 OK — {amt} BTC 시장가 정리")
        except Exception as e:
            print(f"⑤ ❌ 청산 실패: {e}  ← 바이낸스에서 수동 확인 필요!")
    else:
        ok["청산"] = True; print("⑤ 청산 — 포지션 이미 없음")
    try: bx.cancel_all()
    except Exception: pass
    time.sleep(1.0)
    pos = mypos()
    ok["FLAT"] = not (pos and abs(pos[0]["amount"]) > 1e-9)
    bal2 = bx.balance()
    print("-" * 54)
    print(f"{'✅ 최종 FLAT — 포지션/주문 전부 정리됨' if ok['FLAT'] else '⚠️ 포지션 남음 — 바이낸스 확인!'}")
    print(f"잔고 후: wallet={bal2['wallet']} · 가용={bal2['available']}")
    allok = all(ok.values())
    print("=" * 54)
    print(f"결과: {ok}")
    print("🎯 전부 통과 — 라이브 배관 정상!" if allok else "⚠️ 일부 실패 — 위 로그 확인")
    print("=" * 54)
PYEOF_TEST
echo "=== 문법 체크 ==="
python3 -m py_compile binance_exec.py test_live_order.py && echo "COMPILE OK" || { echo "COMPILE FAIL"; exit 1; }
echo "=== 라이브 배관 검증 실행 ==="
python3 test_live_order.py
