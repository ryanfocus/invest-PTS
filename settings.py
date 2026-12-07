"""設定載入。

兩個設計原則，沿用 invest-os：

1. **缺鍵就大聲失敗，不套用預設值。** 靜默的預設值會讓「設定沒生效」變成
   要跑到線上才發現的問題，而這個系統的線上代表真錢。
2. **設定與程式不得漂移，而且由結構保證、不靠人工維護清單。** `build()` 讀了哪些鍵
   是被追蹤出來的（`consumed_keys`），不是抄一份在旁邊——抄的那份遲早會忘記更新。

策略常數（±1000、RSI 70／30、08:50、13:20…）**不在這裡**：改常數等於換了一個策略，
不是調整使用方式。它們只出現在策略判斷一處（規格「設定」一節）。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import yaml

import paths
from broker import INDICATOR_NAMES, MARKET_ORDER_LOT_CAP, PRODUCT_NAMES


@dataclass(frozen=True)
class Config:
    """使用者可調的六個設定（規格第 8、42–45 條）。"""

    # 自動下單。**關閉時完全不呼叫下單 API**，只做模擬。
    auto_order_enabled: bool
    # 交易商品的報價代碼（broker.PRODUCT_CODES 之一）。設定檔裡寫的是 TX／MTX／TMF。
    product: str
    # 指標商品的報價代碼（broker.INDICATOR_CODES 之一）：筆差、1 分 K、昨收、突破價都從它算。
    # 設定檔裡寫的是 TX／MTX。策略的門檻不變，只換算指標的商品。
    indicator: str
    lots_per_entry: int
    # 加碼上限：PTS 一天的部位最多幾口，等待中的突破進場也算在內。
    max_position: int
    discord_enabled: bool


class SettingsError(ValueError):
    """設定寫錯。程式一啟動就擋下來，訊息要講使用者看得到的那個鍵名（規格第 47 條）。"""


class _Tracked:
    """唯讀的 mapping：缺鍵時講出完整鍵名，並記下自己被讀過哪些葉節點。

    兩件事放在一起，是因為它們都需要「完整鍵名」：錯誤訊息要講 `order.max_position`
    而不是 `KeyError: 'max_position'`；漂移檢查要問出 `build()` 到底讀了哪些鍵，
    不必手寫一份清單擺在旁邊等著過期。
    """

    def __init__(self, data: object, prefix: str = "", seen: set[str] | None = None):
        """`data` 是 yaml 剛解析出來、還沒驗證過的值（不一定是 mapping）。"""
        self._data = data
        self._prefix = prefix
        self.seen = set() if seen is None else seen

    def _get(self, key: str) -> tuple[str, object]:
        full = f"{self._prefix}{key}"
        if not isinstance(self._data, dict) or key not in self._data:
            raise SettingsError(f"設定檔缺少 {full}")
        return full, self._data[key]

    def __getitem__(self, key: str) -> object:
        """一個設定值（葉節點），還沒驗證過：交給 `_switch`、`_product` 這些檢查。"""
        full, value = self._get(key)
        self.seen.add(full)
        return value

    def section(self, key: str) -> "_Tracked":
        """一個區段（底下還有設定的那一層，例如 `discord`）。

        ⚠️ 區段裡的鍵全被註解掉時，yaml 給的是 **None**，不是空的 mapping
           （`discord:` 底下什麼都沒有）。當成空區段處理，接下來讀鍵時的錯誤訊息
           才講得出完整鍵名 `discord.enabled`；否則使用者看到的是一個 TypeError。
           分成兩個方法，是因為「這一層是區段還是值」只有呼叫端知道——
           葉節點的 None 是使用者把值留空，要交給各自的檢查講清楚。
        """
        full, value = self._get(key)
        if value is None:
            value = {}
        if not isinstance(value, dict):
            raise SettingsError(
                f"設定檔的 {full} 應該是一個區段（底下再分行列出各個設定），目前是 {value!r}")
        return _Tracked(value, prefix=f"{full}.", seen=self.seen)


def read_raw(path: str | None = None) -> dict:
    with open(path or paths.config_path(), encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def build(raw: dict) -> Config:
    """從原始 mapping 組出 Config。缺鍵會拋 SettingsError，不靜默補預設值。"""
    return _build(_Tracked(raw))


def _build(raw: _Tracked) -> Config:
    order = raw.section("order")
    lots = _whole_number(order["lots_per_entry"], "order.lots_per_entry")
    if lots > MARKET_ORDER_LOT_CAP:
        raise SettingsError(
            f"order.lots_per_entry 不可超過 {MARKET_ORDER_LOT_CAP}，目前是 {lots}。"
            "期交所限制每筆市價委託口數（一般交易時段 10 口），超過會被退單。"
        )
    max_position = _whole_number(order["max_position"], "order.max_position")
    if max_position < lots:
        raise SettingsError(
            f"order.max_position（{max_position}）比每次進場的口數（{lots}）還小，"
            "這樣永遠進不了場"
        )
    return Config(
        auto_order_enabled=_switch(order["auto_enabled"], "order.auto_enabled"),
        product=_product(order["product"]),
        indicator=_indicator(order["indicator"]),
        lots_per_entry=lots,
        max_position=max_position,
        discord_enabled=_switch(raw.section("discord")["enabled"], "discord.enabled"),
    )


def _whole_number(value: object, key: str) -> int:
    """≥ 1 的整數。

    ⚠️ `bool` 是 `int` 的子類：yaml 的 `yes` 會變成 True，而 True == 1。
       不先排除的話，`lots_per_entry: yes` 會被當成 1 口放行。
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise SettingsError(f"{key} 必須是 ≥ 1 的整數，目前是 {value!r}")
    return value


