"""盤中報價中斷：中斷期間不進場；連續中斷 3 分鐘發 Discord（規格第 53 條）——從最上層打進去。

報價中斷的樣子：本機時鐘照走（群益 broker 在訊息幫浦裡自己產生時鐘事件），大台的成交與
累計成交筆數卻不來了。劇本就照這個樣子寫：中斷期間只有時鐘。

斷言送出的委託與發出的訊息。
"""

import logging
from datetime import timedelta

import pytest

from broker import MTX_CODE, QuoteUnavailable
from broker.fake import FakeBroker
from day_script import (PREVIOUS_DAY, at, clock, counts, make_config, minute, product_trade,
                        rally, replayed, run_day, trade, until)

def _run(events, *, config=None, **broker_options) -> tuple[FakeBroker, list[str]]:
    """跑一天（`run_day`，預設自動下單打開），回傳 (broker, 發出的訊息)。"""
    broker, sent, _ = run_day(events, config=config or make_config(auto_order_enabled=True),
                              **broker_options)
    return broker, sent


def _silence(start: str, end: str, step: int = 10) -> list:
    """`start` 到 `end`（含）之間只有本機時鐘，每 `step` 秒一個：報價斷了，程式還活著。"""
    t, stop = at(start), at(end)
    events = []
    while t <= stop:
        events.append(clock(t))
        t += timedelta(seconds=step)
    return events


def _quiet(start: str, end: str, *, buy: int, sell: int, rising: bool = False) -> list:
    """`start` 到 `end`（含）之間沒有大台成交，群益照樣每 5 秒推一次累計成交筆數（時鐘之後 2 秒）。

    `rising=False`：數字不變——交易所真的沒有成交（漲跌停鎖住、極冷清；2026-11-24 實機就是這樣）。
    `rising=True`：每次多一筆——交易所一直有成交，是程式收不到逐筆成交。"""
    t, stop = at(start), at(end)
    events, n = [], 0
    while t <= stop:
        n += rising
        events += [clock(t), counts(t + timedelta(seconds=2), buy=buy + n, sell=sell)]
        t += timedelta(seconds=5)
    return events


def _heads(sent: list[str]) -> list[str]:
    """每一則訊息的第一行。"""
    return [m.splitlines()[0] for m in sent]


_OUTAGE = "PTS 盤中報價中斷超過 3 分鐘"


def test_no_entries_while_quotes_are_down_and_one_alert_after_three_minutes():
    """強勢的早上，條件 1 每分鐘成立。08:50 進一口之後，大台的報價在 08:50:30 那筆成交之後
    就斷了（筆數最後一次是 08:50:20），一直到 08:55 才恢復。

      * 中斷期間沒有任何進場。
      * 連續中斷 3 分鐘（從兩路裡比較早斷的那一路算起，08:53:20）發一則告警，只發一次。
      * 恢復之後照常判斷，只是要等資料完整：08:50 那根少了 08:50:30 之後的成交，它還在
        最近 6 根裡時不判斷（見 test_bars_with_trades_missing_from_an_outage_are_not_used_to_enter）。
        08:55 起的 6 根都是完整的，09:00 那根結束時（09:01:00）才又進場。"""
    events = (rally("08:45", 6) + _silence("08:50:40", "08:54:50")
              + rally("08:55", 7, open_=45200) + [trade(at("09:02:00"), 45280)])
    broker, sent = _run(events)

    assert [o.lots for o in broker.orders] == [1, 1, 1]
    assert [m.splitlines()[-1] for m in sent] == [
        "2026/11/09 08:50:00", "2026/11/09 08:53:20", "2026/11/09 09:01:00",
        "2026/11/09 09:02:00"]
    assert sent[1] == (
        "PTS 盤中報價中斷超過 3 分鐘\n"
        "最後收到的大台成交：08:50:30；累計成交筆數：08:50:20\n"
        "報價恢復之前不會進場；恢復之後盤中程式自己接著判斷。已經有的部位照常了結（微台由 13:25 的"
        "出場程式平倉，大台、小台由券商 13:30 當沖強平），不必處理。\n"
        "今天之後再中斷，不另外通知。\n"
        "2026/11/09 08:53:20")


