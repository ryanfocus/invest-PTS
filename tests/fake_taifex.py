"""期交所每日行情（`taifex.download`）的替身：回的是和期交所一模一樣的 CSV 位元組（cp950）。

格式照實際抓下來的回應（`tests/fixtures/taifex/`，2026-12-17 從期交所存下來）：標題列相同，
每個合約一般、盤後各一列，到期月份補空白到 8 個字，行尾 CRLF。真的回應也可以直接拿來回
（`FakeTaifex(files=...)`）——換月那天的測試就用 12/16 真的那一份。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from broker import INDICATOR_NAMES

FIXTURES = Path(__file__).parent / "fixtures" / "taifex"

HEADER = ("交易日期,契約,到期月份(週別),開盤價,最高價,最低價,收盤價,漲跌價,漲跌%,成交量,結算價,"
          "未沖銷契約數,最後最佳買價,最後最佳賣價,歷史最高價,歷史最低價,是否因訊息面暫停交易,"
          "交易時段,價差對單式委託成交量")

# 期交所錯誤時回的是 HTML，HTTP 狀態碼照樣是 200（invest-os `taifex.py` 2026-11-30 實測）
ERROR_PAGE = "<!DOCTYPE html><html><head><title>系統忙碌中</title></head><body></body></html>"


def fixture(name: str) -> bytes:
    """`tests/fixtures/taifex/` 裡真的回應，原樣的位元組。"""
    return (FIXTURES / name).read_bytes()


def report(day: date, commodity: str, rows: list[tuple[str, float]]) -> bytes:
    """一天一個商品的每日行情：`rows` 是 (到期月份, 一般時段收盤價)。每個合約另外附一列
    收盤價差很遠的盤後時段（夜盤），拿錯時段一看就知道。"""
    lines = [HEADER]
    for month, close in rows:
        for session, price in (("一般", close), ("盤後", close - 777)):
            p = f"{price:g}"
            lines.append(f"{day:%Y/%m/%d},{commodity},{month:<8},{p},{p},{p},{p},0,0.00%,1000,"
                         f"{p},100,{p},{p},50000,20000,,{session},,")
    return ("\r\n".join(lines) + "\r\n").encode("cp950")


class FakeTaifex:
    """`taifex.Download` 的替身。

    - `closes`：{(期交所商品代號, 交易日): 近月一般時段收盤價}。近月的到期月份是那天的年月，
      另外附一個收盤價差很遠的次月，拿錯合約一看就知道。
    - `files`：{(期交所商品代號, 交易日): 整份回應的位元組}，優先於 `closes`。
    - 都沒有的那一天回只有標題列的 CSV——期交所「還沒公布／那天沒有交易」就是這樣。
    - `errors`：每一次下載依序要拋的例外（None 表示那一次正常），用完之後都正常。

    `asked` 記下問過的 (商品代號, 交易日)。
    """

    def __init__(self, closes: dict[tuple[str, date], float] | None = None, *,
                 files: dict[tuple[str, date], bytes] | None = None,
                 errors: list[Exception | None] | None = None):
        self._closes = closes or {}
        self._files = files or {}
        self._errors = list(errors or [])
        self.asked: list[tuple[str, date]] = []

    def __call__(self, commodity: str, day: date) -> bytes:
        self.asked.append((commodity, day))
        if self._errors:
            error = self._errors.pop(0)
            if error is not None:
                raise error
        if (commodity, day) in self._files:
            return self._files[(commodity, day)]
        if (commodity, day) in self._closes:
            close = self._closes[(commodity, day)]
            following = f"{day.year + day.month // 12}{day.month % 12 + 1:02d}"
            return report(day, commodity, [(f"{day:%Y%m}", close), (following, close + 555)])
        return (HEADER + "\r\n").encode("cp950")


def matching(minute_bars: dict) -> FakeTaifex:
    """和假 broker 的 1 分 K（`FakeBroker.bars_given`）一致的期交所：每一天的收盤價就是那天最後一根的收盤價，大台、小台都一樣。
    多數測試不在乎昨收從哪裡來，只要兩邊說的是同一個數字。"""
    closes = {}
    for day, bars in minute_bars.items():
        if bars:
            for commodity in INDICATOR_NAMES:
                closes[(commodity, day)] = bars[-1].close
    return FakeTaifex(closes)
