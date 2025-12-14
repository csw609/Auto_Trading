# 📊 자동매매 시뮬레이션 가이드

## 🔑 필요한 API 키 / 설정

### 1) 업비트 API 키 (실거래용 / 시뮬레이션에는 보통 불필요)
- 시뮬레이션은 `pyupbit.get_ohlcv()` **공개 OHLCV**를 사용하므로 보통 API 키 없이 실행됩니다.
- 실제 거래(실주문)를 하려면 필요:
  - `UPBIT_ACCESS_KEY`
  - `UPBIT_SECRET_KEY`
- 설정 위치: `.env`

### 2) 환율 API 키 (선택사항 / 가용성 향상)
- 기본값(권장): `exchangerate.host`의 **USD/KRW 일별 타임시리즈**를 사용합니다. (키 불필요)
- 만약 `exchangerate.host` 접근이 막히거나 불안정하면 대체로 아래 키를 설정할 수 있습니다.
  - `ALPHAVANTAGE_API_KEY` (Alpha Vantage FX_DAILY)
    - 발급: `https://www.alphavantage.co/support/#api-key`
    - 설정: `.env` 또는 OS 환경변수

### 3) 바이낸스 API 키 (불필요)
- 시뮬레이션은 `api.binance.com`의 **공개 Klines 엔드포인트**를 사용합니다. (키 불필요)

## ⚙️ `.env` 파일 예시 (선택사항)

```bash
# 업비트 API (실거래용)
UPBIT_ACCESS_KEY=YOUR_UPBIT_ACCESS_KEY
UPBIT_SECRET_KEY=YOUR_UPBIT_SECRET_KEY

# 환율(선택사항) - 기본은 키 없이 exchangerate.host 사용
ALPHAVANTAGE_API_KEY=YOUR_ALPHAVANTAGE_API_KEY
```

## 🚀 시뮬레이션 실행 방법

### 1) 기본 실행 (1시간봉, 2024년)

```bash
python simulation.py --start 2024-01-01 --end 2024-12-31 --initial-krw 1000000
```

### 2) 데이터 주기/누락 처리 옵션

```bash
# 업비트 OHLCV 간격 변경
python simulation.py --start 2024-01-01 --end 2024-12-31 --upbit-interval minute60

# 필수 데이터 누락 시, 실행 중에 스킵/중단 선택
python simulation.py --start 2024-01-01 --end 2024-12-31 --on-missing prompt
```

## 📈 시뮬레이션 데이터 소스 (정확 데이터 우선)

- **업비트 체결가(KRW 마켓)**: `pyupbit.get_ohlcv()` (히스토리컬 OHLCV)
- **바이낸스 USD 가격(전략 입력용)**: Binance public Klines (히스토리컬 OHLCV)
- **USD/KRW 환율(김프 계산용)**: `exchangerate.host` timeseries(일별) (필요시 Alpha Vantage로 대체)

## 📊 출력 파일

### 1) `simulation_trades.csv` (거래 내역)

```csv
timestamp,strategy,action,symbol,ticker,price_krw,krw_amount,quantity,fee_krw,krw_before,krw_after,symbol_before,symbol_after
```

### 2) `simulation_monitoring.csv` (일일 모니터링)

```csv
timestamp_utc,timestamp_kst,portfolio_value_krw,krw_balance,kimchi_premium_pct,usdkrw,upbit_usdt_krw,balance_USDT,price_krw_USDT,...
```

## 🔧 문제 해결

### 문제 1: 데이터 수집 실패 / 필수 데이터 누락
- **원인**: 네트워크 문제, 레이트리밋, 기간이 너무 큼, 특정 심볼 데이터 공백
- **해결**: 기간을 줄이거나(`--start/--end`), interval을 키워서(`--upbit-interval minute60`) 재시도

### 문제 2: 환율 소스 접근 실패
- **해결**: `ALPHAVANTAGE_API_KEY`를 설정해 대체 소스를 사용