def test_with_the_small_contract_as_indicator_the_alert_names_it():
    """看小台時，斷掉的是小台的報價：告警講小台，事後查原因才不會去看大台。"""
    events = (rally("08:45", 6) + _silence("08:50:40", "08:54:50")
              + rally("08:55", 7, open_=45200) + [trade(at("09:02:00"), 45280)])
    _, sent = _run(events, config=make_config(indicator=MTX_CODE))
    outages = [m for m in sent if m.startswith(_OUTAGE)]
    assert [m.splitlines()[1] for m in outages] == [
        "最後收到的小台成交：08:50:30；累計成交筆數：08:50:20"]


def test_an_outage_shorter_than_three_minutes_is_not_reported():
    """報價斷了 2 分 50 秒又回來：中斷期間照樣不進場，但不發告警——規格說連續 3 分鐘。"""
    events = (rally("08:45", 6) + _silence("08:50:40", "08:53:10")
              + rally("08:53", 3, open_=45200) + [trade(at("08:56:00"), 45240)])
    _, sent = _run(events, config=make_config())
    assert _OUTAGE not in _heads(sent)


def test_counts_that_stop_while_trades_go_on_are_an_outage_too():
    """大台成交照常，累計成交筆數卻在 09:00:20 之後不來了。沒有筆數就沒有筆差，判斷少了一條腿：
    一樣是報價中斷。告警寫出兩路各自最後一次收到的時刻，查原因時才知道是哪一路斷了。
    （這份劇本每分鐘只在 :00 有一個時鐘，所以 09:03:20 到期的告警在 09:04:00 發出。）"""
    events = rally("08:45", 16, step=1)
    events += [e for i in range(5) for e in minute(f"09:0{i + 1}", 45200, 45201)]
    events += [trade(at("09:06:00"), 45201)]
    _, sent = _run(events, config=make_config())
    outages = [m for m in sent if m.startswith(_OUTAGE)]
    assert [m.splitlines()[1:2] + m.splitlines()[-1:] for m in outages] == [
        ["最後收到的大台成交：09:03:30；累計成交筆數：09:00:20", "2026/11/09 09:04:00"]]


def test_a_waiting_breakout_is_cancelled_when_an_outage_is_reported():
    """自動下單打開。08:50 條件 1 進一口；10:00 那根筆差從 500 跳到 1600、最高 45180，10:01:00
    設突破進場，觸發價 45180。累計成交筆數在 10:00:20 之後就不來了，大台成交照常。

    10:04:00 告警「報價恢復之前不會進場」——說了就要做到：10:04:30 大台碰到 45180，不進場。
    筆數 10:05:20 恢復之後，10:05:30 再碰到 45180 也不進場：等待中的那一筆在告警時就取消了，
    和重啟一樣不恢復（規格第 48 條；ADR-0001「報價中斷時那一筆就不會進場」）。它的觸發價是
    中斷之前的 5 根算的，恢復之後的價格可能早就遠遠超過，那時才進場就是追高。"""
    events = (rally("08:45", 5) + rally("08:50", 70, open_=45150, step=0, bichai=500)
              + minute("10:00", 45150, 45180, bichai=1600)
              + minute("10:01", 45170, 45175) + minute("10:02", 45170, 45175)
              + minute("10:03", 45170, 45175) + minute("10:04", 45175, 45180)
              + [clock(at("10:05:00")), trade(at("10:05:00"), 45175),
                 counts(at("10:05:20"), buy=20000, sell=21700), trade(at("10:05:30"), 45180),
                 product_trade(at("10:05:40"), 45180), trade(at("10:06:00"), 45175)])
    broker, sent = _run(events)

    assert [o.lots for o in broker.orders] == [1]
    assert [(m.splitlines()[0], m.splitlines()[-1]) for m in sent] == [
        ("PTS 做多：買進微台 1 口 @ 45150", "2026/11/09 08:50:00"),
        (_OUTAGE, "2026/11/09 10:04:00")]


