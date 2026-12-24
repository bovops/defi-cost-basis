#!/usr/bin/env python3
"""
Расчет средневзвешенной цены покупки (Weighted Average Cost) для BTC и ETH
с объединением всех оберток (cbBTC, WBTC, cirBTC -> BTC; ETH, WETH -> ETH)
через Zerion API v1 (поддерживает Ethereum, Base, Arbitrum, Arc, Celo).

Без внешних зависимостей — используется только стандартная библиотека Python 3.
"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


ZERION_API_BASE = "https://api.zerion.io/v1"
DEFAULT_CHAINS = ["ethereum", "base", "arbitrum", "arc", "celo"]

DEFAULT_ASSET_GROUPS: dict[str, str] = {
    # BTC wrappers
    "BTC": "BTC",
    "WBTC": "BTC",
    "CBBTC": "BTC",
    "CIRBTC": "BTC",
    "TBTC": "BTC",
    "ZBTC": "BTC",
    # ETH wrappers
    "ETH": "ETH",
    "WETH": "ETH",
    # Gold wrappers
    "XAUT": "GOLD",
    "XAUT0": "GOLD",
    "PAXG": "GOLD",
    # Solana wrappers
    "SOL": "SOL",
    "WSOL": "SOL",
    # Jupiter Perps LP
    "JLP": "JLP",
}

KNOWN_LENDING_APPS = {
    "aave v3",
    "aave v2",
    "morpho",
    "fluid",
    "compound",
    "compound v3",
    "spark",
}

KNOWN_LP_APPS = {
    "aerodrome",
    "aerodrome v3",
    "uniswap v2",
    "uniswap v3",
    "uniswap v4",
    "raydium",
}

# Публичные адреса DeFi-хранилищ/программ (особенно актуально для Solana, где Zerion ставит app=None)
KNOWN_LENDING_CONTRACTS: dict[str, str] = {
    "7s1da8DduuBFqGra5bJBjpnvL5E9mGzCuMk1Qkh4or2Z": "Jupiter Lend",
    "jupr81YtYssSyPt8jbnGuiWon5f6x9TcDEFxYe3Bdzi": "Jupiter Lend",
    "9DrvZvyWh1HuAoZxvYWMvkf2XCzryCpGgHqrMjyDWpmo": "Kamino Lend",
    "B9spsrMK6pJicYtukaZzDyzsUQLgc3jbx5gHVwdDxb6y": "Kamino Lend",
}

KNOWN_LP_CONTRACTS: dict[str, str] = {
    "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK": "Raydium",
    "3ucNos4NbumPLZNWztqGHNFFgkHeRMBQAVemeeomsUxv": "Raydium",
}

KNOWN_CROSS_CHAIN_APPS = {
    "relay",
    "li.fi",
    "lifi",
    "squid",
    "across",
    "socket",
    "stargate",
    "mayan",
    "circle cctp",
    "bungee",
    "debridge",
}

KNOWN_PURE_DEX_APPS = {
    "0x",
    "cow swap",
    "1inch",
    "uniswap",
    "uniswap v2",
    "uniswap v3",
    "uniswap v4",
    "uniswapx",
    "aerodrome",
    "aerodrome v3",
    "velora",
    "paraswap",
    "odos",
    "kyberswap",
    "relay",
    "li.fi",
    "socket",
    "squid",
    "mayan",
}

# Канонические L2 -> L1 мосты (OP Stack / Arbitrum с 7-дневным challenge period)
KNOWN_CANONICAL_L2_BRIDGE_CONTRACTS: dict[str, str] = {
    "0x4200000000000000000000000000000000000010": "OP Bridge",   # OP Stack L2StandardBridge (Celo/Base/OP/etc.)
    "0x4200000000000000000000000000000000000016": "OP Bridge",   # OP Stack L2ToL1MessagePasser (native ETH)
    "0x0000000000000000000000000000000000000064": "Arb Bridge",  # Arbitrum ArbSys (native ETH withdrawal)
    "0x5288c571fd7ad117bea99bf60fe0846c4e84f933": "Arb Bridge",  # Arbitrum L2GatewayRouter (ERC-20 withdrawal)
}
DEFAULT_CANONICAL_BRIDGE_MAX_DAYS = 30

# Relay Router & канонические L2-мосты
KNOWN_CROSS_CHAIN_CONTRACTS = {
    "0x0000000000001ff3684f28c67538d4d072c22734",  # Relay Router
    *KNOWN_CANONICAL_L2_BRIDGE_CONTRACTS.keys(),
}

AAVE_ATOKEN_RE = re.compile(
    r"^a(eth|bas|arb|cel|opt|pol|avax|gno|met|scr|lin|zks|pla)?(w?eth|w?btc|cbbtc|cirbtc|xaut0?|paxg)$",
    re.IGNORECASE,
)

STABLECOIN_SYMBOLS = {
    "USDC",
    "USDT",
    "USDT0",
    "DAI",
    "USDS",
    "SUSDS",
    "SDAI",
    "GHO",
    "RLUSD",
    "CUSD",
    "AXLUSDC",
    "USDBC",
    "EURC",
    "EURE",
    "USAT",
    "USDE",
    "SUSDE",
    "WSTUSR",
    "USR",
    "APXUSD",
    "FDUSD",
    "PYUSD",
    "TUSD",
    "FRAX",
    "CRVUSD",
    "LUSD",
}

EXCLUDED_AUTO_PREFIXES = ("PT-", "YT-", "SY-", "LP-", "UNI-V2", "SLP")
ATOKEN_GENERIC_RE = re.compile(r"^a(Eth|Bas|Arb|Cel|Opt|Pol|Avax|Gno|Met|Scr|Lin|Zks|Pla)[A-Z]")

DEBT_TOKEN_RE = re.compile(
    r"^(?:variable|stable)Debt[A-Za-z]*?(USDC|USDT0?|DAI|USDS|GHO|RLUSD|CUSD|EURC)(?:n|e)?$",
    re.IGNORECASE,
)

ZERO = Decimal("0")


def is_evm_hex(value: str) -> bool:
    s = value.strip()
    return s.startswith(("0x", "0X"))


def is_solana_wallet(address: str) -> bool:
    """EVM-адреса начинаются с 0x; Base58-адреса Solana регистрозависимы (32-44 символа)."""
    s = address.strip()
    return bool(s) and not is_evm_hex(s)


def normalize_id(value: str) -> str:
    """
    Нормализует адреса, хеши транзакций и контракты:
    - EVM (0x...): приводит к нижнему регистру.
    - Solana (Base58): сохраняет исходный регистр (он критичен для API и сравнения).
    """
    s = (value or "").strip()
    return s.lower() if is_evm_hex(s) else s


def to_decimal(value: Any, default: Decimal = ZERO) -> Decimal:
    if value is None or value == "":
        return default
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return default


def parse_iso_dt(ts: str) -> datetime:
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def load_dotenv(env_path: Path) -> None:
    """Минимальный парсер .env без сторонних библиотек."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def aave_atoken_base_asset(symbol: str) -> str | None:
    m = AAVE_ATOKEN_RE.match(symbol.strip())
    if not m:
        return None
    underlying = m.group(2).upper()
    if "BTC" in underlying:
        return "BTC"
    if "ETH" in underlying:
        return "ETH"
    if "XAUT" in underlying or "PAXG" in underlying:
        return "GOLD"
    return None


def is_aave_atoken_for_base(symbol: str, base_asset: str) -> bool:
    return aave_atoken_base_asset(symbol) == base_asset


def debt_token_stable_symbol(symbol: str) -> str | None:
    m = DEBT_TOKEN_RE.match(symbol.strip())
    if not m:
        return None
    return m.group(1).upper()


@dataclass
class TransferItem:
    direction: str  # "in" | "out" | "self"
    symbol: str
    base_asset: str | None
    quantity: Decimal
    value_usd: Decimal
    price_usd: Decimal | None
    sender: str
    recipient: str
    contract_address: str
    verified: bool = True
    fungible_id: str = ""


@dataclass
class ParsedTx:
    tx_hash: str
    chain: str
    wallet: str
    mined_at: datetime
    operation_type: str
    transfers: list[TransferItem]
    fee_usd: Decimal
    fee_symbol: str
    fee_qty: Decimal
    app_name: str = ""
    sent_to: str = ""
    sent_from: str = ""
    has_nft_in: bool = False
    has_nft_out: bool = False


@dataclass
class AssetState:
    asset: str
    quantity: Decimal = ZERO
    total_cost_usd: Decimal = ZERO
    realized_pnl_usd: Decimal = ZERO
    total_bought_qty: Decimal = ZERO
    total_bought_usd: Decimal = ZERO
    total_sold_qty: Decimal = ZERO
    total_sold_usd: Decimal = ZERO
    total_yield_qty: Decimal = ZERO
    total_gas_usd: Decimal = ZERO
    bridge_and_wrap_slippage_qty: Decimal = ZERO
    wrapper_balances: dict[tuple[str, str], Decimal] = field(default_factory=dict)

    @property
    def avg_price(self) -> Decimal:
        if self.quantity <= ZERO:
            return ZERO
        return self.total_cost_usd / self.quantity

    @property
    def net_invested_usd(self) -> Decimal:
        # Себестоимость остатка уже учитывает газ на мостах и внешние выводы.
        # Вычитая прибыль, заменяем списанную себестоимость продаж их чистой выручкой.
        return self.total_cost_usd - self.realized_pnl_usd


@dataclass
class LedgerRow:
    timestamp: str
    chain: str
    tx_hash: str
    operation_type: str
    action: str
    base_asset: str
    symbols: str
    qty_delta: Decimal
    usd_amount: Decimal
    gas_usd: Decimal
    effective_unit_price: Decimal
    running_qty: Decimal
    running_cost_usd: Decimal
    running_avg_price: Decimal
    note: str = ""


