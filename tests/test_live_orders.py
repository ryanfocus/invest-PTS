"""真實下單：送單、部位檔、成交通知 —— 從最上層打進去（ticket 06）。

自動下單打開時，餵一個交易日的劇本給 `intraday.run`，斷言三種外部效果：
**送出了哪些委託**（假 broker 的紀錄）、**發了哪些訊息**（記錄器）、**部位檔寫了什麼**
（暫存資料夾裡的真實檔案，conftest 已經把部位檔的目錄導過去）。

劇本的慣例同 test_early_entry：一根 K 棒在下一分鐘的第一筆成交時結束，策略在那時判斷；
假 broker 預設全部成交在交易商品最後一筆成交的價格。
"""

import json
import os
from datetime import timedelta

import pytest

from broker import (BUY, MTX_CODE, SELL, TMF_CODE, TX_CODE, ContractInfo, OrderFailed,
                    ProductListUnavailable)
from broker.fake import FakeBroker
from day_script import (DAY, DROP, PREVIOUS_DAY, SENDING_MARKER, at, calm_history, clock,
                        contracts, lock_position_file, lock_position_file_once_sent, make_config,
                        minute, position_content, position_on_file as _file, rally,
                        restarted_at, run_day, trade, until, write_position_file)
from fake_skcom import (TMF_INDEX, TX_INDEX, FakeSkcom, TickingClock, capital_broker, reply_row,
                        tick_at, trade_info_event)
from recording import RecordingNotifier
from fake_taifex import FakeTaifex, matching
import intraday
import position_file
import sim_position
import strategy

# 這個檔的每一輪都打開自動下單：要的就是真的送單
LIVE = make_config(auto_order_enabled=True)


def _run(events, *, config=None, **broker_options):
    """跑一天（`run_day`，預設自動下單打開），回傳 (broker, 發出的訊息)。"""
    broker, sent, _ = run_day(events, config=config or LIVE, **broker_options)
    return broker, sent


def test_a_strong_open_sends_a_market_order_writes_the_fill_and_reports_it():
    """開高、紅K、筆差 1500、RSI 被跳空推過 70：08:50 判斷 08:49 那根，條件 1 成立。
    送出微台近月的買單 1 口（微台不標當沖），成交在 45150；部位檔記下這筆委託的序號、
    口數、價格；Discord 是真的成交訊息，沒有「模擬」。"""
    broker, sent = _run(rally("08:45", 5) + [trade(at("08:50:00"), 45150)])

    assert [(o.contract.order_code, o.side, o.lots, o.day_trade, o.trading_day)
            for o in broker.orders] == [("TM2611", BUY, 1, False, DAY)]
    assert sent == [
        "PTS 做多：買進微台 1 口 @ 45150\n"
        "觸發：條件 1（早盤做多）\n"
        "累計：多單 1 口，均價 45150\n"
        "2026/11/09 08:50:00",
    ]
    assert _file() == {
        "trading_day": "2026-11-09",
        "product": "TM0000AM",
        "order_code": "TM2611",
        "contract_month": "202611",
        "direction": "LONG",
        "last_trading_day": "2026-11-18",
        "status": "CONFIRMED",
        "entries": [{"order_seq": "2315610000001", "lots": 1, "price": 45150.0}],
        "exits": [],
        "uncertain": None,
    }


# --- 自動下單關閉：零呼叫（規格第 42 條）---


def test_with_auto_order_off_the_same_day_sends_nothing_and_writes_no_position_file():
    """同一個會進場的早上，開關關著：下單函式一次都沒被呼叫，部位檔不存在——出場程式
    看的是部位檔，模擬的口數寫進去，13:25 它就會去平一個不存在的部位。只有「模擬」訊息。"""
    broker, sent = _run(rally("08:45", 5) + [trade(at("08:50:00"), 45150)],
                        config=make_config())
    assert broker.orders == []
    assert not broker.prepared
    assert not os.path.exists(position_file.path_for(DAY))
    assert sent[0].splitlines()[0] == "【模擬】PTS 做多：買進微台 1 口 @ 45150"


# --- 13:20 之後不送任何進場單（規格第 26 條）---


class _PreparedFirst(FakeBroker):
    """記下訂閱行情的那一刻，下單準備做好了沒有。"""

    def events(self, indicator, product):
        self.prepared_when_subscribed = self.prepared
        return super().events(indicator, product)


def test_orders_are_prepared_before_the_market_is_subscribed():
    """自動下單打開：讀憑證、連回報、等回報補送完（第一筆委託要的那幾秒到幾十秒）在訂閱行情之前
    就做好。留到第一筆委託才做的話，盤中重啟後的第一筆可能是 13:19 觸發的突破進場，準備完已經
    過了 13:20。"""
    broker = _PreparedFirst(events=rally("08:45", 5) + [trade(at("08:50:00"), 45150)],
                            contracts=contracts(),
                            minute_bars={PREVIOUS_DAY: calm_history(45000)})
    intraday.run(broker, LIVE, today=DAY, notify=RecordingNotifier(), taifex=matching(broker.bars_given))
    assert broker.prepared_when_subscribed
    assert len(broker.orders) == 1