def test_a_later_outage_that_is_not_sent_still_cancels_the_waiting_breakout():
    """同 test_a_waiting_breakout_is_cancelled_when_an_outage_is_reported，只是 09:10～09:14 先斷過
    一次（09:12:20 發了今天的那一則）。10:04:00 第二次中斷不發 Discord，但「報價恢復之前不會進場」
    照樣要做到：等待中的突破進場照樣取消，10:04:30、10:05:30 碰到 45180 都不進場。"""
    events = (rally("08:45", 5) + rally("08:50", 20, open_=45150, step=0, bichai=500)
              + _silence("09:10:40", "09:14:50")
              + rally("09:15", 45, open_=45150, step=0, bichai=500)
              + minute("10:00", 45150, 45180, bichai=1600)
              + minute("10:01", 45170, 45175) + minute("10:02", 45170, 45175)
              + minute("10:03", 45170, 45175) + minute("10:04", 45175, 45180)
              + [clock(at("10:05:00")), trade(at("10:05:00"), 45175),
                 counts(at("10:05:20"), buy=20000, sell=21700), trade(at("10:05:30"), 45180),
                 product_trade(at("10:05:40"), 45180), trade(at("10:06:00"), 45175)])
    broker, sent = _run(events)

    assert [o.lots for o in broker.orders] == [1]
    assert [(m.splitlines()[0], m.splitlines()[-1]) for m in sent] == [
        ("PTS 做多：買進微台 1 口 @ 45150", "2026/11/09 08:50:00"),
        (_OUTAGE, "2026/11/09 09:12:20")]


def test_only_the_first_outage_of_the_day_is_sent(caplog):
    """一次中斷只算一次（中斷 4 分鐘也是一次）；恢復之後又斷了 3 分鐘，是新的一次。兩次都從比較早
    斷的筆數（:20）算起，都寫進 log，但**只有第一次發 Discord**：使用者盤中在外面，碰不到這台電腦，
    同一天再收到幾則也做不了什麼（2026-11-24 一天收到 21 則）。第一則已經講了「今天之後再中斷，
    不另外通知」。"""
    caplog.set_level(logging.ERROR, logger="intraday")
    events = (rally("08:45", 2) + _silence("08:46:40", "08:51:00")
              + rally("08:51", 2) + _silence("08:52:40", "08:56:00")
              + rally("08:56", 2))
    _, sent = _run(events, config=make_config())
    assert [m.splitlines()[-1] for m in sent if m.startswith(_OUTAGE)] == ["2026/11/09 08:49:20"]
    assert [r.getMessage().split("：")[0] for r in caplog.records
            if "報價中斷" in r.getMessage()] == ["大台報價中斷超過 3 分鐘"] * 2


def test_a_locked_market_with_no_trades_is_not_an_outage():
    """漲跌停鎖住（2026-11-24 大台 09:03 起鎖在漲停 40324 幾乎一整天）：幾分鐘才一筆成交，群益照樣
    每 5 秒推一次累計成交筆數，數字沒變——交易所沒有成交，報價沒有斷。不告警。原本只看「3 分鐘沒有
    收到成交」，那天發了 21 則假的報價中斷告警。

    08:50:30 之後 3 分半沒有成交、08:54:00 一筆（筆數跟著多 1）、之後又 4 分鐘沒有成交。"""
    events = (rally("08:45", 6) + _quiet("08:50:40", "08:53:55", buy=20000, sell=21500)
              + [clock(at("08:54:00")), trade(at("08:54:00"), 45160),
                 counts(at("08:54:02"), buy=20001, sell=21500)]
              + _quiet("08:54:05", "08:58:00", buy=20001, sell=21500))
    _, sent = _run(events, config=make_config())
    assert not [m for m in sent if "報價中斷" in m]


def test_trades_that_stop_arriving_while_the_counts_keep_rising_are_an_outage():
    """逐筆成交斷了、累計成交筆數照常推來而且一直增加：交易所一直有成交，程式卻收不到——K 棒與
    盯價都瞎了，是報價中斷。3 分鐘從最後收到的那筆成交（08:50:30）算起。"""
    events = rally("08:45", 6) + _quiet("08:50:40", "08:55:00", buy=20000, sell=21500,
                                        rising=True)
    _, sent = _run(events, config=make_config())
    outages = [m for m in sent if m.startswith(_OUTAGE)]
    assert [m.splitlines()[1:2] + m.splitlines()[-1:] for m in outages] == [
        ["最後收到的大台成交：08:50:30；累計成交筆數：08:53:27", "2026/11/09 08:53:30"]]


