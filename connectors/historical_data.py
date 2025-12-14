"""
historical_data.py

과거(히스토리컬) 데이터를 '정확하게' 수집/정규화해서 시뮬레이션에 제공하는 모듈입니다.

- simulation.py 는 이 모듈을 호출해 데이터만 받아 사용합니다.
- 전략/주문/포트폴리오 로직은 여기(또는 simulation.py)에 두지 않습니다.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Dict, Iterable, Optional

import pandas as pd
import requests


class DataIntegrityError(RuntimeError):
    """필수 과거 데이터를 정확히 확보하지 못했을 때 발생합니다."""


@dataclass(frozen=True)
class MarketSnapshot:
    """특정 시점의 시뮬레이션 입력 데이터 스냅샷"""

    timestamp_utc: pd.Timestamp
    current_data: Dict[str, float]
    prices_by_ticker_krw: Dict[str, float]  # 예: {"KRW-USDT": 1350.0, "KRW-ETH": ...}


def _to_utc_timestamp(date_str: str) -> pd.Timestamp:
    """
    date_str(YYYY-MM-DD)을 **KST(Asia/Seoul) 날짜 경계**로 해석한 뒤 UTC로 변환합니다.
    - 사용자가 지정하는 기간은 보통 '한국 날짜' 기준이므로, 업비트 캔들(KST)과 정합성을 맞춥니다.
    """
    ts = pd.Timestamp(date_str).tz_localize("Asia/Seoul").tz_convert("UTC")
    return ts


def _ensure_tz_utc_index(df: pd.DataFrame, assume_tz: str) -> pd.DataFrame:
    """
    외부 라이브러리에서 tz-naive로 오는 시계열을 UTC tz-aware로 정규화합니다.
    - Upbit(pyupbit) OHLCV는 보통 KST(Asia/Seoul) 기준으로 tz-naive가 들어옵니다.
    """
    if df is None or df.empty:
        return df
    idx = df.index
    if getattr(idx, "tz", None) is None:
        df = df.copy()
        df.index = df.index.tz_localize(assume_tz).tz_convert("UTC")
        return df
    df = df.copy()
    df.index = df.index.tz_convert("UTC")
    return df


def _asof_close(df: pd.DataFrame, ts_utc: pd.Timestamp) -> Optional[float]:
    if df is None or df.empty:
        return None
    df = df.sort_index()
    if df.index[0] > ts_utc:
        return None
    # pandas asof: 마지막으로 관측된(<= ts) 값
    try:
        close_series = df["close"]
    except KeyError:
        return None
    v = close_series.asof(ts_utc)
    if pd.isna(v):
        return None
    return float(v)


class HistoricalDataProvider:
    """
    시뮬레이션에 필요한 과거 데이터를 수집/캐싱하고,
    각 timestamp 마다 main/strategy가 요구하는 형태(current_data)로 제공합니다.
    """

    def __init__(
        self,
        start_date: str,
        end_date: str,
        *,
        upbit_interval: str = "minute60",
        binance_interval: str = "1h",
        missing_policy: str = "error",  # error|ffill|skip
        request_timeout_sec: int = 10,
        cache_dir: str = ".cache/historical",
    ):
        self.start_utc = _to_utc_timestamp(start_date)
        # end_date는 그 날의 23:59:59 까지 포함되도록 하루 끝으로 확장
        self.end_utc = _to_utc_timestamp(end_date) + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)

        self.upbit_interval = upbit_interval
        self.binance_interval = binance_interval
        self.missing_policy = missing_policy
        self.request_timeout_sec = request_timeout_sec

        self.cache_dir = cache_dir
        os.makedirs(self.cache_dir, exist_ok=True)

        self._upbit_ohlcv: Dict[str, pd.DataFrame] = {}
        self._binance_ohlcv: Dict[str, pd.DataFrame] = {}
        self._fx_usdkrw_daily: Optional[pd.Series] = None  # index: UTC day, value: KRW per 1 USD

    # -----------------------------
    # Cache helpers
    # -----------------------------
    def _cache_path(self, kind: str, name: str, interval: str) -> str:
        safe = (
            f"{kind}__{name}__{interval}__{self.start_utc.date().isoformat()}__{self.end_utc.date().isoformat()}"
            .replace("/", "_")
            .replace(":", "_")
        )
        return os.path.join(self.cache_dir, f"{safe}.pkl")

    def _load_cached_df(self, kind: str, name: str, interval: str) -> Optional[pd.DataFrame]:
        path = self._cache_path(kind, name, interval)
        if not os.path.exists(path):
            return None
        try:
            df = pd.read_pickle(path)
            if df is None or df.empty:
                return None
            # 범위가 충분히 포함되는지 확인
            df = df.sort_index()
            if df.index.min() > self.start_utc or df.index.max() < self.end_utc:
                return None
            return df
        except Exception:
            return None

    def _save_cached_df(self, df: pd.DataFrame, kind: str, name: str, interval: str) -> None:
        if df is None or df.empty:
            return
        path = self._cache_path(kind, name, interval)
        try:
            df.to_pickle(path)
        except Exception:
            # 캐시 저장 실패는 치명적이지 않음
            pass

    def _load_cached_series(self, kind: str, name: str) -> Optional[pd.Series]:
        path = self._cache_path(kind, name, "daily")
        if not os.path.exists(path):
            return None
        try:
            s = pd.read_pickle(path)
            if s is None or len(s) == 0:
                return None
            s = s.sort_index()
            return s
        except Exception:
            return None

    def _save_cached_series(self, s: pd.Series, kind: str, name: str) -> None:
        if s is None or len(s) == 0:
            return
        path = self._cache_path(kind, name, "daily")
        try:
            s.to_pickle(path)
        except Exception:
            pass

    # -----------------------------
    # Public API
    # -----------------------------
    def preload(self, *, upbit_tickers: Iterable[str], binance_symbols: Iterable[str]) -> None:
        upbit_tickers = sorted(set(upbit_tickers))
        binance_symbols = sorted(set(binance_symbols))

        t0 = time.time()

        for i, ticker in enumerate(upbit_tickers, start=1):
            print(f"[DATA] Upbit OHLCV {i}/{len(upbit_tickers)}: {ticker} ({self.upbit_interval})")
            self._upbit_ohlcv[ticker] = self._fetch_upbit_ohlcv(ticker, interval=self.upbit_interval)

        for i, symbol in enumerate(binance_symbols, start=1):
            print(f"[DATA] Binance Klines {i}/{len(binance_symbols)}: {symbol} ({self.binance_interval})")
            self._binance_ohlcv[symbol] = self._fetch_binance_klines(symbol, interval=self.binance_interval)

        print("[DATA] FX USDKRW daily timeseries")
        self._fx_usdkrw_daily = self._fetch_usdkrw_timeseries_daily()

        dt_sec = time.time() - t0
        print(f"[DATA] preload 완료: {dt_sec:.1f}s")

    def iter_timestamps(self) -> pd.DatetimeIndex:
        freq = self._pandas_freq_for_upbit_interval(self.upbit_interval)
        # UTC 기준으로 일정 간격 스텝을 생성
        return pd.date_range(start=self.start_utc, end=self.end_utc, freq=freq, tz="UTC")

    def snapshot(self, ts_utc: pd.Timestamp, *, traded_symbols: Iterable[str]) -> MarketSnapshot:
        """
        특정 시점(ts_utc) 기준으로, 전략이 필요로 하는 current_data와,
        주문 체결(업비트 KRW 마켓)에 필요한 KRW 가격표를 함께 제공합니다.
        """

        traded_symbols = sorted(set(traded_symbols))
        prices_by_ticker_krw: Dict[str, float] = {}

        # 1) 업비트 KRW 가격(체결 가격 기준)
        for sym in traded_symbols:
            ticker = f"KRW-{sym.upper()}"
            upbit_df = self._upbit_ohlcv.get(ticker)
            price_krw = _asof_close(upbit_df, ts_utc)
            if price_krw is None:
                return self._handle_missing(
                    f"upbit:{ticker}",
                    ts_utc,
                    hint=f"Upbit OHLCV({self.upbit_interval})에서 {ticker} 가격을 찾지 못했습니다.",
                )
            prices_by_ticker_krw[ticker] = price_krw

        # 2) 환율(USD->KRW) : daily를 시간에 맞춰 asof
        fx = self._fx_at(ts_utc)
        if fx is None:
            return self._handle_missing(
                "fx:USDKRW",
                ts_utc,
                hint="USD/KRW 환율(일별)을 확보하지 못했습니다.",
            )

        # 3) 전략 입력(current_data) 구성
        current_data: Dict[str, float] = {}

        # 3-1) 공통: 환율, USDT 업비트 가격, 김프
        usdt_upbit_price = prices_by_ticker_krw.get("KRW-USDT")
        if usdt_upbit_price is None:
            # traded_symbols에 USDT가 없더라도 김프 계산 위해 필요
            usdt_df = self._upbit_ohlcv.get("KRW-USDT")
            usdt_upbit_price = _asof_close(usdt_df, ts_utc)
            if usdt_upbit_price is None:
                return self._handle_missing(
                    "upbit:KRW-USDT",
                    ts_utc,
                    hint="김치 프리미엄 계산을 위한 KRW-USDT 가격이 필요합니다.",
                )
            prices_by_ticker_krw["KRW-USDT"] = usdt_upbit_price

        current_data["usdt_price"] = float(usdt_upbit_price)
        current_data["usdt_krw_price"] = float(fx)
        # 김프 = (업비트 USDT - 환율) / 환율 * 100
        current_data["kimchi_premium"] = (float(usdt_upbit_price) - float(fx)) / float(fx) * 100.0

        # 3-2) 트렌드라인 전략용: {symbol}_usdt_price (바이낸스 USD 가격)
        for sym in traded_symbols:
            if sym.upper() == "USDT":
                continue
            binance_symbol = f"{sym.upper()}USDT"
            bdf = self._binance_ohlcv.get(binance_symbol)
            usd_price = _asof_close(bdf, ts_utc)
            if usd_price is None:
                return self._handle_missing(
                    f"binance:{binance_symbol}",
                    ts_utc,
                    hint=f"Binance Klines({self.binance_interval})에서 {binance_symbol} 가격을 찾지 못했습니다.",
                )
            current_data[f"{sym.lower()}_usdt_price"] = float(usd_price)

        # 3-3) 전략에서 참조 가능하도록 timestamp_ms 제공(UTC)
        current_data["timestamp_ms"] = float(int(ts_utc.timestamp() * 1000))

        return MarketSnapshot(timestamp_utc=ts_utc, current_data=current_data, prices_by_ticker_krw=prices_by_ticker_krw)

    # -----------------------------
    # Missing-data handling
    # -----------------------------
    def _handle_missing(self, series: str, ts_utc: pd.Timestamp, *, hint: str) -> MarketSnapshot:
        msg = f"[MISSING_DATA] {series} @ {ts_utc.isoformat()} | {hint}"
        if self.missing_policy == "skip":
            raise DataIntegrityError(msg + " (missing_policy=skip 은 상위에서 해당 스텝을 skip 처리해야 합니다)")
        if self.missing_policy == "ffill":
            # ffill은 _asof_close가 이미 제공하는 '이전값' 기반이므로,
            # 여기로 들어왔다는 건 ffill도 불가능(초기 구간 결측 등)인 경우입니다.
            raise DataIntegrityError(msg + " (ffill 불가)")
        raise DataIntegrityError(msg)

    # -----------------------------
    # Fetchers
    # -----------------------------
    def _fetch_upbit_ohlcv(self, ticker: str, *, interval: str) -> pd.DataFrame:
        cached = self._load_cached_df("upbit", ticker, interval)
        if cached is not None:
            # 캐시 히트
            return cached

        try:
            import pyupbit
        except Exception as e:
            raise DataIntegrityError(f"pyupbit import 실패: {e}") from e

        # pyupbit paging: to 기준 최대 200개씩
        start = self.start_utc
        end = self.end_utc
        to_dt = end.tz_convert("Asia/Seoul")  # Upbit 캔들 기준이 KST인 경우가 많음

        chunks = []
        last_oldest_kst: Optional[pd.Timestamp] = None
        last_to_dt: Optional[pd.Timestamp] = None

        while True:
            # pyupbit는 tz-aware datetime을 싫어할 수 있어, KST 기준 tz-naive로 전달
            df = None
            # 레이트리밋/일시 실패 대비 재시도
            for attempt in range(3):
                df = pyupbit.get_ohlcv(ticker, interval=interval, to=to_dt.tz_localize(None).to_pydatetime(), count=200)
                if df is not None and not df.empty:
                    break
                time.sleep(0.4 * (attempt + 1))

            if df is None or df.empty:
                break
            chunks.append(df)
            oldest = df.index.min()
            if pd.isna(oldest):
                break
            # df.index는 보통 tz-naive(KST)로 오므로 KST로 가정하고 UTC 변환 전에 비교
            oldest_kst = pd.Timestamp(oldest).tz_localize("Asia/Seoul")
            # 안전장치: 같은 페이지가 반복되면 무한루프를 끊음
            if last_oldest_kst is not None and oldest_kst == last_oldest_kst:
                break
            if last_to_dt is not None and to_dt == last_to_dt:
                break
            last_oldest_kst = oldest_kst
            last_to_dt = to_dt

            if oldest_kst.tz_convert("UTC") <= start:
                break
            to_dt = (oldest_kst - pd.Timedelta(seconds=1))
            time.sleep(0.12)

        if not chunks:
            extra = ""
            if ticker.upper() == "KRW-USDT":
                extra = (
                    " KRW-USDT는 기간/상장시점에 따라 캔들 데이터가 없을 수 있습니다. "
                    "이 경우 (1) 기간을 KRW-USDT 상장 이후로 조정하거나, (2) USDT 전략을 비활성화한 뒤 재시도하세요."
                )
            raise DataIntegrityError(
                f"Upbit OHLCV 수집 실패: {ticker} ({interval}) - 응답이 비었습니다. "
                f"네트워크/레이트리밋을 확인하거나 기간을 줄여주세요.{extra}"
            )

        df_full = pd.concat(chunks).sort_index()
        df_full = df_full[~df_full.index.duplicated(keep="last")]
        df_full = _ensure_tz_utc_index(df_full, assume_tz="Asia/Seoul")

        # 요청 범위로 필터(UTC)
        df_full = df_full[(df_full.index >= start) & (df_full.index <= end)]
        if df_full.empty:
            raise DataIntegrityError(f"Upbit OHLCV 범위 필터 후 데이터 없음: {ticker} ({interval})")

        self._save_cached_df(df_full, "upbit", ticker, interval)
        return df_full

    def _fetch_binance_klines(self, symbol: str, *, interval: str) -> pd.DataFrame:
        """
        Binance public Klines endpoint를 사용합니다. (API 키 불필요)
        - https://api.binance.com/api/v3/klines
        """
        cached = self._load_cached_df("binance", symbol, interval)
        if cached is not None:
            return cached
        start_ms = int(self.start_utc.timestamp() * 1000)
        end_ms = int(self.end_utc.timestamp() * 1000)

        url = "https://api.binance.com/api/v3/klines"
        limit = 1000
        out = []
        cursor = start_ms

        while cursor < end_ms:
            params = {"symbol": symbol, "interval": interval, "startTime": cursor, "endTime": end_ms, "limit": limit}
            try:
                resp = requests.get(url, params=params, timeout=self.request_timeout_sec)
                resp.raise_for_status()
                rows = resp.json()
            except Exception as e:
                # 일시 실패 재시도(최대 3회)
                ok = False
                for attempt in range(3):
                    time.sleep(0.6 * (attempt + 1))
                    try:
                        resp = requests.get(url, params=params, timeout=self.request_timeout_sec)
                        resp.raise_for_status()
                        rows = resp.json()
                        ok = True
                        break
                    except Exception:
                        ok = False
                if not ok:
                    raise DataIntegrityError(f"Binance Klines 요청 실패: {symbol} ({interval}) - {e}") from e

            if not rows:
                break
            out.extend(rows)
            last_open_time = int(rows[-1][0])
            # 다음 페이지: 마지막 openTime 다음 캔들로 이동
            cursor = last_open_time + 1
            time.sleep(0.05)

            # 안전장치: 동일한 openTime 반복 방지
            if len(rows) == 1 and int(rows[0][0]) == last_open_time and cursor <= last_open_time:
                break

        if not out:
            raise DataIntegrityError(f"Binance Klines 수집 실패: {symbol} ({interval}) - 응답이 비었습니다.")

        df = pd.DataFrame(
            out,
            columns=[
                "open_time",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "close_time",
                "quote_asset_volume",
                "num_trades",
                "taker_buy_base",
                "taker_buy_quote",
                "ignore",
            ],
        )
        df["open_time"] = pd.to_datetime(df["open_time"], unit="ms", utc=True)
        for col in ["open", "high", "low", "close", "volume"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.set_index("open_time").sort_index()
        df = df[(df.index >= self.start_utc) & (df.index <= self.end_utc)]
        if df.empty:
            raise DataIntegrityError(f"Binance Klines 범위 필터 후 데이터 없음: {symbol} ({interval})")

        self._save_cached_df(df, "binance", symbol, interval)
        return df

    def _fetch_usdkrw_timeseries_daily(self) -> pd.Series:
        """
        USD/KRW 일별 환율을 타임시리즈로 가져옵니다.
        1) 기본: exchangerate.host (무료, 키 불필요)
        2) 보조: AlphaVantage (키 필요) - ALPHAVANTAGE_API_KEY 환경변수 사용
        """
        cached = self._load_cached_series("fx", "USDKRW")
        if cached is not None:
            return cached
        # 1) exchangerate.host timeseries
        start_date = self.start_utc.date().isoformat()
        end_date = self.end_utc.date().isoformat()
        url = "https://api.exchangerate.host/timeseries"
        params = {"start_date": start_date, "end_date": end_date, "base": "USD", "symbols": "KRW"}
        try:
            r = requests.get(url, params=params, timeout=self.request_timeout_sec)
            r.raise_for_status()
            data = r.json()
            if not data.get("success"):
                raise RuntimeError(f"exchangerate.host 실패 응답: {data}")
            rates = data.get("rates", {})
            if not rates:
                raise RuntimeError("exchangerate.host rates 비어있음")
            s = pd.Series({k: v.get("KRW") for k, v in rates.items()}, dtype="float64")
            s.index = pd.to_datetime(s.index, utc=True)
            s = s.sort_index()
            s = s.dropna()
            if s.empty:
                raise RuntimeError("exchangerate.host 환율 시리즈가 비었습니다.")
            self._save_cached_series(s, "fx", "USDKRW")
            return s
        except Exception:
            # 2) AlphaVantage fallback
            api_key = os.environ.get("ALPHAVANTAGE_API_KEY")
            if not api_key:
                raise DataIntegrityError(
                    "USD/KRW 환율 수집 실패. 기본 소스(exchangerate.host) 접근이 실패했고, "
                    "대체 소스(AlphaVantage)를 쓰려면 환경변수 ALPHAVANTAGE_API_KEY 가 필요합니다."
                )

            url2 = "https://www.alphavantage.co/query"
            params2 = {"function": "FX_DAILY", "from_symbol": "USD", "to_symbol": "KRW", "apikey": api_key, "outputsize": "full"}
            r2 = requests.get(url2, params=params2, timeout=self.request_timeout_sec)
            r2.raise_for_status()
            data2 = r2.json()
            ts = data2.get("Time Series FX (Daily)")
            if not ts:
                raise DataIntegrityError(f"AlphaVantage FX_DAILY 응답에 Time Series 없음: {data2}")

            s2 = pd.Series({k: float(v["4. close"]) for k, v in ts.items()})
            s2.index = pd.to_datetime(s2.index, utc=True)
            s2 = s2.sort_index()
            s2 = s2[(s2.index.date >= self.start_utc.date()) & (s2.index.date <= self.end_utc.date())]
            if s2.empty:
                raise DataIntegrityError("AlphaVantage 환율 시리즈가 비었습니다.")
            self._save_cached_series(s2, "fx", "USDKRW")
            return s2

    def _fx_at(self, ts_utc: pd.Timestamp) -> Optional[float]:
        if self._fx_usdkrw_daily is None or self._fx_usdkrw_daily.empty:
            return None
        s = self._fx_usdkrw_daily.sort_index()
        # 사용자가 지정하는 기간/일자는 KST 기준이므로, 환율도 KST 날짜에 맞춰 조회
        kst_date = ts_utc.tz_convert("Asia/Seoul").date()
        ref = pd.Timestamp(kst_date).tz_localize("UTC")
        v = s.asof(ref)
        if pd.isna(v):
            return None
        return float(v)

    # -----------------------------
    # Helpers
    # -----------------------------
    @staticmethod
    def _pandas_freq_for_upbit_interval(interval: str) -> str:
        # pyupbit interval -> pandas frequency
        mapping = {
            "minute1": "1min",
            "minute3": "3min",
            "minute5": "5min",
            "minute10": "10min",
            "minute15": "15min",
            "minute30": "30min",
            "minute60": "1h",
            "minute240": "4h",
            "day": "1D",
            "week": "1W",
            "month": "1M",
        }
        if interval not in mapping:
            raise ValueError(f"지원하지 않는 upbit_interval: {interval}")
        return mapping[interval]

