"""條件 1、2：早盤進場（模擬模式）—— 從最上層打進去。

餵一個交易日的劇本給 `intraday.run`（假 broker 照劇本回放，前一個交易日的 1 分 K 也由它給），
斷言三件外部的事：發了哪些訊息、下單函式有沒有被呼叫、有沒有寫出部位檔。
期望值是照 GLOSSARY 的定義手算的字面值。

劇本的慣例（見 `day_script.minute`）：一根 K 棒在下一分鐘的第一筆成交時結束，策略在那時
判斷——08:49 那根在 08:50:00 判斷，這就是「08:50 開始」的第一次判斷。
"""

from datetime import date, timedelta

import pytest

from broker import (MTX_CODE, TMF_CODE, TX_CODE, Clock, ProductTrade,
                    QuoteUnavailable)
from day_script import (DAY, PREVIOUS_DAY, at, calm_history, clock, contracts, counts,
                        history as history_bars, make_config, minute, rally, replayed, run_day,
                        trade, whole_morning)
from fake_taifex import ERROR_PAGE, FakeTaifex, fixture
import taifex as taifex_module
import paths

SATURDAY = date(2026, 11, 7)


def _run(events, *, history=None, config=None, today: date = DAY):
    """跑一天（`run_day`），回傳 (broker, 發出的訊息)。`history` 是前一個交易日的 1 分 K，
    預設是平淡的一天、收 45000。"""
    broker, sent, _ = run_day(events, config=config, today=today,
                              minute_bars={PREVIOUS_DAY: calm_history(45000) if history is None
                                           else history})
    return broker, sent


def test_a_strong_open_enters_long_once_a_minute_from_0850_as_simulation():
    """開高（45100 > 昨收 45000）、每根紅K、筆差 1500、RSI 被跳空推過 70。
    08:50 判斷 08:49 那根，第一口進場；08:51 部位不虧（現價 45160 ≥ 均價 45150），再一口。
    模擬成交在交易商品當下的價格，下單函式一次都沒被呼叫。"""
    broker, sent = _run(rally("08:45", 6) + [trade(at("08:51:00"), 45160)])

    assert sent == [
        "【模擬】PTS 做多：買進微台 1 口 @ 45150\n"
        "觸發：條件 1（早盤做多）\n"
        "累計：多單 1 口，均價 45150\n"
        "2026/11/09 08:50:00",
        "【模擬】PTS 做多：買進微台 1 口 @ 45160\n"
        "觸發：條件 1（早盤做多）\n"
        "累計：多單 2 口，均價 45155\n"
        "2026/11/09 08:51:00",
    ]
    assert broker.orders == []


def _times(sent: list[str]) -> list[str]:
    """每則訊息最後一行的時刻（HH:MM:SS）。"""
    return [text.splitlines()[-1][-8:] for text in sent]


def test_while_the_conditions_hold_it_enters_once_a_minute_until_0945():
    """08:45 到 09:50 一路強勢。08:50（判斷 08:49 那根）到 09:45（判斷 09:44 那根）每分鐘一口，
    共 56 口；09:46 之後條件 1 不再判斷。加碼上限調高到 100，才看得到 09:45 這條線。"""
    broker, sent = _run(rally("08:45", 66) + [trade(at("09:51:00"), 45760)],
                        config=make_config(max_position=100))
    times = _times(sent)
    assert len(sent) == 56
    assert (times[0], times[1], times[-1]) == ("08:50:00", "08:51:00", "09:45:00")
    assert sent[-1].splitlines()[2].startswith("累計：多單 56 口")
    assert broker.orders == []


def test_entries_stop_at_the_position_cap():
    """加碼上限 3：08:50、08:51、08:52 各一口，之後條件仍然成立也不再進。"""
    _, sent = _run(rally("08:45", 10) + [trade(at("08:55:00"), 45200)],
                   config=make_config(max_position=3))
    assert _times(sent) == ["08:50:00", "08:51:00", "08:52:00"]
    assert sent[-1].splitlines()[2] == "累計：多單 3 口，均價 45160"