def test_no_quotes_after_the_open_may_be_a_day_off_and_the_alert_says_so():
    """08:45 開盤之後一筆今天的成交都沒有（訂閱回補的是前一個交易日的）。可能是開盤時報價
    斷了，也可能是臨時休市（颱風假）：13:20 之前分不出來。照樣在 08:48 告警，講明休市的話
    不必處理——不告警的話，真的斷線時一整天沒有人知道。"""
    events = ([clock(at("08:40:00")), trade(at("13:44:59", PREVIOUS_DAY), 44100),
               counts(at("08:40:01"), buy=0, sell=0)] + _silence("08:44:00", "08:49:00"))
    _, sent = _run(events, config=make_config())
    assert sent == [
        "PTS 盤中報價中斷超過 3 分鐘\n"
        "最後收到的大台成交：今天還沒有；累計成交筆數：08:40:01\n"
        "報價恢復之前不會進場；恢復之後盤中程式自己接著判斷。已經有的部位照常了結（微台由 13:25 的"
        "出場程式平倉，大台、小台由券商 13:30 當沖強平），不必處理。\n"
        "今天還沒有收到任何成交：如果是臨時休市（例如颱風假），就是這個原因。\n"
        "今天之後再中斷，不另外通知。\n"
        "2026/11/09 08:48:00"]


def test_no_trades_today_is_still_reported_even_if_the_counts_keep_coming():
    """開盤後一筆今天的成交都沒有，累計成交筆數卻照常每 5 秒推來（數字不變）。「沒有成交、筆數沒變」
    平常代表市場鎖住、不是斷線（test_a_locked_market_with_no_trades_is_not_an_outage），但那要今天
    已經有過成交：一筆都沒有時分不出是臨時休市還是開盤就斷線，照舊在 08:48 告警（規格第 40、53 條）。"""
    events = ([clock(at("08:40:00")), trade(at("13:44:59", PREVIOUS_DAY), 44100)]
              + _quiet("08:40:05", "08:49:00", buy=0, sell=0))
    _, sent = _run(events, config=make_config())
    assert [(m.splitlines()[0], m.splitlines()[-1]) for m in sent] == [
        (_OUTAGE, "2026/11/09 08:48:00")]
    assert "今天還沒有收到任何成交：如果是臨時休市（例如颱風假），就是這個原因。" in sent[0]


def test_after_a_late_start_the_three_minutes_count_from_the_start():
    """盤中程式 10:00 才啟動（晚啟動或重啟）：08:45 到 10:00 的空白不是這一輪看到的中斷，
    那是心跳記錄的事。3 分鐘從這一輪的第一個時鐘算起：10:02 之前報價來了就不告警；
    一直沒來的話，10:03 告警，而不是一啟動就告警。"""
    _, sent = _run(_silence("10:00:00", "10:02:00") + rally("10:02", 3),
                   config=make_config())
    assert _OUTAGE not in _heads(sent)

    _, sent = _run(_silence("10:00:00", "10:04:00"), config=make_config())
    assert [m.splitlines()[-1] for m in sent] == ["2026/11/09 10:03:00"]


def test_no_alert_outside_the_day_session():
    """08:45 開盤之前沒有成交是正常的；13:20 收工之後盤中程式也不在了。"""
    _, sent = _run(_silence("08:40:00", "08:44:50") + rally("08:45", 2),
                   config=make_config())
    assert sent == []


