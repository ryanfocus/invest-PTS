"""期交所公布的收盤價：昨收從這裡來（ticket 13，規格第 5 條）。

為什麼不用群益前一交易日 1 分 K 最後一根的收盤價：模擬模式第一週拿它和期交所核對，四天都不對，
最多差 104 點（最後一分鐘的成交沒收齊；結算日早上查前一天只給到 13:30）。開高／開低決定今天只做多
或只做空，開盤離昨收不到這個差距的日子方向就判斷反。群益的 1 分 K 照舊拿來暖身 RSI。

資料是期交所的**每日行情**（`dlFutDataDown`，invest-os 的 `taifex.py` 用了幾個月）：一天一個商品
一份 CSV，每個合約「一般」（日盤）、「盤後」（夜盤）各一列。當天的一般時段在收盤之後幾個小時內就有
（2026-12-17 18:46 已經有了；每筆成交檔是 16:40 前後），盤中程式 08:40 才要前一交易日的，餘裕很大。

昨收取**前一交易日當時的近月**——表上月份最小的那個合約。結算日當天到期的舊合約還在表上，所以換月
後的第一天比的是剛結算的舊合約（作者 2026-12-17 決定，和回測一致），不用另外處理換月。
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import date
from typing import Callable

import requests

from broker import INDICATOR_NAMES

URL = "https://www.taifex.com.tw/cht/3/dlFutDataDown"

# 盤中程式在事件迴圈裡查（`intraday._Lookups`，每分鐘再查一次），等太久的話行情跟著卡住
_TIMEOUT = (5, 10)

# (期交所商品代號 TX／MTX, 交易日) → 期交所回應的原始位元組（cp950）。測試換成假的
Download = Callable[[str, date], bytes]

_ENCODING = "cp950"
_HEADER = "交易日期"
# 欄位：0 交易日期 1 契約 2 到期月份(週別) … 6 收盤價 … 17 交易時段
_DATE, _COMMODITY, _MONTH, _CLOSE, _SESSION = 0, 1, 2, 6, 17
_DAY_SESSION = "一般"


class Unavailable(Exception):
    """這一次問不到期交所的數字：連不上、回的不是那份 CSV（錯誤頁、系統忙碌）、格式看不懂。
    **不是「還沒公布」**——那是 `previous_close` 回 None。兩者都是一分鐘後再查，只是 log 寫得不一樣。"""


@dataclass(frozen=True)
class Close:
    """期交所公布的某交易日、某商品近月的一般時段收盤價。"""

    commodity: str        # 期交所商品代號：TX、MTX
    day: date
    contract_month: str   # 到期月份，例如 202612
    price: float

    def __str__(self) -> str:
        return (f"{self.price:g}（期交所 {self.commodity} {self.contract_month} "
                f"{self.day} 一般時段收盤價）")


def download(commodity: str, day: date) -> bytes:
    """向期交所查 `commodity` 在 `day` 的每日行情。連不上就是 `Unavailable`。"""
    try:
        resp = requests.post(URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=_TIMEOUT, data={
            "down_type": "1",
            "commodity_id": commodity,
            "commodity_id2": "",
            "queryStartDate": f"{day:%Y/%m/%d}",
            "queryEndDate": f"{day:%Y/%m/%d}",
        })
        resp.raise_for_status()
    except requests.RequestException as exc:
        raise Unavailable(f"連不上期交所：{type(exc).__name__}: {exc}") from exc
    return resp.content


def previous_close(indicator: str, day: date, fetch: Download) -> Close | None:
    """期交所公布的 `day` 指標商品（`TX_CODE`／`MTX_CODE`）近月一般時段收盤價。
    還沒公布（或那天沒有交易）是 None；問不到、看不懂是 `Unavailable`。"""
    commodity = next(name for name, code in INDICATOR_NAMES.items() if code == indicator)
    text = fetch(commodity, day).decode(_ENCODING, errors="replace")
    # ⚠️ 期交所出錯時回 HTML 錯誤頁，HTTP 狀態碼照樣是 200；真的沒有資料時回的是只有標題列的
    #    CSV（invest-os 2026-11-30 實測）。兩者要分開：前者不能當成「還沒公布」。
    if not text.startswith(_HEADER):
        raise Unavailable(f"期交所回的不是每日行情的 CSV（{len(text)} 字）：{text[:60]!r}")
    wanted = f"{day:%Y/%m/%d}"
    rows = []
    for row in csv.reader(io.StringIO(text)):
        if len(row) <= _SESSION or row[_COMMODITY].strip() != commodity:
            continue
        month = row[_MONTH].strip()
        # 週別合約（202612W4）、價差組合不是近月；盤後是夜盤，昨收只看一般時段
        if not month.isdigit() or row[_SESSION].strip() != _DAY_SESSION:
            continue
        if row[_DATE].strip() != wanted:
            raise Unavailable(f"問的是 {wanted}，期交所回的是 {row[_DATE].strip()} 的 {commodity}")
        rows.append((month, row[_CLOSE].strip()))
    if not rows:
        return None
    month, close = min(rows)      # 月份最小的就是那天的近月
    try:
        price = float(close.replace(",", ""))
    except ValueError:
        raise Unavailable(f"期交所 {commodity} {month} {wanted} 的收盤價看不懂：{close!r}") from None
    return Close(commodity, day, month, price)