def test_several_lots_per_entry_are_cut_to_what_is_left_under_the_cap():
    """每次 3 口、加碼上限 5：08:50 進 3 口；08:51 只剩 2 口的空間，進 2 口；之後滿了。
    均價照口數加權：(45150 × 3 + 45160 × 2) ÷ 5 = 225770 ÷ 5 = 45154。"""
    _, sent = _run(rally("08:45", 7) + [trade(at("08:52:00"), 45170)],
                   config=make_config(lots_per_entry=3, max_position=5))
    assert sent == [
        "【模擬】PTS 做多：買進微台 3 口 @ 45150\n"
        "觸發：條件 1（早盤做多）\n"
        "累計：多單 3 口，均價 45150\n"
        "2026/11/09 08:50:00",
        "【模擬】PTS 做多：買進微台 2 口 @ 45160\n"
        "觸發：條件 1（早盤做多）\n"
        "累計：多單 5 口，均價 45154\n"
        "2026/11/09 08:51:00",
    ]


def test_the_average_is_weighted_by_lots_and_shown_to_two_decimals():
    """三口成交在 45150、45160、45171：均價 135481 ÷ 3 = 45160.333…，訊息寫 45160.33。"""
    events = (rally("08:45", 6)
              + minute("08:51", 45160, 45170, bichai=1500, product=45171)
              + [trade(at("08:52:00"), 45180)])
    _, sent = _run(events)
    assert sent[-1].splitlines()[:3] == ["【模擬】PTS 做多：買進微台 1 口 @ 45171",
                                         "觸發：條件 1（早盤做多）",
                                         "累計：多單 3 口，均價 45160.33"]


def test_a_losing_position_in_the_trading_product_skips_that_minute():
    """部位不虧看的是**交易商品**的價格（規格第 14 條）。08:50 在 45150 進一口；08:50 那根裡
    交易商品成交在 45149（大台照樣強勢），08:51 就不加碼；08:51 那根回到 45170，08:52 再加。"""
    events = (rally("08:45", 5)
              + minute("08:50", 45150, 45160, bichai=1500, product=45149)
              + minute("08:51", 45160, 45170, bichai=1500)
              + [trade(at("08:52:00"), 45180)])
    _, sent = _run(events)
    assert _times(sent) == ["08:50:00", "08:52:00"]
    assert sent[-1].splitlines()[0] == "【模擬】PTS 做多：買進微台 1 口 @ 45170"


def test_a_weak_open_enters_short_with_condition_2():
    """開低（44900 < 昨收 45000）、每根黑K、筆差 −1500、RSI 被跳空壓到 30 以下。"""
    events = rally("08:45", 5, open_=44900, step=-10, bichai=-1500) + [trade(at("08:50:00"), 44840)]
    broker, sent = _run(events)
    assert sent == [
        "【模擬】PTS 做空：賣出微台 1 口 @ 44850\n"
        "觸發：條件 2（早盤做空）\n"
        "累計：空單 1 口，均價 44850\n"
        "2026/11/09 08:50:00",
    ]
    assert broker.orders == []


# --- 不發訊息的時候（規格第 39、40、45 條）---


def test_with_discord_switched_off_nothing_is_sent_even_when_entering():
    _, sent = _run(rally("08:45", 6) + [trade(at("08:51:00"), 45160)],
                   config=make_config(discord_enabled=False))
    assert sent == []


def test_a_day_without_entries_sends_nothing():
    """一整個平淡的上午：筆差從沒超過 1000。"""
    broker, sent = _run(whole_morning())
    assert sent == []
    assert broker.orders == []


def test_a_non_trading_day_sends_nothing():
    broker, sent = _run(rally("08:45", 6, day=SATURDAY), today=SATURDAY)
    assert sent == []


# --- 模擬部位不寫進真實的部位檔（規格第 42 條）---


def test_simulated_entries_leave_no_file_in_the_program_directory(tmp_path, monkeypatch):
    """出場程式看的是部位檔。模擬的口數寫進去的話，13:25 它會去平一個不存在的部位。
    程式目錄底下（部位檔、設定、log 都從這裡推導）一個檔都不能多；原始行情與 log
    已經由 conftest 導到別處。"""
    app = tmp_path / "app"
    app.mkdir()
    monkeypatch.setattr(paths, "app_root", lambda: str(app))
    _, sent = _run(rally("08:45", 6) + [trade(at("08:51:00"), 45160)])
    assert len(sent) == 2
    assert list(app.rglob("*")) == []


# --- 指標一律看大台（規格第 8 條）---