def test_counts_that_stall_for_a_while_are_not_taken_for_a_bichai_jump():
    """自動下單打開。08:50 條件 1 進場做多一口，之後大台橫盤（開盤價沒有比上一根高）。交易所
    那邊筆差每分鐘穩定多 85——不到 100，不是筆差跳增。大台成交照常，累計成交筆數卻在
    08:55:01 那次之後停了 79 秒，08:56:20 才又來（不到 3 分鐘，不告警）。

    08:55 那根結束時手上的筆數是 08:55:01 的，08:56 那根是 08:56:20 的：兩者相減是 79 秒的
    累積（112），不是一分鐘的。拿它當筆差跳增，08:57:00 條件 3 就送出一張追多的市價單——
    把報價停住前後的差距誤判成「突然大量買進」（ticket 09）。

    筆數恢復正常之後照常判斷：08:59 那根真的多了 100，09:00:00 條件 3 追多加碼。"""
    def at_counts(t, bichai):
        return counts(at(t), buy=20000, sell=20000 + bichai)

    flat = []
    for i, bichai in enumerate([1500, 1585, 1670, 1755, 1840]):       # 08:50–08:54，:20 的筆數
        flat += minute(f"08:5{i}", 45140, 45140, bichai=bichai)
    stalled = [clock(at("08:55:00")), trade(at("08:55:00"), 45140), at_counts("08:55:01", 1898),
               trade(at("08:55:30"), 45140), product_trade(at("08:55:40"), 45140),
               clock(at("08:56:00")), trade(at("08:56:00"), 45140), at_counts("08:56:20", 2010),
               trade(at("08:56:30"), 45140), product_trade(at("08:56:40"), 45140)]
    after = (minute("08:57", 45140, 45140, bichai=2095) + minute("08:58", 45140, 45140, bichai=2180)
             + minute("08:59", 45140, 45140, bichai=2280) + [trade(at("09:00:00"), 45140)])
    broker, sent = _run(rally("08:45", 5) + flat + stalled + after)

    assert [(m.splitlines()[1], m.splitlines()[-1]) for m in sent] == [
        ("觸發：條件 1（早盤做多）", "2026/11/09 08:50:00"),
        ("觸發：條件 3（追多加碼）", "2026/11/09 09:00:00")]
    assert [o.lots for o in broker.orders] == [1, 1]


def test_bars_with_trades_missing_from_an_outage_are_not_used_to_enter():
    """強勢的早上，條件 1 每分鐘成立。大台成交在 08:50:00 之後斷了 70 秒（筆數照常），
    08:51:10 才又有成交。缺了成交的有兩根：

      * 08:50 那根只收到第一筆，收盤價、高點少了後面 60 秒。
      * 08:51 那根少了開頭 10 秒：開盤價其實是 08:51:10 那筆的價格。紅K 正是拿開盤價和
        上一根比（規格第 6 條）。

    拿它們判斷，就是在中斷期間的資料上進場（規格第 53 條）。一次判斷讀到的不只最後一根：
    紅K 與筆差跳增看最後兩根，RSI(5) 看最近 6 根的收盤價，突破進場的觸發價看最近 5 根的
    高低點。所以這兩根還在最近 6 根裡的時候都不判斷：08:52 起的 K 棒完整，到 08:57 那根
    結束（08:58:00）最近 6 根才全是完整的，照常進場。"""
    def bar_counts(t):
        return counts(at(t), buy=20000, sell=21500)

    events = (rally("08:45", 5)
              + [clock(at("08:50:00")), trade(at("08:50:00"), 45150), bar_counts("08:50:20")]
              + _silence("08:50:10", "08:51:10")
              + [trade(at("08:51:10"), 45160), bar_counts("08:51:20"),
                 trade(at("08:51:30"), 45170), product_trade(at("08:51:40"), 45170)]
              + rally("08:52", 7, open_=45180) + [trade(at("08:59:00"), 45260)])
    _, sent = _run(events, config=make_config())
    assert [m.splitlines()[-1] for m in sent] == [
        "2026/11/09 08:50:00", "2026/11/09 08:58:00", "2026/11/09 08:59:00"]


def test_a_gap_inside_one_minute_leaves_the_next_bar_whole():
    """大台成交在 08:50:05 到 08:50:50 之間斷了 45 秒，同一分鐘裡就接回來：只有 08:50 那根缺了
    成交，08:51 那根是完整的。等 08:50 那根離開最近 6 根（08:56 那根結束、08:57:00）才又進場——
    不會因為一次分鐘內的中斷，多停一分鐘。"""
    events = (rally("08:45", 5)
              + [clock(at("08:50:00")), trade(at("08:50:00"), 45150),
                 counts(at("08:50:20"), buy=20000, sell=21500)]
              + _silence("08:50:05", "08:50:50")
              + [trade(at("08:50:50"), 45160), product_trade(at("08:50:55"), 45160)]
              + rally("08:51", 7, open_=45170) + [trade(at("08:58:00"), 45250)])
    _, sent = _run(events, config=make_config())
    assert [m.splitlines()[-1] for m in sent] == [
        "2026/11/09 08:50:00", "2026/11/09 08:57:00", "2026/11/09 08:58:00"]