def test_a_failed_preparation_is_only_logged_and_the_first_order_tries_again():
    """準備下單失敗（例如回報主機一時連不上）：還沒有任何委託，不必打擾人，只記 log；第一筆委託
    送出時 broker 會再準備一次，那時還不行才是「委託沒有送出去」。"""
    broker, sent = _run(rally("08:45", 5) + [trade(at("08:50:00"), 45150)],
                        prepare_error=OrderFailed("回報連線失敗，群益訊息3021"))
    assert len(broker.orders) == 1
    assert [m.splitlines()[0] for m in sent] == ["PTS 做多：買進微台 1 口 @ 45150"]


def _late_breakout_day() -> list:
    """08:50 條件 1 進一口，之後到 13:15 平盤（45150）、筆差 500。13:16 那根筆差跳到 1600、
    最高 45180：13:17:00 設下突破進場（觸發價 45180）。13:19:59 大台成交在 45180，碰到了。"""
    return (rally("08:45", 5) + rally("08:50", 266, open_=45150, step=0, bichai=500)
            + minute("13:16", 45150, 45180, bichai=1600)
            + minute("13:17", 45170, 45175, bichai=1600)
            + minute("13:18", 45175, 45175, bichai=1600)
            + [clock(at("13:19:59")), trade(at("13:19:59"), 45180), clock(at("13:20:00"))])


@pytest.mark.parametrize("delay, orders", [(timedelta(0), 2), (timedelta(seconds=2), 1)],
                         ids=["當下送出", "送出時已經過了 13:20"])
def test_an_entry_order_is_not_sent_once_the_cutoff_has_passed(delay, orders):
    """突破進場在 13:19:59 被觸發，但送出那一刻（broker 的本機時鐘）已經 13:20:01——例如盤中
    重啟後的第一筆委託要先準備下單元件。13:20 之後不能有任何新成交（規格第 26 條）：不送。
    確定沒有部位、也不必使用者做什麼，所以只記 log，不發「委託沒有送出去」（規格第 39 條）；
    部位檔改回送單前的樣子。"""
    broker, sent = _run(_late_breakout_day(), order_delay=delay)
    assert len(broker.orders) == orders
    assert len(sent) == orders
    assert _file()["status"] == "CONFIRMED"
    assert len(_file()["entries"]) == orders


# --- 委託參數：市價 IOC、倉別自動、當沖註記依商品（規格第 27、28 條）---


@pytest.mark.parametrize("product, order_code, day_trade, name", [
    (TX_CODE, "TX11", True, "大台"),
    (MTX_CODE, "MTX11", True, "小台"),
    (TMF_CODE, "TM2611", False, "微台"),
])
def test_tx_and_mtx_entries_are_marked_day_trade_and_tmf_entries_are_not(
        product, order_code, day_trade, name):
    """大台、小台標當沖（保證金減半才放得下 20 口，由券商 13:30 強平）；微台不能標，
    由出場程式 13:25 平倉（ADR-0002）。下單代碼是商品清單裡指名月份的那個。"""
    broker, sent = _run(rally("08:45", 5) + [trade(at("08:50:00"), 45150)],
                        config=make_config(auto_order_enabled=True, product=product))
    assert [(o.contract.order_code, o.day_trade) for o in broker.orders] == [(order_code, day_trade)]
    assert sent[0].splitlines()[0] == f"PTS 做多：買進{name} 1 口 @ 45150"
    assert (_file()["product"], _file()["order_code"]) == (product, order_code)


def test_a_weak_open_sells_and_the_file_says_short():
    events = rally("08:45", 5, open_=44900, step=-10, bichai=-1500) + [trade(at("08:50:00"), 44840)]
    broker, sent = _run(events)
    assert [(o.side, o.lots) for o in broker.orders] == [(SELL, 1)]
    assert sent[0].splitlines()[:3] == ["PTS 做空：賣出微台 1 口 @ 44850",
                                        "觸發：條件 2（早盤做空）",
                                        "累計：空單 1 口，均價 44850"]
    assert _file()["direction"] == "SHORT"


# --- 近月；結算日交易當天到期的合約（規格第 9 條）---


def test_on_the_settlement_day_it_trades_the_contract_expiring_that_day():
    """結算日當天，近月仍是當天到期的合約，13:30 才停止交易。商品清單的近月就是它，
    照樣送單；部位檔記下它的最後交易日，出場程式靠它認出今天是結算日。"""
    expiring = {TMF_CODE: ContractInfo(TMF_CODE, DAY, "TM2611")}
    broker, sent = _run(rally("08:45", 5) + [trade(at("08:50:00"), 45150)], contracts=expiring)
    assert [o.contract.order_code for o in broker.orders] == ["TM2611"]
    assert len(sent) == 1
    assert (_file()["contract_month"], _file()["last_trading_day"]) == ("202611", "2026-11-09")


# --- 記實際成交（規格第 29 條）---