def _product(value: object) -> str:
    """設定檔的商品名稱 → 報價代碼。只收這三個名字，大小寫與空白都不寬容——
    猜對使用者的意思沒有好處，猜錯的代價是下到別的商品上。"""
    if not isinstance(value, str) or value not in PRODUCT_NAMES:
        raise SettingsError(
            f"order.product 必須是 {'、'.join(PRODUCT_NAMES)} 其中之一，目前是 {value!r}"
        )
    return PRODUCT_NAMES[value]


def _indicator(value: object) -> str:
    """設定檔的指標商品名稱 → 報價代碼。只收 TX、MTX：打錯的話判斷就換了一個商品。"""
    if not isinstance(value, str) or value not in INDICATOR_NAMES:
        raise SettingsError(
            f"order.indicator 必須是 {'、'.join(INDICATOR_NAMES)} 其中之一，目前是 {value!r}"
        )
    return INDICATOR_NAMES[value]


def _switch(value: object, key: str) -> bool:
    """開關必須是真正的布林值。

    ⚠️ yaml 的 `auto_enabled: "false"` 會解析成字串 "false"，而非空字串一律為真——
       使用者以為開關關著，程式卻照常送出真單。數字 0／1 也擋：要的是打得出來的
       true／false，不是「剛好能轉成布林」的東西。
    """
    if not isinstance(value, bool):
        raise SettingsError(
            f"{key} 必須是 true 或 false（不加引號），"
            f"目前是 {value!r}（型別 {type(value).__name__}）"
        )
    return value


def flatten_keys(data: dict, prefix: str = "") -> set[str]:
    """把巢狀 dict 的鍵攤平成 {"a.b", "a.c"}。"""
    keys = set()
    for key, value in data.items():
        full = f"{prefix}{key}"
        if isinstance(value, dict):
            keys |= flatten_keys(value, prefix=f"{full}.")
        else:
            keys.add(full)
    return keys


def consumed_keys(raw: dict) -> set[str]:
    """`build()` 實際讀到的設定鍵，供漂移檢查使用。"""
    tracked = _Tracked(raw)
    _build(tracked)
    return tracked.seen


def load(path: str | None = None) -> Config:
    return build(read_raw(path))


# ── 不進版控的帳密（規格第 46 條）────────────────────────────────────────


@dataclass(frozen=True)
class Secrets:
    """登入、下單、通知要用的四個值。

    ⚠️ 密碼與 webhook 不出現在 repr 裡：設定物件常被印進 log 或錯誤訊息，
       密碼等於下單權限，webhook 的 token 等於發訊權限
       （invest-os 2026-09 曾經把 webhook token 寫進日誌）。
    """

    user_id: str
    password: str = field(repr=False)
    # 期貨帳號由這裡明確指定，不從回報裡自動挑——有多個帳號時「自動挑一個」
    # 會把單下到使用者沒預期的帳戶上。
    futures_account: str
    discord_webhook: str = field(repr=False)


# `.env` 裡的名字 → `Secrets` 的欄位。`.env.example` 必須剛好列出這些（有測試守著）。
SECRET_NAMES = {
    "CAPITAL_USER_ID": "user_id",
    "CAPITAL_PASSWORD": "password",
    "CAPITAL_FUTURES_ACCOUNT": "futures_account",
    "DISCORD_WEBHOOK_URL": "discord_webhook",
}


def load_secrets(config: Config | None, path: str | None = None) -> Secrets:
    """從不進版控的 `.env` 讀帳密，並檢查**這次執行**需要的值都在。

    需要哪些取決於設定：登入一定要；期貨帳號只有自動下單時要（模擬模式不碰下單 API）；
    webhook 只有開 Discord 時要。`config` 為 None 代表只需要登入（唯讀檢查工具）。

    缺的一次列完，不是修好一個才發現還有下一個。
    """
    path = path or paths.env_path()
    secrets = read_secrets(path)

    required = ["CAPITAL_USER_ID", "CAPITAL_PASSWORD"]
    if config is not None and config.auto_order_enabled:
        required.append("CAPITAL_FUTURES_ACCOUNT")
    if config is not None and config.discord_enabled:
        required.append("DISCORD_WEBHOOK_URL")
    missing = [n for n in required if not getattr(secrets, SECRET_NAMES[n])]
    if missing:
        raise SettingsError(f"{path} 缺少：{'、'.join(missing)}")
    return secrets


def read_secrets(path: str | None = None) -> Secrets:
    """`.env` 裡有寫的值，**不檢查缺什麼**（沒寫的是空字串）。檔案不在才拋 SettingsError。

    只給一種情況直接用：設定檔有錯、不知道這次需要哪些值，出場程式仍要拿 webhook 告警。
    其他地方一律用 `load_secrets`。
    """
    path = path or paths.env_path()
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        raise SettingsError(
            f"找不到 {path}。把 .env.example 複製成 .env，填入帳號密碼"
        ) from None

    values = dict.fromkeys(SECRET_NAMES.values(), "")
    for line in lines:
        name, sep, value = line.partition("=")
        name = name.strip()
        if sep and name in SECRET_NAMES and not name.startswith("#"):
            values[SECRET_NAMES[name]] = value.strip()
    return Secrets(**values)