@pytest.mark.parametrize("product, name", [(MTX_CODE, "小台"), (TMF_CODE, "微台")])
def test_the_trading_product_does_not_change_when_it_enters(product, name):
    """交易商品的成交價和大台差很多，判斷照樣只看大台：兩種商品在同樣的時刻進場，
    只有訊息裡的商品名稱和成交價（交易商品自己的價格）不同。

    交易大台時不會有「和大台不像的交易商品成交」——大台的成交就是交易商品的成交，
    那種情形見 test_chase_entry 的 test_trading_tx_fills_at_the_very_trade_that_triggered_the_entry。"""
    events = []
    for event in rally("08:45", 6) + [trade(at("08:51:00"), 45160)]:
        if isinstance(event, ProductTrade):
            event = ProductTrade(event.time, 22000.0)      # 和大台完全不像的價格
        events.append(event)
    _, sent = _run(events, config=make_config(product=product))
    assert _times(sent) == ["08:50:00", "08:51:00"]
    assert sent[0].splitlines()[0] == f"【模擬】PTS 做多：買進{name} 1 口 @ 22000"


# --- 昨收與暖身（規格第 4、5 條）---


@pytest.mark.parametrize("official_close, entries", [(45100, 0), (45099, 2)])
def test_yesterdays_close_is_the_close_published_by_taifex(official_close, entries):
    """今天開 45100。群益前一天最後一根收 45000（開高），但昨收看的是期交所公布的一般時段
    收盤價（ticket 13：群益最後一根常和期交所差幾十點）：期交所收 45100 → 開盤價等於昨收，
    不進場；收 45099 → 開高、進場。"""
    _, sent, _ = run_day(rally("08:45", 6) + [trade(at("08:51:00"), 45160)],
                         taifex=FakeTaifex({("TX", PREVIOUS_DAY): official_close}))
    assert len(sent) == entries


def test_without_todays_0845_bar_there_is_no_open_and_nothing_is_entered_all_day():
    """今日開盤價是 08:45 那根的開盤價（規格第 17 條）。開盤時報價斷了，第一筆大台成交在
    08:46：之後一路強勢、開高也看似成立，但拿 08:46 的價格當開盤價只是猜，條件 1、2 整天不判斷。"""
    _, sent = _run(rally("08:46", 6) + [trade(at("08:52:00"), 45170)])
    assert sent == []


def test_a_trading_day_without_bars_is_skipped_when_looking_for_yesterday():
    """週五臨時休市（颱風假），日曆不知道，查不到 K 棒；昨收要往前找到週四。
    今天開 45100：週四收 45099 → 開高、進場。拿錯成週三（收 45100，開盤價等於昨收）
    或因為週五是空的就放棄，都不會進場。"""
    thursday, wednesday = date(2026, 11, 5), date(2026, 11, 4)
    _, sent, _ = run_day(rally("08:45", 6) + [trade(at("08:51:00"), 45160)],
                         minute_bars={PREVIOUS_DAY: [],
                                      thursday: calm_history(45099, thursday),
                                      wednesday: calm_history(45100, wednesday)})
    assert _times(sent) == ["08:50:00", "08:51:00"]


def test_the_rsi_is_carried_over_from_the_previous_day_session():
    """前一天整個日盤每分鐘跌 20，今天開高後一路漲。只看今天的話，08:51 有 6 根收盤價、
    RSI 是 100；接上前一天，跌勢還留在 Wilder 的平滑裡（手算見下），08:50、08:51 都不到 70。

    平均跌幅從 20 開始，今天的變動 +20、+10、+10、+10、+10、+10：
    漲 4／5.2／6.16／6.928／7.5424／8.03392，跌 16／12.8／10.24／8.192／6.5536／5.24288
    → 08:50 的 RSI 53.5、08:51 的 RSI 60.5。
    """
    falling = history_bars([45000 + 20 * (299 - i) for i in range(300)])
    events = (minute("08:45", 45010, 45020, bichai=1500)
              + rally("08:46", 5, open_=45020, step=10)
              + [trade(at("08:51:00"), 45080)])
    _, sent = _run(events, history=falling)
    assert sent == []


ROLL_DAY = date(2026, 12, 17)        # 12/16 結算（TX12、MTX12 到期），12/17 是換月後第一天