def test_a_partial_fill_is_recorded_and_reported_as_the_lots_actually_filled():
    """每次 3 口，IOC 只成交 1 口：部位檔、訊息、之後的加碼上限都照 1 口算。"""
    broker, sent = _run(rally("08:45", 5) + [trade(at("08:50:00"), 45150)],
                        config=make_config(auto_order_enabled=True, lots_per_entry=3), fills=[1])
    assert [o.lots for o in broker.orders] == [3]
    assert _file()["entries"] == [{"order_seq": "2315610000001", "lots": 1, "price": 45150.0}]
    assert sent[0].splitlines()[0] == "PTS 做多：買進微台 1 口 @ 45150"
    assert sent[0].splitlines()[2] == "累計：多單 1 口，均價 45150"


def test_an_order_that_fills_nothing_changes_nothing_and_the_next_minute_tries_again():
    """市價 IOC 當下沒有對手價：0 口，委託結束。沒有成交就沒有訊息、不寫部位檔；
    條件下一分鐘仍然成立就再送一次。"""
    broker, sent = _run(rally("08:45", 6) + [trade(at("08:51:00"), 45160)], fills=[0, 1])
    assert len(broker.orders) == 2
    assert sent == [
        "PTS 做多：買進微台 1 口 @ 45160\n"
        "觸發：條件 1（早盤做多）\n"
        "累計：多單 1 口，均價 45160\n"
        "2026/11/09 08:51:00",
    ]
    assert _file()["entries"] == [{"order_seq": "2315610000002", "lots": 1, "price": 45160.0}]


def test_an_order_that_fills_nothing_on_the_only_chance_leaves_no_position_file():
    """「確定沒有部位」就是沒有部位檔（規格「部位檔」一節）。"""
    broker, sent = _run(rally("08:45", 5) + [trade(at("08:50:00"), 45150)], fills=[0])
    assert len(broker.orders) == 1
    assert sent == []
    assert not os.path.exists(position_file.path_for(DAY))


def test_every_order_is_kept_with_its_own_sequence_and_the_average_comes_from_them():
    """兩口成交在 45150、45160（08:51 那一筆只成交 2 口裡的 1 口）。均價由明細算：
    (45150 × 2 + 45160 × 1) ÷ 3 = 45153.33。每一則訊息都帶累計，看最新的一則就知道部位。"""
    broker, sent = _run(rally("08:45", 6) + [trade(at("08:51:00"), 45160)],
                        config=make_config(auto_order_enabled=True, lots_per_entry=2), fills=[2, 1])
    assert _file()["entries"] == [
        {"order_seq": "2315610000001", "lots": 2, "price": 45150.0},
        {"order_seq": "2315610000002", "lots": 1, "price": 45160.0},
    ]
    assert sent[-1] == ("PTS 做多：買進微台 1 口 @ 45160\n"
                        "觸發：條件 1（早盤做多）\n"
                        "累計：多單 3 口，均價 45153.33\n"
                        "2026/11/09 08:51:00")


def test_the_cap_counts_the_lots_actually_filled():
    """加碼上限 3、每次 2 口。08:50 只成交 1 口 → 08:51 還有 2 口的空間，送 2 口；
    滿了之後就不再送。照委託口數算的話，08:51 只會送 1 口。"""
    broker, _ = _run(rally("08:45", 8) + [trade(at("08:53:00"), 45180)],
                     config=make_config(auto_order_enabled=True, lots_per_entry=2, max_position=3), fills=[1, 2])
    assert [o.lots for o in broker.orders] == [2, 2]
    assert sum(e["lots"] for e in _file()["entries"]) == 3


def test_a_touched_breakout_sends_a_real_order_like_any_other_entry():
    """突破進場被觸發時，和立刻進場走同一條路：送出市價單、寫進部位檔、發真的成交訊息
    （帶觸發價、沒有「模擬」）。設定突破進場本身不送單。

    劇本同 test_chase_entry 的突破進場：08:50 條件 1 在 45150 進一口；10:00 那根筆差
    500 → 1600、最高 45180，10:01 設突破進場（觸發價 45180），10:01 那根沒碰到；
    10:02:30 大台成交在 45180 碰到了，成交在交易商品最新的 45175。"""
    events = (rally("08:45", 5) + rally("08:50", 70, open_=45150, step=0, bichai=500)
              + minute("10:00", 45150, 45180, bichai=1600)
              + minute("10:01", 45170, 45175, bichai=1600)
              + minute("10:02", 45175, 45180, bichai=1600)
              + [trade(at("10:03:00"), 45185)])
    broker, sent = _run(events)

    assert [(o.side, o.lots) for o in broker.orders] == [(BUY, 1), (BUY, 1)]
    assert [(e["lots"], e["price"]) for e in _file()["entries"]] == [(1, 45150.0), (1, 45175.0)]
    assert sent[1:] == ["PTS 做多：買進微台 1 口 @ 45175\n"
                        "觸發：條件 3（追多加碼），突破進場（觸發價 45180）\n"
                        "累計：多單 2 口，均價 45162.5\n"
                        "2026/11/09 10:02:30"]