# --- 斷線之後每一輪都活不久：跨重啟接著算（ticket 09，2026-12-30）---


def _restart(at_: str, events: list) -> list:
    """`at_` 重啟的這一輪：先一個本機時鐘，接著群益回補的今天的成交（`replayed`），然後是 `events`。"""
    return [clock(at(at_))] + replayed(_MORNING) + events


_MORNING = until(rally("08:45", 6), at("08:50:30"))
_DROPPED = QuoteUnavailable("報價連線中斷：代碼 3033（Solace Session down），群益不會自己接回來")


def test_quotes_that_keep_dropping_across_restarts_are_reported_after_three_minutes():
    """群益報價連線斷了，盤中程式就結束這一輪、下一分鐘重新登入（`CapitalBroker.events()`）。斷了又斷，
    每一輪都活不到 3 分鐘：各算各的話永遠不告警，一整個早上沒有行情卻沒有任何訊息（之後恢復、13:20 照常
    收工的話，13:25 出場程式也不會講）。所以斷線結束的那一輪記下「行情從幾點開始沒來」，下一輪從那時
    接著算：08:50:30 斷線（最後的筆數 08:50:20），08:51:30、08:53:30 兩輪都只有時鐘，08:53:30 那一輪
    一起來就已經滿 3 分鐘，告警。"""
    with pytest.raises(QuoteUnavailable):
        run_day(_MORNING + [clock(at("08:50:30"))], stream_error=_DROPPED)
    with pytest.raises(QuoteUnavailable):
        run_day(_restart("08:51:30", _silence("08:51:40", "08:52:30")), stream_error=_DROPPED)
    _, sent, _ = run_day(_restart("08:53:30", _silence("08:53:40", "08:55:00")))

    assert [m.splitlines()[-1] for m in sent if m.startswith(_OUTAGE)] == ["2026/11/09 08:53:30"]


def test_once_quotes_come_back_an_earlier_drop_no_longer_counts():
    """08:50:30 斷線，08:51:30 重啟之後行情照常，09:00 那一輪當掉（不是斷線）、09:05 才重啟。
    08:50:30 那次斷線在 08:51:30 行情回來時就結束了：09:05 重啟之前的空白是當機（心跳記錄的事），
    不是從 08:50 斷到現在。3 分鐘照舊從這一輪的第一個時鐘算起，09:07:30 之前不告警。"""
    with pytest.raises(QuoteUnavailable):
        run_day(_MORNING + [clock(at("08:50:30"))], stream_error=_DROPPED)
    _, sent, _ = run_day(_restart("08:51:30", rally("08:51", 9, open_=45160)))
    assert _OUTAGE not in _heads(sent)

    _, sent, _ = run_day(_restart("09:05:00", _silence("09:05:10", "09:07:30")))
    assert _OUTAGE not in _heads(sent)


def test_only_the_first_outage_of_the_day_is_sent_even_across_restarts():
    """一天只發第一則 Discord（規格第 53 條）。斷線之後重啟是常態了，「今天發過了」放在記憶體裡的話，
    每重啟一次就可能再發一則。08:46:40 起斷了 3 分鐘以上、發了一則，08:52 當掉；09:00 重啟之後又斷了
    3 分鐘以上：寫 log，不再發。"""
    _, sent, _ = run_day(rally("08:45", 2) + _silence("08:46:40", "08:52:00"))
    assert [m.splitlines()[-1] for m in sent if m.startswith(_OUTAGE)] == ["2026/11/09 08:49:20"]

    _, sent, _ = run_day([clock(at("09:00:00"))] + replayed(rally("08:45", 2))
                         + _silence("09:00:10", "09:04:00"))
    assert _OUTAGE not in _heads(sent)