@pytest.mark.parametrize("indicator, name", [(TX_CODE, "TX"), (MTX_CODE, "MTX")])
def test_on_the_first_day_after_settlement_yesterdays_close_is_the_expired_contracts(indicator,
                                                                                    name):
    """換月後第一天比的是**前一天的近月**——剛結算的舊合約（作者 2026-12-17 決定，和回測一致）。
    期交所 12/16 真的每日行情：大台 TX 202612 收 36826（作者給的數字）、TX 202701（今天的近月）
    收 36915；小台 MTX 202612 收 36825、MTX 202701 收 36919。今天開 36900：比舊合約高 → 開高、
    做多；拿成新合約的話是開低，紅K 一根都不會進場。群益那天最後一根收 36834，也不是拿它。"""
    previous = date(2026, 12, 16)
    taifex = FakeTaifex(files={(name, previous): fixture(f"{name}-20261216.csv")})
    _, sent, _ = run_day(rally("08:45", 6, open_=36900, day=ROLL_DAY)
                         + [trade(at("08:51:00", ROLL_DAY), 36960)],
                         today=ROLL_DAY, config=make_config(indicator=indicator), taifex=taifex,
                         minute_bars={previous: calm_history(36834, previous)},
                         contracts=contracts(date(2027, 1, 20)))
    assert [text.splitlines()[0] for text in sent] == ["【模擬】PTS 做多：買進微台 1 口 @ 36950",
                                                      "【模擬】PTS 做多：買進微台 1 口 @ 36960"]


_NO_CLOSE = (
    "PTS 到 08:50 還有資料查不到，今天的進場判斷不完整\n"
    "查不到期交所公布的前一個交易日大台收盤價（昨收）：不知道開高還是開低，條件 1、2 判斷不了。\n"
    "盤中程式每分鐘再查一次，查到之後就照常判斷，不另外通知。原始行情照常記錄，"
    "已經有的部位照常了結。\n"
    "通常不必處理（多半是期交所網站一時查不到）；想知道原因請看 logs/intraday-20261109.log。\n"
    "2026/11/09 08:50:00")


@pytest.mark.parametrize("taifex", [
    FakeTaifex(files={("TX", PREVIOUS_DAY): fixture("TX-20261212-no-data.csv")}),  # 還沒公布
    FakeTaifex({("TX", PREVIOUS_DAY): 45000},
               errors=[taifex_module.Unavailable("連不上期交所：ConnectTimeout")] * 99),
    FakeTaifex(files={("TX", PREVIOUS_DAY): ERROR_PAGE.encode("cp950")}),   # 錯誤頁，HTTP 200
], ids=["還沒公布", "連不上", "錯誤頁"])
def test_without_the_close_published_by_taifex_it_does_not_take_capitals_and_says_so(taifex):
    """期交所查不到昨收時不拿群益最後一根湊（差幾十點就可能判斷反方向）：開高開低不知道，
    條件 1、2 不進場；到 08:50 講一則，講明是期交所查不到。「還沒公布」用的是期交所真的回應
    （週六 12/12 查到的只有標題列）。"""
    _, sent, _ = run_day(rally("08:45", 8) + [trade(at("08:53:00"), 45180)], taifex=taifex)
    assert sent == [_NO_CLOSE]


def test_taifex_is_asked_every_minute_until_0945_and_then_no_more():
    """期交所一直查不到：每分鐘再問一次（請求在事件迴圈裡，連不上時每次都可能卡十幾秒），
    但昨收只有條件 1、2 用、判斷到 09:45 為止，過了就不再問。啟動時一次、08:41～09:45 每分鐘
    一次，共 66 次——整個上午跑完也不會更多。"""
    taifex = FakeTaifex()
    run_day(whole_morning(), taifex=taifex)
    assert len(taifex.asked) == 66


def test_a_close_that_taifex_could_not_give_at_first_is_asked_again_a_minute_later():
    """08:40 期交所回錯誤頁（系統忙碌）：一次失敗不能賠掉一整天。下一分鐘再問就拿到了，
    08:50 起照常判斷，不打擾人。"""
    taifex = FakeTaifex({("TX", PREVIOUS_DAY): 45000},
                        errors=[taifex_module.Unavailable("期交所回的不是每日行情的 CSV")])
    _, sent, _ = run_day(rally("08:45", 6) + [trade(at("08:51:00"), 45160)], taifex=taifex)
    assert _times(sent) == ["08:50:00", "08:51:00"]