# --- 成交之後的下一件事就是寫檔（規格第 52 條）---


class _SnapshotNotifier(RecordingNotifier):
    """收到訊息的那一刻，順便看一眼部位檔裡有幾口。"""

    def __init__(self):
        super().__init__()
        self.lots_on_file: list[int] = []

    def __call__(self, text: str) -> bool:
        self.lots_on_file.append(sum(e["lots"] for e in _file()["entries"]))
        return super().__call__(text)


def test_the_fill_is_on_file_before_the_message_goes_out():
    """發 Discord 會失敗、會卡住，程式也可能在那時被關掉。成交訊息送出時，那一筆成交
    必須已經在部位檔裡——出場程式不看 Discord。"""
    broker = FakeBroker(contracts=contracts(),
                        events=rally("08:45", 6) + [trade(at("08:51:00"), 45160)],
                        minute_bars={PREVIOUS_DAY: calm_history(45000)})
    notifier = _SnapshotNotifier()
    intraday.run(broker, LIVE, today=DAY, notify=notifier, taifex=matching(broker.bars_given))
    assert notifier.lots_on_file == [1, 2]




def test_when_the_position_file_cannot_be_written_before_sending_no_order_goes_out(
        monkeypatch):
    """送單之前，部位檔先記下「送出去了、還不知道成交」（送出去之後當掉的話，重啟後與出場程式
    才知道帳上可能多了這筆，見 test_restart）。這一步寫不進去，就不送：確定沒有部位，和被拒是
    同一種處境——告警「委託沒有送出去」，今天不再進場（下一分鐘多半也寫不進去）。稍早的 2 口
    還在部位檔裡，照常了結。"""
    content = _on_file()
    lock_position_file(monkeypatch)
    broker, sent = _run(rally("08:45", 6) + [trade(at("08:51:00"), 45160)])

    assert broker.orders == []
    assert sent == [
        "【要你處理】PTS 委託沒有送出去，今天不再進場\n"
        "這次：買進小台 1 口\n"
        "原因：送單前部位檔寫不進去，沒有送出委託（PermissionError: [Errno 13] 存取被拒）\n"
        "今天稍早的多單 2 口不受影響，照常了結。\n"
        "帳上不會因為這筆多出部位，不必看帳戶。"
        "請依原因處理（例如補足保證金、更新憑證），明天開盤前排除。\n"
        "2026/11/09 08:50:00",
    ]
    assert _file() == content


def test_a_fill_that_cannot_be_written_to_the_position_file_is_reported_and_ends_entries(
        monkeypatch):
    """單已經成交，寫部位檔卻失敗。部位檔是出場程式唯一看的東西，而它停在送單前記下的
    「不確定」：13:25 出場程式不會自動平倉，微台不平就帶著部位過夜。所以立刻發「部位還在」的
    告警，講明這次成交了什麼、要人自己平掉；之後的部位檔和帳上對不上，加碼上限與部位不虧都算
    不準，今天不再進場（08:51 條件仍然成立，也不送）。盤中程式不因此中止：原始行情照樣記到收工。"""
    lock_position_file_once_sent(monkeypatch)
    broker = FakeBroker(contracts=contracts(),
                        events=rally("08:45", 6) + [trade(at("08:51:00"), 45160)],
                        minute_bars={PREVIOUS_DAY: calm_history(45000)})
    notifier = RecordingNotifier()
    outcome = intraday.run(broker, LIVE, today=DAY, notify=notifier, taifex=matching(broker.bars_given))

    assert [(o.side, o.lots) for o in broker.orders] == [(BUY, 1)]
    assert notifier.sent == [
        "【要你處理】PTS 部位還在，部位檔卻沒記到這次成交\n"
        "這次：買進微台 1 口 @ 45150（委託序號 2315610000001）\n"
        "帳上 PTS 共多單 1 口，部位檔只記到 0 口，而且停在送單前記下的「不確定」\n"
        "原因：PermissionError: [Errno 13] 存取被拒\n"
        "13:25 的出場程式看到「不確定」不會自動平倉，盤中程式今天不再進場。"
        "請到券商 APP 確認帳戶。微台沒有當沖強平。請在日盤 13:45 收盤前自行賣出微台 1 口"
        "（PTS 今天全部的口數）。\n"
        "2026/11/09 08:50:00",
    ]
    assert outcome.ending is intraday.Ending.STREAM_ENDED
    assert _file()["status"] == "UNCERTAIN"
    assert _file()["entries"] == []


