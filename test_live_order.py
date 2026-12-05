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
