"""BingX USDT-M 永續合約公開行情客戶端（唯讀、僅標準庫）。

源自 AI_Trading_Crypto/src/data/bingx.py，改造重點：
- 只用標準庫（GitHub Actions 上不需 pip install）。
- 不讀任何金鑰：本 repo 只打公開 GET 端點，永不簽名、永不下單。
- 任何失敗一律拋 BingXAPIError（帶 endpoint 與原因），由收集器顯式寫入資料檔，不靜默。
- 每個請求都有 timeout；同一進程內做最小間隔節流。

端點（2026-12-02 實測）：
    GET /openApi/swap/v3/quote/openInterest   不帶 symbol → 全市場快照陣列；只有「當下」值，
                                               startTime/endTime 參數被忽略（V8：無歷史）
    GET /openApi/swap/v2/quote/openInterest   單一 symbol 快照（v3 失敗時的備援）
    GET /openApi/swap/v2/quote/premiumIndex   標記價、目前資金費率、下次結算時間
    GET /openApi/swap/v2/quote/fundingRate    歷史資金費率（新到舊）
    GET /openApi/swap/v2/quote/bookTicker     最佳買賣（必須帶 symbol）
    GET /openApi/swap/v3/quote/klines         K 線（新到舊；endTime 語意 = 回傳 ≤ endTime 的最後 limit 根）
    GET /openApi/swap/v2/quote/contracts      合約清單
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = os.environ.get("BDC_BASE_URL") or "https://open-api.bingx.com"  # 覆寫僅供故障模擬
DEMO_BASE_URL = "https://open-api-vst.bingx.com"
USER_AGENT = "bingx-data-collector/0.1 (public market data; read-only)"
# 實測 2026-12-02：連續打 klines 約 1 分鐘後回 HTTP 200 + code=100410 msg='请稍后重试'（限流），需退避重試。
RATE_LIMIT_CODES = {100410}


class BingXAPIError(RuntimeError):
    """BingX 請求或回傳異常。"""

    def __init__(self, msg: str, *, path: str = "", http_status: int | None = None,
                 code: int | None = None):
        super().__init__(msg)
        self.path, self.http_status, self.code = path, http_status, code

    def as_dict(self) -> dict:
        return {"msg": str(self)[:500], "path": self.path, "http_status": self.http_status,
                "code": self.code}


class Client:
    def __init__(self, base_url: str = BASE_URL, timeout: float = 10.0,
                 min_interval_s: float = 0.25, retries: int = 2):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.min_interval_s = min_interval_s
        self.retries = retries
        self._last = 0.0
        self.rate_limit_hits = 0  # 呼叫端可據此自適應放慢

    # -- 底層 --------------------------------------------------------------
    def _pace(self) -> None:
        wait = self.min_interval_s - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()

    def _once(self, path: str, params: dict, empty_ok: bool):
        q = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        url = f"{self.base}{path}" + (f"?{q}" if q else "")
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        self._pace()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            body = exc.read()[:300].decode("utf-8", "replace")
            raise BingXAPIError(f"HTTP {exc.code}: {body}", path=path, http_status=exc.code) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise BingXAPIError(f"network: {exc!r}", path=path) from exc
        try:
            body = json.loads(raw)
        except ValueError as exc:
            raise BingXAPIError(f"non-JSON: {raw[:200]!r}", path=path, http_status=status) from exc
        if not isinstance(body, dict) or "code" not in body:
            raise BingXAPIError(f"bad envelope: {str(body)[:200]}", path=path, http_status=status)
        if body["code"] != 0:
            raise BingXAPIError(f"code={body['code']} msg={body.get('msg')!r}", path=path,
                                http_status=status, code=body["code"])
        data = body.get("data")
        if empty_ok and data is None:
            return []  # 實測：fundingRate 超出保留範圍時回 code=0、data=null
        if data in (None, "", {}) or (data == [] and not empty_ok):
            raise BingXAPIError(f"empty data: {str(body)[:200]}", path=path, http_status=status)
        return data

    def get(self, path: str, params: dict | None = None, *, empty_ok: bool = False):
        """重試只針對網路/5xx/429/限流碼（100410）；其他業務錯誤（code≠0）直接拋。"""
        params = params or {}
        last: BingXAPIError | None = None
        for attempt in range(self.retries + 1):
            try:
                return self._once(path, params, empty_ok)
            except BingXAPIError as exc:
                last = exc
                rate_limited = exc.code in RATE_LIMIT_CODES or exc.http_status == 429
                transient = rate_limited or (exc.code is None and (exc.http_status is None or exc.http_status >= 500))
                if rate_limited:
                    self.rate_limit_hits += 1
                if not transient or attempt == self.retries:
                    raise
                time.sleep((5.0 if rate_limited else 1.5) * (2 ** attempt))
        raise last  # pragma: no cover

    # -- 端點 --------------------------------------------------------------
    def open_interest_all(self) -> list[dict]:
        data = self.get("/openApi/swap/v3/quote/openInterest")
        if not isinstance(data, list):
            raise BingXAPIError(f"v3 openInterest not a list: {str(data)[:200]}",
                                path="/openApi/swap/v3/quote/openInterest")
        return data

    def open_interest(self, symbol: str) -> dict:
        path = "/openApi/swap/v2/quote/openInterest"
        data = self.get(path, {"symbol": symbol})
        if not isinstance(data, dict) or "openInterest" not in data:
            raise BingXAPIError(f"unexpected: {str(data)[:200]}", path=path)
        return data

    def premium_index(self, symbol: str) -> dict:
        path = "/openApi/swap/v2/quote/premiumIndex"
        data = self.get(path, {"symbol": symbol})
        if not isinstance(data, dict) or "lastFundingRate" not in data:
            raise BingXAPIError(f"unexpected: {str(data)[:200]}", path=path)
        return data

    def funding_history(self, symbol: str, *, start_ms: int | None = None,
                        end_ms: int | None = None, limit: int = 1000) -> list[dict]:
        path = "/openApi/swap/v2/quote/fundingRate"
        data = self.get(path, {"symbol": symbol, "startTime": start_ms, "endTime": end_ms,
                               "limit": limit}, empty_ok=True)
        if not isinstance(data, list):
            raise BingXAPIError(f"unexpected: {str(data)[:200]}", path=path)
        return data

    def book_ticker(self, symbol: str) -> dict:
        path = "/openApi/swap/v2/quote/bookTicker"
        data = self.get(path, {"symbol": symbol})
        bt = data.get("book_ticker") if isinstance(data, dict) else None
        if not isinstance(bt, dict) or "bid_price" not in bt:
            raise BingXAPIError(f"unexpected: {str(data)[:200]}", path=path)
        return bt

    def depth(self, symbol: str, limit: int = 10) -> dict:
        """前 limit 檔盤口。回傳 {"T": ms, "bids": [[px, qty], ...], "asks": [...]}，價與量已轉 float。

        實測 2026-12-02：limit=10 合法；bids 由高到低、asks 由低到高；qty 為標的單位（名目 = px × qty）。
        """
        path = "/openApi/swap/v2/quote/depth"
        data = self.get(path, {"symbol": symbol, "limit": limit})
        if not isinstance(data, dict) or "bids" not in data or "asks" not in data:
            raise BingXAPIError(f"unexpected: {str(data)[:200]}", path=path)
        conv = lambda side: [[float(p), float(q)] for p, q in side]  # noqa: E731
        return {"T": data.get("T"), "bids": conv(data["bids"]), "asks": conv(data["asks"])}

    def klines(self, symbol: str, interval: str, *, start_ms: int | None = None,
               end_ms: int | None = None, limit: int = 1000) -> list[dict]:
        """回傳升冪排序；空陣列合法（代表該範圍無資料）。"""
        path = "/openApi/swap/v3/quote/klines"
        data = self.get(path, {"symbol": symbol, "interval": interval, "startTime": start_ms,
                               "endTime": end_ms, "limit": limit}, empty_ok=True)
        if not isinstance(data, list):
            raise BingXAPIError(f"unexpected: {str(data)[:200]}", path=path)
        return sorted(data, key=lambda k: int(k["time"]))

    def contracts(self) -> list[dict]:
        data = self.get("/openApi/swap/v2/quote/contracts")
        if not isinstance(data, list):
            raise BingXAPIError(f"unexpected: {str(data)[:200]}",
                                path="/openApi/swap/v2/quote/contracts")
        return data
