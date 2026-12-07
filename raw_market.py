"""原始行情記錄：每個交易日一個 CSV，存指標商品（大台或小台）的成交與累計成交筆數（規格第 58 條）。

它有三個用途，所以格式要穩定、人和程式都讀得懂：

  1. ticket 03 用一週的紀錄回答筆差的事實問題（正負方向、從什麼時候開始累計）。
  2. 盤中重啟時，重啟前每根 K 棒結束時的筆差**只能從這裡讀回**：群益的筆差沒有歷史回補
     （ticket 09）。照檔案裡的順序重播一次 `indicators`，就得到和當時一樣的筆差。
  3. 作者日後可以拿它做 tick 等級的回測。

格式（`marketdata/TX-YYYYMMDD.csv`，看小台的日子是 `MTX-YYYYMMDD.csv`；UTF-8，第一行是欄名）：

    time,price,buy_count,sell_count
    2026-11-09T08:44:50.000,,100,100        ← 累計筆數（price 空白）
    2026-11-09T08:45:00.000,45000,,         ← 成交（筆數空白）

  * 每一行是一個事件，**依收到的順序**。
  * 成交的 `time` 是交易所的成交時間；累計筆數的 `time` 是本機收到的時刻
    （群益的筆數事件不帶時間）。
  * **沒有任何帳號資訊**，所以不在 30 天清除範圍內，長期保留（`paths.market_data_dir`）。

同一天重新啟動時接在原檔後面寫，重啟前的部分由 `read` 讀回（ticket 09）。檔名帶指標商品：
同一天的指標商品不會變（當天的設定快照，`day_settings`），分開放是為了不讓兩個商品的筆差
混進同一個檔（重播、統計都會算錯）。
"""

from __future__ import annotations

import csv
import logging
import os
from datetime import date, datetime
from typing import IO, Any

import paths
from broker import INDICATOR_NAMES, IndicatorTrade, IndicatorTradeCounts

logger = logging.getLogger(__name__)

HEADER = ("time", "price", "buy_count", "sell_count")


# 報價代碼 → 檔名開頭（期交所的商品代號，和設定檔寫的一樣）
PREFIXES = {code: name for name, code in INDICATOR_NAMES.items()}


def path_for(day: date, indicator: str) -> str:
    """那個交易日、那個指標商品的原始行情檔。"""
    return os.path.join(paths.market_data_dir(), f"{PREFIXES[indicator]}-{day:%Y%m%d}.csv")


def read(day: date, indicator: str) -> list[IndicatorTrade | IndicatorTradeCounts]:
    """那個交易日已經記下的行情事件，依檔案裡的順序（也就是當時收到的順序）。沒有檔是空的。

    讀不懂的行略過、記 log。最可能的是當掉那一刻只寫了一半的最後一行。原始行情是資料，
    不是部位：少一筆的代價是重啟後那一根的高低點或筆差差一點，不值得讓盤中程式起不來。
    """
    path = path_for(day, indicator)
    if not os.path.exists(path):
        return []
    events: list[IndicatorTrade | IndicatorTradeCounts] = []
    unreadable = 0
    with open(path, encoding="utf-8", errors="replace", newline="") as fh:
        for row in csv.reader(fh):
            if tuple(row) == HEADER:
                continue
            try:
                events.append(_event(row))
            except (ValueError, IndexError):
                unreadable += 1
    if unreadable:
        logger.warning("%s 有 %d 行讀不懂（當掉時寫了一半？），略過", path, unreadable)
    return events


def _event(row: list[str]) -> IndicatorTrade | IndicatorTradeCounts:
    time_text, price, buy, sell = row          # 欄數不對是 ValueError
    t = datetime.fromisoformat(time_text)
    if price and not buy and not sell:
        return IndicatorTrade(t, float(price))
    if buy and sell and not price:
        return IndicatorTradeCounts(t, buy_count=int(buy), sell_count=int(sell))
    raise ValueError(f"既不是成交也不是筆數：{row!r}")


class RawMarketWriter:
    """寫一個交易日的原始行情。**確認報價屬於今天之前（`confirm()`）只暫存、不建檔。**

    臨時休市那天收到的是前一個交易日的報價，那一天一行都不能寫；但開盤前（08:40 起）
    的累計筆數又要留下來，所以先暫存，確認之後一次補寫。

    ⚠️ 每一行寫完就落到磁碟（行緩衝）：程式當掉時，已經收到的行情要留在檔案裡，
       重啟後才讀得回重啟前的筆差。
    """

    def __init__(self, day: date, indicator: str) -> None:
        self._day = day
        self._indicator = indicator
        self._pending: list[tuple] | None = []     # confirm() 之後是 None
        self._fh: IO[str] | None = None
        # `csv.writer(...)` 回傳的型別在標準函式庫裡沒有公開的名字（typeshed 叫它 `_csv._writer`）
        self._csv: Any = None

    def trade(self, event: IndicatorTrade) -> None:
        self._write((_time(event), _price(event.price), "", ""))

    def counts(self, event: IndicatorTradeCounts) -> None:
        self._write((_time(event), "", event.buy_count, event.sell_count))

    def confirm(self) -> None:
        """報價屬於今天：建檔（已存在就接在後面），補寫暫存的事件，之後每個事件直接寫。"""
        if self._pending is None:
            return
        path = path_for(self._day, self._indicator)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        is_new = not os.path.exists(path) or os.path.getsize(path) == 0
        cut_off = not is_new and not _ends_with_newline(path)
        self._fh = open(path, "a", encoding="utf-8", newline="", buffering=1)
        self._csv = csv.writer(self._fh, lineterminator="\n")
        if is_new:
            self._csv.writerow(HEADER)
        if cut_off:
            # 上一輪當掉時最後一行只寫了一半：另起一行，否則重啟後的第一筆會黏在它後面，
            # 兩筆一起讀不懂
            self._fh.write("\n")
        self._csv.writerows(self._pending)
        self._pending = None

    def close(self) -> None:
        """沒確認過就關掉的話，暫存的事件直接丟掉——那一天沒有屬於它的行情。"""
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        self._pending = None

    def _write(self, row: tuple) -> None:
        if self._pending is not None:
            self._pending.append(row)
        elif self._csv is not None:
            self._csv.writerow(row)


def _ends_with_newline(path: str) -> bool:
    with open(path, "rb") as fh:
        fh.seek(-1, os.SEEK_END)
        return fh.read(1) == b"\n"


def _time(event: IndicatorTrade | IndicatorTradeCounts) -> str:
    return event.time.isoformat(timespec="milliseconds")


def _price(price: float) -> str:
    """台指期的價格是整數點，寫成 `45000` 而不是 `45000.0`；有小數時照實寫。"""
    return str(int(price)) if price.is_integer() else repr(price)