def test_when_the_write_fails_after_earlier_fills_the_alert_says_how_many_lots_are_on_file(
        monkeypatch):
    """部位檔已經有今天稍早的 2 口：兩個數字都寫出來，對帳時才知道差在哪裡。檔裡是稍早的
    2 口加上送單前記下的「不確定」——這次成交的那一口沒記到。"""
    content = _on_file()
    lock_position_file_once_sent(monkeypatch)
    broker, sent = _run(rally("08:45", 6) + [trade(at("08:51:00"), 45160)])
    assert len(broker.orders) == 1
    assert sent[0].splitlines()[1:3] == [
        "這次：買進小台 1 口 @ 45150（委託序號 2315610000001）",
        "帳上 PTS 共多單 3 口，部位檔只記到 2 口，而且停在送單前記下的「不確定」"]
    assert _file() == dict(content, status="UNCERTAIN", uncertain=SENDING_MARKER)


def test_after_a_fill_that_could_not_be_written_a_restart_enters_nothing(monkeypatch):
    """成交的 1 口寫不進部位檔，檔裡是稍早的 2 口與送單前記下的「不確定」；之後盤中程式重啟。
    帳上的口數和檔裡對不上，照常加碼的話，加碼上限少算 1 口、部位不虧也算在錯的均價上——而告警
    已經說了「盤中程式今天不再進場」。那一則已經發過，重啟不再發。"""
    content = _on_file()
    morning = rally("08:45", 8) + [trade(at("08:53:00"), 45180)]   # 條件 1 每分鐘成立
    with monkeypatch.context() as m:        # 重啟時檔案已經不鎖了
        lock_position_file_once_sent(m)
        _run(until(morning, at("08:50:40")))

    broker, sent = _run(restarted_at(morning, at("08:51:10")))

    assert broker.orders == []
    assert sent == []
    assert _file() == dict(content, status="UNCERTAIN", uncertain=SENDING_MARKER)


def test_without_the_product_list_it_records_the_market_and_enters_once_the_list_arrives(
        market_dir):
    """自動下單打開，08:40 查商品清單失敗（不知道微台近月的下單代碼）。不再在訂閱行情之前就中止
    整輪：照樣訂閱、記原始行情、寫心跳，進場停用到查到為止。08:46 再查就有了，08:50 照常下單。"""
    broker, sent = _run(rally("08:45", 5) + [trade(at("08:50:00"), 45150)],
                        contracts_error=[ProductListUnavailable("10 秒內未取得完整商品清單")])
    assert [o.contract.order_code for o in broker.orders] == ["TM2611"]
    assert [m.splitlines()[0] for m in sent] == ["PTS 做多：買進微台 1 口 @ 45150"]
    assert (market_dir / "TX-20261109.csv").exists()


def test_a_product_list_that_never_arrives_means_no_orders_and_one_alert(market_dir):
    """商品清單一直查不到：不知道下單代碼就不能下單（也不知道是不是結算週）。行情照記，08:50
    講一則，條件成立也一筆都不送——不是模擬，自動下單是開著的。"""
    broker, sent = _run(rally("08:45", 6) + [trade(at("08:51:00"), 45160)],
                        contracts_error=ProductListUnavailable("10 秒內未取得完整商品清單"))
    assert broker.orders == []
    assert sent == [
        "PTS 到 08:50 還有資料查不到，今天的進場判斷不完整\n"
        "查不到商品清單裡大台近月的結算日：不知道今天是不是結算週，條件 3、4 停用。\n"
        "查不到微台的近月合約（下單代碼）：條件成立也不能下單。\n"
        "盤中程式每分鐘再查一次，查到之後就照常判斷，不另外通知。原始行情照常記錄，"
        "已經有的部位照常了結。\n"
        "通常不必處理（多半是群益主機一時查不到）；想知道原因請看 logs/intraday-20261109.log。\n"
        "2026/11/09 08:50:00"]
    assert (market_dir / "TX-20261109.csv").exists()


def test_the_fill_is_on_file_even_with_discord_switched_off():
    _, sent = _run(rally("08:45", 5) + [trade(at("08:50:00"), 45150)],
                   config=make_config(auto_order_enabled=True, discord_enabled=False))
    assert sent == []
    assert len(_file()["entries"]) == 1


# --- 沒有停損（規格第 36 條）---


def test_a_position_deep_in_the_red_is_never_closed_by_the_intraday_program():
    """08:50 做多一口之後大台一路崩到收工。PTS 沒有停損，出場只由出場程式負責：
    盤中程式送出的委託從頭到尾只有那一筆買單。"""
    crash = [e for i in range(20)
             for e in minute(f"09:{i:02d}", 45000 - 50 * i, 44950 - 50 * i, bichai=-3000)]
    broker, _ = _run(rally("08:45", 5) + [trade(at("08:50:00"), 45150)] + crash
                     + [clock(at("13:20:00"))])
    assert [(o.side, o.lots) for o in broker.orders] == [(BUY, 1)]
    assert len(_file()["entries"]) == 1


# --- 當天已經有部位：交易商品以部位檔為準（規格第 43 條）---


# 今天稍早（例如重啟之前）寫下的部位檔：小台多單 2 口 @ 45100
_MTX_ON_FILE = dict(product="MTX00AM", order_code="MTX11",
                    entries=[{"order_seq": "2315619999999", "lots": 2, "price": 45100.0}])


