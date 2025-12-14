"""simulation.py

과거 데이터를 기반으로 자동매매 프로그램을 '가상 실행'하여 성과를 계산합니다.

중요 원칙
- 이 파일은 **시뮬레이션 오케스트레이션**만 담당합니다.
- 전략(매수/매도 판단) 코드는 strategies/* 를 그대로 사용합니다.
- 주문/체결/잔고 업데이트 로직은 execution/order_manager.py(시뮬레이션 ledger) 를 사용합니다.
- 과거 데이터는 connectors/historical_data.py 를 통해 확보합니다.

출력
- simulation_monitoring.csv : 일별 모니터링(잔고/평가액/핵심지표)
- simulation_trades.csv     : 체결(거래) 내역

실행 예시
- python simulation.py --start 2024-01-01 --end 2024-12-31 --initial-krw 1000000
"""

from __future__ import annotations

import argparse
import sys
from typing import List, Set

from config import settings
from connectors.historical_data import DataIntegrityError, HistoricalDataProvider
from execution.order_manager import OrderManager
from simulation_csv import SimulationCSVLogger

# 전략은 기존 코드 그대로 import
from strategies.USDT_kimchipremium import KimchiPremiumStrategy
from strategies.TrendlineStrategy import TrendlineStrategy


def get_strategy_class(strategy_type: str):
    if strategy_type == "KIMP_GRID":
        return KimchiPremiumStrategy
    if strategy_type == "TRENDLINE":
        return TrendlineStrategy
    return None


def build_active_strategies():
    active = []
    for conf in settings.STRATEGY_LIST:
        if not conf.get("is_active"):
            continue
        cls = get_strategy_class(conf.get("strategy_type"))
        if cls is None:
            continue
        active.append(cls(conf))
    return active


def traded_symbols_from_strategies(strategies) -> List[str]:
    syms: Set[str] = set()
    for s in strategies:
        syms.add(str(s.symbol).upper())
    return sorted(syms)