class ZerionClient:
    def __init__(
        self,
        api_key: str,
        timeout: int = 30,
        max_retries: int = 5,
        min_request_interval: float = 0.65,
        chart_request_interval: float = 1.1,
    ):
        token = base64.b64encode(f"{api_key}:".encode("utf-8")).decode("ascii")
        self.headers = {
            "Accept": "application/json",
            "Authorization": f"Basic {token}",
            "User-Agent": "crypto-avg-price-calc/1.1",
        }
        self.timeout = timeout
        self.max_retries = max_retries
        self._request_interval = max(0.0, float(min_request_interval))
        self._chart_interval = max(self._request_interval, float(chart_request_interval))
        self._last_request_ts = 0.0

    def _pace_request(self, url: str) -> None:
        interval = self._chart_interval if "/charts/" in url else self._request_interval
        if interval > 0.0 and self._last_request_ts > 0.0:
            elapsed = time.monotonic() - self._last_request_ts
            if elapsed < interval:
                time.sleep(interval - elapsed)

    @staticmethod
    def _parse_retry_after(header_val: str | None) -> float | None:
        if not header_val:
            return None
        try:
            val = float(header_val.strip())
            return val if val > 0 else None
        except ValueError:
            return None

    def _get_json(self, url: str) -> dict[str, Any]:
        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            self._pace_request(url)
            req = urllib.request.Request(url, headers=self.headers, method="GET")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    self._last_request_ts = time.monotonic()
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                self._last_request_ts = time.monotonic()
                last_err = exc
                body = ""
                try:
                    body = exc.read().decode("utf-8", errors="replace")[:300]
                except Exception:
                    pass
                if exc.code == 429 or exc.code >= 500:
                    retry_after = self._parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
                    wait_s = retry_after if retry_after is not None else (2 ** attempt) * 1.5
                    if exc.code == 429:
                        # Адаптивно увеличиваем паузу между последующими запросами,
                        # чтобы не ловить каскадные HTTP 429 подряд.
                        self._request_interval = min(3.0, max(self._request_interval * 1.5, 1.2))
                        self._chart_interval = max(self._chart_interval, self._request_interval)
                    print(
                        f"[Zerion API] HTTP {exc.code}, повтор через {wait_s:.1f}с...",
                        file=sys.stderr,
                    )
                    time.sleep(wait_s)
                    continue
                raise RuntimeError(f"Zerion API HTTP {exc.code} для {url}: {body}") from exc
            except urllib.error.URLError as exc:
                self._last_request_ts = time.monotonic()
                last_err = exc
                wait_s = (2 ** attempt) * 1.5
                print(
                    f"[Zerion API] Ошибка сети ({exc.reason}), повтор через {wait_s:.1f}с...",
                    file=sys.stderr,
                )
                time.sleep(wait_s)
        raise RuntimeError(f"Не удалось выполнить запрос к Zerion API: {last_err}")

    def fetch_transactions(
        self,
        wallet: str,
        chains: list[str] | None,
        page_size: int = 100,
        known_keys: set[tuple[str, str]] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Загружает транзакции кошелька (от новых к старым).
        Если chains=None — загружает по всем сетям Zerion без фильтра filter[chain_ids].
        Если передан known_keys={(chain, tx_hash), ...}, работает инкрементально:
        останавливается, как только доходит до уже известных транзакций в кеше.
        """
        params: dict[str, str] = {
            "currency": "usd",
            "filter[trash]": "only_non_trash",
            "page[size]": str(page_size),
        }
        if chains:
            params["filter[chain_ids]"] = ",".join(chains)
        url: str | None = f"{ZERION_API_BASE}/wallets/{wallet}/transactions/?{urllib.parse.urlencode(params)}"
        all_items: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        page = 0
        consecutive_known = 0
        # Небольшой запас перекрытия (10 подряд известных транзакций), чтобы не пропустить
        # транзакции с близким timestamp на стыке разных сетей
        stop_after_consecutive_known = 10

        while url and url not in seen_urls:
            seen_urls.add(url)
            page += 1
            payload = self._get_json(url)
            items = payload.get("data") or []
            page_new = 0
            should_stop = False

            for item in items:
                item["_wallet"] = normalize_id(wallet)
                all_items.append(item)
                if known_keys:
                    attrs = item.get("attributes") or {}
                    tx_hash = normalize_id(attrs.get("hash") or item.get("id") or "")
                    chain = (((item.get("relationships") or {}).get("chain") or {}).get("data") or {}).get("id", "unknown").lower()
                    if (chain, tx_hash) in known_keys:
                        consecutive_known += 1
                        if consecutive_known >= stop_after_consecutive_known:
                            should_stop = True
                    else:
                        consecutive_known = 0
                        page_new += 1

            mode_str = f"новых на стр.: {page_new}" if known_keys else f"всего: {len(all_items)}"
            print(
                f"  [{wallet[:8]}...] стр. {page}: получено {len(items)} транзакций ({mode_str})",
                file=sys.stderr,
            )

            if known_keys and (should_stop or (items and page_new == 0)):
                print(
                    f"  [{wallet[:8]}...] дошли до уже закешированной истории, остановка пагинации.",
                    file=sys.stderr,
                )
                break

            next_url = (payload.get("links") or {}).get("next")
            url = next_url

        return all_items

    def fetch_fungible_price(self, fungible_id: str) -> Decimal | None:
        """Получает актуальную spot-цену токена по его Zerion fungible_id."""
        if not fungible_id:
            return None
        url = f"{ZERION_API_BASE}/fungibles/{urllib.parse.quote(fungible_id)}?currency=usd"
        try:
            payload = self._get_json(url)
            price = (((payload.get("data") or {}).get("attributes") or {}).get("market_data") or {}).get("price")
            val = to_decimal(price)
            return val if val > ZERO else None
        except Exception as exc:
            print(f"  [Zerion API] Не удалось получить цену fungible {fungible_id}: {exc}", file=sys.stderr)
            return None

    def fetch_fungible_chart(self, fungible_id: str, period: str) -> list[list[float]]:
        """
        Загружает график цены токена (day | week | month | year) из Zerion API.
        Возвращает список точек [[unix_seconds, price], ...].
        """
        if not fungible_id:
            return []
        url = f"{ZERION_API_BASE}/fungibles/{urllib.parse.quote(fungible_id)}/charts/{period}?currency=usd"
        try:
            payload = self._get_json(url)
            attrs = (payload.get("data") or {}).get("attributes") or {}
            raw_points = attrs.get("points") or []
            points: list[list[float]] = []
            for pt in raw_points:
                if isinstance(pt, (list, tuple)) and len(pt) >= 2 and pt[0] is not None and pt[1] is not None:
                    p_val = float(pt[1])
                    if p_val > 0:
                        points.append([int(pt[0]), p_val])
            return points
        except Exception as exc:
            print(f"  [Zerion API] Не удалось получить график {period} для {fungible_id}: {exc}", file=sys.stderr)
            return []

    def fetch_positions(self, wallet: str, chains: list[str] | None) -> list[dict[str, Any]]:
        # Для Solana Zerion API пока поддерживает только filter[positions]=only_simple (без complex DeFi-позиций)
        positions_filter = "only_simple" if is_solana_wallet(wallet) else "no_filter"
        params: dict[str, str] = {
            "currency": "usd",
            "filter[positions]": positions_filter,
            "filter[trash]": "only_non_trash",
            "page[size]": "100",
        }
        if chains:
            params["filter[chain_ids]"] = ",".join(chains)
        url: str | None = f"{ZERION_API_BASE}/wallets/{wallet}/positions/?{urllib.parse.urlencode(params)}"
        all_items: list[dict[str, Any]] = []
        seen_urls: set[str] = set()

        while url and url not in seen_urls:
            seen_urls.add(url)
            payload = self._get_json(url)
            items = payload.get("data") or []
            for item in items:
                item["_wallet"] = normalize_id(wallet)
            all_items.extend(items)
            url = (payload.get("links") or {}).get("next")

        return all_items

    def fetch_fungible_price(self, fungible_id: str) -> Decimal | None:
        """Получает актуальную spot-цену токена по его Zerion fungible_id."""
        if not fungible_id:
            return None
        url = f"{ZERION_API_BASE}/fungibles/{urllib.parse.quote(fungible_id)}?currency=usd"
        try:
            payload = self._get_json(url)
            price = (((payload.get("data") or {}).get("attributes") or {}).get("market_data") or {}).get("price")
            val = to_decimal(price)
            return val if val > ZERO else None
        except Exception as exc:
            print(f"  [Zerion API] Не удалось получить цену fungible {fungible_id}: {exc}", file=sys.stderr)
            return None

    def fetch_fungible_chart(self, fungible_id: str, period: str) -> list[list[float]]:
        """
        Загружает график цены токена (day | week | month | year) из Zerion API.
        Возвращает список точек [[unix_seconds, price], ...].
        """
        if not fungible_id:
            return []
        url = f"{ZERION_API_BASE}/fungibles/{urllib.parse.quote(fungible_id)}/charts/{period}?currency=usd"
        try:
            payload = self._get_json(url)
            attrs = (payload.get("data") or {}).get("attributes") or {}
            raw_points = attrs.get("points") or []
            points: list[list[float]] = []
            for pt in raw_points:
                if isinstance(pt, (list, tuple)) and len(pt) >= 2 and pt[0] is not None and pt[1] is not None:
                    p_val = float(pt[1])
                    if p_val > 0:
                        points.append([int(pt[0]), p_val])
            return points
        except Exception as exc:
            print(f"  [Zerion API] Не удалось получить график {period} для {fungible_id}: {exc}", file=sys.stderr)
            return []


def resolve_base_asset(
    symbol: str,
    contract_address: str,
    symbol_map: dict[str, str],
    contract_map: dict[str, str],
) -> str | None:
    if contract_address:
        mapped = contract_map.get(normalize_id(contract_address))
        if mapped:
            return mapped
    return symbol_map.get(symbol.upper())


def parse_raw_transactions(
    raw_txs: list[dict[str, Any]],
    symbol_map: dict[str, str],
    contract_map: dict[str, str],
) -> list[ParsedTx]:
    dedup: dict[tuple[str, str, str], ParsedTx] = {}

    for item in raw_txs:
        attrs = item.get("attributes") or {}
        if attrs.get("status") != "confirmed":
            continue

        tx_hash = normalize_id(attrs.get("hash") or item.get("id") or "")
        chain = (((item.get("relationships") or {}).get("chain") or {}).get("data") or {}).get("id", "unknown").lower()
        wallet = normalize_id(item.get("_wallet") or attrs.get("address") or "")
        mined_at_str = attrs.get("mined_at")
        if not tx_hash or not mined_at_str:
            continue

        key = (chain, tx_hash, wallet)
        if key in dedup:
            continue

        op_type = (attrs.get("operation_type") or "unknown").lower()
        app_meta = attrs.get("application_metadata") or {}
        app_name = str(app_meta.get("name") or "").strip() if isinstance(app_meta, dict) else ""
        sent_to = normalize_id(attrs.get("sent_to") or "")
        sent_from = normalize_id(attrs.get("sent_from") or "")

        fee_obj = attrs.get("fee") or {}
        # Учитываем комиссию за газ только если транзакцию отправил сам кошелек пользователя
        # (а не кипер GMX, релеер Relay/Across или горячий кошелек биржи).
        user_paid_gas = (not sent_from) or (not wallet) or (sent_from == wallet)
        fee_usd = to_decimal(fee_obj.get("value")) if user_paid_gas else ZERO
        fee_info = fee_obj.get("fungible_info") or {}
        fee_symbol = (fee_info.get("symbol") or "").upper() if user_paid_gas else ""
        fee_qty_obj = fee_obj.get("quantity") or {}
        fee_qty = to_decimal(fee_qty_obj.get("numeric", fee_qty_obj.get("float"))) if user_paid_gas else ZERO

        parsed_transfers: list[TransferItem] = []
        has_nft_in = False
        has_nft_out = False

        for tr in attrs.get("transfers") or []:
            direction = (tr.get("direction") or "").lower()
            finfo = tr.get("fungible_info")
            if not finfo:
                if tr.get("nft_info"):
                    if direction == "in":
                        has_nft_in = True
                    elif direction == "out":
                        has_nft_out = True
                continue
            symbol = (finfo.get("symbol") or "").strip()
            if not symbol:
                continue

            qty_obj = tr.get("quantity")
            if isinstance(qty_obj, dict):
                qty = to_decimal(qty_obj.get("numeric", qty_obj.get("float")))
            else:
                qty = to_decimal(qty_obj)
            if qty <= ZERO:
                continue

            contract_address = ""
            for impl in finfo.get("implementations") or []:
                if (impl.get("chain_id") or "").lower() == chain and impl.get("address"):
                    contract_address = normalize_id(str(impl["address"]))
                    break

            flags = finfo.get("flags") or {}
            # Если flags не передан (например, в упрощенных данных), считаем verified=True
            verified = bool(flags.get("verified", True)) if isinstance(flags, dict) else True

            price_raw = tr.get("price")
            price_usd = to_decimal(price_raw) if price_raw is not None else None
            value_raw = tr.get("value")
            if value_raw is not None:
                value_usd = to_decimal(value_raw)
            elif price_usd is not None:
                value_usd = qty * price_usd
            else:
                value_usd = ZERO

            base_asset = resolve_base_asset(symbol, contract_address, symbol_map, contract_map)
            # Отсеиваем фейковые спам-токены (address poisoning), маскирующиеся под BTC/ETH (например, фейковый cbBTC),
            # у которых verified=False и нет цены. DeFi-токены вроде GM или aToken оставляем.
            explicitly_whitelisted = contract_address and contract_address in contract_map
            if base_asset and not verified and value_raw is None and price_raw is None and not explicitly_whitelisted:
                continue
            parsed_transfers.append(
                TransferItem(
                    direction=direction,
                    symbol=symbol,
                    base_asset=base_asset,
                    quantity=qty,
                    value_usd=value_usd,
                    price_usd=price_usd,
                    sender=normalize_id(tr.get("sender") or ""),
                    recipient=normalize_id(tr.get("recipient") or ""),
                    contract_address=contract_address,
                    verified=verified,
                    fungible_id=str(finfo.get("id") or "").strip(),
                )
            )

        dedup[key] = ParsedTx(
            tx_hash=tx_hash,
            chain=chain,
            wallet=wallet,
            mined_at=parse_iso_dt(mined_at_str),
            operation_type=op_type,
            transfers=parsed_transfers,
            fee_usd=fee_usd,
            fee_symbol=fee_symbol,
            fee_qty=fee_qty,
            app_name=app_name,
            sent_to=sent_to,
            sent_from=sent_from,
            has_nft_in=has_nft_in,
            has_nft_out=has_nft_out,
        )

    return sorted(dedup.values(), key=lambda tx: (tx.mined_at, tx.chain, tx.tx_hash))


def is_supply_and_borrow_tx(tx: ParsedTx) -> bool:
    """
    Определяет транзакцию вида «внес BTC/ETH в залог + занял стейблы в одной tx»
    (например, Morpho bundler на Base/Arc), которую Zerion маркирует как op=trade.
    """
    if tx.operation_type != "trade":
        return False
    if tx.app_name.lower() in KNOWN_PURE_DEX_APPS:
        return False

    tracked_out = [t for t in tx.transfers if t.base_asset and t.direction == "out"]
    tracked_in = [t for t in tx.transfers if t.base_asset and t.direction == "in"]
    other_in = [t for t in tx.transfers if not t.base_asset and t.direction == "in"]
    other_out = [t for t in tx.transfers if not t.base_asset and t.direction == "out"]

    if not tracked_out or tracked_in or not other_in or other_out:
        return False

    out_usd = sum((t.value_usd for t in tracked_out), ZERO)
    in_usd = sum((t.value_usd for t in other_in), ZERO)
    if out_usd < Decimal("50") or in_usd <= ZERO:
        return False

    # В реальном DEX-свопе in_usd / out_usd близко к 1.0; при залоге+займе это LTV (обычно 10%-82%)
    ltv = in_usd / out_usd
    return Decimal("0.10") <= ltv <= Decimal("0.82")


def is_repay_and_withdraw_tx(tx: ParsedTx) -> bool:
    """
    Зеркальная операция: «погасил долг в стейблах + вывел свой залог BTC/ETH в одной tx»
    (например, Morpho bundler), которую Zerion маркирует как op=trade.
    """
    if tx.operation_type != "trade":
        return False
    if tx.app_name.lower() in KNOWN_PURE_DEX_APPS:
        return False

    tracked_in = [t for t in tx.transfers if t.base_asset and t.direction == "in"]
    tracked_out = [t for t in tx.transfers if t.base_asset and t.direction == "out"]
    other_out = [t for t in tx.transfers if not t.base_asset and t.direction == "out"]
    other_in = [t for t in tx.transfers if not t.base_asset and t.direction == "in"]

    if not tracked_in or tracked_out or not other_out or other_in:
        return False

    in_usd = sum((t.value_usd for t in tracked_in), ZERO)
    out_usd = sum((t.value_usd for t in other_out), ZERO)
    if in_usd < Decimal("50") or out_usd <= ZERO:
        return False

    # Ни на одном DEX нельзя купить BTC/ETH с дисконтом >18%: это погашение займа и возврат залога
    ratio = out_usd / in_usd
    return Decimal("0.05") <= ratio <= Decimal("0.82")


def tx_matched_contract_label(tx: ParsedTx, contract_labels: dict[str, str]) -> str | None:
    if tx.sent_to and tx.sent_to in contract_labels:
        return contract_labels[tx.sent_to]
    if tx.sent_from and tx.sent_from in contract_labels:
        return contract_labels[tx.sent_from]
    for t in tx.transfers:
        if t.recipient and t.recipient in contract_labels:
            return contract_labels[t.recipient]
        if t.sender and t.sender in contract_labels:
            return contract_labels[t.sender]
    return None


def tx_touches_any_address(tx: ParsedTx, addresses: set[str]) -> bool:
    if tx.sent_to in addresses or tx.sent_from in addresses:
        return True
    return any(t.recipient in addresses or t.sender in addresses for t in tx.transfers)


def detect_cross_chain_bridges(
    txs: list[ParsedTx],
    max_window_minutes: int = 120,
    min_ratio: Decimal = Decimal("0.95"),
    max_ratio: Decimal = Decimal("1.005"),
    canonical_bridge_max_days: int = DEFAULT_CANONICAL_BRIDGE_MAX_DAYS,
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """
    Находит пары send/execute/burn (сеть A) -> receive/mint (сеть B) для одного базового актива
    и помечает их как бридж. Поддерживает и канонические выводы L2 -> Ethereum (7+ дней).
    """
    candidates_send: list[tuple[int, ParsedTx, str, Decimal]] = []
    candidates_recv: list[tuple[int, ParsedTx, str, Decimal]] = []

    for idx, tx in enumerate(txs):
        if tx.operation_type not in {"send", "receive", "bridge", "execute", "mint", "burn"}:
            continue
        if tx.has_nft_in or tx.has_nft_out:
            continue
        if tx.app_name.lower() in KNOWN_LENDING_APPS or tx_matched_contract_label(tx, KNOWN_LENDING_CONTRACTS):
            continue

        tracked_in = [t for t in tx.transfers if t.base_asset and t.direction == "in"]
        tracked_out = [t for t in tx.transfers if t.base_asset and t.direction == "out"]

        if tracked_out and not tracked_in:
            bases = {t.base_asset for t in tracked_out}
            if len(bases) == 1:
                base = next(iter(bases))
                assert base is not None
                qty = sum((t.quantity for t in tracked_out), ZERO)
                candidates_send.append((idx, tx, base, qty))
        elif tracked_in and not tracked_out:
            bases = {t.base_asset for t in tracked_in}
            if len(bases) == 1:
                base = next(iter(bases))
                assert base is not None
                qty = sum((t.quantity for t in tracked_in), ZERO)
                candidates_recv.append((idx, tx, base, qty))

    bridge_info: dict[tuple[str, str, str], dict[str, Any]] = {}
    used_recvs: set[int] = set()

    for s_idx, s_tx, s_base, s_qty in candidates_send:
        if s_qty <= ZERO:
            continue
        best_match: tuple[tuple[Decimal, float], int, ParsedTx, Decimal] | None = None
        for r_idx, r_tx, r_base, r_qty in candidates_recv:
            if r_idx in used_recvs:
                continue
            if r_base != s_base or r_tx.chain == s_tx.chain:
                continue

            delta_s = (r_tx.mined_at - s_tx.mined_at).total_seconds()
            is_canonical_l2_exit = (
                s_tx.chain != "ethereum"
                and r_tx.chain == "ethereum"
                and (
                    s_tx.operation_type == "burn"
                    or s_tx.sent_to in KNOWN_CANONICAL_L2_BRIDGE_CONTRACTS
                )
            )
            canonical_window_days = max(8, canonical_bridge_max_days)
            max_s = (canonical_window_days * 24 * 3600) if is_canonical_l2_exit else (max_window_minutes * 60)
            if delta_s < -60 or delta_s > max_s:
                continue

            ratio = r_qty / s_qty
            lo = Decimal("0.99") if is_canonical_l2_exit else min_ratio
            if not (lo <= ratio <= max_ratio):
                continue

            score = (abs(Decimal("1") - ratio), abs(delta_s))
            if best_match is None or score < best_match[0]:
                best_match = (score, r_idx, r_tx, r_qty)

        if best_match is not None:
            _, r_idx, r_tx, r_qty = best_match
            used_recvs.add(r_idx)
            s_key = (s_tx.chain, s_tx.tx_hash, s_tx.wallet)
            r_key = (r_tx.chain, r_tx.tx_hash, r_tx.wallet)
            bridge_info[s_key] = {
                "role": "bridge_out",
                "base_asset": s_base,
                "paired_tx": r_tx.tx_hash,
                "paired_chain": r_tx.chain,
                "slippage_qty": r_qty - s_qty,
            }
            bridge_info[r_key] = {
                "role": "bridge_in",
                "base_asset": s_base,
                "paired_tx": s_tx.tx_hash,
                "paired_chain": s_tx.chain,
                "slippage_qty": r_qty - s_qty,
                "send_fee_usd": s_tx.fee_usd,
            }

    return bridge_info


def _canonical_stable_family(symbol: str) -> str:
    u = symbol.strip().upper()
    if u in {"USDT", "USDT0"}:
        return "USDT"
    if u in {"USDC", "USDBC", "AXLUSDC"}:
        return "USDC"
    return u


def detect_pending_canonical_bridges(
    txs: list[ParsedTx],
    already_paired: set[tuple[str, str, str]],
    overrides: dict[str, Any] | None = None,
    ref_dt: datetime | None = None,
    max_age_days: int = DEFAULT_CANONICAL_BRIDGE_MAX_DAYS,
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """
    Находит незавершённые выводы через канонические L2 -> Ethereum мосты (OP Stack, Arbitrum),
    которые были отправлены на L2, но ещё не получили парную транзакцию receive/mint на Ethereum.
    Защищено окном max_age_days (чтобы очень старые выводы на сторонние адреса не висели «в пути» вечно).
    """
    if max_age_days <= 0:
        return {}

    overrides = overrides or {}
    tx_overrides: dict[str, dict[str, Any]] = {
        normalize_id(k): v for k, v in (overrides.get("tx_overrides") or {}).items()
    }
    canonical_contracts = dict(KNOWN_CANONICAL_L2_BRIDGE_CONTRACTS)
    for addr, label in (overrides.get("canonical_bridge_contracts") or {}).items():
        canonical_contracts[normalize_id(addr)] = str(label or "L2 Bridge")

    effective_ref_dt = ref_dt or max((tx.mined_at for tx in txs), default=None)
    if effective_ref_dt is None:
        return {}
    max_age_s = max_age_days * 24 * 3600

    # Индекс входящих стейблов на Ethereum для проверки, что стейбл-вывод из L2 ещё не был заклеймлен
    l1_stable_receives: list[tuple[int, ParsedTx, str, Decimal]] = []
    for idx, tx in enumerate(txs):
        if tx.chain != "ethereum" or tx.operation_type not in {"receive", "mint"}:
            continue
        for t in tx.transfers:
            if t.direction == "in" and t.base_asset is None and t.symbol.upper() in STABLECOIN_SYMBOLS:
                l1_stable_receives.append((idx, tx, _canonical_stable_family(t.symbol), t.quantity))
    used_l1_stable_recvs: set[int] = set()

    pending_map: dict[tuple[str, str, str], dict[str, Any]] = {}

    for tx in txs:
        tx_key = (tx.chain, tx.tx_hash, tx.wallet)
        if tx_key in already_paired:
            continue
        if tx.chain in {"ethereum", "solana"}:
            continue
        if tx.has_nft_in or tx.has_nft_out:
            continue
        if tx.app_name.lower() in KNOWN_LENDING_APPS or tx_matched_contract_label(tx, KNOWN_LENDING_CONTRACTS):
            continue

        override = tx_overrides.get(tx.tx_hash)
        ov_action = (override.get("action") or "").lower() if override else ""
        if ov_action in {"ignore", "buy", "sell", "send", "bridge"}:
            continue

        is_manual_pending = ov_action == "bridge_pending"
        bridge_name = canonical_contracts.get(tx.sent_to)
        if not bridge_name:
            for t in tx.transfers:
                if t.direction == "out" and t.recipient in canonical_contracts:
                    bridge_name = canonical_contracts[t.recipient]
                    break
        if not bridge_name and not is_manual_pending:
            continue
        if not is_manual_pending and tx.operation_type not in {"burn", "send", "execute", "bridge"}:
            continue

        age_s = (effective_ref_dt - tx.mined_at).total_seconds()
        if not is_manual_pending and (age_s < -300 or age_s > max_age_s):
            continue

        has_in = any(t.direction == "in" for t in tx.transfers)
        if has_in:
            continue

        out_items: list[dict[str, Any]] = []
        for t in tx.transfers:
            if t.direction != "out" or t.quantity <= ZERO:
                continue
            if t.base_asset is not None:
                out_items.append(
                    {
                        "base_asset": t.base_asset,
                        "symbol": t.symbol,
                        "quantity": t.quantity,
                        "value_usd": t.value_usd,
                        "is_stable": False,
                    }
                )
            elif t.symbol.upper() in STABLECOIN_SYMBOLS:
                # Проверяем, не был ли этот стейбл уже получен на Ethereum
                fam = _canonical_stable_family(t.symbol)
                claimed_idx: int | None = None
                for r_idx, r_tx, r_fam, r_qty in l1_stable_receives:
                    if r_idx in used_l1_stable_recvs or r_fam != fam:
                        continue
                    dt_s = (r_tx.mined_at - tx.mined_at).total_seconds()
                    if dt_s < -60 or dt_s > max_age_s:
                        continue
                    ratio = r_qty / t.quantity
                    if Decimal("0.99") <= ratio <= Decimal("1.005"):
                        claimed_idx = r_idx
                        break
                if claimed_idx is not None:
                    used_l1_stable_recvs.add(claimed_idx)
                    continue
                out_items.append(
                    {
                        "base_asset": None,
                        "symbol": t.symbol,
                        "quantity": t.quantity,
                        "value_usd": t.value_usd if t.value_usd > ZERO else t.quantity,
                        "is_stable": True,
                    }
                )

        if not out_items:
            continue

        pending_map[tx_key] = {
            "role": "bridge_pending",
            "bridge_name": bridge_name or (override.get("note") if override else None) or "L2 Bridge",
            "chain": tx.chain,
            "target_chain": "ethereum",
            "tx_hash": tx.tx_hash,
            "mined_at": tx.mined_at,
            "items": out_items,
        }

    return pending_map


def collect_pending_canonical_bridges(
    txs: list[ParsedTx],
    overrides: dict[str, Any] | None = None,
    bridge_window_minutes: int = 120,
    ref_dt: datetime | None = None,
    canonical_bridge_max_days: int = DEFAULT_CANONICAL_BRIDGE_MAX_DAYS,
) -> list[dict[str, Any]]:
    """
    Возвращает плоский список незавершённых позиций в канонических L2 -> Ethereum мостах
    для добавления в live_qty / live_breakdown / Gross Assets / NAV.
    """
    bridge_map = detect_cross_chain_bridges(
        txs,
        max_window_minutes=bridge_window_minutes,
        canonical_bridge_max_days=canonical_bridge_max_days,
    )
    pending_map = detect_pending_canonical_bridges(
        txs=txs,
        already_paired=set(bridge_map.keys()),
        overrides=overrides,
        ref_dt=ref_dt,
        max_age_days=canonical_bridge_max_days,
    )
    flat: list[dict[str, Any]] = []
    for info in pending_map.values():
        for item in info["items"]:
            flat.append(
                {
                    "tx_hash": info["tx_hash"],
                    "chain": info["chain"],
                    "target_chain": info["target_chain"],
                    "bridge_name": info["bridge_name"],
                    "mined_at": info["mined_at"],
                    "base_asset": item["base_asset"],
                    "symbol": item["symbol"],
                    "quantity": item["quantity"],
                    "value_usd": item["value_usd"],
                    "is_stable": item["is_stable"],
                }
            )
    return flat


def detect_cross_chain_swaps(
    txs: list[ParsedTx],
    already_paired: set[tuple[str, str, str]],
    discovered_lending_contracts: set[str],
    default_window_seconds: int = 300,
    router_window_seconds: int = 3600,
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """
    Находит кросс-чейн свопы (Relay, LI.FI, Squid, Across, Socket и др.), где:
    - CROSS_CHAIN_BUY:  out non-tracked (например, USDT0 на Arbitrum) -> in BTC/ETH (например, cirBTC на Arc)
    - CROSS_CHAIN_SELL: out BTC/ETH (например, cbBTC на Ethereum)     -> in non-tracked (например, USDC на Base)
    """
    def is_cross_chain_router(tx: ParsedTx) -> bool:
        return (
            tx.app_name.lower() in KNOWN_CROSS_CHAIN_APPS
            or tx.sent_to in KNOWN_CROSS_CHAIN_CONTRACTS
        )

    def is_lending_tx(tx: ParsedTx) -> bool:
        return (
            tx.app_name.lower() in KNOWN_LENDING_APPS
            or tx_matched_contract_label(tx, KNOWN_LENDING_CONTRACTS) is not None
            or tx_touches_any_address(tx, discovered_lending_contracts)
        )

    # Кандидаты для BUY: (out non-tracked) -> (in tracked)
    buy_outs: list[tuple[int, ParsedTx, Decimal, str]] = []
    buy_ins: list[tuple[int, ParsedTx, str, Decimal, Decimal]] = []

    # Кандидаты для SELL: (out tracked) -> (in non-tracked)
    sell_outs: list[tuple[int, ParsedTx, str, Decimal, Decimal]] = []
    sell_ins: list[tuple[int, ParsedTx, Decimal, str]] = []

    for idx, tx in enumerate(txs):
        key = (tx.chain, tx.tx_hash, tx.wallet)
        if key in already_paired or is_lending_tx(tx) or tx.has_nft_in or tx.has_nft_out:
            continue

        tracked_in = [t for t in tx.transfers if t.base_asset and t.direction == "in"]
        tracked_out = [t for t in tx.transfers if t.base_asset and t.direction == "out"]
        other_in = [t for t in tx.transfers if not t.base_asset and t.direction == "in"]
        other_out = [t for t in tx.transfers if not t.base_asset and t.direction == "out"]

        if tx.operation_type in {"send", "execute", "burn"}:
            if not tracked_in and not tracked_out and other_out and not other_in:
                out_usd = sum((t.value_usd for t in other_out), ZERO)
                if out_usd >= Decimal("5"):
                    syms = ",".join(sorted({t.symbol for t in other_out}))
                    buy_outs.append((idx, tx, out_usd, syms))
            elif tracked_out and not tracked_in and not other_in:
                bases = {t.base_asset for t in tracked_out}
                if len(bases) == 1:
                    base = next(iter(bases))
                    assert base is not None
                    out_qty = sum((t.quantity for t in tracked_out), ZERO)
                    out_usd = sum((t.value_usd for t in tracked_out), ZERO)
                    if out_usd >= Decimal("5"):
                        sell_outs.append((idx, tx, base, out_qty, out_usd))

        elif tx.operation_type in {"receive", "mint"}:
            if tracked_in and not tracked_out:
                bases = {t.base_asset for t in tracked_in}
                if len(bases) == 1:
                    base = next(iter(bases))
                    assert base is not None
                    in_qty = sum((t.quantity for t in tracked_in), ZERO)
                    in_usd = sum((t.value_usd for t in tracked_in), ZERO)
                    if in_usd >= Decimal("5"):
                        buy_ins.append((idx, tx, base, in_qty, in_usd))
            elif not tracked_in and not tracked_out and other_in and not other_out:
                in_usd = sum((t.value_usd for t in other_in), ZERO)
                if in_usd >= Decimal("5"):
                    syms = ",".join(sorted({t.symbol for t in other_in}))
                    sell_ins.append((idx, tx, in_usd, syms))

    swap_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    used_buy_outs: set[int] = set()
    used_sell_ins: set[int] = set()

    # 1. Склеиваем CROSS_CHAIN_BUY: для каждого incoming BTC/ETH ищем ближайший по времени outgoing stable/token
    for r_idx, r_tx, r_base, r_qty, r_usd in buy_ins:
        best: tuple[tuple[float, Decimal], int, ParsedTx, Decimal, str] | None = None
        for s_idx, s_tx, s_usd, s_syms in buy_outs:
            if s_idx in used_buy_outs or s_tx.chain == r_tx.chain:
                continue
            dt_s = (r_tx.mined_at - s_tx.mined_at).total_seconds()
            known_router = is_cross_chain_router(s_tx) or is_cross_chain_router(r_tx)
            max_s = router_window_seconds if known_router else default_window_seconds
            if dt_s < -60 or dt_s > max_s:
                continue
            ratio = r_usd / s_usd
            lo = Decimal("0.80") if known_router else Decimal("0.88")
            hi = Decimal("1.20") if known_router else Decimal("1.12")
            if not (lo <= ratio <= hi):
                continue
            score = (abs(dt_s), abs(Decimal("1") - ratio))
            if best is None or score < best[0]:
                best = (score, s_idx, s_tx, s_usd, s_syms)

        if best is not None:
            _, s_idx, s_tx, s_usd, s_syms = best
            used_buy_outs.add(s_idx)
            s_key = (s_tx.chain, s_tx.tx_hash, s_tx.wallet)
            r_key = (r_tx.chain, r_tx.tx_hash, r_tx.wallet)
            router_label = r_tx.app_name or s_tx.app_name or "cross-chain"
            swap_map[s_key] = {"role": "cross_swap_leg_skip"}
            swap_map[r_key] = {
                "role": "cross_chain_buy",
                "base_asset": r_base,
                "spent_usd": s_usd,
                "spent_symbols": s_syms,
                "send_fee_usd": s_tx.fee_usd,
                "paired_chain": s_tx.chain,
                "paired_tx": s_tx.tx_hash,
                "router": router_label,
            }

    # 2. Склеиваем CROSS_CHAIN_SELL: для каждого outgoing BTC/ETH ищем ближайший по времени incoming stable/token
    for s_idx, s_tx, s_base, s_qty, s_usd in sell_outs:
        best_s: tuple[tuple[float, Decimal], int, ParsedTx, Decimal, str] | None = None
        for r_idx, r_tx, r_usd, r_syms in sell_ins:
            if r_idx in used_sell_ins or r_tx.chain == s_tx.chain:
                continue
            dt_s = (r_tx.mined_at - s_tx.mined_at).total_seconds()
            known_router = is_cross_chain_router(s_tx) or is_cross_chain_router(r_tx)
            max_s = router_window_seconds if known_router else default_window_seconds
            if dt_s < -60 or dt_s > max_s:
                continue
            ratio = r_usd / s_usd
            lo = Decimal("0.80") if known_router else Decimal("0.88")
            hi = Decimal("1.20") if known_router else Decimal("1.12")
            if not (lo <= ratio <= hi):
                continue
            score = (abs(dt_s), abs(Decimal("1") - ratio))
            if best_s is None or score < best_s[0]:
                best_s = (score, r_idx, r_tx, r_usd, r_syms)

        if best_s is not None:
            _, r_idx, r_tx, r_usd, r_syms = best_s
            used_sell_ins.add(r_idx)
            s_key = (s_tx.chain, s_tx.tx_hash, s_tx.wallet)
            r_key = (r_tx.chain, r_tx.tx_hash, r_tx.wallet)
            router_label = s_tx.app_name or r_tx.app_name or "cross-chain"
            swap_map[r_key] = {"role": "cross_swap_leg_skip"}
            swap_map[s_key] = {
                "role": "cross_chain_sell",
                "base_asset": s_base,
                "proceeds_usd": r_usd,
                "recv_symbols": r_syms,
                "recv_fee_usd": r_tx.fee_usd,
                "paired_chain": r_tx.chain,
                "paired_tx": r_tx.tx_hash,
                "router": router_label,
            }

    return swap_map


def is_excluded_auto_symbol(symbol: str) -> bool:
    """
    Токены, которые НЕ должны автоматически становиться отдельными активами портфеля
    (стейблкоины, долговые токены, aToken-квитанции Aave, GMX GM, Pendle PT/YT).
    """
    s = (symbol or "").strip()
    if not s:
        return True
    u = s.upper()
    if u in STABLECOIN_SYMBOLS:
        return True
    if is_gm_token(s):
        return True
    if debt_token_stable_symbol(s) is not None or "DEBT" in u:
        return True
    if aave_atoken_base_asset(s) is not None or ATOKEN_GENERIC_RE.match(s):
        return True
    if u.startswith(EXCLUDED_AUTO_PREFIXES):
        return True
    return False


def discover_auto_symbols(
    raw_positions: list[dict[str, Any]],
    raw_txs: list[dict[str, Any]],
    symbol_map: dict[str, str],
    min_discovery_usd: Decimal = Decimal("10"),
) -> dict[str, str]:
    """
    Автоматически расширяет symbol_map верифицированными не-стейблкоин токенами,
    которые присутствуют в текущих позициях (или в известных неиндексируемых лендингах),
    чтобы скрипт работал для любого портфеля без ручного редактирования списка токенов.
    """
    expanded = dict(symbol_map)

    for item in raw_positions:
        attrs = item.get("attributes") or {}
        pos_type = (attrs.get("position_type") or "wallet").lower()
        if pos_type == "loan":
            continue
        finfo = attrs.get("fungible_info") or {}
        symbol = (finfo.get("symbol") or "").strip()
        if not symbol:
            continue
        u = symbol.upper()
        if u in expanded or is_excluded_auto_symbol(symbol):
            continue
        flags = finfo.get("flags") or {}
        verified = bool(flags.get("verified", True)) if isinstance(flags, dict) else True
        val = to_decimal(attrs.get("value"))
        if not verified and val <= ZERO:
            continue
        if val >= min_discovery_usd:
            expanded[u] = u

    # Также проверяем активы, внесенные в известные неиндексируемые лендинги (например, Solana Jupiter/Kamino Lend)
    for item in raw_txs:
        attrs = item.get("attributes") or {}
        if attrs.get("status") != "confirmed":
            continue
        for tr in attrs.get("transfers") or []:
            rec = normalize_id(tr.get("recipient") or "")
            snd = normalize_id(tr.get("sender") or "")
            if rec not in KNOWN_LENDING_CONTRACTS and snd not in KNOWN_LENDING_CONTRACTS:
                continue
            finfo = tr.get("fungible_info") or {}
            symbol = (finfo.get("symbol") or "").strip()
            if not symbol:
                continue
            u = symbol.upper()
            if u in expanded or is_excluded_auto_symbol(symbol):
                continue
            val = to_decimal(tr.get("value"))
            if val >= min_discovery_usd:
                expanded[u] = u

    return expanded


def is_gm_token(symbol: str) -> bool:
    u = symbol.strip().upper()
    return u == "GM" or u.startswith("GM:")


def detect_gmx_orders(
    txs: list[ParsedTx],
    already_paired: set[tuple[str, str, str]],
    max_window_seconds: int = 120,
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """
    Склеивает двухшаговые ордера GMX V2 (user submit tx -> keeper execution tx на той же сети):
    1. GMX_REDEEM:  send (out GM + execution fee ETH) -> receive (in WBTC/WETH/ETH + USDC + refund ETH)
    2. GMX_DEPOSIT: send (out USDC + execution fee ETH) -> receive (in GM + refund ETH)
    """
    keeper_fee_limit = Decimal("0.01")

    # Кандидаты на redeem: send с out GM -> receive с in BTC/ETH
    redeem_sends: list[tuple[int, ParsedTx, Decimal, Decimal, Decimal]] = []
    redeem_recvs: list[tuple[int, ParsedTx]] = []

    # Кандидаты на deposit: send с out non-tracked + tiny ETH -> receive с in GM
    deposit_sends: list[tuple[int, ParsedTx, Decimal, Decimal]] = []
    deposit_recvs: list[tuple[int, ParsedTx, Decimal, Decimal]] = []

    for idx, tx in enumerate(txs):
        key = (tx.chain, tx.tx_hash, tx.wallet)
        if key in already_paired:
            continue

        gm_out = [t for t in tx.transfers if t.direction == "out" and is_gm_token(t.symbol)]
        gm_in = [t for t in tx.transfers if t.direction == "in" and is_gm_token(t.symbol)]
        eth_out = [t for t in tx.transfers if t.direction == "out" and t.symbol.upper() == "ETH"]
        eth_in = [t for t in tx.transfers if t.direction == "in" and t.symbol.upper() == "ETH"]
        tracked_in = [t for t in tx.transfers if t.direction == "in" and t.base_asset is not None]
        tracked_out = [t for t in tx.transfers if t.direction == "out" and t.base_asset is not None]
        other_out = [t for t in tx.transfers if t.direction == "out" and t.base_asset is None and not is_gm_token(t.symbol)]

        if tx.operation_type == "send":
            eth_fee_q = sum((t.quantity for t in eth_out), ZERO)
            eth_fee_usd = sum((t.value_usd for t in eth_out), ZERO)
            if gm_out and not gm_in:
                gm_q = sum((t.quantity for t in gm_out), ZERO)
                redeem_sends.append((idx, tx, gm_q, eth_fee_q, eth_fee_usd))
            elif (
                other_out
                and not gm_out
                and not gm_in
                and eth_out
                and eth_fee_q <= keeper_fee_limit
                and len(tracked_out) == len(eth_out)
            ):
                deposit_sends.append((idx, tx, eth_fee_q, eth_fee_usd))

        elif tx.operation_type == "receive":
            if gm_in and not gm_out:
                refund_q = sum((t.quantity for t in eth_in), ZERO)
                refund_usd = sum((t.value_usd for t in eth_in), ZERO)
                deposit_recvs.append((idx, tx, refund_q, refund_usd))
            elif not gm_in and not gm_out and tracked_in:
                redeem_recvs.append((idx, tx))

    gmx_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    used_redeem_recvs: set[int] = set()
    used_deposit_sends: set[int] = set()

    # 1. Склеиваем GMX_REDEEM (продажа GM -> получение WBTC/WETH/ETH + USDC)
    for s_idx, s_tx, gm_q, fee_eth_q, fee_eth_usd in redeem_sends:
        best_r: tuple[float, int, ParsedTx] | None = None
        for r_idx, r_tx in redeem_recvs:
            if r_idx in used_redeem_recvs or r_tx.chain != s_tx.chain:
                continue
            dt_s = (r_tx.mined_at - s_tx.mined_at).total_seconds()
            if not (0 <= dt_s <= max_window_seconds):
                continue
            if best_r is None or dt_s < best_r[0]:
                best_r = (dt_s, r_idx, r_tx)

        if best_r is not None:
            _, r_idx, r_tx = best_r
            used_redeem_recvs.add(r_idx)
            s_key = (s_tx.chain, s_tx.tx_hash, s_tx.wallet)
            r_key = (r_tx.chain, r_tx.tx_hash, r_tx.wallet)
            gmx_map[s_key] = {"role": "gmx_leg_skip"}
            gmx_map[r_key] = {
                "role": "gmx_redeem",
                "gm_qty": gm_q,
                "order_tx": s_tx.tx_hash,
                "order_fee_usd": s_tx.fee_usd,
                "keeper_eth_sent": fee_eth_q,
                "keeper_eth_sent_usd": fee_eth_usd,
            }

    # 2. Склеиваем GMX_DEPOSIT (покупка GM за USDC: игнорируем dust keeper fee/refund ETH)
    for r_idx, r_tx, refund_q, refund_usd in deposit_recvs:
        best_s: tuple[float, int, ParsedTx, Decimal, Decimal] | None = None
        for s_idx, s_tx, fee_eth_q, fee_eth_usd in deposit_sends:
            if s_idx in used_deposit_sends or s_tx.chain != r_tx.chain:
                continue
            dt_s = (r_tx.mined_at - s_tx.mined_at).total_seconds()
            if not (0 <= dt_s <= max_window_seconds):
                continue
            if refund_q > fee_eth_q * Decimal("1.05") and fee_eth_q > ZERO:
                continue
            if best_s is None or dt_s < best_s[0]:
                best_s = (dt_s, s_idx, s_tx, fee_eth_q, fee_eth_usd)

        if best_s is not None:
            _, s_idx, s_tx, fee_eth_q, _ = best_s
            used_deposit_sends.add(s_idx)
            s_key = (s_tx.chain, s_tx.tx_hash, s_tx.wallet)
            r_key = (r_tx.chain, r_tx.tx_hash, r_tx.wallet)
            gmx_map[s_key] = {"role": "gmx_leg_skip"}
            gmx_map[r_key] = {
                "role": "gmx_deposit_skip",
                "net_keeper_eth": max(ZERO, fee_eth_q - refund_q),
            }

    return gmx_map


def calculate_portfolio(
    txs: list[ParsedTx],
    user_wallets: set[str],
    overrides: dict[str, Any],
    include_gas: bool = True,
    bridge_window_minutes: int = 120,
    yield_at_market: bool = False,
    ref_dt: datetime | None = None,
    canonical_bridge_max_days: int = DEFAULT_CANONICAL_BRIDGE_MAX_DAYS,
) -> tuple[dict[str, AssetState], list[LedgerRow], dict[str, Decimal], set[str]]:
    states: dict[str, AssetState] = {}
    ledger: list[LedgerRow] = []
    gas_spent_native: dict[str, Decimal] = {}
    lp_deposited_qty: dict[str, Decimal] = {}
    lending_deposited_qty: dict[tuple[str, str], Decimal] = {}

    def get_state(base: str) -> AssetState:
        return states.setdefault(base, AssetState(asset=base))

    tx_overrides: dict[str, dict[str, Any]] = {
        normalize_id(k): v for k, v in (overrides.get("tx_overrides") or {}).items()
    }

    # Автоматически определяем лендинг-контракты (например, Morpho bundler на Arc/Base)
    # из транзакций вида «залог BTC/ETH + займ USDC»
    discovered_lending_contracts: set[str] = {
        normalize_id(addr) for addr in (overrides.get("lending_contracts") or [])
    }
    supply_borrow_keys: set[tuple[str, str, str]] = set()
    repay_withdraw_keys: set[tuple[str, str, str]] = set()
    for tx in txs:
        if is_supply_and_borrow_tx(tx):
            supply_borrow_keys.add((tx.chain, tx.tx_hash, tx.wallet))
            if tx.sent_to:
                discovered_lending_contracts.add(tx.sent_to)
        elif is_repay_and_withdraw_tx(tx):
            repay_withdraw_keys.add((tx.chain, tx.tx_hash, tx.wallet))
            if tx.sent_to:
                discovered_lending_contracts.add(tx.sent_to)

    bridge_map = detect_cross_chain_bridges(
        txs,
        max_window_minutes=bridge_window_minutes,
        canonical_bridge_max_days=canonical_bridge_max_days,
    )
    pending_bridge_map = detect_pending_canonical_bridges(
        txs=txs,
        already_paired=set(bridge_map.keys()) | supply_borrow_keys | repay_withdraw_keys,
        overrides=overrides,
        ref_dt=ref_dt,
        max_age_days=canonical_bridge_max_days,
    )
    cross_swap_map = detect_cross_chain_swaps(
        txs=txs,
        already_paired=set(bridge_map.keys()) | set(pending_bridge_map.keys()) | supply_borrow_keys | repay_withdraw_keys,
        discovered_lending_contracts=discovered_lending_contracts,
    )
    gmx_map = detect_gmx_orders(
        txs=txs,
        already_paired=(
            set(bridge_map.keys())
            | set(pending_bridge_map.keys())
            | set(cross_swap_map.keys())
            | supply_borrow_keys
            | repay_withdraw_keys
        ),
    )

    def apply_wrapper_delta(state: AssetState, chain: str, symbol: str, delta: Decimal) -> None:
        key = (chain, symbol)
        state.wrapper_balances[key] = state.wrapper_balances.get(key, ZERO) + delta

    def record_buy(
        tx: ParsedTx,
        base: str,
        qty: Decimal,
        usd_cost: Decimal,
        gas_usd: Decimal,
        symbols: str,
        action: str,
        note: str = "",
    ) -> None:
        st = states.setdefault(base, AssetState(asset=base))
        total_spend = usd_cost + (gas_usd if include_gas else ZERO)
        st.quantity += qty
        st.total_cost_usd += total_spend
        st.total_bought_qty += qty
        st.total_bought_usd += total_spend
        if include_gas:
            st.total_gas_usd += gas_usd
        unit_price = (total_spend / qty) if qty > ZERO else ZERO
        ledger.append(
            LedgerRow(
                timestamp=tx.mined_at.isoformat(),
                chain=tx.chain,
                tx_hash=tx.tx_hash,
                operation_type=tx.operation_type,
                action=action,
                base_asset=base,
                symbols=symbols,
                qty_delta=qty,
                usd_amount=total_spend,
                gas_usd=gas_usd if include_gas else ZERO,
                effective_unit_price=unit_price,
                running_qty=st.quantity,
                running_cost_usd=st.total_cost_usd,
                running_avg_price=st.avg_price,
                note=note,
            )
        )

    def record_sell(
        tx: ParsedTx,
        base: str,
        qty: Decimal,
        proceeds_usd: Decimal,
        gas_usd: Decimal,
        symbols: str,
        action: str,
        realize_pnl: bool = True,
        note: str = "",
    ) -> None:
        st = states.setdefault(base, AssetState(asset=base))
        avg_before = st.avg_price
        disposed_qty = min(qty, st.quantity) if st.quantity > ZERO else ZERO
        cost_removed = disposed_qty * avg_before

        if realize_pnl:
            net_proceeds = max(ZERO, proceeds_usd - (gas_usd if include_gas else ZERO))
            st.realized_pnl_usd += net_proceeds - cost_removed
            st.total_sold_qty += qty
            st.total_sold_usd += net_proceeds
            if include_gas:
                st.total_gas_usd += gas_usd

        st.quantity = max(ZERO, st.quantity - qty)
        st.total_cost_usd = max(ZERO, st.total_cost_usd - cost_removed)
        if st.quantity == ZERO:
            st.total_cost_usd = ZERO

        unit_price = (proceeds_usd / qty) if qty > ZERO else avg_before
        ledger.append(
            LedgerRow(
                timestamp=tx.mined_at.isoformat(),
                chain=tx.chain,
                tx_hash=tx.tx_hash,
                operation_type=tx.operation_type,
                action=action,
                base_asset=base,
                symbols=symbols,
                qty_delta=-qty,
                usd_amount=proceeds_usd,
                gas_usd=gas_usd if (include_gas and realize_pnl) else ZERO,
                effective_unit_price=unit_price,
                running_qty=st.quantity,
                running_cost_usd=st.total_cost_usd,
                running_avg_price=st.avg_price,
                note=note,
            )
        )

    def record_neutral(
        tx: ParsedTx,
        base: str,
        qty_delta: Decimal,
        gas_usd: Decimal,
        symbols: str,
        action: str,
        note: str = "",
    ) -> None:
        st = states.setdefault(base, AssetState(asset=base))
        st.quantity = max(ZERO, st.quantity + qty_delta)
        st.bridge_and_wrap_slippage_qty += qty_delta
        if include_gas and gas_usd > ZERO:
            st.total_cost_usd += gas_usd
            st.total_gas_usd += gas_usd
        ledger.append(
            LedgerRow(
                timestamp=tx.mined_at.isoformat(),
                chain=tx.chain,
                tx_hash=tx.tx_hash,
                operation_type=tx.operation_type,
                action=action,
                base_asset=base,
                symbols=symbols,
                qty_delta=qty_delta,
                usd_amount=ZERO,
                gas_usd=gas_usd if include_gas else ZERO,
                effective_unit_price=ZERO,
                running_qty=st.quantity,
                running_cost_usd=st.total_cost_usd,
                running_avg_price=st.avg_price,
                note=note,
            )
        )

    def record_defi_collateral(
        tx: ParsedTx,
        in_by_base: dict[str, list[TransferItem]],
        out_by_base: dict[str, list[TransferItem]],
        tracked_transfers: list[TransferItem],
        action: str,
        note: str,
    ) -> None:
        for base in sorted(set(in_by_base) | set(out_by_base)):
            in_q = sum((t.quantity for t in in_by_base.get(base, [])), ZERO)
            out_q = sum((t.quantity for t in out_by_base.get(base, [])), ZERO)
            for t in in_by_base.get(base, []):
                apply_wrapper_delta(get_state(base), tx.chain, t.symbol, t.quantity)
            for t in out_by_base.get(base, []):
                apply_wrapper_delta(get_state(base), tx.chain, t.symbol, -t.quantity)
            syms = ",".join(sorted({t.symbol for t in tracked_transfers if t.base_asset == base}))
            st = get_state(base)
            ledger.append(
                LedgerRow(
                    timestamp=tx.mined_at.isoformat(),
                    chain=tx.chain,
                    tx_hash=tx.tx_hash,
                    operation_type=tx.operation_type,
                    action=action,
                    base_asset=base,
                    symbols=syms,
                    qty_delta=in_q - out_q,
                    usd_amount=ZERO,
                    gas_usd=ZERO,
                    effective_unit_price=ZERO,
                    running_qty=st.quantity,
                    running_cost_usd=st.total_cost_usd,
                    running_avg_price=st.avg_price,
                    note=note,
                )
            )

    for tx in txs:
        if tx.fee_qty > ZERO and tx.fee_symbol:
            gas_spent_native[tx.fee_symbol] = gas_spent_native.get(tx.fee_symbol, ZERO) + tx.fee_qty

        if tx.operation_type == "approve":
            continue

        override = tx_overrides.get(tx.tx_hash)
        if override and override.get("action") == "ignore":
            continue

        tx_key = (tx.chain, tx.tx_hash, tx.wallet)
        cs_info = cross_swap_map.get(tx_key)
        if cs_info and cs_info["role"] == "cross_swap_leg_skip":
            continue

        gmx_info = gmx_map.get(tx_key)
        if gmx_info and gmx_info["role"] == "gmx_leg_skip":
            continue
        if gmx_info and gmx_info["role"] == "gmx_deposit_skip":
            net_eth = gmx_info.get("net_keeper_eth", ZERO)
            if net_eth > ZERO:
                gas_spent_native["ETH"] = gas_spent_native.get("ETH", ZERO) + net_eth
            continue

        tracked_transfers = [t for t in tx.transfers if t.base_asset is not None]
        if not tracked_transfers:
            # Проверяем погашение долга залогом / ликвидацию в Aave (out: aToken BTC/ETH/GOLD + out: variableDebt*)
            atoken_outs = [
                (t, aave_atoken_base_asset(t.symbol))
                for t in tx.transfers
                if t.direction == "out" and aave_atoken_base_asset(t.symbol) is not None
            ]
            debt_outs = [
                (t, debt_token_stable_symbol(t.symbol))
                for t in tx.transfers
                if t.direction == "out" and debt_token_stable_symbol(t.symbol) is not None
            ]
            if atoken_outs and debt_outs and not (override and override.get("action") == "ignore"):
                bases_out = {b for _, b in atoken_outs if b is not None}
                if len(bases_out) == 1:
                    base = next(iter(bases_out))
                    qty = sum((t.quantity for t, _ in atoken_outs), ZERO)
                    # Долг погашен на сумму burned variableDebt в стейблкоине (~$1/токен)
                    repaid_usd = sum(
                        (t.value_usd if t.value_usd > ZERO else t.quantity for t, _ in debt_outs),
                        ZERO,
                    )
                    if override and "usd_cost" in override:
                        repaid_usd = to_decimal(override["usd_cost"])
                    syms = ",".join(sorted({t.symbol for t, _ in atoken_outs}))
                    debt_syms = ",".join(sorted({s for _, s in debt_outs if s}))
                    record_sell(
                        tx=tx,
                        base=base,
                        qty=qty,
                        proceeds_usd=repaid_usd,
                        gas_usd=tx.fee_usd,
                        symbols=syms,
                        action="COLLATERAL_REPAY",
                        realize_pnl=True,
                        note=f"Погашение долга {debt_syms} залогом ({syms})",
                    )
            continue

        # 0. GMX V2: погашение (продажа) GM-токенов -> получение WBTC/WETH/ETH + USDC (+ возврат остатка ETH за газ кипера)
        if gmx_info and gmx_info["role"] == "gmx_redeem":
            keeper_sent = gmx_info["keeper_eth_sent"]
            keeper_sent_usd = gmx_info["keeper_eth_sent_usd"]
            # Отделяем возврат остатка execution fee кипера (маленький in:ETH <= keeper_sent) от реального актива
            refund_idx: int | None = None
            refund_qty = ZERO
            refund_usd = ZERO
            if keeper_sent > ZERO:
                for idx_t, t in enumerate(tracked_transfers):
                    if t.direction == "in" and t.symbol.upper() == "ETH" and t.quantity <= keeper_sent * Decimal("1.05"):
                        if refund_idx is None or t.quantity < refund_qty:
                            refund_idx = idx_t
                            refund_qty = t.quantity
                            refund_usd = t.value_usd

            net_keeper_eth = max(ZERO, keeper_sent - refund_qty)
            if net_keeper_eth > ZERO:
                gas_spent_native["ETH"] = gas_spent_native.get("ETH", ZERO) + net_keeper_eth
            net_keeper_usd = max(ZERO, keeper_sent_usd - refund_usd)
            total_gmx_gas_usd = tx.fee_usd + gmx_info["order_fee_usd"] + net_keeper_usd

            redeemed_by_base: dict[str, list[TransferItem]] = {}
            for idx_t, t in enumerate(tracked_transfers):
                if idx_t == refund_idx or t.direction != "in" or not t.base_asset:
                    continue
                redeemed_by_base.setdefault(t.base_asset, []).append(t)

            if redeemed_by_base:
                gas_share = total_gmx_gas_usd / Decimal(len(redeemed_by_base))
                for base, items in sorted(redeemed_by_base.items()):
                    qty = sum((t.quantity for t in items), ZERO)
                    usd_val = sum((t.value_usd for t in items), ZERO)
                    for t in items:
                        apply_wrapper_delta(get_state(base), tx.chain, t.symbol, t.quantity)
                    syms = ",".join(sorted({t.symbol for t in items}))
                    if override and "usd_cost" in override:
                        usd_val = to_decimal(override["usd_cost"])
                    elif override and "unit_price_usd" in override:
                        usd_val = qty * to_decimal(override["unit_price_usd"])
                    record_buy(
                        tx=tx,
                        base=base,
                        qty=qty,
                        usd_cost=usd_val,
                        gas_usd=gas_share,
                        symbols=syms,
                        action="GMX_REDEEM",
                        note=f"Продажа {gmx_info['gm_qty']:.2f} GM (GMX V2, ордер {gmx_info['order_tx'][:10]}...) -> {syms}",
                    )
            continue

        in_by_base: dict[str, list[TransferItem]] = {}
        out_by_base: dict[str, list[TransferItem]] = {}
        for t in tracked_transfers:
            assert t.base_asset is not None
            if t.direction == "in":
                in_by_base.setdefault(t.base_asset, []).append(t)
            elif t.direction == "out":
                out_by_base.setdefault(t.base_asset, []).append(t)

        other_in = [t for t in tx.transfers if t.base_asset is None and t.direction == "in"]
        other_out = [t for t in tx.transfers if t.base_asset is None and t.direction == "out"]

        other_in_usd = sum((t.value_usd for t in other_in), ZERO)
        other_out_usd = sum((t.value_usd for t in other_out), ZERO)

        # 1. Внутренний перевод между собственными кошельками пользователя
        if (
            tx.operation_type in {"send", "receive"}
            and len(user_wallets) > 1
            and all(t.sender in user_wallets and t.recipient in user_wallets for t in tracked_transfers)
        ):
            for base, items in in_by_base.items():
                for t in items:
                    apply_wrapper_delta(get_state(base), tx.chain, t.symbol, t.quantity)
            for base, items in out_by_base.items():
                for t in items:
                    apply_wrapper_delta(get_state(base), tx.chain, t.symbol, -t.quantity)
            continue

        # 2. Распознанный бридж между сетями
        if tx_key in bridge_map or (override and override.get("action") == "bridge"):
            binfo = bridge_map.get(tx_key)
            for base, items in in_by_base.items():
                for t in items:
                    apply_wrapper_delta(get_state(base), tx.chain, t.symbol, t.quantity)
            for base, items in out_by_base.items():
                for t in items:
                    apply_wrapper_delta(get_state(base), tx.chain, t.symbol, -t.quantity)

            if binfo and binfo["role"] == "bridge_in":
                base = binfo["base_asset"]
                syms = ",".join(sorted({t.symbol for t in tracked_transfers}))
                slip = binfo["slippage_qty"]
                total_bridge_gas = tx.fee_usd + binfo.get("send_fee_usd", ZERO)
                record_neutral(
                    tx=tx,
                    base=base,
                    qty_delta=slip,
                    gas_usd=total_bridge_gas,
                    symbols=syms,
                    action="BRIDGE",
                    note=f"Бридж из {binfo['paired_chain']} ({binfo['paired_tx'][:10]}...)",
                )
            elif override and override.get("action") == "bridge":
                for base in set(in_by_base) | set(out_by_base):
                    in_q = sum((t.quantity for t in in_by_base.get(base, [])), ZERO)
                    out_q = sum((t.quantity for t in out_by_base.get(base, [])), ZERO)
                    syms = ",".join(sorted({t.symbol for t in tracked_transfers if t.base_asset == base}))
                    record_neutral(
                        tx=tx,
                        base=base,
                        qty_delta=in_q - out_q,
                        gas_usd=tx.fee_usd,
                        symbols=syms,
                        action="BRIDGE_OVERRIDE",
                        note=override.get("note", "Ручная пометка bridge"),
                    )
            continue

        # 2a. Незавершённый канонический L2 -> Ethereum бридж (токены в пути, например 7-дневный вывод OP Stack/Arbitrum)
        pb_info = pending_bridge_map.get(tx_key)
        if pb_info and not (override and override.get("action") in {"buy", "sell", "send"}):
            for base, items in sorted(out_by_base.items()):
                for t in items:
                    apply_wrapper_delta(get_state(base), tx.chain, t.symbol, -t.quantity)
                out_q = sum((t.quantity for t in items), ZERO)
                syms = ",".join(sorted({t.symbol for t in items}))
                record_neutral(
                    tx=tx,
                    base=base,
                    qty_delta=ZERO,
                    gas_usd=tx.fee_usd,
                    symbols=syms,
                    action="BRIDGE_PENDING",
                    note=(
                        f"В пути ({pb_info['bridge_name']}: {tx.chain} -> {pb_info['target_chain']}, "
                        f"{out_q:.6f} {syms}; себестоимость сохранена)"
                    ),
                )
            continue

        # 3. Кросс-чейн своп (Relay, LI.FI, Squid, Across, Socket и др.)
        if cs_info and cs_info["role"] == "cross_chain_buy" and not (override and override.get("action") == "ignore"):
            base = cs_info["base_asset"]
            in_items = in_by_base.get(base, [])
            qty = sum((t.quantity for t in in_items), ZERO)
            for t in in_items:
                apply_wrapper_delta(get_state(base), tx.chain, t.symbol, t.quantity)
            syms = ",".join(sorted({t.symbol for t in in_items}))
            usd_cost = to_decimal(override["usd_cost"]) if (override and "usd_cost" in override) else cs_info["spent_usd"]
            total_gas = tx.fee_usd + cs_info["send_fee_usd"]
            record_buy(
                tx=tx,
                base=base,
                qty=qty,
                usd_cost=usd_cost,
                gas_usd=total_gas,
                symbols=syms,
                action="CROSS_CHAIN_BUY",
                note=(
                    f"Кросс-чейн своп ({cs_info['router']}): "
                    f"{cs_info['spent_symbols']} на {cs_info['paired_chain']} ({cs_info['paired_tx'][:10]}...) -> {syms}"
                ),
            )
            continue

        if cs_info and cs_info["role"] == "cross_chain_sell" and not (override and override.get("action") == "ignore"):
            base = cs_info["base_asset"]
            out_items = out_by_base.get(base, [])
            qty = sum((t.quantity for t in out_items), ZERO)
            for t in out_items:
                apply_wrapper_delta(get_state(base), tx.chain, t.symbol, -t.quantity)
            syms = ",".join(sorted({t.symbol for t in out_items}))
            proceeds = to_decimal(override["usd_cost"]) if (override and "usd_cost" in override) else cs_info["proceeds_usd"]
            total_gas = tx.fee_usd + cs_info["recv_fee_usd"]
            record_sell(
                tx=tx,
                base=base,
                qty=qty,
                proceeds_usd=proceeds,
                gas_usd=total_gas,
                symbols=syms,
                action="CROSS_CHAIN_SELL",
                realize_pnl=True,
                note=(
                    f"Кросс-чейн продажа ({cs_info['router']}): "
                    f"{syms} -> {cs_info['recv_symbols']} на {cs_info['paired_chain']} ({cs_info['paired_tx'][:10]}...)"
                ),
            )
            continue

        # 4. Aave aToken депозит/вывод, ошибочно помеченный Zerion как trade (например, aEthWETH -> ETH)
        if not (override and override.get("action") in {"buy", "sell"}):
            all_bases_preview = set(in_by_base) | set(out_by_base)
            non_tracked_all = other_in + other_out
            if (
                len(all_bases_preview) == 1
                and non_tracked_all
                and all(is_aave_atoken_for_base(t.symbol, next(iter(all_bases_preview))) for t in non_tracked_all)
            ):
                record_defi_collateral(
                    tx,
                    in_by_base,
                    out_by_base,
                    tracked_transfers,
                    action="DEFI_COLLATERAL",
                    note="Aave aToken депозит/вывод — не меняет цену входа",
                )
                continue

        # 5. Залог + займ в одной транзакции (Morpho Supply+Borrow) или операции известных лендингов (Morpho, Fluid, Aave)
        if not (override and override.get("action") in {"buy", "sell"}):
            if tx_key in supply_borrow_keys:
                record_defi_collateral(
                    tx,
                    in_by_base,
                    out_by_base,
                    tracked_transfers,
                    action="DEFI_BORROW",
                    note=f"Залог + займ ({tx.app_name or tx.sent_to[:10]}) — не продажа",
                )
                continue

            if tx_key in repay_withdraw_keys:
                record_defi_collateral(
                    tx,
                    in_by_base,
                    out_by_base,
                    tracked_transfers,
                    action="DEFI_REPAY_WITHDRAW",
                    note=f"Погашение займа + возврат залога ({tx.app_name or tx.sent_to[:10]}) — не покупка",
                )
                continue

            lending_label = tx_matched_contract_label(tx, KNOWN_LENDING_CONTRACTS)
            lp_label = tx_matched_contract_label(tx, KNOWN_LP_CONTRACTS)
            is_lp_tx = tx.app_name.lower() in KNOWN_LP_APPS or lp_label is not None

            if not is_lp_tx and tx.operation_type in {"send", "receive", "deposit", "withdraw", "mint", "burn"} and (
                tx.app_name.lower() in KNOWN_LENDING_APPS
                or lending_label is not None
                or tx_touches_any_address(tx, discovered_lending_contracts)
                or (tx.operation_type == "mint" and tx.has_nft_in and not in_by_base and out_by_base)
            ):
                proto_label = lending_label or tx.app_name or tx.operation_type
                if lending_label is not None:
                    # Для адресных лендинг-хранилищ (напр. Kamino Multiply / Jupiter Lend) отслеживаем
                    # внесенный залог: возврат своего залога не меняет среднюю цену, а избыток
                    # (например, купленный внутри Multiply) учитывается как DEFI_ACQUIRE.
                    for base in sorted(set(in_by_base) | set(out_by_base)):
                        in_items = in_by_base.get(base, [])
                        out_items = out_by_base.get(base, [])
                        in_q = sum((t.quantity for t in in_items), ZERO)
                        out_q = sum((t.quantity for t in out_items), ZERO)
                        in_usd = sum((t.value_usd for t in in_items), ZERO)
                        for t in in_items:
                            apply_wrapper_delta(get_state(base), tx.chain, t.symbol, t.quantity)
                        for t in out_items:
                            apply_wrapper_delta(get_state(base), tx.chain, t.symbol, -t.quantity)
                        syms = ",".join(sorted({t.symbol for t in tracked_transfers if t.base_asset == base}))
                        net_q = in_q - out_q
                        lk = (lending_label, base)
                        if net_q < ZERO:
                            lending_deposited_qty[lk] = lending_deposited_qty.get(lk, ZERO) + (-net_q)
                            st = get_state(base)
                            ledger.append(
                                LedgerRow(
                                    timestamp=tx.mined_at.isoformat(),
                                    chain=tx.chain,
                                    tx_hash=tx.tx_hash,
                                    operation_type=tx.operation_type,
                                    action="DEFI_COLLATERAL",
                                    base_asset=base,
                                    symbols=syms,
                                    qty_delta=net_q,
                                    usd_amount=ZERO,
                                    gas_usd=ZERO,
                                    effective_unit_price=ZERO,
                                    running_qty=st.quantity,
                                    running_cost_usd=st.total_cost_usd,
                                    running_avg_price=st.avg_price,
                                    note=f"Депозит в {proto_label} — не меняет цену входа",
                                )
                            )
                        elif net_q > ZERO:
                            deposited = lending_deposited_qty.get(lk, ZERO)
                            returned = min(net_q, deposited)
                            lending_deposited_qty[lk] = deposited - returned
                            excess = net_q - returned
                            if returned > ZERO:
                                st = get_state(base)
                                ledger.append(
                                    LedgerRow(
                                        timestamp=tx.mined_at.isoformat(),
                                        chain=tx.chain,
                                        tx_hash=tx.tx_hash,
                                        operation_type=tx.operation_type,
                                        action="DEFI_COLLATERAL",
                                        base_asset=base,
                                        symbols=syms,
                                        qty_delta=returned,
                                        usd_amount=ZERO,
                                        gas_usd=ZERO,
                                        effective_unit_price=ZERO,
                                        running_qty=st.quantity,
                                        running_cost_usd=st.total_cost_usd,
                                        running_avg_price=st.avg_price,
                                        note=f"Возврат залога из {proto_label} — себестоимость сохранена",
                                    )
                                )
                            if excess > ZERO:
                                excess_usd = (in_usd * (excess / in_q)) if in_q > ZERO else ZERO
                                record_buy(
                                    tx=tx,
                                    base=base,
                                    qty=excess,
                                    usd_cost=excess_usd,
                                    gas_usd=tx.fee_usd,
                                    symbols=syms,
                                    action="DEFI_ACQUIRE",
                                    note=f"Получено из {proto_label} сверх прямых депозитов (напр. Multiply)",
                                )
                else:
                    record_defi_collateral(
                        tx,
                        in_by_base,
                        out_by_base,
                        tracked_transfers,
                        action="DEFI_COLLATERAL",
                        note=f"DeFi позиция ({proto_label}) — не меняет цену входа",
                    )
                continue

        # 5a. Сбор комиссий LP (claim LP fees):
        # Характерный паттерн: NFT позиции уходит в роутер/контракт и возвращается в той же tx
        # (has_nft_in and has_nft_out), либо op=trade у LP-протокола без исходящих токенов.
        # По умолчанию добавляет монеты с себестоимостью $0 (снижает реальную среднюю цену входа);
        # при --yield-at-market учитывается по рыночной цене на момент клейма.
        if (
            in_by_base
            and not out_by_base
            and not other_out
            and not (override and override.get("action") in {"buy", "sell"})
            and (
                (tx.has_nft_in and tx.has_nft_out)
                or (tx.app_name.lower() in KNOWN_LP_APPS and tx.operation_type == "trade")
            )
        ):
            gas_share = tx.fee_usd / Decimal(len(in_by_base))
            for base, items in sorted(in_by_base.items()):
                qty = sum((t.quantity for t in items), ZERO)
                market_usd = sum((t.value_usd for t in items), ZERO)
                for t in items:
                    apply_wrapper_delta(get_state(base), tx.chain, t.symbol, t.quantity)
                syms = ",".join(sorted({t.symbol for t in items}))
                st = states.setdefault(base, AssetState(asset=base))
                st.total_yield_qty += qty
                usd_cost = market_usd if yield_at_market else ZERO
                if override and "usd_cost" in override:
                    usd_cost = to_decimal(override["usd_cost"])
                proto = tx.app_name or "LP"
                mode_note = "по рыночной цене" if yield_at_market else "себестоимость $0"
                record_buy(
                    tx=tx,
                    base=base,
                    qty=qty,
                    usd_cost=usd_cost,
                    gas_usd=gas_share,
                    symbols=syms,
                    action="LP_FEE_CLAIM",
                    note=f"Доход с LP ({proto}, {mode_note}, рыночн. ~${market_usd:.2f})",
                )
            continue

        # 5b. Концентрированная ликвидность (Aerodrome V3 / Uniswap V3/V4 / Raydium CLMM):
        # Внесенные в LP монеты не продаются; при выводе из LP сначала возвращаются свои монеты
        # (без изменения средней цены), а избыток (конвертация USDC -> ETH/SOL в пуле или комиссии)
        # учитывается как приобретение (LP_ACQUIRE) по рыночной цене вывода.
        lp_proto_label = tx.app_name or tx_matched_contract_label(tx, KNOWN_LP_CONTRACTS) or ""
        if (
            (tx.app_name.lower() in KNOWN_LP_APPS or tx_matched_contract_label(tx, KNOWN_LP_CONTRACTS) is not None)
            and tx.operation_type in {"deposit", "withdraw", "mint", "burn", "send", "receive"}
            and not (override and override.get("action") in {"buy", "sell"})
        ):
            for base in sorted(set(in_by_base) | set(out_by_base)):
                in_items = in_by_base.get(base, [])
                out_items = out_by_base.get(base, [])
                in_q = sum((t.quantity for t in in_items), ZERO)
                out_q = sum((t.quantity for t in out_items), ZERO)
                in_usd = sum((t.value_usd for t in in_items), ZERO)
                for t in in_items:
                    apply_wrapper_delta(get_state(base), tx.chain, t.symbol, t.quantity)
                for t in out_items:
                    apply_wrapper_delta(get_state(base), tx.chain, t.symbol, -t.quantity)

                syms = ",".join(sorted({t.symbol for t in tracked_transfers if t.base_asset == base}))
                net_q = in_q - out_q
                if net_q < ZERO:
                    # Вносим монеты в LP — себестоимость и остаток не меняются
                    lp_deposited_qty[base] = lp_deposited_qty.get(base, ZERO) + (-net_q)
                    st = get_state(base)
                    ledger.append(
                        LedgerRow(
                            timestamp=tx.mined_at.isoformat(),
                            chain=tx.chain,
                            tx_hash=tx.tx_hash,
                            operation_type=tx.operation_type,
                            action="LP_DEPOSIT",
                            base_asset=base,
                            symbols=syms,
                            qty_delta=net_q,
                            usd_amount=ZERO,
                            gas_usd=ZERO,
                            effective_unit_price=ZERO,
                            running_qty=st.quantity,
                            running_cost_usd=st.total_cost_usd,
                            running_avg_price=st.avg_price,
                            note=f"Внесение в LP ({lp_proto_label}) — не продажа",
                        )
                    )
                elif net_q > ZERO:
                    deposited = lp_deposited_qty.get(base, ZERO)
                    returned = min(net_q, deposited)
                    lp_deposited_qty[base] = deposited - returned
                    excess = net_q - returned
                    if returned > ZERO:
                        st = get_state(base)
                        ledger.append(
                            LedgerRow(
                                timestamp=tx.mined_at.isoformat(),
                                chain=tx.chain,
                                tx_hash=tx.tx_hash,
                                operation_type=tx.operation_type,
                                action="LP_WITHDRAW",
                                base_asset=base,
                                symbols=syms,
                                qty_delta=returned,
                                usd_amount=ZERO,
                                gas_usd=ZERO,
                                effective_unit_price=ZERO,
                                running_qty=st.quantity,
                                running_cost_usd=st.total_cost_usd,
                                running_avg_price=st.avg_price,
                                note=f"Возврат своих монет из LP ({lp_proto_label}) — себестоимость сохранена",
                            )
                        )
                    if excess > ZERO:
                        excess_usd = (in_usd * (excess / in_q)) if in_q > ZERO else ZERO
                        record_buy(
                            tx=tx,
                            base=base,
                            qty=excess,
                            usd_cost=excess_usd,
                            gas_usd=tx.fee_usd,
                            symbols=syms,
                            action="LP_ACQUIRE",
                            note=f"Приобретено в LP ({lp_proto_label}: конвертация из пула / комиссии)",
                        )
            continue

        # 6. DeFi депозит/вывод в лендинг или пул (не является покупкой или продажей)
        if tx.operation_type in {"deposit", "withdraw"} and not (override and override.get("action") in {"buy", "sell"}):
            # Исключение: wrap/unwrap ETH <-> WETH иногда маркируется как deposit/withdraw,
            # но содержит одновременно и in, и out одного базового актива.
            same_base_wrap = (
                len(in_by_base) == 1
                and len(out_by_base) == 1
                and set(in_by_base.keys()) == set(out_by_base.keys())
            )
            if not same_base_wrap:
                record_defi_collateral(
                    tx,
                    in_by_base,
                    out_by_base,
                    tracked_transfers,
                    action="DEFI_COLLATERAL",
                    note=f"DeFi {tx.operation_type} ({tx.app_name or 'protocol'}) — не меняет цену входа",
                )
                continue

        # Обновляем балансы оберток для всех остальных операций
        for base, items in in_by_base.items():
            for t in items:
                apply_wrapper_delta(get_state(base), tx.chain, t.symbol, t.quantity)
        for base, items in out_by_base.items():
            for t in items:
                apply_wrapper_delta(get_state(base), tx.chain, t.symbol, -t.quantity)

        all_bases = set(in_by_base) | set(out_by_base)

        # 7. Обмен обертки на обертку одного базового актива (WBTC -> cbBTC, ETH <-> WETH)
        if (
            len(all_bases) == 1
            and in_by_base
            and out_by_base
            and not other_in
            and not other_out
        ):
            base = next(iter(all_bases))
            in_q = sum((t.quantity for t in in_by_base[base]), ZERO)
            out_q = sum((t.quantity for t in out_by_base[base]), ZERO)
            out_syms = "/".join(sorted({t.symbol for t in out_by_base[base]}))
            in_syms = "/".join(sorted({t.symbol for t in in_by_base[base]}))
            record_neutral(
                tx=tx,
                base=base,
                qty_delta=in_q - out_q,
                gas_usd=tx.fee_usd,
                symbols=f"{out_syms}->{in_syms}",
                action="WRAP_SWAP",
                note="Перелив между обертками (себестоимость сохранена)",
            )
            continue

        # 8. Кросс-своп между BTC и ETH (например, WETH -> cbBTC)
        if len(in_by_base) == 1 and len(out_by_base) == 1 and set(in_by_base) != set(out_by_base):
            out_base = next(iter(out_by_base))
            in_base = next(iter(in_by_base))
            out_q = sum((t.quantity for t in out_by_base[out_base]), ZERO)
            in_q = sum((t.quantity for t in in_by_base[in_base]), ZERO)
            out_usd = sum((t.value_usd for t in out_by_base[out_base]), ZERO)
            in_usd = sum((t.value_usd for t in in_by_base[in_base]), ZERO)

            if override and "usd_cost" in override:
                trade_usd = to_decimal(override["usd_cost"])
            elif out_usd > ZERO and in_usd > ZERO:
                trade_usd = (out_usd + in_usd) / Decimal("2")
            else:
                trade_usd = out_usd if out_usd > ZERO else in_usd

            out_syms = ",".join(sorted({t.symbol for t in out_by_base[out_base]}))
            in_syms = ",".join(sorted({t.symbol for t in in_by_base[in_base]}))
            record_sell(
                tx=tx,
                base=out_base,
                qty=out_q,
                proceeds_usd=trade_usd,
                gas_usd=tx.fee_usd / Decimal("2"),
                symbols=out_syms,
                action="SWAP_SELL",
                realize_pnl=True,
                note=f"Своп {out_syms} -> {in_syms}",
            )
            record_buy(
                tx=tx,
                base=in_base,
                qty=in_q,
                usd_cost=trade_usd,
                gas_usd=tx.fee_usd / Decimal("2"),
                symbols=in_syms,
                action="SWAP_BUY",
                note=f"Своп {out_syms} -> {in_syms}",
            )
            continue

        # 9. Обычные покупки (DEX buy или входящий перевод с биржи) и продажи / исходящие переводы
        for base in sorted(all_bases):
            in_items = in_by_base.get(base, [])
            out_items = out_by_base.get(base, [])
            in_q = sum((t.quantity for t in in_items), ZERO)
            out_q = sum((t.quantity for t in out_items), ZERO)
            in_usd = sum((t.value_usd for t in in_items), ZERO)
            out_usd = sum((t.value_usd for t in out_items), ZERO)

            net_q = in_q - out_q
            if net_q > ZERO:
                syms = ",".join(sorted({t.symbol for t in in_items}))
                is_dex_buy = tx.operation_type == "trade" or other_out_usd > ZERO or bool(other_out)
                gas_for_buy = tx.fee_usd

                if override and "usd_cost" in override:
                    usd_cost = to_decimal(override["usd_cost"])
                    note = override.get("note", "Ручная цена из overrides.json")
                    action = "BUY_OVERRIDE"
                elif override and "unit_price_usd" in override:
                    usd_cost = net_q * to_decimal(override["unit_price_usd"])
                    note = override.get("note", "Ручная цена за монету из overrides.json")
                    action = "BUY_OVERRIDE"
                elif is_dex_buy:
                    # Проверяем, не является ли транзакция Zap/LP-депозитом (например, долив USDC
                    # в существующую LP-позицию через роутер с возвратом пылевой сдачи cbBTC/WETH):
                    # если у входящего актива есть известная рыночная цена, а потраченный стейбл
                    # в >=5 раз (и минимум на $5) превышает рыночную стоимость полученных монет,
                    # нельзя приписывать всю сумму депозита этой сдаче.
                    has_in_price = any(
                        (t.price_usd is not None and t.price_usd > ZERO) or t.value_usd > ZERO
                        for t in in_items
                    )
                    in_market_usd = sum(
                        (
                            t.value_usd
                            if t.value_usd > ZERO
                            else (t.quantity * t.price_usd if (t.price_usd is not None and t.price_usd > ZERO) else ZERO)
                        )
                        for t in in_items
                    )
                    net_market_usd = (in_market_usd * (net_q / in_q)) if in_q > ZERO else ZERO
                    is_zap_dust = (
                        has_in_price
                        and other_out_usd > ZERO
                        and (other_out_usd - net_market_usd) >= Decimal("5")
                        and (net_market_usd == ZERO or other_out_usd >= net_market_usd * Decimal("5"))
                    )
                    spent_syms = ",".join(sorted({t.symbol for t in other_out})) or (
                        f"{tx.app_name} LP/reward" if tx.app_name else "USD"
                    )
                    if is_zap_dust:
                        usd_cost = net_market_usd
                        gas_for_buy = ZERO
                        note = f"Сдача с Zap/LP депозита ({spent_syms}, учтена по рыночной цене остатка)"
                        action = "ZAP_DUST"
                    else:
                        # Для DEX берем потраченную сумму (например, USDC), чтобы учесть спред/комиссию пула.
                        # Если other_out пуст (например, claim LP-комиссий с op=trade), берем in_usd.
                        usd_cost = other_out_usd if other_out_usd > ZERO else in_usd
                        note = f"DEX покупка за {spent_syms}"
                        action = "DEX_BUY"
                else:
                    usd_cost = in_usd
                    src = f" ({tx.app_name})" if tx.app_name else ""
                    note = f"Входящий перевод{src} — проверьте и при желании задайте цену в overrides.json"
                    action = "RECEIVE_IN"

                record_buy(
                    tx=tx,
                    base=base,
                    qty=net_q,
                    usd_cost=usd_cost,
                    gas_usd=gas_for_buy,
                    symbols=syms,
                    action=action,
                    note=note,
                )

            elif net_q < ZERO:
                sell_q = -net_q
                syms = ",".join(sorted({t.symbol for t in out_items}))
                is_dex_sell = tx.operation_type == "trade" or other_in_usd > ZERO or bool(other_in)

                if is_dex_sell:
                    proceeds = other_in_usd if other_in_usd > ZERO else out_usd
                    recv_syms = ",".join(sorted({t.symbol for t in other_in})) or "USD"
                    record_sell(
                        tx=tx,
                        base=base,
                        qty=sell_q,
                        proceeds_usd=proceeds,
                        gas_usd=tx.fee_usd,
                        symbols=syms,
                        action="DEX_SELL",
                        realize_pnl=True,
                        note=f"DEX продажа в {recv_syms}",
                    )
                else:
                    record_sell(
                        tx=tx,
                        base=base,
                        qty=sell_q,
                        proceeds_usd=out_usd,
                        gas_usd=ZERO,
                        symbols=syms,
                        action="SEND_OUT",
                        realize_pnl=False,
                        note="Внешний вывод (если это свой кошелек — добавьте адрес в WALLET_ADDRESSES)",
                    )

    return states, ledger, gas_spent_native, discovered_lending_contracts


# Канонические символы для выбора наиболее ликвидного графика цены (с полной годовой историей)
CHART_SYMBOL_PRIORITY: dict[str, tuple[str, ...]] = {
    "BTC": ("WBTC", "BTC", "CBBTC", "TBTC", "ZBTC", "CIRBTC"),
    "ETH": ("ETH", "WETH"),
    "GOLD": ("XAUT", "PAXG", "XAUT0"),
    "SOL": ("SOL", "WSOL"),
}


def collect_fallback_prices_and_fungible_ids(
    txs: list[ParsedTx],
) -> tuple[dict[str, Decimal], dict[str, str]]:
    """
    Собирает последнюю известную цену и наиболее ликвидный Zerion fungible_id
    для каждого базового актива из истории транзакций.
    """
    last_prices: dict[str, Decimal] = {}
    fungible_ids: dict[str, str] = {}
    fungible_prio: dict[str, int] = {}

    def symbol_rank(base: str, symbol: str, fid: str) -> int:
        # Меньше число = выше приоритет
        if base == "ETH" and fid == "eth":
            return 0
        if base == "BTC" and fid == "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599":
            return 0
        if base == "SOL" and fid == "11111111111111111111111111111111":
            return 0
        order = CHART_SYMBOL_PRIORITY.get(base)
        if order:
            u = symbol.upper()
            if u in order:
                return order.index(u) + 1
        return 50

    for tx in txs:
        for t in tx.transfers:
            if not t.base_asset:
                continue
            if t.fungible_id and t.verified:
                rank = symbol_rank(t.base_asset, t.symbol, t.fungible_id)
                if t.base_asset not in fungible_ids or rank <= fungible_prio.get(t.base_asset, 999):
                    fungible_ids[t.base_asset] = t.fungible_id
                    fungible_prio[t.base_asset] = rank
            if t.price_usd is not None and t.price_usd > ZERO:
                last_prices[t.base_asset] = t.price_usd
            elif t.quantity > ZERO and t.value_usd > ZERO:
                last_prices[t.base_asset] = t.value_usd / t.quantity
    return last_prices, fungible_ids


def position_base_asset(
    finfo: dict[str, Any], chain: str, symbol_map: dict[str, str], contract_map: dict[str, str],
) -> str | None:
    symbol = (finfo.get("symbol") or "").strip()
    address = next(
        (str(impl["address"]) for impl in finfo.get("implementations") or []
         if (impl.get("chain_id") or "").lower() == chain and impl.get("address")),
        "",
    )
    return resolve_base_asset(symbol, address, symbol_map, contract_map)


def summarize_debt_and_leverage(
    txs: list[ParsedTx],
    raw_positions: list[dict[str, Any]],
    discovered_lending_contracts: set[str],
    spot_prices: dict[str, Decimal] | None = None,
    pending_bridges: list[dict[str, Any]] | None = None,
    symbol_map: dict[str, str] | None = None,
    contract_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    """
    Считает сводку по долгу в стейблкоинах, LTV по рынкам (сеть + протокол),
    чистый капитал (NAV), плечо и оценку набежавших процентов по займам.
    """
    # Распределяем те же суммы, что входят в Gross Assets, без переоценки обёрток.
    asset_values_usd: dict[str, Decimal] = {}
    if symbol_map is None:
        symbol_map = DEFAULT_ASSET_GROUPS
    if contract_map is None:
        contract_map = {}

    def add_asset(base: str, value: Decimal) -> None:
        asset_values_usd[base] = asset_values_usd.get(base, ZERO) + value

    total_debt_usd = ZERO
    markets: dict[tuple[str, str], dict[str, Any]] = {}
    live_debt_by_token: dict[tuple[str, str, str], Decimal] = {}

    for item in raw_positions:
        attrs = item.get("attributes") or {}
        finfo = attrs.get("fungible_info") or {}
        symbol = (finfo.get("symbol") or "").strip().upper()
        chain = (((item.get("relationships") or {}).get("chain") or {}).get("data") or {}).get("id", "unknown").lower()
        pos_type = (attrs.get("position_type") or "wallet").lower()
        protocol = str(attrs.get("protocol") or "wallet")
        qty_obj = attrs.get("quantity") or {}
        qty = to_decimal(qty_obj.get("numeric", qty_obj.get("float")))
        value = to_decimal(attrs.get("value"))

        if pos_type == "loan":
            total_debt_usd += value
            m = markets.setdefault(
                (chain, protocol.lower()),
                {
                    "chain": chain,
                    "protocol": protocol,
                    "collateral_usd": ZERO,
                    "collateral_breakdown": {},
                    "debt_usd": ZERO,
                    "debt_tokens": {},
                },
            )
            m["debt_usd"] += value
            m["debt_tokens"][symbol] = m["debt_tokens"].get(symbol, ZERO) + qty
            if symbol in STABLECOIN_SYMBOLS:
                dk = (chain, protocol.lower(), symbol)
                live_debt_by_token[dk] = live_debt_by_token.get(dk, ZERO) + qty
        else:
            base = position_base_asset(finfo, chain, symbol_map, contract_map)
            if pos_type == "wallet" and _canonical_stable_family(symbol) in {"USDT", "USDC"}:
                add_asset("STABLECOINS", value)
            else:
                add_asset(base or symbol, value)
            if protocol.lower() != "wallet" and pos_type in {"deposit", "staked", "locked"}:
                m = markets.setdefault(
                    (chain, protocol.lower()),
                    {
                        "chain": chain,
                        "protocol": protocol,
                        "collateral_usd": ZERO,
                        "collateral_breakdown": {},
                        "debt_usd": ZERO,
                        "debt_tokens": {},
                    },
                )
                m["collateral_usd"] += value
                col_key = base or symbol
                m["collateral_breakdown"][col_key] = m["collateral_breakdown"].get(col_key, ZERO) + value

    # Считаем историю займов и погашений стейблкоинов для оценки процентов
    principal_flows: dict[tuple[str, str, str], dict[str, Decimal]] = {}

    def add_flow(chain: str, proto_key: str, sym: str, borrowed: Decimal = ZERO, repaid: Decimal = ZERO) -> None:
        rec = principal_flows.setdefault((chain, proto_key, sym), {"borrowed": ZERO, "repaid": ZERO})
        rec["borrowed"] += borrowed
        rec["repaid"] += repaid

    for tx in txs:
        debt_in = [(t, debt_token_stable_symbol(t.symbol)) for t in tx.transfers if t.direction == "in" and debt_token_stable_symbol(t.symbol)]
        debt_out = [(t, debt_token_stable_symbol(t.symbol)) for t in tx.transfers if t.direction == "out" and debt_token_stable_symbol(t.symbol)]
        stable_in = [t for t in tx.transfers if t.direction == "in" and t.symbol.upper() in STABLECOIN_SYMBOLS]
        stable_out = [t for t in tx.transfers if t.direction == "out" and t.symbol.upper() in STABLECOIN_SYMBOLS]

        # 1. Aave V3 (определяется по variableDebt* токенам)
        if debt_in or debt_out:
            proto_key = "aave v3"
            if stable_in or stable_out:
                for t in stable_in:
                    add_flow(tx.chain, proto_key, t.symbol.upper(), borrowed=t.quantity)
                for t in stable_out:
                    add_flow(tx.chain, proto_key, t.symbol.upper(), repaid=t.quantity)
            elif debt_in and debt_out:
                # Debt swap (например, GHO -> USDT)
                for t, sym in debt_in:
                    if sym:
                        add_flow(tx.chain, proto_key, sym, borrowed=t.quantity)
                for t, sym in debt_out:
                    if sym:
                        add_flow(tx.chain, proto_key, sym, repaid=t.quantity)
            elif debt_out:
                # Погашение долга aToken-ами или залогом (например, aCelUSDT или aCelWETH)
                for t, sym in debt_out:
                    if not sym:
                        continue
                    # Если сжигался aToken того же стейблкоина (repayWithATokens), берем его фактическую сумму
                    same_atoken_out = [
                        x.quantity
                        for x in tx.transfers
                        if x.direction == "out"
                        and x.symbol.lower().startswith(("aeth", "abas", "aarb", "acel", "aopt", "apol", "aavax"))
                        and x.symbol.upper().endswith(sym)
                    ]
                    repaid_amt = sum(same_atoken_out, ZERO) if same_atoken_out else t.quantity
                    add_flow(tx.chain, proto_key, sym, repaid=repaid_amt)
            continue

        # 2. Morpho / другие обнаруженные EVM лендинг-контракты (Solana исключаем из расчета %, т.к. Zerion не отдает live-долг Solana)
        is_morpho = tx.app_name.lower() == "morpho" or (tx.sent_to and tx.sent_to in discovered_lending_contracts)
        if tx.chain != "solana" and is_morpho and (stable_in or stable_out):
            proto_key = "morpho"
            for t in stable_in:
                add_flow(tx.chain, proto_key, t.symbol.upper(), borrowed=t.quantity)
            for t in stable_out:
                add_flow(tx.chain, proto_key, t.symbol.upper(), repaid=t.quantity)

    # Оцениваем залоги и долг по истории для DeFi-протоколов, которых нет в Zerion /positions (например, Solana Jupiter/Kamino Lend)
    tx_estimated_lending: dict[tuple[str, str], dict[str, Any]] = {}
    for tx in txs:
        label = tx_matched_contract_label(tx, KNOWN_LENDING_CONTRACTS)
        if not label:
            continue
        mk = (tx.chain, label.lower())
        if mk in markets and markets[mk]["debt_usd"] > ZERO:
            continue
        rec = tx_estimated_lending.setdefault(
            mk,
            {"chain": tx.chain, "protocol": label, "collateral": {}, "debt_principal": {}},
        )
        for t in tx.transfers:
            sym = t.symbol.upper()
            if t.base_asset:
                delta = t.quantity if t.direction == "out" else (-t.quantity if t.direction == "in" else ZERO)
                rec["collateral"][t.base_asset] = rec["collateral"].get(t.base_asset, ZERO) + delta
            elif sym in STABLECOIN_SYMBOLS:
                delta = t.quantity if t.direction == "in" else (-t.quantity if t.direction == "out" else ZERO)
                rec["debt_principal"][sym] = rec["debt_principal"].get(sym, ZERO) + delta

    # Оцениваем набежавшие проценты по каждому рынку: live_debt - (borrowed - repaid)
    interest_by_market: dict[tuple[str, str], Decimal] = {}
    total_interest_est = ZERO
    all_debt_keys = set(live_debt_by_token.keys()) | set(principal_flows.keys())
    for chain, proto_key, sym in sorted(all_debt_keys):
        live_q = live_debt_by_token.get((chain, proto_key, sym), ZERO)
        flow = principal_flows.get((chain, proto_key, sym))
        if not flow:
            continue
        net_principal = flow["borrowed"] - flow["repaid"]
        interest = live_q - net_principal
        # Игнорируем нереалистичные выбросы (например, если часть истории по другому протоколу/сети не попала в кеш)
        if interest >= Decimal("-50") and interest <= max(Decimal("50000"), flow["borrowed"] * Decimal("0.5")):
            interest_by_market[(chain, proto_key)] = interest_by_market.get((chain, proto_key), ZERO) + interest
            total_interest_est += interest

    active_debt_markets: list[dict[str, Any]] = []
    for (chain, proto_key), m in markets.items():
        if m["debt_usd"] <= ZERO:
            continue
        col = m["collateral_usd"]
        debt = m["debt_usd"]
        ltv_pct = (debt / col * Decimal("100")) if col > ZERO else ZERO
        active_debt_markets.append(
            {
                "chain": chain,
                "protocol": m["protocol"],
                "collateral_usd": col,
                "collateral_breakdown": dict(m["collateral_breakdown"]),
                "debt_usd": debt,
                "ltv_pct": ltv_pct,
                "debt_tokens": m["debt_tokens"],
                "interest_est_usd": interest_by_market.get((chain, proto_key)),
                "is_estimated": False,
            }
        )

    prices_lookup = spot_prices or {}
    estimated_unindexed_markets = []
    unindexed_collateral_usd = ZERO
    unindexed_debt_usd = ZERO
    for rec in tx_estimated_lending.values():
        col = {k: v for k, v in rec["collateral"].items() if v > Decimal("0.001")}
        debt = {k: v for k, v in rec["debt_principal"].items() if v > Decimal("1")}
        if col or debt:
            col_usd = ZERO
            col_breakdown: dict[str, Decimal] = {}
            for base, qty in col.items():
                value = qty * prices_lookup.get(base, ZERO)
                add_asset(base, value)
                col_usd += value
                col_breakdown[base] = col_breakdown.get(base, ZERO) + value
            debt_usd = sum(debt.values(), ZERO)
            unindexed_collateral_usd += col_usd
            unindexed_debt_usd += debt_usd
            ltv_pct = (debt_usd / col_usd * Decimal("100")) if col_usd > ZERO else ZERO
            estimated_unindexed_markets.append(
                {
                    "chain": rec["chain"],
                    "protocol": rec["protocol"],
                    "collateral": col,
                    "collateral_usd": col_usd,
                    "collateral_breakdown": col_breakdown,
                    "debt_principal": debt,
                    "debt_usd": debt_usd,
                    "ltv_pct": ltv_pct,
                }
            )
    estimated_unindexed_markets.sort(key=lambda x: (x["chain"], x["protocol"]))

    # Включаем неиндексируемые DeFi-лендинги (например, Solana Jupiter Lend) в общие итоги портфеля и таблицу рынков
    total_debt_usd += unindexed_debt_usd

    # Включаем активы, находящиеся в пути в канонических L2 -> Ethereum мостах
    in_transit_assets_usd = ZERO
    for pb in pending_bridges or []:
        pb_base = pb.get("base_asset")
        pb_qty = to_decimal(pb.get("quantity"))
        if pb_qty <= ZERO:
            continue
        if pb_base:
            pb_val = pb_qty * prices_lookup.get(pb_base, ZERO)
            if pb_val <= ZERO:
                pb_val = to_decimal(pb.get("value_usd"))
        else:
            pb_val = to_decimal(pb.get("value_usd"))
            if pb_val <= ZERO:
                pb_val = pb_qty
        in_transit_assets_usd += pb_val
        add_asset(pb_base or (pb.get("symbol") or "").upper(), pb_val)

    for m in estimated_unindexed_markets:
        if m["debt_usd"] > ZERO:
            active_debt_markets.append(
                {
                    "chain": m["chain"],
                    "protocol": f"{m['protocol']}*",
                    "collateral_usd": m["collateral_usd"],
                    "collateral_breakdown": dict(m["collateral_breakdown"]),
                    "debt_usd": m["debt_usd"],
                    "ltv_pct": m["ltv_pct"],
                    "debt_tokens": m["debt_principal"],
                    "interest_est_usd": None,
                    "is_estimated": True,
                }
            )
    active_debt_markets.sort(key=lambda x: -x["ltv_pct"])

    gross_assets_usd = sum(asset_values_usd.values(), ZERO)
    net_equity_usd = gross_assets_usd - total_debt_usd
    overall_ltv_pct = (total_debt_usd / gross_assets_usd * Decimal("100")) if gross_assets_usd > ZERO else ZERO
    leverage = (gross_assets_usd / net_equity_usd) if net_equity_usd > ZERO else ZERO

    return {
        "gross_assets_usd": gross_assets_usd,
        "asset_values_usd": asset_values_usd,
        "total_debt_usd": total_debt_usd,
        "net_equity_usd": net_equity_usd,
        "overall_ltv_pct": overall_ltv_pct,
        "leverage": leverage,
        "total_interest_est_usd": total_interest_est,
        "active_debt_markets": active_debt_markets,
        "estimated_unindexed_markets": estimated_unindexed_markets,
        "unindexed_collateral_usd": unindexed_collateral_usd,
        "unindexed_debt_usd": unindexed_debt_usd,
        "in_transit_assets_usd": in_transit_assets_usd,
    }


def summarize_live_positions(
    raw_positions: list[dict[str, Any]],
    symbol_map: dict[str, str],
    contract_map: dict[str, str],
) -> tuple[dict[str, Decimal], dict[str, Decimal], list[dict[str, Any]]]:
    live_qty: dict[str, Decimal] = {}
    spot_prices: dict[str, Decimal] = {}
    breakdown: list[dict[str, Any]] = []

    for item in raw_positions:
        attrs = item.get("attributes") or {}
        finfo = attrs.get("fungible_info") or {}
        symbol = (finfo.get("symbol") or "").strip()
        chain = (((item.get("relationships") or {}).get("chain") or {}).get("data") or {}).get("id", "unknown").lower()
        pos_type = (attrs.get("position_type") or "wallet").lower()
        protocol = str(attrs.get("protocol") or "wallet")

        base = position_base_asset(finfo, chain, symbol_map, contract_map)
        if not base:
            continue

        qty_obj = attrs.get("quantity") or {}
        qty = to_decimal(qty_obj.get("numeric", qty_obj.get("float")))
        if pos_type == "loan":
            qty = -qty

        price = to_decimal(attrs.get("price"))
        value = to_decimal(attrs.get("value"))

        live_qty[base] = live_qty.get(base, ZERO) + qty
        if price > ZERO:
            spot_prices[base] = price

        breakdown.append(
            {
                "base": base,
                "chain": chain,
                "symbol": symbol,
                "protocol": protocol,
                "position_type": pos_type,
                "qty": qty,
                "value_usd": value,
            }
        )

    return live_qty, spot_prices, breakdown


def write_ledger_csv(path: Path, rows: list[LedgerRow]) -> None:
    fieldnames = [
        "timestamp",
        "chain",
        "tx_hash",
        "operation_type",
        "action",
        "base_asset",
        "symbols",
        "qty_delta",
        "usd_amount",
        "gas_usd",
        "effective_unit_price",
        "running_qty",
        "running_cost_usd",
        "running_avg_price",
        "note",
    ]
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow(
                {
                    "timestamp": r.timestamp,
                    "chain": r.chain,
                    "tx_hash": r.tx_hash,
                    "operation_type": r.operation_type,
                    "action": r.action,
                    "base_asset": r.base_asset,
                    "symbols": r.symbols,
                    "qty_delta": f"{r.qty_delta:.8f}",
                    "usd_amount": f"{r.usd_amount:.2f}",
                    "gas_usd": f"{r.gas_usd:.2f}",
                    "effective_unit_price": f"{r.effective_unit_price:.2f}",
                    "running_qty": f"{r.running_qty:.8f}",
                    "running_cost_usd": f"{r.running_cost_usd:.2f}",
                    "running_avg_price": f"{r.running_avg_price:.2f}",
                    "note": r.note,
                }
            )


def merge_chart_points(
    existing: list[list[float]],
    new_points: list[list[float]],
    max_age_days: int = 400,
    ref_ts: int | None = None,
) -> list[list[float]]:
    """Объединяет и уплотняет точки графика [[ts, price], ...], сохраняя историю до max_age_days."""
    by_ts: dict[int, float] = {}
    cutoff = (ref_ts or int(time.time())) - max_age_days * 86400
    for pt in existing:
        if len(pt) >= 2 and int(pt[0]) >= cutoff and float(pt[1]) > 0:
            by_ts[int(pt[0])] = float(pt[1])
    for pt in new_points:
        if len(pt) >= 2 and int(pt[0]) >= cutoff and float(pt[1]) > 0:
            by_ts[int(pt[0])] = float(pt[1])

    sorted_items = sorted(by_ts.items())
    # Чтобы кеш не раздувался: за последние 48ч оставляем точки не чаще раза в 30 мин, старше — не чаще раза в 6ч
    if not sorted_items:
        return []
    now_ts = sorted_items[-1][0]
    recent_cutoff = now_ts - 48 * 3600
    compacted: list[list[float]] = []
    last_kept_ts = -10**12
    for idx, (ts, price) in enumerate(sorted_items):
        is_edge = idx == 0 or idx == len(sorted_items) - 1
        min_step = 1800 if ts >= recent_cutoff else 6 * 3600
        if is_edge or (ts - last_kept_ts) >= min_step:
            compacted.append([ts, price])
            last_kept_ts = ts
    return compacted


def collect_tx_price_points(txs: list[ParsedTx]) -> dict[str, list[list[float]]]:
    """Строит резервные точки цен [[ts, price], ...] из самой истории транзакций (для офлайн --from-cache)."""
    by_base: dict[str, list[list[float]]] = {}
    for tx in txs:
        ts = int(tx.mined_at.timestamp())
        for t in tx.transfers:
            if not t.base_asset:
                continue
            price = t.price_usd
            if (price is None or price <= ZERO) and t.quantity > ZERO and t.value_usd > ZERO:
                price = t.value_usd / t.quantity
            if price is not None and price > ZERO:
                by_base.setdefault(t.base_asset, []).append([ts, float(price)])
    return {b: sorted(pts, key=lambda x: x[0]) for b, pts in by_base.items()}


def update_price_charts_cache(
    client: ZerionClient,
    bases: list[str],
    fungible_ids: dict[str, str],
    cached_charts: dict[str, Any],
    force_refresh: bool = False,
    day_ttl_seconds: int = 900,
    year_ttl_seconds: int = 6 * 3600,
) -> tuple[dict[str, Any], bool]:
    """
    Обновляет кеш графиков цен (charts/year + charts/day) только для выбранных топ-активов
    с учетом TTL, чтобы не дергать Zerion API лишний раз.
    Возвращает (updated_charts, changed).
    """
    updated = dict(cached_charts)
    now_dt = datetime.now(timezone.utc)
    now_ts = int(now_dt.timestamp())
    changed = False

    pending: list[tuple[str, str, dict[str, Any], list[list[float]], bool, bool]] = []
    for base in bases:
        fid = fungible_ids.get(base)
        if not fid:
            continue
        entry = dict(updated.get(base) or {})
        existing_pts: list[list[float]] = entry.get("points") or []

        last_year_str = entry.get("year_fetched_at")
        last_day_str = entry.get("day_fetched_at")
        need_year = force_refresh or not existing_pts or not last_year_str
        if not need_year and last_year_str:
            try:
                need_year = (now_dt - parse_iso_dt(last_year_str)).total_seconds() >= year_ttl_seconds
            except Exception:
                need_year = True

        need_day = force_refresh or not last_day_str
        if not need_day and last_day_str:
            try:
                need_day = (now_dt - parse_iso_dt(last_day_str)).total_seconds() >= day_ttl_seconds
            except Exception:
                need_day = True

        if need_year or need_day:
            pending.append((base, fid, entry, existing_pts, need_year, need_day))

    if pending:
        print(
            f"Обновляю кеш графиков цен для {', '.join(item[0] for item in pending)}...",
            file=sys.stderr,
        )

    for base, fid, entry, existing_pts, need_year, need_day in pending:
        new_pts: list[list[float]] = []
        if need_year:
            pts_y = client.fetch_fungible_chart(fid, "year")
            if pts_y:
                new_pts.extend(pts_y)
                entry["year_fetched_at"] = now_dt.isoformat()
        if need_day:
            pts_d = client.fetch_fungible_chart(fid, "day")
            if pts_d:
                new_pts.extend(pts_d)
                entry["day_fetched_at"] = now_dt.isoformat()

        if new_pts:
            entry["fungible_id"] = fid
            entry["points"] = merge_chart_points(existing_pts, new_pts, ref_ts=now_ts)
            updated[base] = entry
            changed = True

    return updated, changed


def lookup_price_at(
    points: list[list[float]],
    target_dt: datetime,
    max_tolerance_seconds: int,
) -> Decimal | None:
    """Находит ближайшую цену к target_dt в пределах max_tolerance_seconds."""
    if not points:
        return None
    target_ts = target_dt.timestamp()
    best_diff = float("inf")
    best_price: float | None = None
    for pt in points:
        diff = abs(float(pt[0]) - target_ts)
        if diff < best_diff:
            best_diff = diff
            best_price = float(pt[1])
    if best_price is None or best_diff > max_tolerance_seconds:
        return None
    return to_decimal(best_price)


def collect_debt_flow_events(
    txs: list[ParsedTx],
    discovered_lending_contracts: set[str],
) -> list[tuple[datetime, Decimal]]:
    """
    Возвращает хронологический список изменений тела долга в USD:
    +amt при займе стейблкоинов, -amt при погашении (Aave V3, Morpho, Jupiter/Kamino Lend).
    """
    events: list[tuple[datetime, Decimal]] = []
    for tx in txs:
        debt_in = [(t, debt_token_stable_symbol(t.symbol)) for t in tx.transfers if t.direction == "in" and debt_token_stable_symbol(t.symbol)]
        debt_out = [(t, debt_token_stable_symbol(t.symbol)) for t in tx.transfers if t.direction == "out" and debt_token_stable_symbol(t.symbol)]
        stable_in = [t for t in tx.transfers if t.direction == "in" and t.symbol.upper() in STABLECOIN_SYMBOLS]
        stable_out = [t for t in tx.transfers if t.direction == "out" and t.symbol.upper() in STABLECOIN_SYMBOLS]

        delta = ZERO
        if debt_in or debt_out:
            if stable_in or stable_out:
                delta += sum((t.quantity for t in stable_in), ZERO)
                delta -= sum((t.quantity for t in stable_out), ZERO)
            elif debt_in and debt_out:
                delta += sum((t.quantity for t, _ in debt_in), ZERO)
                delta -= sum((t.quantity for t, _ in debt_out), ZERO)
            elif debt_out:
                for t, sym in debt_out:
                    if not sym:
                        continue
                    same_atoken = [
                        x.quantity
                        for x in tx.transfers
                        if x.direction == "out"
                        and ATOKEN_GENERIC_RE.match(x.symbol)
                        and x.symbol.upper().endswith(sym)
                    ]
                    delta -= sum(same_atoken, ZERO) if same_atoken else t.quantity
        else:
            known_label = tx_matched_contract_label(tx, KNOWN_LENDING_CONTRACTS)
            is_morpho = tx.app_name.lower() == "morpho" or tx_touches_any_address(tx, discovered_lending_contracts)
            if (known_label or is_morpho) and (stable_in or stable_out):
                delta += sum((t.quantity for t in stable_in), ZERO)
                delta -= sum((t.quantity for t in stable_out), ZERO)

        if delta != ZERO:
            events.append((tx.mined_at, delta))
    return events


PERIOD_DEFINITIONS: list[tuple[str, int, int]] = [
    # (label, days, max_price_tolerance_seconds)
    ("24ч", 1, 12 * 3600),
    ("7д", 7, 36 * 3600),
    ("30д", 30, 5 * 86400),
    ("1г", 365, 14 * 86400),
]

QTY_AFFECTING_ACTIONS = {
    "DEX_BUY",
    "BUY_OVERRIDE",
    "RECEIVE_IN",
    "CROSS_CHAIN_BUY",
    "SWAP_BUY",
    "GMX_REDEEM",
    "LP_ACQUIRE",
    "LP_FEE_CLAIM",
    "DEFI_ACQUIRE",
    "ZAP_DUST",
    "DEX_SELL",
    "CROSS_CHAIN_SELL",
    "SWAP_SELL",
    "SEND_OUT",
    "COLLATERAL_REPAY",
    "BRIDGE",
    "BRIDGE_OVERRIDE",
    "WRAP_SWAP",
}

BUY_FLOW_ACTIONS = {
    "DEX_BUY",
    "BUY_OVERRIDE",
    "RECEIVE_IN",
    "CROSS_CHAIN_BUY",
    "SWAP_BUY",
    "GMX_REDEEM",
    "LP_ACQUIRE",
    "LP_FEE_CLAIM",
    "DEFI_ACQUIRE",
    "ZAP_DUST",
}

SELL_FLOW_ACTIONS = {
    "DEX_SELL",
    "CROSS_CHAIN_SELL",
    "SWAP_SELL",
    "SEND_OUT",
    "COLLATERAL_REPAY",
}


def calculate_period_performance(
    selected_bases: list[str],
    ledger: list[LedgerRow],
    txs: list[ParsedTx],
    live_qty: dict[str, Decimal],
    spot_prices: dict[str, Decimal],
    debt_summary: dict[str, Any] | None,
    discovered_lending_contracts: set[str],
    price_charts: dict[str, Any],
    ref_dt: datetime,
) -> dict[str, Any]:
    """
    Считает результаты портфеля и каждого топ-актива за 24ч, 7д, 30д и 1г:
    - реконструирует остаток монет и долг на начало периода (обратным ходом от текущих балансов);
    - отделяет рыночный PnL от чистых вводов/выводов собственного капитала;
    - считает доходность % по формуле Modified Dietz.
    """
    tx_price_fallback = collect_tx_price_points(txs)
    debt_events = collect_debt_flow_events(txs, discovered_lending_contracts)

    # Предпарсим события ledger с datetime
    parsed_ledger: list[tuple[datetime, LedgerRow]] = [
        (parse_iso_dt(r.timestamp), r) for r in ledger
    ]

    # Текущие итоговые показатели
    current_tracked_val = sum(
        (live_qty.get(b, ZERO) * spot_prices.get(b, ZERO) for b in selected_bases),
        ZERO,
    )
    if debt_summary:
        gross_now = debt_summary["gross_assets_usd"]
        debt_now = debt_summary["total_debt_usd"]
        nav_now = debt_summary["net_equity_usd"]
    else:
        gross_now = current_tracked_val
        debt_now = ZERO
        nav_now = current_tracked_val
    other_assets_val = max(ZERO, gross_now - current_tracked_val)

    used_tx_fallback = False
    portfolio_rows: list[dict[str, Any]] = []
    asset_rows: dict[str, dict[str, dict[str, Any]]] = {b: {} for b in selected_bases}

    for label, days, tol_s in PERIOD_DEFINITIONS:
        t0 = ref_dt - timedelta(days=days)
        span_s = max(1.0, (ref_dt - t0).total_seconds())

        v0_tracked = ZERO
        total_pnl = ZERO
        total_asset_net_invested = ZERO
        weighted_own_flows = ZERO
        period_missing_price = False

        for base in selected_bases:
            q_now = live_qty.get(base, ZERO)
            p_now = spot_prices.get(base, ZERO)
            v_now = q_now * p_now

            # События актива за период (t0, ref_dt]
            qty_delta_sum = ZERO
            net_invested = ZERO
            for ev_dt, row in parsed_ledger:
                if row.base_asset != base or ev_dt <= t0 or ev_dt > ref_dt:
                    continue
                if row.action in QTY_AFFECTING_ACTIONS:
                    qty_delta_sum += row.qty_delta
                if row.action in BUY_FLOW_ACTIONS:
                    net_invested += row.usd_amount
                    w = Decimal(str(max(0.0, min(1.0, (ref_dt - ev_dt).total_seconds() / span_s))))
                    weighted_own_flows += row.usd_amount * w
                elif row.action in SELL_FLOW_ACTIONS:
                    net_invested -= row.usd_amount
                    w = Decimal(str(max(0.0, min(1.0, (ref_dt - ev_dt).total_seconds() / span_s))))
                    weighted_own_flows -= row.usd_amount * w

            q0 = max(ZERO, q_now - qty_delta_sum)

            # Ищем цену на момент t0: сначала в кеше графиков Zerion, затем в истории транзакций
            chart_pts = (price_charts.get(base) or {}).get("points") or []
            p0 = lookup_price_at(chart_pts, t0, tol_s)
            if p0 is None:
                p0 = lookup_price_at(tx_price_fallback.get(base) or [], t0, max(tol_s, 14 * 86400))
                if p0 is not None:
                    used_tx_fallback = True
            if p0 is None:
                if q0 == ZERO and q_now > ZERO:
                    # Актив впервые появился уже внутри периода -> v0 = 0
                    p0 = ZERO
                else:
                    period_missing_price = True
                    asset_rows[base][label] = {"price_pct": None, "pnl_usd": None}
                    continue

            v0 = q0 * p0
            pnl = (v_now - v0) - net_invested
            price_pct = ((p_now / p0 - Decimal("1")) * Decimal("100")) if (p0 > ZERO and p_now > ZERO) else None

            v0_tracked += v0
            total_pnl += pnl
            total_asset_net_invested += net_invested
            asset_rows[base][label] = {
                "price_pct": price_pct,
                "pnl_usd": pnl,
                "p0": p0,
                "q0": q0,
            }

        # Изменение долга за период (t0, ref_dt]
        debt_delta = ZERO
        for d_dt, d_amt in debt_events:
            if t0 < d_dt <= ref_dt:
                debt_delta += d_amt
                w = Decimal(str(max(0.0, min(1.0, (ref_dt - d_dt).total_seconds() / span_s))))
                weighted_own_flows -= d_amt * w

        debt_0 = max(ZERO, debt_now - debt_delta)
        nav_0 = v0_tracked + other_assets_val - debt_0
        net_own_flow = total_asset_net_invested - debt_delta

        # Доходность % по Modified Dietz
        dietz_base = nav_0 + weighted_own_flows
        if dietz_base <= ZERO:
            dietz_base = max(nav_0, abs(net_own_flow), nav_now)
        ret_pct = (total_pnl / dietz_base * Decimal("100")) if (dietz_base > ZERO and not period_missing_price) else None

        portfolio_rows.append(
            {
                "label": label,
                "nav_0": None if period_missing_price else nav_0,
                "nav_now": nav_now,
                "net_own_flow": net_own_flow,
                "pnl_usd": None if period_missing_price else total_pnl,
                "ret_pct": ret_pct,
            }
        )

    return {
        "ref_dt": ref_dt,
        "portfolio_rows": portfolio_rows,
        "asset_rows": asset_rows,
        "used_tx_fallback": used_tx_fallback,
    }


def select_top_assets(
    states: dict[str, AssetState],
    live_qty: dict[str, Decimal] | None,
    spot_prices: dict[str, Decimal] | None,
    top_n: int = 10,
    min_usd: Decimal = Decimal("100"),
) -> tuple[list[str], list[str]]:
    """
    Отбирает активы для отображения в итогах портфеля:
    - фильтрует по порогу max(себестоимость остатка, текущая стоимость) >= min_usd;
    - сортирует по убыванию текущей себестоимости остатка (затем по текущей стоимости);
    - оставляет не более top_n (если top_n > 0).
    Возвращает (selected_bases, hidden_bases).
    """
    all_bases = set(states.keys()) | (set(live_qty.keys()) if live_qty else set())
    scored: list[tuple[Decimal, Decimal, str]] = []
    hidden: list[str] = []

    for base in sorted(all_bases):
        st = states.get(base, AssetState(asset=base))
        actual = (live_qty or {}).get(base, ZERO)
        spot = (spot_prices or {}).get(base, ZERO)
        current_val = (actual * spot) if (actual > ZERO and spot > ZERO) else ZERO
        cost_basis = st.total_cost_usd
        relevance = max(cost_basis, current_val)

        if relevance < min_usd or (st.quantity <= ZERO and actual <= ZERO and min_usd == ZERO):
            if st.quantity > ZERO or actual > ZERO or st.total_bought_qty > ZERO:
                hidden.append(base)
            continue
        scored.append((cost_basis, current_val, base))

    scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
    if top_n > 0 and len(scored) > top_n:
        hidden.extend(x[2] for x in scored[top_n:])
        scored = scored[:top_n]

    return [x[2] for x in scored], sorted(set(hidden))


DEFAULT_CGS_TARGET_LTV_PCT = Decimal("50")
DEFAULT_CGS_MIN_HF = Decimal("1.3")
DEFAULT_CGS_TARGET_HF = Decimal("1.5")
DEFAULT_CGS_GM_TRIGGERS_PCT = (Decimal("7"), Decimal("15"), Decimal("30"))

# Ориентировочные пороги ликвидации (Liquidation Threshold / LLTV) по протоколу и активу.
# Можно переопределить точно для любого рынка в overrides.json -> cgs.liquidation_thresholds.
DEFAULT_LIQUIDATION_THRESHOLDS: dict[str, dict[str, Decimal]] = {
    "morpho": {"BTC": Decimal("0.86"), "ETH": Decimal("0.86"), "*": Decimal("0.86")},
    "aave v3": {
        "ETH": Decimal("0.825"),
        "BTC": Decimal("0.78"),
        "GOLD": Decimal("0.75"),
        "STABLE": Decimal("0.78"),
        "*": Decimal("0.75"),
    },
    "aave v2": {"ETH": Decimal("0.825"), "BTC": Decimal("0.75"), "*": Decimal("0.75")},
    "jupiter lend": {
        "JLP": Decimal("0.85"),
        "SOL": Decimal("0.85"),
        "BTC": Decimal("0.85"),
        "ETH": Decimal("0.85"),
        "*": Decimal("0.80"),
    },
    "kamino lend": {"SOL": Decimal("0.80"), "JLP": Decimal("0.80"), "*": Decimal("0.78")},
    "fluid": {"BTC": Decimal("0.80"), "ETH": Decimal("0.85"), "*": Decimal("0.80")},
    "compound": {"BTC": Decimal("0.77"), "ETH": Decimal("0.83"), "*": Decimal("0.78")},
    "compound v3": {"BTC": Decimal("0.77"), "ETH": Decimal("0.83"), "*": Decimal("0.78")},
    "spark": {"ETH": Decimal("0.825"), "BTC": Decimal("0.78"), "*": Decimal("0.75")},
}

KNOWN_CLMM_LP_HINTS = (
    "uniswap",
    "aerodrome",
    "pancakeswap",
    "raydium",
    "orca",
    "meteora",
    "velodrome",
    "camelot",
    "sushiswap",
    "balancer",
    "curve",
)

GM_SYMBOL_ASSET_RE = re.compile(r"^GM:\s*([A-Z0-9]+)(?:/|$)", re.IGNORECASE)


def parse_cgs_config(overrides: dict[str, Any]) -> dict[str, Any]:
    """Параметры анализа Capital Growth System из overrides.json -> cgs."""
    raw = overrides.get("cgs")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("cgs должен быть объектом с настройками Capital Growth System")

    target_ltv_pct = to_decimal(raw.get("target_ltv_pct", DEFAULT_CGS_TARGET_LTV_PCT), Decimal("NaN"))
    if not target_ltv_pct.is_finite() or not (ZERO < target_ltv_pct < Decimal("100")):
        raise ValueError("cgs.target_ltv_pct должен быть числом в диапазоне (0, 100)")

    min_hf = to_decimal(raw.get("min_hf", DEFAULT_CGS_MIN_HF), Decimal("NaN"))
    if not min_hf.is_finite() or min_hf <= Decimal("1"):
        raise ValueError("cgs.min_hf должен быть числом больше 1")

    target_hf = to_decimal(raw.get("target_hf", DEFAULT_CGS_TARGET_HF), Decimal("NaN"))
    if not target_hf.is_finite() or target_hf < min_hf:
        raise ValueError("cgs.target_hf должен быть числом >= cgs.min_hf")

    raw_triggers = raw.get("gm_triggers_pct", list(DEFAULT_CGS_GM_TRIGGERS_PCT))
    if not isinstance(raw_triggers, list) or not raw_triggers:
        raise ValueError("cgs.gm_triggers_pct должен быть непустым списком процентов")
    gm_triggers_pct: list[Decimal] = []
    for item in raw_triggers:
        v = to_decimal(item, Decimal("NaN"))
        if not v.is_finite() or not (ZERO < v < Decimal("100")):
            raise ValueError(f"cgs.gm_triggers_pct: некорректный триггер {item!r}")
        gm_triggers_pct.append(v)
    gm_triggers_pct.sort()

    raw_lts = raw.get("liquidation_thresholds") or {}
    if not isinstance(raw_lts, dict):
        raise ValueError("cgs.liquidation_thresholds должен быть объектом вида {'chain:protocol': 0.85}")
    lt_overrides: dict[str, Decimal] = {}
    for key, val in raw_lts.items():
        norm_key = str(key).strip().lower()
        v = to_decimal(val, Decimal("NaN"))
        if not v.is_finite() or v <= ZERO:
            raise ValueError(f"cgs.liquidation_thresholds[{key!r}]: ожидается положительное число")
        if v > Decimal("1"):
            v = v / Decimal("100")
        if not (ZERO < v <= Decimal("1")):
            raise ValueError(f"cgs.liquidation_thresholds[{key!r}]: значение должно быть в (0, 1] или (0, 100]")
        lt_overrides[norm_key] = v

    return {
        "target_ltv_pct": target_ltv_pct,
        "min_hf": min_hf,
        "target_hf": target_hf,
        "gm_triggers_pct": gm_triggers_pct,
        "liquidation_thresholds": lt_overrides,
    }


def estimate_market_liquidation_threshold(
    chain: str,
    protocol: str,
    collateral_breakdown: dict[str, Decimal],
    lt_overrides: dict[str, Decimal],
) -> tuple[Decimal, bool]:
    """
    Возвращает (weighted_lt, is_override) для лендинг-рынка.
    Сначала проверяет точное переопределение в cgs.liquidation_thresholds ('chain:protocol' или 'protocol').
    """
    proto_clean = protocol.rstrip("*").strip().lower()
    chain_l = chain.strip().lower()
    for key in (f"{chain_l}:{proto_clean}", proto_clean):
        if key in lt_overrides:
            return lt_overrides[key], True

    proto_table = DEFAULT_LIQUIDATION_THRESHOLDS.get(proto_clean, {})
    default_lt = proto_table.get("*", Decimal("0.80"))

    total_val = ZERO
    weighted_sum = ZERO
    for asset_key, val in collateral_breakdown.items():
        if val <= ZERO:
            continue
        u = asset_key.upper()
        if u in proto_table:
            tok_lt = proto_table[u]
        elif u in STABLECOIN_SYMBOLS or _canonical_stable_family(u) in {"USDT", "USDC"}:
            tok_lt = proto_table.get("STABLE", default_lt)
        else:
            tok_lt = default_lt
        weighted_sum += val * tok_lt
        total_val += val

    if total_val > ZERO:
        return weighted_sum / total_val, False
    return default_lt, False


def _is_clmm_lp_protocol(protocol_lower: str) -> bool:
    return protocol_lower in KNOWN_LP_APPS or any(h in protocol_lower for h in KNOWN_CLMM_LP_HINTS)


def summarize_gm_layers(
    txs: list[ParsedTx],
    raw_positions: list[dict[str, Any]],
    spot_prices: dict[str, Decimal],
    symbol_map: dict[str, str],
    contract_map: dict[str, str],
    gm_triggers_pct: list[Decimal],
    price_charts: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """
    Реконструирует открытые слои GM-пулов (GMX V2) по методу FIFO из истории транзакций
    и сопоставляет их с текущими позициями Zerion и триггерами CGS (-7% / -15% / -30%).
    """
    # 1. Текущие живые GMX-позиции (Zerion раскладывает GM-пул на 2 токена с общим pool_address)
    live_pools: dict[tuple[str, str], dict[str, Any]] = {}
    for item in raw_positions:
        attrs = item.get("attributes") or {}
        pos_type = (attrs.get("position_type") or "wallet").lower()
        if pos_type == "loan":
            continue
        protocol = str(attrs.get("protocol") or "")
        if not protocol.lower().startswith("gmx"):
            continue
        chain = (((item.get("relationships") or {}).get("chain") or {}).get("data") or {}).get("id", "unknown").lower()
        pool_addr = normalize_id(str(attrs.get("pool_address") or ""))
        if not pool_addr:
            continue
        finfo = attrs.get("fungible_info") or {}
        sym = (finfo.get("symbol") or "").strip().upper()
        base = position_base_asset(finfo, chain, symbol_map, contract_map)
        qty_obj = attrs.get("quantity") or {}
        qty = to_decimal(qty_obj.get("numeric", qty_obj.get("float")))
        val = to_decimal(attrs.get("value"))
        price = to_decimal(attrs.get("price"))
        rec = live_pools.setdefault(
            (chain, pool_addr),
            {
                "chain": chain,
                "pool_address": pool_addr,
                "name": str(attrs.get("name") or f"{protocol} Pool"),
                "live_usd": ZERO,
                "tokens": {},
                "underlying_base": None,
                "live_underlying_price": ZERO,
            },
        )
        rec["live_usd"] += val
        if sym:
            prev_q, prev_v = rec["tokens"].get(sym, (ZERO, ZERO))
            rec["tokens"][sym] = (prev_q + qty, prev_v + val)
        if sym not in STABLECOIN_SYMBOLS and _canonical_stable_family(sym) not in {"USDT", "USDC"}:
            if base:
                rec["underlying_base"] = base
            elif sym:
                rec["underlying_base"] = sym
            if price > ZERO:
                rec["live_underlying_price"] = price

    # 2. Склеиваем пары депозитов и погашений GM для определения вложенной суммы и базового актива
    keeper_fee_limit = Decimal("0.01")
    dep_sends: list[tuple[int, ParsedTx, Decimal]] = []
    dep_recvs: list[tuple[int, ParsedTx]] = []
    red_sends: list[tuple[int, ParsedTx, str]] = []
    red_recvs: list[tuple[int, ParsedTx]] = []

    for idx, tx in enumerate(txs):
        gm_out = [t for t in tx.transfers if t.direction == "out" and is_gm_token(t.symbol)]
        gm_in = [t for t in tx.transfers if t.direction == "in" and is_gm_token(t.symbol)]
        eth_out = [t for t in tx.transfers if t.direction == "out" and t.symbol.upper() == "ETH"]
        tracked_out = [t for t in tx.transfers if t.direction == "out" and t.base_asset is not None]
        tracked_in = [t for t in tx.transfers if t.direction == "in" and t.base_asset is not None]
        other_out = [
            t for t in tx.transfers
            if t.direction == "out" and t.base_asset is None and not is_gm_token(t.symbol)
        ]

        if tx.operation_type == "send":
            eth_fee_q = sum((t.quantity for t in eth_out), ZERO)
            if gm_out and not gm_in:
                pool_addr = gm_out[0].contract_address or gm_out[0].symbol.upper()
                red_sends.append((idx, tx, pool_addr))
            elif (
                other_out
                and not gm_out
                and not gm_in
                and eth_out
                and eth_fee_q <= keeper_fee_limit
                and len(tracked_out) == len(eth_out)
            ):
                dep_usd = sum((t.value_usd for t in other_out), ZERO)
                dep_sends.append((idx, tx, dep_usd))
        elif tx.operation_type == "receive":
            if gm_in and not gm_out:
                dep_recvs.append((idx, tx))
            elif not gm_in and not gm_out and tracked_in:
                red_recvs.append((idx, tx))

    paired_deposit_by_recv: dict[int, tuple[ParsedTx, Decimal]] = {}
    used_dep_sends: set[int] = set()
    for r_idx, r_tx in dep_recvs:
        best: tuple[float, int, ParsedTx, Decimal] | None = None
        for s_idx, s_tx, dep_usd in dep_sends:
            if s_idx in used_dep_sends or s_tx.chain != r_tx.chain:
                continue
            dt_s = (r_tx.mined_at - s_tx.mined_at).total_seconds()
            if 0 <= dt_s <= 120 and (best is None or dt_s < best[0]):
                best = (dt_s, s_idx, s_tx, dep_usd)
        if best is not None:
            _, s_idx, s_tx, dep_usd = best
            used_dep_sends.add(s_idx)
            paired_deposit_by_recv[r_idx] = (s_tx, dep_usd)

    inferred_base_by_pool: dict[tuple[str, str], str] = {}
    used_red_recvs: set[int] = set()
    for s_idx, s_tx, pool_addr in red_sends:
        best_r: tuple[float, int, ParsedTx] | None = None
        for r_idx, r_tx in red_recvs:
            if r_idx in used_red_recvs or r_tx.chain != s_tx.chain:
                continue
            dt_s = (r_tx.mined_at - s_tx.mined_at).total_seconds()
            if 0 <= dt_s <= 120 and (best_r is None or dt_s < best_r[0]):
                best_r = (dt_s, r_idx, r_tx)
        if best_r is not None:
            _, r_idx, r_tx = best_r
            used_red_recvs.add(r_idx)
            # Исключаем dust refund ETH кипера
            candidates = [
                t for t in r_tx.transfers
                if t.direction == "in" and t.base_asset and not (t.symbol.upper() == "ETH" and t.quantity <= keeper_fee_limit)
            ]
            if candidates:
                top_tr = max(candidates, key=lambda t: t.value_usd)
                if top_tr.base_asset:
                    inferred_base_by_pool[(s_tx.chain, pool_addr)] = top_tr.base_asset

    # 3. FIFO-слои по каждому (chain, gm_contract)
    lots_by_pool: dict[tuple[str, str], list[dict[str, Any]]] = {}
    symbol_by_pool: dict[tuple[str, str], str] = {}
    for idx, tx in enumerate(txs):
        for tr in tx.transfers:
            if not is_gm_token(tr.symbol):
                continue
            pool_addr = tr.contract_address or tr.symbol.upper()
            pkey = (tx.chain, pool_addr)
            symbol_by_pool.setdefault(pkey, tr.symbol)
            if tr.direction == "in":
                paired_tx: ParsedTx | None = None
                if idx in paired_deposit_by_recv:
                    paired_tx, dep_usd = paired_deposit_by_recv[idx]
                else:
                    non_gm_out = [
                        x for x in tx.transfers
                        if x.direction == "out" and not is_gm_token(x.symbol)
                        and not (x.symbol.upper() == "ETH" and x.quantity <= keeper_fee_limit)
                    ]
                    dep_usd = sum((x.value_usd for x in non_gm_out), ZERO)
                lots_by_pool.setdefault(pkey, []).append(
                    {
                        "opened_at": tx.mined_at,
                        "tx_hash": tx.tx_hash,
                        "gm_qty_orig": tr.quantity,
                        "gm_qty_rem": tr.quantity,
                        "cost_usd_orig": dep_usd,
                        "tx": tx,
                        "paired_tx": paired_tx,
                    }
                )
            elif tr.direction == "out":
                rem_to_consume = tr.quantity
                pool_lots = lots_by_pool.get(pkey) or []
                while rem_to_consume > Decimal("0.000001") and pool_lots:
                    head = pool_lots[0]
                    take = min(head["gm_qty_rem"], rem_to_consume)
                    head["gm_qty_rem"] -= take
                    rem_to_consume -= take
                    if head["gm_qty_rem"] <= Decimal("0.000001"):
                        pool_lots.pop(0)

    tx_price_fallback = collect_tx_price_points(txs)
    charts = price_charts or {}

    def find_entry_price(base: str | None, lot: dict[str, Any]) -> Decimal | None:
        if not base:
            return None
        for src_tx in (lot["tx"], lot["paired_tx"]):
            if src_tx is None:
                continue
            for t in src_tx.transfers:
                if t.base_asset == base:
                    if t.price_usd is not None and t.price_usd > ZERO:
                        return t.price_usd
                    if t.quantity > ZERO and t.value_usd > ZERO:
                        return t.value_usd / t.quantity
        chart_pts = (charts.get(base) or {}).get("points") or []
        p = lookup_price_at(chart_pts, lot["opened_at"], 36 * 3600)
        if p is not None and p > ZERO:
            return p
        p = lookup_price_at(tx_price_fallback.get(base) or [], lot["opened_at"], 14 * 86400)
        if p is not None and p > ZERO:
            return p
        return None

    all_pool_keys = sorted(set(live_pools.keys()) | set(lots_by_pool.keys()))
    result: list[dict[str, Any]] = []
    for pkey in all_pool_keys:
        chain, pool_addr = pkey
        live = live_pools.get(pkey)
        open_lots = [l for l in (lots_by_pool.get(pkey) or []) if l["gm_qty_rem"] > Decimal("0.01")]
        total_gm = sum((l["gm_qty_rem"] for l in open_lots), ZERO)
        live_usd = live["live_usd"] if live else ZERO
        if total_gm <= Decimal("0.01") and live_usd < Decimal("1"):
            continue

        underlying_base = (live["underlying_base"] if live else None) or inferred_base_by_pool.get(pkey)
        if not underlying_base:
            m_sym = GM_SYMBOL_ASSET_RE.match(symbol_by_pool.get(pkey, ""))
            if m_sym:
                underlying_base = symbol_map.get(m_sym.group(1).upper(), m_sym.group(1).upper())

        spot = ZERO
        if live and live["live_underlying_price"] > ZERO:
            spot = live["live_underlying_price"]
        elif underlying_base:
            spot = spot_prices.get(underlying_base, ZERO)

        pool_name = (
            live["name"]
            if live
            else (f"GMX V2 {underlying_base}/USDC" if underlying_base else f"GMX V2 ({pool_addr[:10]}...)")
        )

        layers_out: list[dict[str, Any]] = []
        for lot in open_lots:
            ratio = (lot["gm_qty_rem"] / lot["gm_qty_orig"]) if lot["gm_qty_orig"] > ZERO else ZERO
            cost_rem = lot["cost_usd_orig"] * ratio
            entry_p = find_entry_price(underlying_base, lot)
            chg_pct = ((spot / entry_p - Decimal("1")) * Decimal("100")) if (entry_p and entry_p > ZERO and spot > ZERO) else None
            triggers: list[dict[str, Any]] = []
            if entry_p and entry_p > ZERO:
                for drop_pct in gm_triggers_pct:
                    trig_p = entry_p * (Decimal("1") - drop_pct / Decimal("100"))
                    triggers.append(
                        {
                            "drop_pct": drop_pct,
                            "price": trig_p,
                            "hit": spot > ZERO and spot <= trig_p,
                        }
                    )
            layers_out.append(
                {
                    "opened_at": lot["opened_at"].strftime("%Y-%m-%d"),
                    "gm_qty_rem": lot["gm_qty_rem"],
                    "gm_qty_orig": lot["gm_qty_orig"],
                    "cost_usd_rem": cost_rem,
                    "entry_price": entry_p,
                    "price_change_pct": chg_pct,
                    "triggers": triggers,
                    "tx_hash": lot["tx_hash"],
                }
            )

        result.append(
            {
                "chain": chain,
                "pool_address": pool_addr,
                "name": pool_name,
                "underlying_base": underlying_base,
                "spot_price": spot,
                "total_gm_qty": total_gm,
                "live_usd": live_usd,
                "tokens": dict(live["tokens"]) if live else {},
                "layers": layers_out,
            }
        )

    result.sort(key=lambda r: (-r["live_usd"], r["chain"], r["name"]))
    return result


def summarize_cgs(
    txs: list[ParsedTx],
    raw_positions: list[dict[str, Any]],
    debt_summary: dict[str, Any],
    spot_prices: dict[str, Decimal],
    symbol_map: dict[str, str],
    contract_map: dict[str, str],
    cgs_config: dict[str, Any],
    price_charts: dict[str, Any] | None = None,
    pending_bridges: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Рассчитывает аналитику по модели Capital Growth System (CGS):
    - распределение активов по 3 зонам (Growth / Yield / Stability + кошелёк);
    - ориентировочный Health Factor, запас до ликвидации и план погашения по каждому рынку;
    - открытые FIFO-слои GM-пулов (GMX V2) и триггеры падения (-7% / -15% / -30%).
    """
    active_debt_keys: set[tuple[str, str]] = {
        (m["chain"].lower(), m["protocol"].rstrip("*").strip().lower())
        for m in (debt_summary.get("active_debt_markets") or [])
    }

    # Определяем пулы ликвидности с волатильными активами (чтобы обе половины пары BTC/USDC попали в Yield,
    # а чисто стейбловые пулы USDC/USDT — в Stability).
    volatile_pool_keys: set[tuple[str, str, str]] = set()
    for item in raw_positions:
        attrs = item.get("attributes") or {}
        if (attrs.get("position_type") or "wallet").lower() == "loan":
            continue
        pool_addr = normalize_id(str(attrs.get("pool_address") or ""))
        if not pool_addr:
            continue
        chain = (((item.get("relationships") or {}).get("chain") or {}).get("data") or {}).get("id", "unknown").lower()
        proto_l = str(attrs.get("protocol") or "wallet").lower()
        sym = ((attrs.get("fungible_info") or {}).get("symbol") or "").strip().upper()
        if sym and sym not in STABLECOIN_SYMBOLS and _canonical_stable_family(sym) not in {"USDT", "USDC"}:
            volatile_pool_keys.add((chain, proto_l, pool_addr))

    growth_usd = ZERO
    yield_gm_usd = ZERO
    yield_lp_usd = ZERO
    yield_other_usd = ZERO
    stability_wallet_usd = ZERO
    stability_defi_usd = ZERO
    wallet_other_usd = ZERO

    for item in raw_positions:
        attrs = item.get("attributes") or {}
        pos_type = (attrs.get("position_type") or "wallet").lower()
        if pos_type == "loan":
            continue
        value = to_decimal(attrs.get("value"))
        if value <= ZERO:
            continue
        chain = (((item.get("relationships") or {}).get("chain") or {}).get("data") or {}).get("id", "unknown").lower()
        proto_l = str(attrs.get("protocol") or "wallet").lower()
        sym = ((attrs.get("fungible_info") or {}).get("symbol") or "").strip().upper()
        pool_addr = normalize_id(str(attrs.get("pool_address") or ""))
        is_stable = sym in STABLECOIN_SYMBOLS or _canonical_stable_family(sym) in {"USDT", "USDC"}

        if (chain, proto_l) in active_debt_keys and pos_type in {"deposit", "staked", "locked"}:
            growth_usd += value
        elif proto_l.startswith("gmx"):
            yield_gm_usd += value
        elif _is_clmm_lp_protocol(proto_l) or pos_type in {"liquidity", "lp"}:
            if is_stable and (not pool_addr or (chain, proto_l, pool_addr) not in volatile_pool_keys):
                stability_defi_usd += value
            else:
                yield_lp_usd += value
        elif is_stable:
            if pos_type == "wallet":
                stability_wallet_usd += value
            else:
                stability_defi_usd += value
        elif proto_l != "wallet" and pos_type in {"deposit", "staked", "locked"}:
            if proto_l in KNOWN_LENDING_APPS:
                growth_usd += value
            else:
                yield_other_usd += value
        else:
            wallet_other_usd += value

    # Неиндексируемые лендинги (например, Solana Jupiter Lend)
    growth_usd += to_decimal(debt_summary.get("unindexed_collateral_usd"))

    # Активы в пути в каноническом L2->L1 мосту
    for pb in pending_bridges or []:
        pb_qty = to_decimal(pb.get("quantity"))
        if pb_qty <= ZERO:
            continue
        pb_base = pb.get("base_asset")
        pb_sym = (pb.get("symbol") or "").upper()
        if pb_base:
            pb_val = pb_qty * spot_prices.get(pb_base, ZERO)
            if pb_val <= ZERO:
                pb_val = to_decimal(pb.get("value_usd"))
        else:
            pb_val = to_decimal(pb.get("value_usd"))
            if pb_val <= ZERO:
                pb_val = pb_qty
        if pb_sym in STABLECOIN_SYMBOLS or _canonical_stable_family(pb_sym) in {"USDT", "USDC"}:
            stability_defi_usd += pb_val
        else:
            wallet_other_usd += pb_val

    yield_total_usd = yield_gm_usd + yield_lp_usd + yield_other_usd
    stability_total_usd = stability_wallet_usd + stability_defi_usd
    gross_usd = debt_summary.get("gross_assets_usd", ZERO)
    total_debt_usd = debt_summary.get("total_debt_usd", ZERO)

    target_ltv_pct = cgs_config["target_ltv_pct"]
    min_hf = cgs_config["min_hf"]
    target_hf = cgs_config["target_hf"]
    lt_overrides = cgs_config["liquidation_thresholds"]

    market_risks: list[dict[str, Any]] = []
    total_repay_to_target_hf = ZERO
    total_repay_to_target_ltv_markets = ZERO
    active_col_total = ZERO

    for m in debt_summary.get("active_debt_markets") or []:
        col = m["collateral_usd"]
        debt = m["debt_usd"]
        active_col_total += col
        lt, lt_is_override = estimate_market_liquidation_threshold(
            m["chain"],
            m["protocol"],
            m.get("collateral_breakdown") or {},
            lt_overrides,
        )
        est_hf = ((col * lt) / debt) if debt > ZERO else ZERO
        drop_to_liq_pct = max(ZERO, (Decimal("1") - Decimal("1") / est_hf) * Decimal("100")) if est_hf > ZERO else ZERO
        repay_hf = max(ZERO, debt - (col * lt) / target_hf)
        repay_ltv = max(ZERO, debt - col * (target_ltv_pct / Decimal("100")))
        total_repay_to_target_hf += repay_hf
        total_repay_to_target_ltv_markets += repay_ltv

        if est_hf < min_hf:
            status = "CRIT"
        elif est_hf < target_hf or m["ltv_pct"] > target_ltv_pct:
            status = "WARN"
        else:
            status = "OK"

        market_risks.append(
            {
                "chain": m["chain"],
                "protocol": m["protocol"],
                "collateral_usd": col,
                "debt_usd": debt,
                "ltv_pct": m["ltv_pct"],
                "est_lt": lt,
                "lt_is_override": lt_is_override,
                "est_hf": est_hf,
                "drop_to_liq_pct": drop_to_liq_pct,
                "repay_to_target_hf": repay_hf,
                "repay_to_target_ltv": repay_ltv,
                "status": status,
                "is_estimated": bool(m.get("is_estimated")),
            }
        )

    market_risks.sort(key=lambda r: (r["est_hf"], -r["ltv_pct"]))

    coll_ltv_pct = (total_debt_usd / active_col_total * Decimal("100")) if active_col_total > ZERO else ZERO
    target_ltv_frac = target_ltv_pct / Decimal("100")
    net_repay_to_target_ltv = max(ZERO, total_debt_usd - active_col_total * target_ltv_frac)
    rally_to_target_ltv_pct = (
        max(ZERO, (total_debt_usd / (active_col_total * target_ltv_frac) - Decimal("1")) * Decimal("100"))
        if active_col_total > ZERO and target_ltv_frac > ZERO
        else ZERO
    )

    gm_pools = summarize_gm_layers(
        txs=txs,
        raw_positions=raw_positions,
        spot_prices=spot_prices,
        symbol_map=symbol_map,
        contract_map=contract_map,
        gm_triggers_pct=cgs_config["gm_triggers_pct"],
        price_charts=price_charts,
    )

    return {
        "config": cgs_config,
        "gross_assets_usd": gross_usd,
        "total_debt_usd": total_debt_usd,
        "zones": {
            "growth_usd": growth_usd,
            "yield_total_usd": yield_total_usd,
            "yield_gm_usd": yield_gm_usd,
            "yield_lp_usd": yield_lp_usd,
            "yield_other_usd": yield_other_usd,
            "stability_total_usd": stability_total_usd,
            "stability_wallet_usd": stability_wallet_usd,
            "stability_defi_usd": stability_defi_usd,
            "wallet_other_usd": wallet_other_usd,
            "yield_vs_debt_pct": (yield_total_usd / total_debt_usd * Decimal("100")) if total_debt_usd > ZERO else ZERO,
            "collateral_ltv_pct": coll_ltv_pct,
        },
        "market_risks": market_risks,
        "total_repay_to_target_hf": total_repay_to_target_hf,
        "total_repay_to_target_ltv_markets": total_repay_to_target_ltv_markets,
        "net_repay_to_target_ltv": net_repay_to_target_ltv,
        "rally_to_target_ltv_pct": rally_to_target_ltv_pct,
        "gm_pools": gm_pools,
    }


def print_cgs_summary(cgs: dict[str, Any]) -> None:
    gross = cgs["gross_assets_usd"]
    if gross <= ZERO:
        return
    cfg = cgs["config"]
    z = cgs["zones"]
    debt = cgs["total_debt_usd"]
    min_hf = cfg["min_hf"]
    target_hf = cfg["target_hf"]
    target_ltv = cfg["target_ltv_pct"]

    def fmt_share(val: Decimal) -> str:
        pct = val * Decimal("100") / gross
        return "<0.01%" if ZERO < pct < Decimal("0.005") else f"{pct:.2f}%"

    print("\n" + "-" * 72)
    print("АНАЛИТИКА CAPITAL GROWTH SYSTEM (CGS)")
    print("-" * 72)
    print("  1. Зоны портфеля (от Gross Assets):")
    print(f"    Growth (залоги)      ${z['growth_usd']:>11,.2f}  ({fmt_share(z['growth_usd']):>7})  LTV залогов: {z['collateral_ltv_pct']:.1f}% (цель ≤{target_ltv:.0f}%)")
    yield_detail = f"GM ${z['yield_gm_usd']:,.0f}, CLMM/LP ${z['yield_lp_usd']:,.0f}"
    if z["yield_other_usd"] >= Decimal("1"):
        yield_detail += f", проч. ${z['yield_other_usd']:,.0f}"
    debt_cov = f" | {z['yield_vs_debt_pct']:.1f}% от долга" if debt > ZERO else ""
    print(f"    Yield (GM/CLMM)      ${z['yield_total_usd']:>11,.2f}  ({fmt_share(z['yield_total_usd']):>7})  {yield_detail}{debt_cov}")
    stab_detail = f"кошелёк ${z['stability_wallet_usd']:,.0f}, DeFi ${z['stability_defi_usd']:,.0f}"
    print(f"    Stability (стейблы)  ${z['stability_total_usd']:>11,.2f}  ({fmt_share(z['stability_total_usd']):>7})  {stab_detail}")
    if z["wallet_other_usd"] >= Decimal("0.01"):
        print(f"    Кошелёк / Прочее     ${z['wallet_other_usd']:>11,.2f}  ({fmt_share(z['wallet_other_usd']):>7})")

    markets = cgs.get("market_risks") or []
    if markets:
        print(f"\n  2. Запас до ликвидации и погашение (цель HF {target_hf:.2f} / LTV {target_ltv:.0f}%):")
        print(
            f"    {'Рынок':<24} | {'LTV':>5} | {'LT':>4} | {'HF*':>5} | "
            f"{'Запас':>6} | {'До HF' + f'{target_hf:.2f}':>9} | {'До LTV' + f'{target_ltv:.0f}%':>9} | Статус"
        )
        crit_count = 0
        for m in markets:
            label = f"{m['chain']} / {m['protocol']}"
            lt_pct = m["est_lt"] * Decimal("100")
            lt_s = f"{lt_pct:.0f}%" if m["lt_is_override"] else f"~{lt_pct:.0f}%"
            hf_s = f"{m['est_hf']:.2f}"
            margin_s = f"-{m['drop_to_liq_pct']:.1f}%"
            rep_hf_s = f"${m['repay_to_target_hf']:,.0f}" if m["repay_to_target_hf"] > ZERO else "$0"
            rep_ltv_s = f"${m['repay_to_target_ltv']:,.0f}" if m["repay_to_target_ltv"] > ZERO else "$0"
            if m["status"] == "CRIT":
                st_s = f"!! HF<{min_hf:.1f}"
                crit_count += 1
            elif m["status"] == "WARN":
                st_s = "Осторожно"
            else:
                st_s = "OK"
            print(
                f"    {label:<24} | {m['ltv_pct']:>4.1f}% | {lt_s:>4} | {hf_s:>5} | "
                f"{margin_s:>6} | {rep_hf_s:>9} | {rep_ltv_s:>9} | {st_s}"
            )
        print(
            f"    Итого погасить по рынкам: до HF {target_hf:.2f} -> ${cgs['total_repay_to_target_hf']:,.0f} | "
            f"до LTV {target_ltv:.0f}% -> ${cgs['total_repay_to_target_ltv_markets']:,.0f}"
        )
        if cgs["net_repay_to_target_ltv"] > ZERO:
            print(
                f"    Общий LTV залогов до {target_ltv:.0f}%: погасить ${cgs['net_repay_to_target_ltv']:,.0f} "
                f"(или рост залогов на +{cgs['rally_to_target_ltv_pct']:.1f}%)"
            )
        if crit_count:
            print(f"    ! На {crit_count} рынках оц. HF < {min_hf:.1f}: по правилам CGS не наращивать долг, приоритет — погашение.")
        print("    * LT/HF оценочные; точные LT можно задать в overrides.json -> cgs.liquidation_thresholds.")

    gm_pools = cgs.get("gm_pools") or []
    print("\n  3. Открытые слои GM-пулов (GMX V2, FIFO) и триггеры CGS:")
    if not gm_pools:
        print("    Открытых GM-пулов не найдено.")
    else:
        for pool in gm_pools:
            tok_parts = [f"{q:.4f} {sym}" for sym, (q, _) in sorted(pool["tokens"].items())]
            tok_str = f" ({' + '.join(tok_parts)})" if tok_parts else ""
            gm_str = f"{pool['total_gm_qty']:.2f} GM" if pool["total_gm_qty"] > ZERO else "GM н/д"
            print(f"    {pool['name']} [{pool['chain']}]: {gm_str} | тек. ${pool['live_usd']:,.2f}{tok_str}")
            for layer in pool["layers"]:
                base = pool["underlying_base"] or "актив"
                if layer["entry_price"] is not None and pool["spot_price"] > ZERO:
                    chg_s = f"{layer['price_change_pct']:+.1f}%" if layer["price_change_pct"] is not None else "н/д"
                    px_str = f"{base} ${layer['entry_price']:,.2f} -> ${pool['spot_price']:,.2f} ({chg_s})"
                else:
                    px_str = f"{base} цена входа н/д"
                cost_str = f"вход ~${layer['cost_usd_rem']:,.0f}" if layer["cost_usd_rem"] > ZERO else "вход н/д"
                orig_note = (
                    f" (ост. от {layer['gm_qty_orig']:.2f})"
                    if abs(layer["gm_qty_orig"] - layer["gm_qty_rem"]) > Decimal("0.01")
                    else ""
                )
                print(f"      слой {layer['opened_at']}: {layer['gm_qty_rem']:.2f} GM{orig_note} | {cost_str} | {px_str}")
                if layer["triggers"]:
                    trig_parts = [
                        f"-{t['drop_pct']:.0f}% (${t['price']:,.0f}{'✓' if t['hit'] else ''})"
                        for t in layer["triggers"]
                    ]
                    print(f"        триггеры: {', '.join(trig_parts)}")


def parse_target_weights(overrides: dict[str, Any], symbol_map: dict[str, str]) -> dict[str, Decimal]:
    """Цели в процентах. Порядок ключей задаёт порядок строк в отчёте."""
    raw = overrides.get("target_weights_pct", {})
    if not isinstance(raw, dict):
        raise ValueError("target_weights_pct должен быть объектом с долями в процентах")
    targets: dict[str, Decimal] = {}
    for key, value in raw.items():
        symbol = key.strip().upper()
        base = symbol_map.get(symbol, symbol)
        if _canonical_stable_family(symbol) in {"USDT", "USDC"}:
            base = "STABLECOINS"
        if not base or base in targets:
            raise ValueError(f"target_weights_pct: пустая или повторная группа {key!r} ({base})")
        pct = to_decimal(value, Decimal("NaN"))
        if not pct.is_finite() or not ZERO <= pct <= 100:
            raise ValueError(f"target_weights_pct: доля {key} должна быть числом от 0 до 100")
        targets[base] = pct
    total = sum(targets.values(), ZERO)
    if targets and total != 100:
        raise ValueError(f"target_weights_pct: сумма должна быть 100%, получено {total}%")
    return targets


def print_allocation(
    values: dict[str, Decimal], gross: Decimal, selected: list[str], targets: dict[str, Decimal],
) -> None:
    print("\n" + "=" * 72)
    print("ДОЛИ В ПОРТФЕЛЕ (рыночная стоимость до вычета долга)")
    if gross <= ZERO:
        print("  Нет активов с положительной суммарной стоимостью.")
        return

    bases = list(targets)
    for base in [*selected, "STABLECOINS"]:
        if base not in bases and values.get(base, ZERO) > ZERO:
            bases.append(base)
    rows = [(base, values.get(base, ZERO)) for base in bases]
    other = sum((value for base, value in values.items() if base not in bases), ZERO)
    if other > ZERO:
        rows.append(("Прочее", other))

    header = f"  {'Актив':<12} {'Стоимость, $':>13} {'Доля':>9}"
    if targets:
        header += f" {'Цель':>8} {'Δ п.п.':>8} {'Δ $':>12}"
    print(header)
    for base, value in rows:
        pct = value * 100 / gross
        share = "<0.01%" if ZERO < pct < Decimal("0.005") else f"{pct:.2f}%"
        line = f"  {base:<12} {value:>13,.2f} {share:>9}"
        if base in targets:
            target = targets[base]
            diff = value - gross * target / 100
            line += f" {target:>7.2f}% {pct - target:>+8.2f} {diff:>+12,.2f}"
        print(line)
    print(f"  {'Итого':<12} {gross:>13,.2f} {'100.00%':>9}")
    if targets:
        print("  Δ = факт − цель при текущей стоимости портфеля.")
    if "STABLECOINS" in bases:
        print("  STABLECOINS — свободные USDT и USDC на кошельках.")


def print_report(
    states: dict[str, AssetState],
    ledger: list[LedgerRow],
    gas_spent_native: dict[str, Decimal],
    live_qty: dict[str, Decimal] | None = None,
    spot_prices: dict[str, Decimal] | None = None,
    live_breakdown: list[dict[str, Any]] | None = None,
    debt_summary: dict[str, Any] | None = None,
    stale_price_bases: set[str] | None = None,
    top_n: int = 10,
    min_usd: Decimal = Decimal("100"),
    period_perf: dict[str, Any] | None = None,
    target_weights: dict[str, Decimal] | None = None,
    cgs_summary: dict[str, Any] | None = None,
) -> None:
    ordered_bases, hidden_bases = select_top_assets(
        states=states,
        live_qty=live_qty,
        spot_prices=spot_prices,
        top_n=top_n,
        min_usd=min_usd,
    )

    if debt_summary and "asset_values_usd" in debt_summary:
        print_allocation(
            debt_summary["asset_values_usd"], debt_summary["gross_assets_usd"],
            ordered_bases, target_weights or {},
        )

    filter_parts = []
    if top_n > 0:
        filter_parts.append(f"топ-{top_n} по себестоимости")
    if min_usd > ZERO:
        filter_parts.append(f"порог >= ${min_usd:,.0f}")
    subtitle = f" ({', '.join(filter_parts)})" if filter_parts else ""

    print("\n" + "=" * 72)
    print(f"ИТОГИ ПОРТФЕЛЯ{subtitle}")
    print("=" * 72)

    if not ordered_bases:
        print(f"\n  Нет активов с себестоимостью или стоимостью >= ${min_usd:,.0f}.")
        print("  Попробуйте запустить с --min-usd 0.")

    for base in ordered_bases:
        st = states.get(base, AssetState(asset=base))
        print(f"\n▶ {base}")
        print(f"  Средняя цена покупки:   ${st.avg_price:,.2f}")
        print(f"  Расчетный остаток:      {st.quantity:.8f} {base}")
        print(f"  Себестоимость остатка:  ${st.total_cost_usd:,.2f}")
        print(f"  Всего куплено:          {st.total_bought_qty:.8f} {base} на ${st.total_bought_usd:,.2f}")
        if st.total_yield_qty > ZERO:
            print(f"  В т.ч. доход с LP:      +{st.total_yield_qty:.8f} {base}")
        if st.total_sold_qty > ZERO:
            print(f"  Всего продано:          {st.total_sold_qty:.8f} {base} на ${st.total_sold_usd:,.2f}")
        if st.bridge_and_wrap_slippage_qty != ZERO:
            print(f"  Потери на бриджах/wrap: {st.bridge_and_wrap_slippage_qty:+.8f} {base}")
        if st.total_gas_usd > ZERO:
            print(f"  Учтенный газ (USD):     ${st.total_gas_usd:,.2f}")

        if base in {"ETH", "SOL"} and gas_spent_native.get(base, ZERO) > ZERO:
            native_gas = gas_spent_native[base]
            print(f"  Потрачено {base} на газ:   -{native_gas:.8f} {base} (ожидаемый баланс ≈ {max(ZERO, st.quantity - native_gas):.8f} {base})")

        invested = st.net_invested_usd
        current_val = ZERO
        cost_for_actual = ZERO
        if live_qty is not None and spot_prices is not None:
            actual = live_qty.get(base, ZERO)
            spot = spot_prices.get(base, ZERO)
            print(f"  Фактический баланс:     {actual:.8f} {base}")
            if spot > ZERO and st.avg_price > ZERO and actual > ZERO:
                current_val = actual * spot
                cost_for_actual = actual * st.avg_price
                price_label = (
                    "Текущая цена (из посл. tx):"
                    if stale_price_bases and base in stale_price_bases
                    else "Текущая цена (spot):   "
                )
                print(f"  {price_label} ${spot:,.2f}")
                print(f"  Стоимость по spot:      ${current_val:,.2f}")
                print(f"  Чистые вложения:        ${invested:,.2f}")

        if st.total_sold_qty > ZERO:
            print(f"  Реализованный PnL:      ${st.realized_pnl_usd:+,.2f}")
        if cost_for_actual > ZERO:
            unrealized = current_val - cost_for_actual
            pnl_pct = unrealized * 100 / cost_for_actual
            print(f"  Нереализованный PnL:    ${unrealized:+,.2f} ({pnl_pct:+.2f}%)")
            adjustment = cost_for_actual - st.total_cost_usd
            if round(adjustment, 2) != ZERO:
                print(f"  Поправка на баланс:     ${adjustment:+,.2f}")
            total_pnl = current_val - invested
            pct_label = f" ({total_pnl * 100 / invested:+.2f}%)" if invested > ZERO else ""
            print(f"  Общий PnL:              ${total_pnl:+,.2f}{pct_label}")

    if hidden_bases:
        print(
            f"\n  Скрыто активов вне топ-{top_n} или ниже ${min_usd:,.0f}: "
            f"{', '.join(hidden_bases)} (флаги --top / --min-usd 0)."
        )

    if live_breakdown:
        selected_set = set(ordered_bases)
        rank_index = {b: idx for idx, b in enumerate(ordered_bases)}
        shown_breakdown = [r for r in live_breakdown if r["base"] in selected_set] if ordered_bases else live_breakdown
        print("\n" + "-" * 72)
        print("ТЕКУЩИЕ БАЛАНСЫ ПО ОБЕРТКАМ И СЕТЯМ (из Zerion Positions)")
        print("-" * 72)
        for row in sorted(shown_breakdown, key=lambda r: (rank_index.get(r["base"], 999), r["chain"], r["symbol"])):
            print(
                f"  {row['base']:<4} | {row['chain']:<10} | {row['symbol']:<8} | "
                f"{row['protocol']:<14} | {row['qty']:>14.8f} | ${row['value_usd']:>11,.2f}"
            )
        if any(r.get("position_type") == "in_transit" for r in shown_breakdown):
            print("  * Токены в пути в каноническом L2 -> Ethereum мосту (ещё не заклеймлены на L1).")

    if debt_summary and debt_summary["total_debt_usd"] > ZERO:
        print("\n" + "-" * 72)
        print("ДОЛГ В СТЕЙБЛКОИНАХ, ПЛЕЧО И СОБСТВЕННЫЙ КАПИТАЛ (Lending / NAV)")
        print("-" * 72)
        gross = debt_summary["gross_assets_usd"]
        debt = debt_summary["total_debt_usd"]
        nav = debt_summary["net_equity_usd"]
        print(f"  Активы брутто (Gross Assets):   ${gross:,.2f}")
        if debt_summary.get("in_transit_assets_usd", ZERO) > ZERO:
            print(f"  В т.ч. в пути (L2->L1 мост):    ${debt_summary['in_transit_assets_usd']:,.2f}")
        print(f"  Заемные стейблы (Total Debt):  -${debt:,.2f}")
        print(f"  Чистый капитал (Net Equity):    ${nav:,.2f}")
        print(f"  Общий LTV / Плечо:              {debt_summary['overall_ltv_pct']:.1f}% / {debt_summary['leverage']:.2f}x")

        # Оценка собственных вложений в текущий портфель и ROE
        if live_qty is not None:
            tracked_cost = ZERO
            tracked_val = ZERO
            for b, st in states.items():
                actual = live_qty.get(b, ZERO)
                spot = (spot_prices or {}).get(b, ZERO)
                if actual > ZERO and st.avg_price > ZERO:
                    tracked_cost += actual * st.avg_price
                    tracked_val += actual * spot
            other_assets_val = max(ZERO, gross - tracked_val)
            est_own_cost = tracked_cost + other_assets_val - debt
            if est_own_cost > ZERO:
                roe_usd = nav - est_own_cost
                roe_pct = (roe_usd / est_own_cost) * Decimal("100")
                print(f"  Свои вложения в остатке (оц.):  ${est_own_cost:,.2f} (себестоимость активов − долг)")
                print(f"  Нереализ. PnL на свой капитал:  ${roe_usd:+,.2f} ({roe_pct:+.2f}% ROE)")

        if debt_summary["total_interest_est_usd"] > ZERO:
            print(f"  Набежавшие % по займам (оц.):  ~${debt_summary['total_interest_est_usd']:,.2f} (вкл. закрытые займы)")

        print("\n  Разбивка долга и LTV по рынкам:")
        for m in debt_summary["active_debt_markets"]:
            tokens_str = ", ".join(f"{k}" for k in sorted(m["debt_tokens"].keys()))
            if m.get("is_estimated"):
                int_str = " | по истории tx"
            elif m["interest_est_usd"] is not None and m["interest_est_usd"] > ZERO:
                int_str = f" | % ~${m['interest_est_usd']:,.0f}"
            else:
                int_str = ""
            print(
                f"    {m['chain']:<10} | {m['protocol']:<13} | {tokens_str:<10} | "
                f"долг ${m['debt_usd']:>9,.2f} | залог ${m['collateral_usd']:>9,.2f} | "
                f"LTV {m['ltv_pct']:>5.1f}%{int_str}"
            )

        if debt_summary.get("estimated_unindexed_markets"):
            print("  * Оценка залога и тела долга по истории tx (Zerion /positions не индексирует Solana DeFi).")

    if cgs_summary:
        print_cgs_summary(cgs_summary)

    if period_perf and period_perf.get("portfolio_rows"):
        print("\n" + "-" * 72)
        print("ДИНАМИКА ПОРТФЕЛЯ ПО ПЕРИОДАМ (Net Equity / чистый PnL)")
        print("-" * 72)
        print(
            f"  {'Период':<6} | {'NAV было':>11} | {'NAV сейчас':>11} | "
            f"{'Свои вводы':>11} | {'Чистый PnL':>12} | {'Доходн.':>8}"
        )
        for pr in period_perf["portfolio_rows"]:
            nav0_s = f"${pr['nav_0']:>10,.0f}" if pr["nav_0"] is not None else f"{'н/д':>11}"
            nav1_s = f"${pr['nav_now']:>10,.0f}"
            flow_s = f"${pr['net_own_flow']:>+10,.0f}"
            pnl_s = f"${pr['pnl_usd']:>+11,.0f}" if pr["pnl_usd"] is not None else f"{'н/д':>12}"
            ret_s = f"{pr['ret_pct']:>+7.1f}%" if pr["ret_pct"] is not None else f"{'н/д':>8}"
            print(f"  {pr['label']:<6} | {nav0_s} | {nav1_s} | {flow_s} | {pnl_s} | {ret_s}")

        asset_rows = period_perf.get("asset_rows") or {}
        if asset_rows and ordered_bases:
            print("\n  Вклад активов (изменение цены % и PnL за период):")
            print(f"  {'Актив':<6} | {'24ч':<17} | {'7д':<17} | {'30д':<17} | {'1г':<17}")
            for base in ordered_bases:
                b_data = asset_rows.get(base) or {}
                cells: list[str] = []
                for lbl in ("24ч", "7д", "30д", "1г"):
                    cell = b_data.get(lbl) or {}
                    p_pct = cell.get("price_pct")
                    pnl_u = cell.get("pnl_usd")
                    if p_pct is not None and pnl_u is not None:
                        cells.append(f"{p_pct:+.1f}% ({pnl_u:+,.0f}$)")
                    elif pnl_u is not None:
                        cells.append(f"({pnl_u:+,.0f}$)")
                    else:
                        cells.append("н/д")
                print(f"  {base:<6} | {cells[0]:<17} | {cells[1]:<17} | {cells[2]:<17} | {cells[3]:<17}")

        if period_perf.get("used_tx_fallback"):
            print("  * Часть исторических цен взята из транзакций (запустите без --from-cache для точных графиков).")

    cex_receives = [r for r in ledger if r.action == "RECEIVE_IN" and r.usd_amount >= Decimal("10")]
    if cex_receives:
        print("\n" + "-" * 72)
        print("ВНИМАНИЕ: найдены входящие переводы >= $10 (CEX/внешние/LP).")
        print("Для них взята рыночная цена на момент поступления. Если покупали на бирже")
        print("по другой цене — добавьте их tx_hash в overrides.json:")
        print("-" * 72)
        for r in cex_receives:
            print(
                f"  {r.timestamp[:19]} | {r.chain:<9} | {r.base_asset} +{r.qty_delta:.6f} "
                f"(~${r.usd_amount:,.2f}, ${r.effective_unit_price:,.2f}/шт) | {r.tx_hash}"
            )

    print("\n" + "=" * 72)


def tx_cache_key(item: dict[str, Any]) -> tuple[str, str, str]:
    attrs = item.get("attributes") or {}
    tx_hash = normalize_id(attrs.get("hash") or item.get("id") or "")
    chain = (((item.get("relationships") or {}).get("chain") or {}).get("data") or {}).get("id", "unknown").lower()
    wallet = normalize_id(item.get("_wallet") or attrs.get("address") or "")
    return (wallet, chain, tx_hash)


def chains_for_wallet(
    wallet: str,
    requested_chains: list[str] | None,
    all_chains_mode: bool,
) -> list[str] | None:
    """
    Подбирает список сетей для конкретного кошелька:
    - Solana (Base58) всегда опрашивает сеть ['solana'].
    - EVM (0x...) опрашивает все запрошенные EVM-сети (без 'solana') либо None при режиме all.
    """
    if is_solana_wallet(wallet):
        return ["solana"]
    if all_chains_mode:
        return None
    evm_chains = [c for c in (requested_chains or []) if c != "solana"]
    return evm_chains or None


def merge_raw_transactions(
    existing_txs: list[dict[str, Any]],
    new_txs: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """
    Объединяет старые и свежие транзакции по ключу (wallet, chain, hash).
    Свежие данные из API перезаписывают старую запись с тем же ключом (на случай
    перехода pending -> confirmed или обновления исторической цены в Zerion).
    Возвращает (merged_list, added_count).
    """
    merged: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in existing_txs:
        merged[tx_cache_key(item)] = item
    before_count = len(merged)
    for item in new_txs:
        merged[tx_cache_key(item)] = item
    added_count = len(merged) - before_count
    result = sorted(
        merged.values(),
        key=lambda x: ((x.get("attributes") or {}).get("mined_at") or ""),
        reverse=True,
    )
    return result, added_count


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Расчет средней цены покупки BTC (cbBTC, WBTC, cirBTC) и ETH (WETH) через Zerion API."
    )
    p.add_argument(
        "--wallets",
        help="Адреса кошельков через запятую (иначе берется WALLET_ADDRESSES из .env)",
    )
    p.add_argument(
        "--api-key",
        help="Ключ Zerion API (иначе берется ZERION_API_KEY из .env)",
    )
    p.add_argument(
        "--chains",
        help=f"Сети через запятую или 'all' для всех сетей (по умолчанию: {','.join(DEFAULT_CHAINS)})",
    )
    p.add_argument(
        "--overrides",
        default="overrides.json",
        help="JSON-файл с ручными ценами, обёртками и целевыми долями (по умолчанию: overrides.json)",
    )
    p.add_argument(
        "--csv-out",
        default="ledger.csv",
        help="Путь для сохранения детального CSV-лога операций (по умолчанию: ledger.csv)",
    )
    p.add_argument(
        "--cache",
        default="zerion_cache.json",
        help="Сохранять/читать сырой ответ Zerion API в этот JSON-файл",
    )
    p.add_argument(
        "--from-cache",
        action="store_true",
        help="Не делать запросы к API, пересчитать данные из файла --cache (удобно после правки overrides.json)",
    )
    p.add_argument(
        "--full-refresh",
        action="store_true",
        help="Игнорировать кеш и скачать всю историю транзакций с нуля (по умолчанию догружаются только новые)",
    )
    p.add_argument(
        "--no-gas",
        action="store_true",
        help="Не включать стоимость газа в себестоимость покупок",
    )
    p.add_argument(
        "--yield-at-market",
        action="store_true",
        help="Оценивать доход с LP (LP_FEE_CLAIM) по рыночной цене на момент клейма вместо $0",
    )
    p.add_argument(
        "--top",
        type=int,
        default=10,
        help="Сколько крупнейших активов по себестоимости показывать в итогах (по умолчанию: 10; 0 — без ограничения)",
    )
    p.add_argument(
        "--min-usd",
        type=str,
        default="100",
        help="Минимальная себестоимость или текущая стоимость актива в USD для показа (по умолчанию: 100)",
    )
    p.add_argument(
        "--no-auto-assets",
        action="store_true",
        help="Отключить авто-обнаружение доп. токенов из позиций (считать только встроенные группы и overrides.json)",
    )
    p.add_argument(
        "--no-periods",
        action="store_true",
        help="Не запрашивать графики цен и не выводить таблицу результатов за 24ч/7д/30д/1г",
    )
    p.add_argument(
        "--no-cgs",
        action="store_true",
        help="Не выводить блок аналитики Capital Growth System (зоны, оценка HF, слои GM-пулов)",
    )
    p.add_argument(
        "--bridge-window",
        type=int,
        default=120,
        help="Макс. окно в минутах для склейки кросс-чейн бриджа (по умолчанию: 120)",
    )
    p.add_argument(
        "--canonical-bridge-days",
        type=int,
        default=DEFAULT_CANONICAL_BRIDGE_MAX_DAYS,
        help=(
            f"Макс. срок в днях для учёта незавершённых выводов в каноническом L2->L1 мосту "
            f"(по умолчанию: {DEFAULT_CANONICAL_BRIDGE_MAX_DAYS}; 0 — отключить)"
        ),
    )
    return p


def main() -> int:
    load_dotenv(Path(".env"))
    args = build_arg_parser().parse_args()

    wallets_raw = args.wallets or os.environ.get("WALLET_ADDRESSES", "")
    wallets = [normalize_id(w) for w in wallets_raw.split(",") if w.strip()]
    if not wallets:
        print("Ошибка: укажите адрес кошелька в .env (WALLET_ADDRESSES) или через --wallets.", file=sys.stderr)
        return 1

    chains_raw = args.chains or os.environ.get("CHAINS", ",".join(DEFAULT_CHAINS))
    all_chains_mode = chains_raw.strip().lower() in {"all", "*"}
    chains: list[str] | None = None if all_chains_mode else [c.strip().lower() for c in chains_raw.split(",") if c.strip()]
    has_sol_wallet = any(is_solana_wallet(w) for w in wallets)
    if has_sol_wallet and chains is not None and "solana" not in chains:
        chains.append("solana")

    overrides: dict[str, Any] = {}
    overrides_path = Path(args.overrides)
    if overrides_path.exists():
        try:
            overrides = json.loads(overrides_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"Ошибка чтения {overrides_path}: {exc}", file=sys.stderr)
            return 1
        if not isinstance(overrides, dict):
            print(f"Ошибка: {overrides_path} должен содержать JSON-объект.", file=sys.stderr)
            return 1

    symbol_map = dict(DEFAULT_ASSET_GROUPS)
    for sym, base in (overrides.get("extra_symbols") or {}).items():
        symbol_map[sym.upper()] = base.upper()
    try:
        target_weights = parse_target_weights(overrides, symbol_map)
        cgs_config = parse_cgs_config(overrides)
    except ValueError as exc:
        print(f"Ошибка в {overrides_path}: {exc}", file=sys.stderr)
        return 1
    contract_map = {
        normalize_id(addr): base.upper()
        for addr, base in (overrides.get("contract_addresses") or {}).items()
    }

    cache_path = Path(args.cache)
    raw_txs: list[dict[str, Any]] = []
    raw_positions: list[dict[str, Any]] = []
    cached_extra_spot: dict[str, Decimal] = {}
    cached_price_charts: dict[str, Any] = {}
    ref_dt = datetime.now(timezone.utc)
    client: ZerionClient | None = None
    all_saved_wallets: list[str] = []
    all_saved_chains: list[str] = []

    if args.from_cache:
        if not cache_path.exists():
            print(f"Ошибка: файл кеша {cache_path} не найден.", file=sys.stderr)
            return 1
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        raw_txs = cached.get("transactions") or []
        raw_positions = cached.get("positions") or []
        cached_extra_spot = {
            k.upper(): to_decimal(v)
            for k, v in (cached.get("extra_spot_prices") or {}).items()
            if to_decimal(v) > ZERO
        }
        cached_price_charts = cached.get("price_charts") or {}
        if cached.get("fetched_at"):
            try:
                ref_dt = parse_iso_dt(cached["fetched_at"])
            except Exception:
                pass
        print(f"Загружено из кеша {cache_path}: {len(raw_txs)} транзакций, {len(raw_positions)} позиций.", file=sys.stderr)
    else:
        api_key = args.api_key or os.environ.get("ZERION_API_KEY", "").strip()
        if not api_key:
            print("Ошибка: укажите ZERION_API_KEY в .env или через --api-key.", file=sys.stderr)
            return 1

        cached_txs: list[dict[str, Any]] = []
        cached_wallets: set[str] = set()
        cached_chains: set[str] = set()
        if cache_path.exists():
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            cached_price_charts = cached.get("price_charts") or {}
            if not args.full_refresh:
                cached_txs = cached.get("transactions") or []
                cached_wallets = {normalize_id(w) for w in (cached.get("wallets") or [])}
                cached_chains = {c.lower() for c in (cached.get("chains") or [])}

        client = ZerionClient(api_key=api_key)
        fetched_txs: list[dict[str, Any]] = []

        if cached_txs and not args.full_refresh and (not all_chains_mode or "all" in cached_chains):
            print(
                f"Инкрементальное обновление из Zerion API (в кеше уже {len(cached_txs)} транзакций)...",
                file=sys.stderr,
            )
            # Индекс подтвержденных (chain, hash) по каждому кошельку
            known_by_wallet: dict[str, set[tuple[str, str]]] = {}
            for item in cached_txs:
                attrs = item.get("attributes") or {}
                if attrs.get("status") != "confirmed":
                    continue
                w, c, h = tx_cache_key(item)
                if w and h:
                    known_by_wallet.setdefault(w, set()).add((c, h))

            for wallet in wallets:
                w_chains = chains_for_wallet(wallet, chains, all_chains_mode)
                if wallet not in cached_wallets or not known_by_wallet.get(wallet):
                    kind = "Solana" if is_solana_wallet(wallet) else "EVM"
                    print(f"  Новый {kind}-кошелек {wallet[:10]}... — загружаю полную историю.", file=sys.stderr)
                    fetched_txs.extend(client.fetch_transactions(wallet, w_chains))
                elif is_solana_wallet(wallet):
                    fetched_txs.extend(
                        client.fetch_transactions(wallet, ["solana"], known_keys=known_by_wallet[wallet])
                    )
                else:
                    new_chains = [] if all_chains_mode else [c for c in (w_chains or []) if c not in cached_chains]
                    existing_chains = None if all_chains_mode else [c for c in (w_chains or []) if c in cached_chains]
                    if all_chains_mode or existing_chains:
                        fetched_txs.extend(
                            client.fetch_transactions(
                                wallet,
                                existing_chains,
                                known_keys=known_by_wallet[wallet],
                            )
                        )
                    if new_chains:
                        print(
                            f"  Новые сети ({', '.join(new_chains)}) — загружаю полную историю по ним.",
                            file=sys.stderr,
                        )
                        fetched_txs.extend(client.fetch_transactions(wallet, new_chains))
                raw_positions.extend(client.fetch_positions(wallet, w_chains))

            raw_txs, added_count = merge_raw_transactions(cached_txs, fetched_txs)
            print(
                f"Обновление завершено: добавлено {added_count} новых транзакций (всего в кеше: {len(raw_txs)}).",
                file=sys.stderr,
            )
            all_saved_wallets = sorted(cached_wallets | set(wallets))
            all_saved_chains = ["all"] if all_chains_mode else sorted(cached_chains | set(chains or []))
        else:
            chains_label = "все сети (all)" if all_chains_mode else ", ".join(chains or [])
            print(f"Полная загрузка истории из Zerion API по сетям: {chains_label}...", file=sys.stderr)
            for wallet in wallets:
                w_chains = chains_for_wallet(wallet, chains, all_chains_mode)
                fetched_txs.extend(client.fetch_transactions(wallet, w_chains))
                raw_positions.extend(client.fetch_positions(wallet, w_chains))
            raw_txs, _ = merge_raw_transactions([], fetched_txs)
            all_saved_wallets = sorted(set(wallets))
            all_saved_chains = ["all"] if all_chains_mode else sorted(set(chains or []))

        cache_path.write_text(
            json.dumps(
                {
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "wallets": all_saved_wallets,
                    "chains": all_saved_chains,
                    "transactions": raw_txs,
                    "positions": raw_positions,
                    "price_charts": cached_price_charts,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"Кеш обновлен: {cache_path}", file=sys.stderr)

    # Фильтруем сырые данные под запрошенные wallets и chains (на случай если в кеше больше сетей/кошельков)
    wallet_set = set(wallets)
    chain_set = set(chains or [])
    filtered_txs = [
        t for t in raw_txs
        if (not tx_cache_key(t)[0] or tx_cache_key(t)[0] in wallet_set)
        and (all_chains_mode or tx_cache_key(t)[1] in chain_set)
    ]
    filtered_positions = [
        p for p in raw_positions
        if (not (p.get("_wallet") or "") or normalize_id(p.get("_wallet") or "") in wallet_set)
        and (all_chains_mode or ((((p.get("relationships") or {}).get("chain") or {}).get("data") or {}).get("id", "").lower() in chain_set))
    ]

    min_usd = max(ZERO, to_decimal(args.min_usd, Decimal("100")))
    if not args.no_auto_assets:
        discovery_floor = min(min_usd, Decimal("10")) if min_usd > ZERO else Decimal("1")
        symbol_map = discover_auto_symbols(
            raw_positions=filtered_positions,
            raw_txs=filtered_txs,
            symbol_map=symbol_map,
            min_discovery_usd=discovery_floor,
        )

    parsed_txs = parse_raw_transactions(filtered_txs, symbol_map, contract_map)
    canonical_bridge_days = max(0, int(args.canonical_bridge_days))
    states, ledger, gas_spent_native, discovered_lending_contracts = calculate_portfolio(
        txs=parsed_txs,
        user_wallets=wallet_set,
        overrides=overrides,
        include_gas=not args.no_gas,
        bridge_window_minutes=args.bridge_window,
        yield_at_market=args.yield_at_market,
        ref_dt=ref_dt,
        canonical_bridge_max_days=canonical_bridge_days,
    )
    pending_bridges = collect_pending_canonical_bridges(
        txs=parsed_txs,
        overrides=overrides,
        bridge_window_minutes=args.bridge_window,
        ref_dt=ref_dt,
        canonical_bridge_max_days=canonical_bridge_days,
    )

    live_qty, spot_prices, live_breakdown = summarize_live_positions(
        filtered_positions, symbol_map, contract_map
    )

    # Подтягиваем недостающие spot-цены (например, для JLP в залоге на Solana, которого нет в /positions)
    fallback_prices, fungible_ids = collect_fallback_prices_and_fungible_ids(parsed_txs)
    stale_price_bases: set[str] = set()
    extra_spot_fetched: dict[str, str] = {}
    for base, st in states.items():
        if st.quantity <= ZERO or base in spot_prices:
            continue
        if client is not None and base in fungible_ids:
            live_p = client.fetch_fungible_price(fungible_ids[base])
            if live_p is not None and live_p > ZERO:
                spot_prices[base] = live_p
                extra_spot_fetched[base] = str(live_p)
                continue
        if base in cached_extra_spot:
            spot_prices[base] = cached_extra_spot[base]
        elif base in fallback_prices:
            spot_prices[base] = fallback_prices[base]
            stale_price_bases.add(base)

    # Сохраняем догруженные spot-цены в кеш (чтобы работали и в --from-cache)
    if client is not None and extra_spot_fetched and cache_path.exists():
        cached_obj = json.loads(cache_path.read_text(encoding="utf-8"))
        saved_extra = cached_obj.get("extra_spot_prices") or {}
        saved_extra.update(extra_spot_fetched)
        cached_obj["extra_spot_prices"] = saved_extra
        cache_path.write_text(json.dumps(cached_obj, ensure_ascii=False, indent=2), encoding="utf-8")

    debt_summary = (
        summarize_debt_and_leverage(
            parsed_txs,
            filtered_positions,
            discovered_lending_contracts,
            spot_prices=spot_prices,
            pending_bridges=pending_bridges,
            symbol_map=symbol_map,
            contract_map=contract_map,
        )
        if filtered_positions
        else None
    )

    # Добавляем залоги неиндексируемых DeFi-лендингов (например, Solana Jupiter Lend) в общий баланс и таблицу позиций
    if debt_summary:
        for m in debt_summary.get("estimated_unindexed_markets") or []:
            for base, qty in m["collateral"].items():
                live_qty[base] = live_qty.get(base, ZERO) + qty
                val = qty * spot_prices.get(base, ZERO)
                live_breakdown.append(
                    {
                        "base": base,
                        "chain": m["chain"],
                        "symbol": base,
                        "protocol": f"{m['protocol']}*",
                        "position_type": "deposit",
                        "qty": qty,
                        "value_usd": val,
                    }
                )

    # Добавляем токены в пути (незавершённые канонические L2 -> Ethereum выводы) в общий баланс и таблицу позиций
    for pb in pending_bridges:
        base = pb.get("base_asset")
        if not base:
            continue
        qty = pb["quantity"]
        live_qty[base] = live_qty.get(base, ZERO) + qty
        val = qty * spot_prices.get(base, ZERO)
        if val <= ZERO:
            val = pb.get("value_usd", ZERO)
        live_breakdown.append(
            {
                "base": base,
                "chain": pb["chain"],
                "symbol": pb["symbol"],
                "protocol": f"{pb['bridge_name']}*",
                "position_type": "in_transit",
                "qty": qty,
                "value_usd": val,
            }
        )

    # Расчет результатов за 24ч / 7д / 30д / 1г (с кешированием исторических графиков цен)
    period_perf: dict[str, Any] | None = None
    if not args.no_periods and filtered_positions:
        selected_bases, _ = select_top_assets(
            states=states,
            live_qty=live_qty,
            spot_prices=spot_prices,
            top_n=args.top,
            min_usd=min_usd,
        )
        # Также собираем fungible_id из текущих позиций (на случай, если по активу мало tx)
        for p in filtered_positions:
            attrs = p.get("attributes") or {}
            fi = attrs.get("fungible_info") or {}
            sym = (fi.get("symbol") or "").strip()
            fid = str(fi.get("id") or "").strip()
            b = resolve_base_asset(sym, "", symbol_map, contract_map)
            if b and fid and b not in fungible_ids:
                fungible_ids[b] = fid

        if client is not None and selected_bases:
            cached_price_charts, charts_changed = update_price_charts_cache(
                client=client,
                bases=selected_bases,
                fungible_ids=fungible_ids,
                cached_charts=cached_price_charts,
                force_refresh=args.full_refresh,
            )
            if charts_changed and cache_path.exists():
                cached_obj = json.loads(cache_path.read_text(encoding="utf-8"))
                cached_obj["price_charts"] = cached_price_charts
                cache_path.write_text(json.dumps(cached_obj, ensure_ascii=False, indent=2), encoding="utf-8")

        if selected_bases:
            period_perf = calculate_period_performance(
                selected_bases=selected_bases,
                ledger=ledger,
                txs=parsed_txs,
                live_qty=live_qty,
                spot_prices=spot_prices,
                debt_summary=debt_summary,
                discovered_lending_contracts=discovered_lending_contracts,
                price_charts=cached_price_charts,
                ref_dt=ref_dt,
            )

    cgs_summary: dict[str, Any] | None = None
    if not args.no_cgs and debt_summary:
        cgs_summary = summarize_cgs(
            txs=parsed_txs,
            raw_positions=filtered_positions,
            debt_summary=debt_summary,
            spot_prices=spot_prices,
            symbol_map=symbol_map,
            contract_map=contract_map,
            cgs_config=cgs_config,
            price_charts=cached_price_charts,
            pending_bridges=pending_bridges,
        )

    csv_path = Path(args.csv_out)
    write_ledger_csv(csv_path, ledger)
    print(f"Детальный лог операций сохранен в: {csv_path}", file=sys.stderr)

    print_report(
        states=states,
        ledger=ledger,
        gas_spent_native=gas_spent_native,
        live_qty=live_qty if filtered_positions else None,
        spot_prices=spot_prices if filtered_positions else None,
        live_breakdown=live_breakdown if filtered_positions else None,
        debt_summary=debt_summary,
        stale_price_bases=stale_price_bases,
        top_n=args.top,
        min_usd=min_usd,
        period_perf=period_perf,
        target_weights=target_weights,
        cgs_summary=cgs_summary,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