def _on_file(**overrides) -> dict:
    """把今天稍早的部位檔（`_MTX_ON_FILE`，換掉 `overrides` 那幾欄）放進去，回傳內容。"""
    content = position_content(**{**_MTX_ON_FILE, **overrides})
    write_position_file(content)
    return content


def test_a_position_already_on_file_today_decides_the_product_not_the_settings():
    """使用者盤中把設定改成微台，盤中程式重啟。今天已經有小台的部位，所以仍然看小台的
    行情、下小台的單；新的一筆接在原來的明細後面，累計與均價算進原來的 2 口：
    (45100 × 2 + 45150) ÷ 3 = 45116.67。設定從下一個交易日起才生效。"""
    _on_file()
    broker, sent = _run(rally("08:45", 5) + [trade(at("08:50:00"), 45150)],
                        config=make_config(auto_order_enabled=True, product=TMF_CODE))
    assert broker.streamed == [MTX_CODE]
    assert [(o.contract.order_code, o.day_trade) for o in broker.orders] == [("MTX11", True)]
    assert sent[0].splitlines()[0] == "PTS 做多：買進小台 1 口 @ 45150"
    assert sent[0].splitlines()[2] == "累計：多單 3 口，均價 45116.67"
    assert _file()["entries"] == [
        {"order_seq": "2315619999999", "lots": 2, "price": 45100.0},
        {"order_seq": "2315610000001", "lots": 1, "price": 45150.0},
    ]
    assert _file()["product"] == MTX_CODE


def test_the_lots_on_file_count_toward_the_cap():
    """加碼上限 3、每次 2 口、部位檔已有 2 口：今天只剩 1 口的空間，第一筆就只送 1 口。
    重啟時沒把檔裡的口數算進去的話，第一筆會送 2 口、衝過上限。"""
    _on_file()
    broker, _ = _run(rally("08:45", 7) + [trade(at("08:52:00"), 45170)],
                     config=make_config(auto_order_enabled=True, lots_per_entry=2, max_position=3))
    assert [o.lots for o in broker.orders] == [1]


def test_a_position_on_file_that_is_losing_blocks_conditions_1_and_2():
    """部位檔記著多單 2 口 @ 46000，小台現價只有 45100 上下：部位在虧，條件 1、2 要求的
    「部位不虧」不成立，整個早上一筆都不送。重啟時沒把檔裡的部位恢復的話，會被當成
    沒有部位（「部位不虧」直接成立）而照樣加碼。"""
    _on_file(entries=[{"order_seq": "2315619999999", "lots": 2, "price": 46000.0}])
    broker, sent = _run(rally("08:45", 8) + [trade(at("08:53:00"), 45180)])
    assert broker.orders == []
    assert sent == []


_AGAINST_LONG = (rally("08:45", 6, open_=44900, step=-10, bichai=-1500)
                 + [trade(at("08:51:00"), 44830)])


def test_a_signal_against_the_direction_on_file_is_never_entered():
    """一天只做一個方向（規格第 17 條）。部位檔記著今天稍早的多單 2 口 @ 44000，重啟後
    這一次卻判斷成開低（例如前一交易日的 1 分 K 這次查不到，往前多退一天，昨收變了），
    條件 2 每分鐘成立。賣單一送出，倉別「自動」會把它變成平倉：帳上剩 1 口，部位檔卻記成
    多單 3 口，13:25 出場程式賣 3 口，就開出空單 2 口帶過夜。所以一筆都不送、不寫、
    不發成交訊息。"""
    content = _on_file(entries=[{"order_seq": "2315619999999", "lots": 2, "price": 44000.0}])
    broker, sent = _run(_AGAINST_LONG)
    assert broker.orders == []
    assert sent == []
    assert _file() == content


def test_a_simulated_signal_against_the_simulated_direction_is_never_entered():
    """模擬模式也一樣：今天稍早模擬了多單 2 口（重啟前），這一次判斷成開低，不把反向的口數
    累計進模擬部位，也不發模擬訊息。"""
    sim_position.write(DAY, strategy.Position(strategy.LONG, 2, 44000.0))
    broker, sent = _run(_AGAINST_LONG, config=make_config())
    assert broker.orders == []
    assert sent == []
    assert sim_position.read(DAY) == strategy.Position(strategy.LONG, 2, 44000.0)


def test_a_position_file_left_from_another_day_is_not_todays_position():
    """一個交易日一個檔。前一天的檔不會被當成今天的部位，也不會被今天的成交覆蓋——
    那一天沒了結的話，出場程式的告警與人工處理都要靠它。"""
    friday = position_file.path_for(PREVIOUS_DAY)
    os.makedirs(os.path.dirname(friday), exist_ok=True)
    with open(friday, "w", encoding="utf-8") as fh:
        fh.write("前一天的檔，內容不重要")
    broker, sent = _run(rally("08:45", 5) + [trade(at("08:50:00"), 45150)])
    assert [o.contract.order_code for o in broker.orders] == ["TM2611"]
    assert sent[0].splitlines()[2] == "累計：多單 1 口，均價 45150"
    with open(friday, encoding="utf-8") as fh:
        assert fh.read() == "前一天的檔，內容不重要"