def parse_args(argv: List[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Backtest simulation runner")
    p.add_argument("--start", default="2024-01-01", help="시작일 (YYYY-MM-DD)")
    p.add_argument("--end", default="2024-12-31", help="종료일 (YYYY-MM-DD)")
    p.add_argument("--initial-krw", type=float, default=1_000_000, help="초기 KRW 자본")

    # 데이터 주기
    p.add_argument(
        "--upbit-interval",
        default="minute60",
        choices=["minute1", "minute3", "minute5", "minute10", "minute15", "minute30", "minute60", "minute240", "day"],
        help="업비트 OHLCV 간격(pyupbit interval)",
    )
    p.add_argument(
        "--binance-interval",
        default="1h",
        choices=["1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d"],
        help="바이낸스 Klines 간격",
    )

    # 데이터 결측 처리
    p.add_argument(
        "--on-missing",
        default="prompt",
        choices=["prompt", "abort", "skip"],
        help="필수 데이터 누락 시 처리: prompt(질문) / abort(중단) / skip(해당 스텝 스킵)",
    )

    p.add_argument("--trades-csv", default="simulation_trades.csv")
    p.add_argument("--monitoring-csv", default="simulation_monitoring.csv")
    p.add_argument(
        "--cache-dir",
        default=".cache/historical",
        help="과거 데이터 캐시 디렉토리 (첫 실행 로딩을 줄이려면 유지 권장)",
    )
    return p.parse_args(argv)


def main(argv: List[str]) -> int:
    args = parse_args(argv)

    # 시뮬레이션 모드로 강제
    settings.IS_SIMULATION = True

    strategies = build_active_strategies()
    if not strategies:
        print("[FATAL] 활성화된 전략이 없습니다. config/settings.py 의 STRATEGY_LIST 를 확인하세요.")
        return 2

    def build_provider_and_symbols(active_strategies):
        syms = traded_symbols_from_strategies(active_strategies)
        upbit_tickers_local = {f"KRW-{sym}" for sym in syms}
        # KimchiPremiumStrategy가 활성일 때만 KRW-USDT가 필수
        needs_usdt_market = any(getattr(s, "symbol", "").upper() == "USDT" for s in active_strategies)
        if needs_usdt_market:
            upbit_tickers_local.add("KRW-USDT")
        binance_symbols_local = {f"{sym}USDT" for sym in syms if sym != "USDT"}

        provider_local = HistoricalDataProvider(
            args.start,
            args.end,
            upbit_interval=args.upbit_interval,
            binance_interval=args.binance_interval,
            missing_policy="error",  # 정확성 우선: 기본은 error
            cache_dir=args.cache_dir,
        )
        return syms, upbit_tickers_local, binance_symbols_local, provider_local

    traded_symbols, upbit_tickers, binance_symbols, provider = build_provider_and_symbols(strategies)

    print("=" * 60)
    print("🚀 시뮬레이션 시작")
    print(f"- 기간: {args.start} ~ {args.end}")
    print(f"- 초기자본: {args.initial_krw:,.0f} KRW")
    print(f"- 업비트 interval: {args.upbit_interval} | 바이낸스 interval: {args.binance_interval}")
    print(f"- 활성 전략: {len(strategies)}개 | 대상 심볼: {', '.join(traded_symbols)}")
    print("=" * 60)

    print("📥 과거 데이터 로딩 중...")
    try:
        provider.preload(upbit_tickers=upbit_tickers, binance_symbols=binance_symbols)
    except DataIntegrityError as e:
        if args.on_missing != "prompt":
            raise

        print("\n" + str(e))
        print("\n필수 과거 데이터(특히 KRW-USDT)가 비어있습니다.")
        print("가능한 원인: 해당 기간에 업비트 KRW-USDT 마켓이 없었거나, API가 일시적으로 빈 응답을 반환함")
        print("\n선택지:")
        print("- A) 중단 후 기간을 조정(권장)")
        print("- D) USDT 전략(김프 그리드)을 끄고 계속(USDT 매매는 시뮬레이션하지 않음)")
        choice = input("선택 (A/D): ").strip().lower()
        if choice.startswith("d"):
            strategies = [s for s in strategies if getattr(s, "symbol", "").upper() != "USDT"]
            if not strategies:
                print("[FATAL] USDT 전략을 제외하니 활성 전략이 0개입니다. 기간 조정이 필요합니다.")
                return 2
            traded_symbols, upbit_tickers, binance_symbols, provider = build_provider_and_symbols(strategies)
            print("\n📥 (USDT 전략 제외) 과거 데이터 재로딩 중...")
            provider.preload(upbit_tickers=upbit_tickers, binance_symbols=binance_symbols)
        else:
            return 2
    print("✅ 데이터 로딩 완료")

    order_mgr = OrderManager(None)
    order_mgr.configure_simulation(initial_krw=args.initial_krw)

    logger = SimulationCSVLogger(trades_path=args.trades_csv, monitoring_path=args.monitoring_csv)

    try:
        timestamps = provider.iter_timestamps()
        total = len(timestamps)

        for i, ts in enumerate(timestamps):
            # 진행률(대량 출력 방지: 하루 1회)
            if ts.hour == 0:
                pct = (i / max(total, 1)) * 100
                print(f"📈 진행률 {pct:5.1f}% | {ts.tz_convert('Asia/Seoul').strftime('%Y-%m-%d')} (KST)")

            try:
                snap = provider.snapshot(ts, traded_symbols=traded_symbols)
            except DataIntegrityError as e:
                if args.on_missing == "skip":
                    print(f"[WARN] 데이터 누락으로 스킵: {e}")
                    continue
                if args.on_missing == "prompt":
                    print("\n" + str(e))
                    print("\n필수 과거 데이터를 확보하지 못했습니다.")
                    print("- 1) (권장) 중단 후 네트워크/레이트리밋 확인, 기간/interval 조정")
                    print("- 2) 이 스텝만 무시하고 계속(결과 왜곡 가능)")
                    choice = input("선택 (A=중단 / S=스킵): ").strip().lower()
                    if choice.startswith("s"):
                        continue
                # abort
                raise

            # 주문 체결을 위한 현재가 주입
            ts_iso = snap.timestamp_utc.isoformat()
            order_mgr.set_simulation_market_state(timestamp_iso=ts_iso, prices_by_ticker_krw=snap.prices_by_ticker_krw)

            # 전략 실행 및 주문
            for strat in strategies:
                symbol_balance, krw_balance = order_mgr.get_current_balance(strat.symbol)
                action, amount_type, amount_value = strat.determine_action_and_amount(
                    snap.current_data, krw_balance, symbol_balance
                )

                if action not in ("BUY", "SELL"):
                    continue
                if amount_value is None or float(amount_value) <= 0:
                    continue

                try:
                    res = order_mgr.execute_market_order_simulation(
                        action,
                        float(amount_value),
                        strat.symbol,
                        strategy_name=strat.name,
                        timestamp_iso=ts_iso,
                    )
                    trade = res.get("trade")
                    if trade:
                        logger.log_trade(trade)
                except Exception as e:
                    # 주문 실패는 시뮬레이션을 중단하지 않고 기록만 남김
                    print(f"[ORDER_FAIL] {strat.name} {action} {strat.symbol}: {e}")

            # 일별 모니터링(자정 KST 기준): CSV 저장
            ts_kst = ts.tz_convert("Asia/Seoul")
            if ts_kst.hour == 0:
                pv = order_mgr.get_simulation_portfolio_value_krw() or 0.0
                balances = order_mgr.get_simulation_balances()

                row = {
                    "timestamp_utc": ts_iso,
                    "timestamp_kst": ts_kst.isoformat(),
                    "portfolio_value_krw": pv,
                    "krw_balance": balances.get("KRW", 0.0),
                    "kimchi_premium_pct": snap.current_data.get("kimchi_premium", 0.0),
                    "usdkrw": snap.current_data.get("usdt_krw_price", 0.0),
                    "upbit_usdt_krw": snap.current_data.get("usdt_price", 0.0),
                }

                # 대상 심볼별 잔고/가격
                for sym in traded_symbols:
                    row[f"balance_{sym}"] = balances.get(sym, 0.0)
                    row[f"price_krw_{sym}"] = snap.prices_by_ticker_krw.get(f"KRW-{sym}", 0.0)

                # 트렌드라인용 바이낸스 USD 가격도 같이 저장
                for sym in traded_symbols:
                    if sym == "USDT":
                        continue
                    row[f"binance_{sym}USDT_usd"] = snap.current_data.get(f"{sym.lower()}_usdt_price", 0.0)

                logger.log_monitoring(row)

        # 종료 요약
        final_pv = order_mgr.get_simulation_portfolio_value_krw() or 0.0
        total_return = (final_pv - args.initial_krw) / args.initial_krw * 100.0 if args.initial_krw > 0 else 0.0

        print("\n" + "=" * 60)
        print("✅ 시뮬레이션 완료")
        print(f"- 최종 평가액: {final_pv:,.0f} KRW")
        print(f"- 총 수익률: {total_return:+.2f}%")
        print(f"- 거래내역 CSV: {args.trades_csv}")
        print(f"- 모니터링 CSV: {args.monitoring_csv}")
        print("=" * 60)

        return 0

    finally:
        logger.close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