_BLIND = (
    "PTS 到 08:50 還有資料查不到，今天的進場判斷不完整\n"
    "查不到前一個交易日的大台 1 分 K（RSI 暖身，也要靠它知道昨收查哪一天）：條件 1～4 都判斷不了。\n"
    "盤中程式每分鐘再查一次，查到之後就照常判斷，不另外通知。原始行情照常記錄，"
    "已經有的部位照常了結。\n"
    "通常不必處理（多半是群益主機一時查不到）；想知道原因請看 logs/intraday-20261109.log。\n"
    "2026/11/09 08:50:00")


def test_without_bars_of_the_previous_day_it_records_the_market_and_says_it_cannot_judge(
        market_dir):
    """查不到昨收與暖身，就判斷不了開高開低與 RSI：今天不進場。但原始行情照樣要記
    （ticket 03 要一週的資料），盤中程式不能因此中止。每分鐘再查一次；到 08:50 還沒有，就講
    一則——不講的話，使用者分不出「今天沒有訊號」和「今天程式是瞎的」。只講一次。"""
    _, sent, outcome = run_day(rally("08:45", 8) + [trade(at("08:53:00"), 45180)],
                               minute_bars_error=QuoteUnavailable("群益訊息3022"))
    assert sent == [_BLIND]
    assert len(outcome.bars) == 8
    assert (market_dir / "TX-20261109.csv").exists()


def test_bars_of_the_previous_day_that_failed_at_first_are_fetched_again_a_minute_later():
    """08:40 查前一交易日的 1 分 K 逾時（群益主機一時忙）：一次失敗不能賠掉一整天。下一分鐘
    再查就拿到了，08:50 起照常判斷，不打擾人。"""
    _, sent, _ = run_day(rally("08:45", 6) + [trade(at("08:51:00"), 45160)],
                         minute_bars_error=[QuoteUnavailable("群益訊息3022")])
    assert _times(sent) == ["08:50:00", "08:51:00"]


def test_once_the_bars_arrive_after_0850_it_judges_from_that_moment_on():
    """一直查不到，08:50 講了一則；08:51 終於查到：從那一刻起照常判斷（08:51 判斷 08:50 那根）。
    之前那幾分鐘的機會就沒了，不補。"""
    failures = [QuoteUnavailable("群益訊息3022")] * 6      # 啟動時、08:46–08:50 每分鐘一次
    _, sent, _ = run_day(rally("08:45", 8) + [trade(at("08:53:00"), 45180)],
                         minute_bars_error=failures)
    assert sent[0] == _BLIND
    assert _times(sent[1:]) == ["08:51:00", "08:52:00", "08:53:00"]


# --- 晚啟動或重啟：回補的舊成交不判斷 ---


def test_a_late_start_judges_only_the_minutes_after_the_backfill():
    """08:51:50 才啟動。群益先回補 08:45 起的成交（交易所當時的時間），累計筆數只有現在的值。
    回補的 08:49、08:50 那兩根照樣組起來（開盤價、RSI 要用），但那兩分鐘早就過去了，
    不在 08:51:50 的價格補進場；接上即時行情後，08:52:00 結束的 08:51 那根才判斷。
    （累計筆數從訂閱那一刻起每 30 秒推一次。）"""
    events = ([clock(at("08:51:50"))]
              + [counts(at("08:51:50"), buy=20000, sell=21500)]
              + replayed(rally("08:45", 7))
              + rally("08:52", 1, open_=45170)
              + [counts(at("08:52:50"), buy=20000, sell=21500)]
              + [trade(at("08:53:00"), 45190)])
    _, sent = _run(events)
    assert sent == [
        "【模擬】PTS 做多：買進微台 1 口 @ 45170\n"
        "觸發：條件 1（早盤做多）\n"
        "累計：多單 1 口，均價 45170\n"
        "2026/11/09 08:52:00",
        "【模擬】PTS 做多：買進微台 1 口 @ 45180\n"
        "觸發：條件 1（早盤做多）\n"
        "累計：多單 2 口，均價 45175\n"
        "2026/11/09 08:53:00",
    ]


@pytest.mark.parametrize("skew", [-5, 5])
def test_a_local_clock_a_few_seconds_off_the_exchange_still_enters(skew):
    """本機時鐘和交易所差幾秒是常態：即時收到的成交不能因此被當成回補的舊成交。"""
    events = [clock(e.time + timedelta(seconds=skew)) if isinstance(e, Clock) else e
              for e in rally("08:45", 6) + [trade(at("08:51:00"), 45160)]]
    _, sent = _run(events)
    assert _times(sent) == ["08:50:00", "08:51:00"]