# --- 部位檔讀不懂：大聲失敗，不能當成「沒有部位」---


def _with(**changes) -> str:
    """今天稍早的部位檔，換掉（`DROP`：拿掉）其中幾欄之後的原始文字。"""
    return json.dumps(position_content(**{**_MTX_ON_FILE, **changes}), ensure_ascii=False)

DAMAGE = {
    "寫到一半": '{"trading_day": "2026-11-09", "product": "MTX0',
    "不是 JSON 物件": "[]",
    "空檔": "",
    "少了欄位": _with(order_code=DROP),
    "多了不認得的欄位": _with(stop_loss=44000),
    "別天的內容": _with(trading_day="2026-11-06"),
    "日期寫錯": _with(last_trading_day="2026/11/18"),
    "不認得的商品": _with(product="TMF"),
    "不認得的方向": _with(direction="BUY"),
    "不認得的狀態": _with(status="OK"),
    "口數是 0": _with(entries=[{"order_seq": "2315619999999", "lots": 0, "price": 45100.0}]),
    "口數是 true": _with(entries=[{"order_seq": "2315619999999", "lots": True, "price": 45100.0}]),
    "口數是字串": _with(entries=[{"order_seq": "2315619999999", "lots": "2", "price": 45100.0}]),
    "價格不是數字": _with(entries=[{"order_seq": "2315619999999", "lots": 2, "price": "45100"}]),
    "成交少了序號": _with(entries=[{"lots": 2, "price": 45100.0}]),
    "平倉比進場多": _with(exits=[{"order_seq": "2315619999998", "lots": 3, "price": 45200.0}]),
    "不確定卻沒說哪一筆": _with(status="UNCERTAIN"),
    "已確認卻掛著不確定的委託": _with(uncertain={"stage": "ENTRY", "order_seq": "x",
                                                  "requested_lots": 1, "known_filled": 0}),
    "契約月份和最後交易日對不上": _with(contract_month="202612"),
}


@pytest.mark.parametrize("text", DAMAGE.values(), ids=DAMAGE.keys())
def test_a_position_file_that_cannot_be_read_stops_the_day_and_says_so(text, market_dir):
    """讀不懂的部位檔可能記著今天已經成交的口數。當成「沒有部位」照常進場的話，
    口數、均價、加碼上限、甚至商品都會錯；這一天不進場，發 Discord 請人看帳戶。
    檔案原封不動——那是人工處理時唯一的線索。原始行情照樣記（規格第 58 條）。"""
    write_position_file(text)
    broker, sent = _run(rally("08:45", 6) + [trade(at("08:51:00"), 45160)])
    assert broker.orders == []
    assert len(sent) == 1
    assert sent[0].startswith("【要你處理】PTS 部位檔讀不懂，盤中程式今天不進場\n")
    assert sent[0].splitlines()[2:4] == [
        "今天 PTS 可能已經有部位。13:25 的出場程式同樣讀不懂這個檔，不會替你平倉：微台要自行平掉"
        "（日盤 13:45 收盤；今天如果是結算日，到期的近月 13:30 就停止交易，之後由交易所以最後結算價"
        "現金了結）；大台、小台標了當沖，券商 13:30 會強平。",
        "PTS 的口數：logs/intraday-20261109.log 最後一筆「進場成交」的累計口數，減掉 "
        "logs/exit-20261109.log 與 logs/stop-20261109.log 裡每一筆「平倉成交」的口數（有「不知道成交幾口」"
        "的委託時，另外到券商 APP 用委託序號查）。只平這個口數。",
    ]
    with open(position_file.path_for(DAY), encoding="utf-8") as fh:
        assert fh.read() == text
    assert (market_dir / "TX-20261109.csv").exists()


# --- 部位不確定：當天不再進場（規格第 50 條）---


def test_an_uncertain_position_on_file_means_no_more_entries_today():
    """今天稍早有一筆進場單送出去了、卻不知道成交幾口（ticket 07 寫下「不確定」），之後
    盤中程式重啟。帳上的口數不知道，部位不虧、加碼上限都算不了：這一天不再進場。
    當時已經處理過（停止進場記錄就是證據），重啟不再講；檔案原封不動，留給出場程式與人工處理。"""
    content = _on_file(status="UNCERTAIN", uncertain={
        "stage": "ENTRY", "order_seq": "2315619999998", "requested_lots": 1, "known_filled": 0})
    with open(intraday.stop_path(DAY), "w", encoding="utf-8") as fh:
        fh.write("2026/11/09 08:50:00 委託 2315619999998 送出去了，但不知道成交幾口\n")
    broker, sent = _run(rally("08:45", 8) + [trade(at("08:53:00"), 45180)])
    assert broker.orders == []
    assert sent == []
    assert _file() == content


def test_an_uncertain_micro_entry_left_unhandled_by_a_crash_is_left_to_1325_after_the_restart():
    """送出那筆微台進場單的那一輪，在委託序號寫進部位檔之後、處理之前就停了（沒有停止進場記錄）。
    重啟後的這一輪替它補上：今天不再進場，但**不發 Discord**——13:25 的出場程式會用序號查，
    查到全部成交就照常平倉，查不到才發一則寫明要平幾口（規格第 50 條）。檔案原封不動。"""
    content = _on_file(product="TM0000AM", order_code="TM2611", status="UNCERTAIN", uncertain={
        "stage": "ENTRY", "order_seq": "2315619999998", "requested_lots": 1, "known_filled": 0})
    broker, sent = _run(rally("08:45", 8) + [trade(at("08:53:00"), 45180)])
    assert broker.orders == []
    assert sent == []
    assert _file() == content


# --- 只認自己委託序號的成交回報（規格第 56 條）：從群益 broker 一路打到部位檔 ---


def test_fills_of_other_orders_on_the_shared_reply_line_never_become_ptss_position():
    """回報頻道是共用的：OS 的單、使用者手動下的單、連線時補送的舊回報，全部走同一條線進來。
    這裡不用假 broker，換掉的是群益元件本身（`FakeSkcom`），從盤中程式一路打到部位檔：
    PTS 的委託成交 1 口 @ 45152；同一段時間 OS 成交 2 口、手動成交 3 口，連上回報主機時
    還補送了 OS 前一天的 1 口——部位檔與訊息只有 PTS 自己那 1 口。"""
    market = []
    for i in range(5):                       # 08:45–08:49 一路強勢，同 rally("08:45", 5)
        start = at(f"08:4{5 + i}:00")
        market += [tick_at(TX_INDEX, start, 45100 + 10 * i),
                   trade_info_event(20000, 21500),
                   tick_at(TX_INDEX, start + timedelta(seconds=30), 45110 + 10 * i),
                   tick_at(TMF_INDEX, start + timedelta(seconds=40), 45110 + 10 * i)]
    market.append(tick_at(TX_INDEX, at("08:50:00"), 45150))
    calm = [f"2026/11/06 {b.start:%H:%M}, {b.open:g}, {b.high:g}, {b.low:g}, {b.close:g}, 100"
            for b in calm_history(45000)]

    def crowded(order, seq):
        os_seq, manual_seq = "2315620000001", "2315630000001"
        return seq, 0, [reply_row("N", seq=os_seq, qty=2),
                        reply_row("N", seq=seq, qty=order.nQty),
                        reply_row("D", seq=os_seq, qty=2, price=45140.0),
                        reply_row("D", seq=manual_seq, qty=3, price=45145.0),
                        reply_row("D", seq=seq, qty=1, price=45152.0)]

    old = "2315600000007"
    skcom = FakeSkcom(market=market, klines={"20261106": calm}, on_send=crowded,
                      replayed_rows=(reply_row("N", seq=old, qty=1),
                                     reply_row("D", seq=old, qty=1, price=44000.0)))
    broker = capital_broker(skcom, connect_timeout=1, fill_timeout=1,
                            now=TickingClock(at("08:50:00"), timedelta(minutes=10)))
    notifier = RecordingNotifier()
    intraday.run(broker, LIVE, today=DAY, notify=notifier,
                 taifex=FakeTaifex({("TX", PREVIOUS_DAY): 45000}))

    # 市價（M）、IOC（1）、倉別自動（2）、微台不標當沖（0）、買進（0）——送到群益的就是這些
    assert [(o.bstrStockNo, o.sBuySell, o.nQty, o.bstrPrice, o.sTradeType, o.sNewClose,
             o.sDayTrade) for o in skcom.sent] == [("TM2611", 0, 1, "M", 1, 2, 0)]
    assert _file()["entries"] == [{"order_seq": "2315610000001", "lots": 1, "price": 45152.0}]
    # 08:50 之後劇本沒有行情，本機時鐘一次跳 10 分鐘直到 13:20：那是一次報價中斷，
    # 後面跟著一則中斷告警（ticket 09，test_quote_outage）。這裡只看成交訊息。
    assert notifier.sent[0] == ("PTS 做多：買進微台 1 口 @ 45152\n"
                                "觸發：條件 1（早盤做多）\n"
                                "累計：多單 1 口，均價 45152\n"
                                "2026/11/09 08:50:00")
    assert [m.splitlines()[0] for m in notifier.sent[1:]] == [
        "PTS 盤中報價中斷超過 3 分鐘"]


def test_every_entry_fill_is_logged_with_the_running_total_the_alerts_point_to(caplog):
    """部位檔讀不懂時，告警叫人從盤中程式的 log 算 PTS 的口數：最後一筆「進場成交」的累計口數
    （帳戶 APP 是淨部位，含使用者自己的與 OS 的口數，不能拿來算）。log 改了寫法，告警就指錯地方。"""
    caplog.set_level("INFO", logger="intraday")
    _run(rally("08:45", 5) + [trade(at("08:50:00"), 45150)])
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("進場成交：")]
    assert len(lines) == 1
    assert "累計 1 口" in lines[0]
