#!/usr/bin/env python3
"""Тесты для calc_avg_price.py на реалистичных сценариях Zerion API v1."""

import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO

from calc_avg_price import (
    DEFAULT_ASSET_GROUPS,
    AssetState,
    ZerionClient,
    calculate_period_performance,
    calculate_portfolio,
    chains_for_wallet,
    collect_pending_canonical_bridges,
    discover_auto_symbols,
    is_solana_wallet,
    merge_raw_transactions,
    normalize_id,
    parse_cgs_config,
    parse_raw_transactions,
    parse_target_weights,
    print_allocation,
    print_cgs_summary,
    print_report,
    select_top_assets,
    summarize_cgs,
    summarize_debt_and_leverage,
    summarize_live_positions,
    update_price_charts_cache,
)


WALLET = "0x1111111111111111111111111111111111111111"
OTHER = "0x9999999999999999999999999999999999999999"
RELAY_ROUTER = "0x0000000000001ff3684f28c67538d4d072c22734"
MORPHO_LENDING = "0x2222222222222222222222222222222222222222"


def make_tx(
    tx_hash: str,
    chain: str,
    mined_at: str,
    operation_type: str,
    transfers: list[dict],
    fee_usd: str = "0",
    fee_symbol: str = "ETH",
    fee_qty: str = "0",
    status: str = "confirmed",
    wallet: str = WALLET,
    app_name: str | None = None,
    sent_to: str = OTHER,
) -> dict:
    attrs: dict = {
        "hash": tx_hash,
        "mined_at": mined_at,
        "status": status,
        "operation_type": operation_type,
        "sent_to": sent_to,
        "sent_from": wallet,
        "fee": {
            "value": fee_usd,
            "fungible_info": {"symbol": fee_symbol},
            "quantity": {"numeric": fee_qty},
        },
        "transfers": transfers,
    }
    if app_name:
        attrs["application_metadata"] = {"name": app_name}
    return {
        "_wallet": wallet,
        "id": tx_hash,
        "type": "transactions",
        "attributes": attrs,
        "relationships": {
            "chain": {"data": {"type": "chains", "id": chain}},
        },
    }


def make_transfer(
    direction: str,
    symbol: str,
    qty: str,
    value_usd: str | None,
    sender: str = OTHER,
    recipient: str = WALLET,
    chain: str = "ethereum",
    address: str = "",
    verified: bool = True,
    price_usd: str | None = None,
) -> dict:
    impls = [{"chain_id": chain, "address": address}] if address else []
    tr = {
        "direction": direction,
        "sender": sender,
        "recipient": recipient,
        "quantity": {"numeric": qty},
        "value": value_usd,
        "fungible_info": {
            "symbol": symbol,
            "flags": {"verified": verified},
            "implementations": impls,
        },
    }
    if price_usd is not None:
        tr["price"] = price_usd
    return tr


class TestAllocation(unittest.TestCase):
    def test_target_weights(self) -> None:
        self.assertEqual(parse_target_weights({}, DEFAULT_ASSET_GROUPS), {})
        targets = parse_target_weights(
            {"target_weights_pct": {"cbBTC": 75, "xaut": 12.5, "USDT": 12.5}},
            DEFAULT_ASSET_GROUPS,
        )
        self.assertEqual(targets, {"BTC": Decimal(75), "GOLD": Decimal("12.5"), "STABLECOINS": Decimal("12.5")})
        for invalid in (
            [], {"BTC": 99}, {"ETH": -1, "SOL": 101}, {"BTC": "NaN"},
            {"BTC": True}, {"BTC": 60, "WBTC": 40}, {"USDC": 50, "STABLECOINS": 50},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse_target_weights({"target_weights_pct": invalid}, DEFAULT_ASSET_GROUPS)

    def test_gross_weights_and_wallet_reserve(self) -> None:
        def position(symbol, value, kind="wallet", address=""):
            return {
                "attributes": {
                    "position_type": kind, "value": value,
                    "fungible_info": {"symbol": symbol, "implementations": [
                        {"chain_id": "base", "address": address},
                    ]},
                },
                "relationships": {"chain": {"data": {"id": "base"}}},
            }

        positions = [
            position("WBTC", 500, "deposit"), position("cbBTC", 100),
            position("custom", 100, address=OTHER), position("PAXG", 50),
            position("USDT0", 40), position("USDC", 50), position("USDbC", 10),
            position("USDC", 150, "deposit"), position("USDC", 400, "loan"),
        ]
        summary = summarize_debt_and_leverage([], positions, set(), contract_map={OTHER: "BTC"})
        self.assertEqual(summary["gross_assets_usd"], Decimal(1000))
        self.assertEqual(summary["net_equity_usd"], Decimal(600))
        values = summary["asset_values_usd"]
        self.assertEqual(values, {"BTC": 700, "GOLD": 50, "STABLECOINS": 100, "USDC": 150})

        # Цели остаются видимы даже при пустом списке после --top / --min-usd.
        targets = {"BTC": Decimal(60), "ETH": Decimal(25), "STABLECOINS": Decimal(15)}
        out = StringIO()
        with redirect_stdout(out):
            print_allocation(values, summary["gross_assets_usd"], [], targets)
        report = " ".join(out.getvalue().split())
        self.assertIn("BTC 700.00 70.00% 60.00% +10.00 +100.00", report)
        self.assertIn("ETH 0.00 0.00% 25.00% -25.00 -250.00", report)
        self.assertIn("STABLECOINS 100.00 10.00% 15.00% -5.00 -50.00", report)
        self.assertIn("Прочее 200.00 20.00%", report)

    def test_without_targets_and_empty_portfolio(self) -> None:
        out = StringIO()
        with redirect_stdout(out):
            print_allocation({"SOL": Decimal(100)}, Decimal(100), ["SOL"], {})
            print_allocation({}, Decimal(0), [], {"ETH": Decimal(100)})
        self.assertIn("SOL 100.00 100.00%", " ".join(out.getvalue().split()))
        self.assertNotIn("Цель", out.getvalue())
        self.assertIn("Нет активов", out.getvalue())


class TestReportPnl(unittest.TestCase):
    def test_partial_sale_and_actual_balance(self) -> None:
        eth = AssetState(
            asset="ETH", quantity=Decimal(3), total_cost_usd=Decimal(300),
            total_sold_qty=Decimal(1), total_sold_usd=Decimal(130), realized_pnl_usd=Decimal(30),
        )
        out = StringIO()
        with redirect_stdout(out):
            print_report({"ETH": eth}, [], {}, {"ETH": Decimal(2)}, {"ETH": Decimal(80)})
        # Из вложенных $400 вернулось $130. Фактический остаток стоит $160.
        self.assertIn("Чистые вложения:        $270.00", out.getvalue())
        self.assertIn(
            "  Реализованный PnL:      $+30.00\n"
            "  Нереализованный PnL:    $-40.00 (-20.00%)\n"
            "  Поправка на баланс:     $-100.00\n"
            "  Общий PnL:              $-110.00 (-40.74%)",
            out.getvalue(),
        )

    def test_repurchase_after_loss_and_extra_balance(self) -> None:
        # Купили за $1000, продали за $600 и снова купили за $600.
        btc = AssetState(
            asset="BTC", quantity=Decimal(1), total_cost_usd=Decimal(600),
            total_bought_qty=Decimal(2), total_bought_usd=Decimal(1600),
            total_sold_qty=Decimal(1), total_sold_usd=Decimal(600), realized_pnl_usd=Decimal(-400),
        )
        out = StringIO()
        with redirect_stdout(out):
            print_report({"BTC": btc}, [], {}, {"BTC": Decimal("1.1")}, {"BTC": Decimal(500)})
        self.assertIn("Чистые вложения:        $1,000.00", out.getvalue())
        self.assertIn("Поправка на баланс:     $+60.00", out.getvalue())
        self.assertIn("Общий PnL:              $-450.00 (-45.00%)", out.getvalue())

    def test_nonpositive_net_investment_omits_percentage(self) -> None:
        for profit in (100, 150):
            with self.subTest(profit=profit):
                eth = AssetState(
                    asset="ETH", quantity=Decimal(1), total_cost_usd=Decimal(100),
                    total_sold_qty=Decimal(1), total_sold_usd=Decimal(100 + profit),
                    realized_pnl_usd=Decimal(profit),
                )
                out = StringIO()
                with redirect_stdout(out):
                    print_report({"ETH": eth}, [], {}, {"ETH": Decimal(1)}, {"ETH": Decimal(125)})
                self.assertIn(f"  Общий PnL:              $+{profit + 25}.00", out.getvalue().splitlines())

    def test_without_sales(self) -> None:
        eth = AssetState(asset="ETH", quantity=Decimal(1), total_cost_usd=Decimal(100))
        out = StringIO()
        with redirect_stdout(out):
            print_report({"ETH": eth}, [], {}, {"ETH": Decimal(1)}, {"ETH": Decimal(125)})
        self.assertNotIn("Реализованный PnL:", out.getvalue())
        self.assertIn("Общий PnL:              $+25.00 (+25.00%)", out.getvalue())

    def test_realized_pnl_without_live_data(self) -> None:
        eth = AssetState(
            asset="ETH", quantity=Decimal(1), total_cost_usd=Decimal(100),
            total_sold_qty=Decimal(1), total_sold_usd=Decimal(90), realized_pnl_usd=Decimal(-10),
        )
        out = StringIO()
        with redirect_stdout(out):
            print_report({"ETH": eth}, [], {})
        self.assertIn("Реализованный PnL:      $-10.00", out.getvalue())
        self.assertNotIn("Общий PnL:", out.getvalue())


class TestPortfolioCalculation(unittest.TestCase):
    def test_full_multichain_wrapped_portfolio(self) -> None:
        raw_txs = [
            # 1. Стартовый вывод 1.0 WBTC с биржи на Ethereum (рыночная $70k, но реальная $60k через override)
            make_tx(
                tx_hash="0xtx1_cex_wbtc",
                chain="ethereum",
                mined_at="2026-01-10T10:00:00Z",
                operation_type="receive",
                transfers=[make_transfer("in", "WBTC", "1.0", "70000")],
            ),
            # 2. Стартовый вывод 10.0 ETH с биржи на Arbitrum по $3,000 ($30,000)
            make_tx(
                tx_hash="0xtx2_cex_eth",
                chain="arbitrum",
                mined_at="2026-01-11T10:00:00Z",
                operation_type="receive",
                transfers=[make_transfer("in", "ETH", "10.0", "30000")],
            ),
            # 3. DEX покупка 0.5 cbBTC на Base за 40,000 USDC (газ $2)
            make_tx(
                tx_hash="0xtx3_dex_cbbtc",
                chain="base",
                mined_at="2026-02-01T12:00:00Z",
                operation_type="trade",
                transfers=[
                    make_transfer("out", "USDC", "40000", "40000", sender=WALLET, recipient=OTHER),
                    make_transfer("in", "cbBTC", "0.5", "39950"),
                ],
                fee_usd="2",
                fee_symbol="ETH",
                fee_qty="0.0005",
            ),
            # 4. Перелив WBTC -> cbBTC (1.0 WBTC -> 0.998 cbBTC)
            make_tx(
                tx_hash="0xtx4_wrap_swap",
                chain="ethereum",
                mined_at="2026-03-01T12:00:00Z",
                operation_type="trade",
                transfers=[
                    make_transfer("out", "WBTC", "1.0", "85000", sender=WALLET, recipient=OTHER),
                    make_transfer("in", "cbBTC", "0.998", "84830"),
                ],
                fee_usd="10",
                fee_symbol="ETH",
                fee_qty="0.003",
            ),
            # 5. Бридж 0.5 cbBTC с Base -> 0.499 cirBTC на Arc через 15 минут
            make_tx(
                tx_hash="0xtx5_bridge_out",
                chain="base",
                mined_at="2026-04-01T12:00:00Z",
                operation_type="send",
                transfers=[make_transfer("out", "cbBTC", "0.5", "45000", sender=WALLET, recipient=OTHER)],
                fee_usd="1",
            ),
            make_tx(
                tx_hash="0xtx6_bridge_in",
                chain="arc",
                mined_at="2026-04-01T12:15:00Z",
                operation_type="receive",
                transfers=[make_transfer("in", "cirBTC", "0.499", "44910")],
                fee_usd="0",
            ),
            # 6. Wrap 4.0 ETH -> 4.0 WETH на Arbitrum
            make_tx(
                tx_hash="0xtx7_wrap_eth",
                chain="arbitrum",
                mined_at="2026-04-10T10:00:00Z",
                operation_type="deposit",
                transfers=[
                    make_transfer("out", "ETH", "4.0", "14000", sender=WALLET, recipient=OTHER),
                    make_transfer("in", "WETH", "4.0", "14000"),
                ],
            ),
            # 7. DeFi депозит 0.499 cirBTC в лендинг на Arc
            make_tx(
                tx_hash="0xtx8_defi_deposit",
                chain="arc",
                mined_at="2026-04-15T10:00:00Z",
                operation_type="deposit",
                transfers=[make_transfer("out", "cirBTC", "0.499", "45000", sender=WALLET, recipient=OTHER)],
            ),
            # 8. Кросс-своп 2.0 WETH -> 0.1 cbBTC на Celo по $8,000
            make_tx(
                tx_hash="0xtx9_eth_to_btc",
                chain="celo",
                mined_at="2026-05-01T10:00:00Z",
                operation_type="trade",
                transfers=[
                    make_transfer("out", "WETH", "2.0", "8000", sender=WALLET, recipient=OTHER, verified=False),
                    make_transfer("in", "cbBTC", "0.1", "8000"),
                ],
            ),
            # 9. Failed tx должна быть проигнорирована
            make_tx(
                tx_hash="0xtx10_failed",
                chain="ethereum",
                mined_at="2026-05-02T10:00:00Z",
                operation_type="trade",
                transfers=[make_transfer("in", "WBTC", "5.0", "500000")],
                status="failed",
            ),
        ]

        overrides = {
            "tx_overrides": {
                "0xtx1_cex_wbtc": {
                    "usd_cost": 60000,
                    "note": "Реальная покупка на CEX",
                }
            }
        }

        parsed = parse_raw_transactions(raw_txs, DEFAULT_ASSET_GROUPS, {})
        states, ledger, gas_native, _ = calculate_portfolio(
            txs=parsed,
            user_wallets={WALLET},
            overrides=overrides,
            include_gas=True,
        )

        btc = states["BTC"]
        self.assertEqual(btc.quantity, Decimal("1.597"))
        self.assertEqual(btc.total_cost_usd, Decimal("108013"))
        self.assertEqual(btc.net_invested_usd, Decimal("108013"))
        self.assertAlmostEqual(float(btc.avg_price), 108013 / 1.597, places=2)

        eth = states["ETH"]
        self.assertEqual(eth.quantity, Decimal("8.0"))
        self.assertEqual(eth.total_cost_usd, Decimal("24000"))
        self.assertEqual(eth.avg_price, Decimal("3000"))
        self.assertEqual(eth.realized_pnl_usd, Decimal("2000"))
        self.assertEqual(eth.net_invested_usd, Decimal("22000"))
        self.assertEqual(gas_native["ETH"], Decimal("0.0035"))

        actions = {r.tx_hash: r.action for r in ledger}
        self.assertEqual(actions["0xtx1_cex_wbtc"], "BUY_OVERRIDE")
        self.assertEqual(actions["0xtx2_cex_eth"], "RECEIVE_IN")
        self.assertEqual(actions["0xtx4_wrap_swap"], "WRAP_SWAP")
        self.assertEqual(actions["0xtx6_bridge_in"], "BRIDGE")
        self.assertEqual(actions["0xtx8_defi_deposit"], "DEFI_COLLATERAL")

    def test_relay_cross_chain_swaps_and_defi_edge_cases(self) -> None:
        raw_txs = [
            # 1. Relay кросс-чейн покупка: send 1000 USDT0 ($998.00) на Arbitrum -> receive 0.025 cirBTC на Arc (1s)
            # Плюс более ранняя попытка 60s назад (должна быть проигнорирована в пользу ближайшей 1s)
            make_tx(
                tx_hash="0xrelay_old_attempt",
                chain="arbitrum",
                mined_at="2026-06-15T10:12:00Z",
                operation_type="send",
                sent_to=RELAY_ROUTER,
                transfers=[make_transfer("out", "USDT0", "1000", "999.00", sender=WALLET, recipient=OTHER)],
                fee_usd="0.10",
            ),
            make_tx(
                tx_hash="0xrelay_send_usdt0",
                chain="arbitrum",
                mined_at="2026-06-15T10:13:00Z",
                operation_type="send",
                sent_to=RELAY_ROUTER,
                transfers=[make_transfer("out", "USDT0", "1000", "998.00", sender=WALLET, recipient=OTHER)],
                fee_usd="0.10",
            ),
            make_tx(
                tx_hash="0xrelay_recv_cirbtc",
                chain="arc",
                mined_at="2026-06-15T10:13:01Z",
                operation_type="receive",
                app_name="Relay",
                transfers=[make_transfer("in", "cirBTC", "0.025", "985.00")],
                fee_usd="0",
            ),
            # 2. Фейковый address-poisoning cbBTC (verified=False, value=None) — должен быть полностью отброшен
            make_tx(
                tx_hash="0xfake_cbbtc_spam",
                chain="base",
                mined_at="2026-06-15T10:14:00Z",
                operation_type="send",
                transfers=[
                    make_transfer("out", "cbBTC", "0.10", None, sender=WALLET, recipient=OTHER, chain="base", address="0xdead", verified=False)
                ],
            ),
            # 3. Покупка 1.0 ETH + Morpho Supply+Borrow и Repay+Withdraw (не должны считаться продажей/покупкой)
            make_tx(
                tx_hash="0xbuy_eth",
                chain="base",
                mined_at="2026-06-15T11:00:00Z",
                operation_type="trade",
                app_name="0x",
                transfers=[
                    make_transfer("out", "USDC", "3000", "3000", sender=WALLET, recipient=OTHER),
                    make_transfer("in", "WETH", "1.0", "3000"),
                ],
            ),
            make_tx(
                tx_hash="0xmorpho_borrow",
                chain="base",
                mined_at="2026-06-15T12:00:00Z",
                operation_type="trade",
                sent_to=MORPHO_LENDING,
                transfers=[
                    make_transfer("out", "WETH", "1.0", "3000", sender=WALLET, recipient=OTHER),
                    make_transfer("in", "USDC", "1500", "1500"),
                ],
            ),
            make_tx(
                tx_hash="0xmorpho_repay_withdraw",
                chain="base",
                mined_at="2026-06-15T13:00:00Z",
                operation_type="trade",
                sent_to=MORPHO_LENDING,
                transfers=[
                    make_transfer("out", "USDC", "1500", "1500", sender=WALLET, recipient=OTHER),
                    make_transfer("in", "WETH", "1.0", "3500"),
                ],
            ),
            # 4. Aave aToken вывод, ошибочно помеченный Zerion как trade
            make_tx(
                tx_hash="0xaave_trade_withdraw",
                chain="base",
                mined_at="2026-06-15T14:00:00Z",
                operation_type="trade",
                transfers=[
                    make_transfer("out", "aEthWETH", "1.0", "3500", sender=WALLET, recipient=OTHER),
                    make_transfer("in", "ETH", "1.0", "3500"),
                ],
            ),
            # 5. Канонический 7-дневный вывод Celo -> Ethereum (burn -> receive через 7 дней)
            make_tx(
                tx_hash="0xcelo_burn_exit",
                chain="celo",
                mined_at="2026-06-16T10:00:00Z",
                operation_type="burn",
                transfers=[make_transfer("out", "WETH", "0.5", "1750", sender=WALLET, recipient=OTHER)],
            ),
            make_tx(
                tx_hash="0xeth_l1_claim",
                chain="ethereum",
                mined_at="2026-06-23T10:30:00Z",
                operation_type="receive",
                transfers=[make_transfer("in", "WETH", "0.5", "1800")],
            ),
            # 6. Relay кросс-чейн продажа: send 0.5 WETH на Ethereum -> receive 2000 USDC на Base
            make_tx(
                tx_hash="0xrelay_sell_weth",
                chain="ethereum",
                mined_at="2026-06-24T10:00:00Z",
                operation_type="send",
                app_name="Relay",
                transfers=[make_transfer("out", "WETH", "0.5", "2000", sender=WALLET, recipient=OTHER)],
                fee_usd="2",
            ),
            make_tx(
                tx_hash="0xrelay_recv_usdc",
                chain="base",
                mined_at="2026-06-24T10:00:04Z",
                operation_type="receive",
                app_name="Relay",
                transfers=[make_transfer("in", "USDC", "1998", "1998")],
            ),
        ]

        parsed = parse_raw_transactions(raw_txs, DEFAULT_ASSET_GROUPS, {})
        states, ledger, _, _ = calculate_portfolio(
            txs=parsed,
            user_wallets={WALLET},
            overrides={},
            include_gas=True,
        )

        # BTC: куплен через Relay за $998.00 + $0.10 газ = $998.10 (НЕ $985.00 и НЕ потерян на spam!)
        btc = states["BTC"]
        self.assertEqual(btc.quantity, Decimal("0.025"))
        self.assertEqual(btc.total_cost_usd, Decimal("998.10"))

        # ETH: куплено 1.0 за $3,000 -> Morpho borrow/repay/Aave/7-day bridge сохранили среднюю $3,000
        # -> Relay продажа 0.5 за $1,998 - $2 газ = $1,996 -> осталось 0.5 ETH по $3,000, PnL = +$496
        eth = states["ETH"]
        self.assertEqual(eth.quantity, Decimal("0.5"))
        self.assertEqual(eth.avg_price, Decimal("3000"))
        self.assertEqual(eth.realized_pnl_usd, Decimal("496"))

        actions = {r.tx_hash: r.action for r in ledger}
        self.assertEqual(actions["0xrelay_recv_cirbtc"], "CROSS_CHAIN_BUY")
        self.assertEqual(actions["0xrelay_sell_weth"], "CROSS_CHAIN_SELL")
        self.assertEqual(actions["0xmorpho_borrow"], "DEFI_BORROW")
        self.assertEqual(actions["0xmorpho_repay_withdraw"], "DEFI_REPAY_WITHDRAW")
        self.assertEqual(actions["0xaave_trade_withdraw"], "DEFI_COLLATERAL")
        self.assertEqual(actions["0xeth_l1_claim"], "BRIDGE")
        self.assertNotIn("0xfake_cbbtc_spam", actions)

    def test_lp_deposit_withdraw_and_acquire(self) -> None:
        raw_txs = [
            make_tx(
                tx_hash="0xbuy",
                chain="base",
                mined_at="2026-01-01T10:00:00Z",
                operation_type="trade",
                app_name="0x",
                transfers=[
                    make_transfer("out", "USDC", "3000", "3000", sender=WALLET, recipient=OTHER),
                    make_transfer("in", "ETH", "1.0", "3000"),
                ],
            ),
            # Внесли 1.0 ETH + USDC в Aerodrome V3 LP
            make_tx(
                tx_hash="0xlp_in",
                chain="base",
                mined_at="2026-01-02T10:00:00Z",
                operation_type="mint",
                app_name="Aerodrome V3",
                transfers=[
                    make_transfer("out", "ETH", "1.0", "3000", sender=WALLET, recipient=OTHER),
                    make_transfer("out", "USDC", "2000", "2000", sender=WALLET, recipient=OTHER),
                ],
            ),
            # Вывели 2.0 WETH (1.0 свой + 1.0 сконвертирован из USDC по $2,000)
            make_tx(
                tx_hash="0xlp_out",
                chain="base",
                mined_at="2026-01-10T10:00:00Z",
                operation_type="withdraw",
                app_name="Aerodrome V3",
                transfers=[make_transfer("in", "WETH", "2.0", "4000")],
            ),
        ]
        parsed = parse_raw_transactions(raw_txs, DEFAULT_ASSET_GROUPS, {})
        states, _, _, _ = calculate_portfolio(parsed, {WALLET}, {}, include_gas=False)
        eth = states["ETH"]
        # 1.0 ETH по $3,000 + 1.0 ETH из LP по $2,000 -> 2.0 ETH по $2,500
        self.assertEqual(eth.quantity, Decimal("2.0"))
        self.assertEqual(eth.total_cost_usd, Decimal("5000"))
        self.assertEqual(eth.avg_price, Decimal("2500"))

    def test_gmx_v2_gm_deposit_and_redeem(self) -> None:
        raw_txs = [
            # 1. GMX V2 покупка GM за USDC (+ keeper ETH fee 0.0005, возврат 0.0001 -> чистый газ 0.0004 ETH)
            make_tx(
                tx_hash="0xgmx_dep_order",
                chain="arbitrum",
                mined_at="2026-11-01T10:00:00Z",
                operation_type="send",
                transfers=[
                    make_transfer("out", "USDC", "4000", "4000", sender=WALLET, recipient=OTHER),
                    make_transfer("out", "ETH", "0.0005", "1.00", sender=WALLET, recipient=OTHER),
                ],
                fee_usd="0.10",
                fee_symbol="ETH",
                fee_qty="0.00005",
            ),
            make_tx(
                tx_hash="0xgmx_dep_exec",
                chain="arbitrum",
                mined_at="2026-11-01T10:00:03Z",
                operation_type="receive",
                transfers=[
                    make_transfer("in", "GM", "2000", None, verified=False),
                    make_transfer("in", "ETH", "0.0001", "0.20"),
                ],
                fee_usd="0.50",  # оплачено кипером
                fee_symbol="ETH",
                fee_qty="0.00025",
            ),
            # 2. GMX V2 продажа GM -> получение WETH + USDC (+ keeper ETH fee 0.0003, возврат 0.0002)
            make_tx(
                tx_hash="0xgmx_red_order",
                chain="arbitrum",
                mined_at="2026-11-10T12:00:03Z",
                operation_type="send",
                transfers=[
                    make_transfer("out", "GM", "2500.00", None, sender=WALLET, recipient=OTHER, verified=False),
                    make_transfer("out", "ETH", "0.0003", "0.50", sender=WALLET, recipient=OTHER),
                ],
                fee_usd="0.05",
                fee_symbol="ETH",
                fee_qty="0.00003",
            ),
            make_tx(
                tx_hash="0xgmx_red_exec",
                chain="arbitrum",
                mined_at="2026-11-10T12:00:07Z",
                operation_type="receive",
                transfers=[
                    make_transfer("in", "ETH", "0.0002", "0.35"),
                    make_transfer("in", "USDC", "2000.00", "2000.00"),
                    make_transfer("in", "WETH", "1.25", "2000.00"),
                ],
                fee_usd="0.40",  # оплачено кипером
                fee_symbol="ETH",
                fee_qty="0.00020",
            ),
        ]
        # Помечаем keeper tx как отправленные чужим адресом (кипером)
        raw_txs[1]["attributes"]["sent_from"] = OTHER
        raw_txs[3]["attributes"]["sent_from"] = OTHER

        parsed = parse_raw_transactions(raw_txs, DEFAULT_ASSET_GROUPS, {})
        states, ledger, gas_native, _ = calculate_portfolio(parsed, {WALLET}, {}, include_gas=True)

        eth = states["ETH"]
        # Получено ровно 1.25 WETH (без dust-возврата 0.0002 ETH), стоимость = 2000.00 + 0.05 (order gas) + 0.15 (net keeper) = 2000.20
        self.assertEqual(eth.quantity, Decimal("1.25"))
        self.assertEqual(eth.total_cost_usd, Decimal("2000.20"))
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0].action, "GMX_REDEEM")
        self.assertIn("0xgmx_red_", ledger[0].note)
        # Потрачено ETH на газ: 0.00005 + 0.0004 (dep keeper) + 0.00003 + 0.0001 (red keeper) = 0.00058
        self.assertEqual(gas_native["ETH"], Decimal("0.00058"))

    def test_incremental_fetch_and_merge(self) -> None:
        # Имитируем 2 страницы API (от новых к старым):
        # стр. 1: 2 новые транзакции + 10 уже известных -> клиент должен остановиться на стр. 1 и не запрашивать стр. 2
        known_txs = [
            make_tx(f"0xold_{i}", "base", f"2026-12-01T10:{i:02d}:00Z", "receive", [])
            for i in range(10)
        ]
        new_txs = [
            make_tx("0xnew_2", "base", "2026-12-08T12:00:00Z", "trade", []),
            make_tx("0xnew_1", "arc", "2026-12-08T11:00:00Z", "receive", []),
        ]
        page1 = {
            "data": new_txs + list(reversed(known_txs)),
            "links": {"next": "https://api.zerion.io/v1/page2"},
        }

        calls: list[str] = []
        client = ZerionClient(api_key="test_key")

        def fake_get_json(url: str) -> dict:
            calls.append(url)
            if "page2" in url:
                raise AssertionError("Не должен запрашивать 2-ю страницу после 10 известных транзакций!")
            return page1

        client._get_json = fake_get_json  # type: ignore[method-assign]
        known_keys = {("base", f"0xold_{i}") for i in range(10)}
        fetched = client.fetch_transactions(WALLET, ["base", "arc"], known_keys=known_keys)

        self.assertEqual(len(calls), 1)
        self.assertEqual(len(fetched), 12)

        # Проверяем merge: 10 старых + 2 новых = 12, added_count = 2
        merged, added = merge_raw_transactions(known_txs, fetched)
        self.assertEqual(added, 2)
        self.assertEqual(len(merged), 12)
        # Сортировка от новых к старым
        self.assertEqual(merged[0]["attributes"]["hash"], "0xnew_2")

    def test_lp_fee_claim_zero_cost_and_market_mode(self) -> None:
        nft_in = {"direction": "in", "nft_info": {"name": "#12345 NFT"}}
        nft_out = {"direction": "out", "nft_info": {"name": "#12345 NFT"}}
        raw_txs = [
            make_tx(
                tx_hash="0xbuy",
                chain="arbitrum",
                mined_at="2026-01-01T10:00:00Z",
                operation_type="trade",
                app_name="0x",
                transfers=[
                    make_transfer("out", "USDC", "3000", "3000", sender=WALLET, recipient=OTHER),
                    make_transfer("in", "ETH", "1.0", "3000"),
                ],
            ),
            # Claim LP fees (NFT round-trip, app=None)
            make_tx(
                tx_hash="0xlp_fee_nft",
                chain="arbitrum",
                mined_at="2026-05-10T10:00:00Z",
                operation_type="receive",
                transfers=[
                    nft_in,
                    nft_out,
                    make_transfer("in", "ETH", "0.25", "500"),
                    make_transfer("in", "USDT0", "0.15", "0.15"),
                ],
            ),
            # Claim LP fees на Aerodrome V3 (op=trade без исходящих токенов)
            make_tx(
                tx_hash="0xlp_fee_aero",
                chain="base",
                mined_at="2026-05-10T10:05:00Z",
                operation_type="trade",
                app_name="Aerodrome V3",
                transfers=[make_transfer("in", "ETH", "0.25", "500")],
            ),
        ]
        parsed = parse_raw_transactions(raw_txs, DEFAULT_ASSET_GROUPS, {})

        # По умолчанию (себестоимость дохода $0): 1.5 ETH за $3,000 -> средняя $2,000
        states_zero, ledger_zero, _, _ = calculate_portfolio(
            parsed, {WALLET}, {}, include_gas=False, yield_at_market=False
        )
        self.assertEqual(states_zero["ETH"].quantity, Decimal("1.5"))
        self.assertEqual(states_zero["ETH"].total_cost_usd, Decimal("3000"))
        self.assertEqual(states_zero["ETH"].avg_price, Decimal("2000"))
        self.assertEqual(states_zero["ETH"].total_yield_qty, Decimal("0.5"))
        actions = {r.tx_hash: r.action for r in ledger_zero}
        self.assertEqual(actions["0xlp_fee_nft"], "LP_FEE_CLAIM")
        self.assertEqual(actions["0xlp_fee_aero"], "LP_FEE_CLAIM")

        # В режиме --yield-at-market: 1.5 ETH за $4,000
        states_mkt, _, _, _ = calculate_portfolio(
            parsed, {WALLET}, {}, include_gas=False, yield_at_market=True
        )
        self.assertEqual(states_mkt["ETH"].total_cost_usd, Decimal("4000"))

    def test_debt_ltv_borrow_interest_and_collateral_repay(self) -> None:
        raw_txs = [
            # Покупка 10 ETH по $3,000 ($30,000)
            make_tx(
                tx_hash="0xbuy",
                chain="celo",
                mined_at="2026-01-01T10:00:00Z",
                operation_type="trade",
                app_name="0x",
                transfers=[
                    make_transfer("out", "USDT", "30000", "30000", sender=WALLET, recipient=OTHER),
                    make_transfer("in", "WETH", "10.0", "30000"),
                ],
            ),
            # Займ 10,000 USDT в Aave V3 на Celo
            make_tx(
                tx_hash="0xborrow",
                chain="celo",
                mined_at="2026-01-02T10:00:00Z",
                operation_type="receive",
                app_name="AAVE V3",
                transfers=[
                    make_transfer("in", "USDT", "10000", "10000"),
                    make_transfer("in", "variableDebtCelUSDT", "10000", None, verified=False),
                ],
            ),
            # Погашение 3,000 USDT долга залогом (2.0 aCelWETH)
            make_tx(
                tx_hash="0xcol_repay",
                chain="celo",
                mined_at="2026-06-01T10:00:00Z",
                operation_type="send",
                app_name="AAVE V3",
                transfers=[
                    make_transfer("out", "aCelWETH", "2.0", None, sender=WALLET, recipient=OTHER, verified=False),
                    make_transfer("out", "variableDebtCelUSDT", "3000", None, sender=WALLET, recipient=OTHER, verified=False),
                ],
            ),
        ]
        raw_positions = [
            {
                "attributes": {
                    "position_type": "deposit",
                    "protocol": "Aave V3",
                    "price": 1500,
                    "value": 12000,
                    "quantity": {"numeric": "8.0"},
                    "fungible_info": {"symbol": "WETH", "implementations": []},
                },
                "relationships": {"chain": {"data": {"id": "celo"}}},
            },
            {
                "attributes": {
                    "position_type": "loan",
                    "protocol": "Aave V3",
                    "price": 1,
                    "value": 7250,
                    "quantity": {"numeric": "7250"},
                    "fungible_info": {"symbol": "USDT", "implementations": []},
                },
                "relationships": {"chain": {"data": {"id": "celo"}}},
            },
        ]

        parsed = parse_raw_transactions(raw_txs, DEFAULT_ASSET_GROUPS, {})
        states, ledger, _, lending_contracts = calculate_portfolio(parsed, {WALLET}, {}, include_gas=False)

        # Остаток ETH = 10 - 2 = 8 ETH по $3,000, реализованный PnL по 2 ETH = 3,000 - 6,000 = -3,000
        self.assertEqual(states["ETH"].quantity, Decimal("8.0"))
        self.assertEqual(states["ETH"].avg_price, Decimal("3000"))
        self.assertEqual(states["ETH"].realized_pnl_usd, Decimal("-3000"))
        self.assertEqual(ledger[-1].action, "COLLATERAL_REPAY")

        debt = summarize_debt_and_leverage(parsed, raw_positions, lending_contracts)
        self.assertEqual(debt["gross_assets_usd"], Decimal("12000"))
        self.assertEqual(debt["total_debt_usd"], Decimal("7250"))
        self.assertEqual(debt["net_equity_usd"], Decimal("4750"))
        # Заняли 10,000, погасили 3,000 -> тело 7,000; текущий долг 7,250 -> проценты 250
        self.assertEqual(debt["total_interest_est_usd"], Decimal("250"))
        self.assertEqual(len(debt["active_debt_markets"]), 1)
        self.assertAlmostEqual(float(debt["active_debt_markets"][0]["ltv_pct"]), 7250 / 12000 * 100, places=2)

    def test_solana_wallet_case_sensitivity_and_evm_bridge(self) -> None:
        sol_wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        sol_other = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"
        sol_sig_buy = "5VERv8NMvzbJMEkV8xnrLkEaWRtSz9CosKDYjCJjBRnbJLgp8uirBgmQpjKhoR4tjF3ZpRzrFmBV6UjKdiSZkQUW"
        sol_sig_bridge = "4uQeVj5tqViQh7yWWGStvkEG1Zmhx6uasJtWCJziofM5VERv8NMvzbJMEkV8xnrLkEaWRtSz9CosKDYjCJjBRn"

        # Проверяем нормализацию адресов и маршрутизацию сетей
        self.assertTrue(is_solana_wallet(sol_wallet))
        self.assertFalse(is_solana_wallet(WALLET))
        self.assertEqual(normalize_id(sol_wallet), sol_wallet)  # регистр Base58 сохранен!
        self.assertEqual(normalize_id("0xAbCdEf"), "0xabcdef")  # EVM в lower
        self.assertEqual(chains_for_wallet(sol_wallet, ["ethereum", "base"], False), ["solana"])
        self.assertEqual(chains_for_wallet(WALLET, ["ethereum", "base", "solana"], False), ["ethereum", "base"])

        # Проверяем, что fetch_positions для Solana передает only_simple, а для EVM — no_filter
        pos_urls: list[str] = []
        client = ZerionClient(api_key="test_key")

        def fake_pos_get(url: str) -> dict:
            pos_urls.append(url)
            return {"data": [], "links": {}}

        client._get_json = fake_pos_get  # type: ignore[method-assign]
        client.fetch_positions(sol_wallet, ["solana"])
        client.fetch_positions(WALLET, ["base"])
        self.assertIn("filter%5Bpositions%5D=only_simple", pos_urls[0])
        self.assertIn("filter%5Bpositions%5D=no_filter", pos_urls[1])

        raw_txs = [
            # 1. Покупка 10 SOL на Solana за 1,500 USDC (газ 0.001 SOL)
            make_tx(
                tx_hash=sol_sig_buy,
                chain="solana",
                mined_at="2026-06-01T10:00:00Z",
                operation_type="trade",
                app_name="Jupiter",
                wallet=sol_wallet,
                transfers=[
                    make_transfer("out", "USDC", "1500", "1500", sender=sol_wallet, recipient=sol_other, chain="solana"),
                    make_transfer("in", "SOL", "10.0", "1500", sender=sol_other, recipient=sol_wallet, chain="solana"),
                ],
                fee_usd="0.15",
                fee_symbol="SOL",
                fee_qty="0.001",
            ),
            # 2. Wrap 5 SOL -> 5 WSOL на Solana (не меняет среднюю цену)
            make_tx(
                tx_hash="3wrapSolSignatureCaseSensitive11111111111111111111111111111111111111111111111111111",
                chain="solana",
                mined_at="2026-06-02T10:00:00Z",
                operation_type="deposit",
                wallet=sol_wallet,
                transfers=[
                    make_transfer("out", "SOL", "5.0", "800", sender=sol_wallet, recipient=sol_other, chain="solana"),
                    make_transfer("in", "WSOL", "5.0", "800", sender=sol_other, recipient=sol_wallet, chain="solana"),
                ],
                fee_usd="0.01",
                fee_symbol="SOL",
                fee_qty="0.0001",
            ),
            # 3. Покупка 0.5 cbBTC на Base (EVM) и бридж на Solana-кошелек
            make_tx(
                tx_hash="0xbase_buy_cbbtc",
                chain="base",
                mined_at="2026-06-03T10:00:00Z",
                operation_type="trade",
                app_name="0x",
                wallet=WALLET,
                transfers=[
                    make_transfer("out", "USDC", "30000", "30000", sender=WALLET, recipient=OTHER, chain="base"),
                    make_transfer("in", "cbBTC", "0.5", "30000", sender=OTHER, recipient=WALLET, chain="base"),
                ],
            ),
            make_tx(
                tx_hash="0xbase_bridge_out",
                chain="base",
                mined_at="2026-06-04T10:00:00Z",
                operation_type="send",
                app_name="Relay",
                wallet=WALLET,
                transfers=[
                    make_transfer("out", "cbBTC", "0.5", "35000", sender=WALLET, recipient=OTHER, chain="base"),
                ],
            ),
            make_tx(
                tx_hash=sol_sig_bridge,
                chain="solana",
                mined_at="2026-06-04T10:01:00Z",
                operation_type="receive",
                app_name="Relay",
                wallet=sol_wallet,
                transfers=[
                    make_transfer("in", "cbBTC", "0.499", "34930", sender=sol_other, recipient=sol_wallet, chain="solana"),
                ],
            ),
        ]
        # Убеждаемся, что sent_from для Solana tx совпадает по регистру
        raw_txs[0]["attributes"]["sent_from"] = sol_wallet
        raw_txs[1]["attributes"]["sent_from"] = sol_wallet
        raw_txs[4]["attributes"]["sent_from"] = sol_other

        parsed = parse_raw_transactions(raw_txs, DEFAULT_ASSET_GROUPS, {})
        # Проверяем, что регистр подписи Solana не был потерян при парсинге
        self.assertEqual(parsed[0].tx_hash, sol_sig_buy)
        self.assertEqual(parsed[0].wallet, sol_wallet)

        states, ledger, gas_native, _ = calculate_portfolio(
            parsed, {WALLET, sol_wallet}, {}, include_gas=True
        )

        # SOL: 10 SOL за $1500 + $0.15 + $0.01 = $1500.16, газ = 0.0011 SOL
        self.assertEqual(states["SOL"].quantity, Decimal("10.0"))
        self.assertEqual(states["SOL"].total_cost_usd, Decimal("1500.16"))
        self.assertEqual(gas_native["SOL"], Decimal("0.0011"))

        # BTC: 0.5 cbBTC куплено за $30,000, сбриджено Base -> Solana -> 0.499 BTC с той же себестоимостью $30,000!
        self.assertEqual(states["BTC"].quantity, Decimal("0.499"))
        self.assertEqual(states["BTC"].total_cost_usd, Decimal("30000"))
        actions = {r.tx_hash: r.action for r in ledger}
        self.assertEqual(actions[sol_sig_bridge], "BRIDGE")

    def test_solana_jupiter_and_kamino_lending_collateral(self) -> None:
        sol_wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        sol_other = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"
        jup_vault = "7s1da8DduuBFqGra5bJBjpnvL5E9mGzCuMk1Qkh4or2Z"
        kamino_jlp = "B9spsrMK6pJicYtukaZzDyzsUQLgc3jbx5gHVwdDxb6y"

        raw_txs = [
            # 1. Купили 100 JLP по $4.00 ($400) и внесли в Kamino Lend
            make_tx(
                tx_hash="SolSigBuyJlp111111111111111111111111111111111111111111111111111111111111111111111111111",
                chain="solana",
                mined_at="2026-01-01T10:00:00Z",
                operation_type="trade",
                app_name="Jupiter",
                wallet=sol_wallet,
                transfers=[
                    make_transfer("out", "USDC", "400", "400", sender=sol_wallet, recipient=sol_other, chain="solana"),
                    make_transfer("in", "JLP", "100", "400", sender=sol_other, recipient=sol_wallet, chain="solana"),
                ],
            ),
            make_tx(
                tx_hash="SolSigKaminoDep11111111111111111111111111111111111111111111111111111111111111111111111",
                chain="solana",
                mined_at="2026-01-01T10:05:00Z",
                operation_type="send",
                wallet=sol_wallet,
                sent_to="",
                transfers=[
                    make_transfer("out", "JLP", "100", "400", sender=sol_wallet, recipient=kamino_jlp, chain="solana"),
                ],
            ),
            # 2. Вывели из Kamino 200 JLP (100 своих + 100 из Multiply по $5.00 = $500)
            make_tx(
                tx_hash="SolSigKaminoWdr11111111111111111111111111111111111111111111111111111111111111111111111",
                chain="solana",
                mined_at="2026-02-01T10:00:00Z",
                operation_type="receive",
                wallet=sol_wallet,
                sent_to="",
                transfers=[
                    make_transfer("in", "JLP", "200", "1000", sender=kamino_jlp, recipient=sol_wallet, chain="solana"),
                ],
            ),
            # 3. Внесли все 200 JLP в Jupiter Lend и заняли 500 USDC
            make_tx(
                tx_hash="SolSigJupDep11111111111111111111111111111111111111111111111111111111111111111111111111",
                chain="solana",
                mined_at="2026-02-01T10:05:00Z",
                operation_type="send",
                wallet=sol_wallet,
                sent_to="",
                transfers=[
                    make_transfer("out", "JLP", "200", "1000", sender=sol_wallet, recipient=jup_vault, chain="solana"),
                ],
            ),
            make_tx(
                tx_hash="SolSigJupBorrow11111111111111111111111111111111111111111111111111111111111111111111111",
                chain="solana",
                mined_at="2026-02-01T10:06:00Z",
                operation_type="receive",
                wallet=sol_wallet,
                sent_to="",
                transfers=[
                    make_transfer("in", "USDC", "500", "500", sender=jup_vault, recipient=sol_wallet, chain="solana"),
                ],
            ),
        ]

        parsed = parse_raw_transactions(raw_txs, DEFAULT_ASSET_GROUPS, {})
        states, _, _, lending_contracts = calculate_portfolio(parsed, {sol_wallet}, {}, include_gas=False)

        # JLP: 100 по $4 ($400) + 100 из Kamino Multiply по $5 ($500) = 200 JLP по $4.50, депозит в Jupiter Lend не списал остаток!
        self.assertEqual(states["JLP"].quantity, Decimal("200"))
        self.assertEqual(states["JLP"].total_cost_usd, Decimal("900"))
        self.assertEqual(states["JLP"].avg_price, Decimal("4.5"))

        debt = summarize_debt_and_leverage(
            parsed, [], lending_contracts, spot_prices={"JLP": Decimal("4.0")}
        )
        unindexed = debt["estimated_unindexed_markets"]
        self.assertEqual(len(unindexed), 1)
        self.assertEqual(unindexed[0]["protocol"], "Jupiter Lend")
        self.assertEqual(unindexed[0]["collateral"]["JLP"], Decimal("200"))
        self.assertEqual(unindexed[0]["debt_principal"]["USDC"], Decimal("500"))
        # Залог (200 * $4 = $800) и долг ($500) включены в общие итоги портфеля (LTV = 62.5%)
        self.assertEqual(debt["gross_assets_usd"], Decimal("800"))
        self.assertEqual(debt["asset_values_usd"], {"JLP": Decimal("800")})
        self.assertEqual(debt["total_debt_usd"], Decimal("500"))
        self.assertEqual(debt["net_equity_usd"], Decimal("300"))
        self.assertEqual(debt["active_debt_markets"][0]["protocol"], "Jupiter Lend*")
        self.assertEqual(debt["active_debt_markets"][0]["ltv_pct"], Decimal("62.5"))
        self.assertEqual(debt["total_interest_est_usd"], Decimal("0"))

    def test_auto_discovery_and_top_by_cost_basis(self) -> None:
        raw_positions = [
            {
                "attributes": {
                    "position_type": "wallet",
                    "value": 5000,
                    "fungible_info": {"symbol": "LINK", "flags": {"verified": True}},
                },
            },
            {
                "attributes": {
                    "position_type": "wallet",
                    "value": 500,
                    "fungible_info": {"symbol": "USDC", "flags": {"verified": True}},
                },
            },
            {
                "attributes": {
                    "position_type": "deposit",
                    "value": 2000,
                    "fungible_info": {"symbol": "aEthWETH", "flags": {"verified": False}},
                },
            },
            {
                "attributes": {
                    "position_type": "wallet",
                    "value": 2,
                    "fungible_info": {"symbol": "DUST", "flags": {"verified": True}},
                },
            },
            {
                "attributes": {
                    "position_type": "loan",
                    "value": 1000,
                    "fungible_info": {"symbol": "AAVE", "flags": {"verified": True}},
                },
            },
        ]

        expanded = discover_auto_symbols(raw_positions, [], DEFAULT_ASSET_GROUPS, min_discovery_usd=Decimal("10"))
        self.assertIn("LINK", expanded)
        self.assertNotIn("USDC", expanded)      # стейблкоин исключен
        self.assertNotIn("AETHWETH", expanded)  # aToken исключен
        self.assertNotIn("DUST", expanded)      # ниже порога discovery
        self.assertNotIn("AAVE", expanded)      # loan не считается активом

        states = {
            "BTC": AssetState(asset="BTC", quantity=Decimal("1"), total_cost_usd=Decimal("50000")),
            "ETH": AssetState(asset="ETH", quantity=Decimal("20"), total_cost_usd=Decimal("60000")),
            "LINK": AssetState(asset="LINK", quantity=Decimal("300"), total_cost_usd=Decimal("4000")),
            "TINY": AssetState(asset="TINY", quantity=Decimal("5"), total_cost_usd=Decimal("50")),
        }
        live_qty = {"BTC": Decimal("1"), "ETH": Decimal("20"), "LINK": Decimal("300"), "TINY": Decimal("5")}
        spot = {"BTC": Decimal("70000"), "ETH": Decimal("2000"), "LINK": Decimal("15"), "TINY": Decimal("10")}

        # По умолчанию (top=2, min_usd=100): сортировка по себестоимости (ETH $60k > BTC $50k > LINK $4k), TINY < $100 скрыт
        selected, hidden = select_top_assets(states, live_qty, spot, top_n=2, min_usd=Decimal("100"))
        self.assertEqual(selected, ["ETH", "BTC"])
        self.assertEqual(hidden, ["LINK", "TINY"])

    def test_period_performance_and_price_chart_cache(self) -> None:
        ref_dt = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
        t_24h = ref_dt - timedelta(days=1)
        t_7d = ref_dt - timedelta(days=7)
        t_30d = ref_dt - timedelta(days=30)
        t_365d = ref_dt - timedelta(days=365)

        # История:
        # - 1 год назад: купили 1.0 BTC по $50,000 (цена сейчас $60,000)
        # - 3 дня назад: заняли $5,500 USDC в Aave и докупили 0.1 BTC за $5,500 (свои вводы за 7д = $0!)
        raw_txs = [
            make_tx(
                tx_hash="0xbuy_old",
                chain="base",
                mined_at=(t_365d - timedelta(days=10)).isoformat().replace("+00:00", "Z"),
                operation_type="trade",
                app_name="0x",
                transfers=[
                    make_transfer("out", "USDC", "50000", "50000", sender=WALLET, recipient=OTHER),
                    make_transfer("in", "cbBTC", "1.0", "50000"),
                ],
            ),
            make_tx(
                tx_hash="0xborrow_3d",
                chain="base",
                mined_at=(ref_dt - timedelta(days=3)).isoformat().replace("+00:00", "Z"),
                operation_type="receive",
                app_name="AAVE V3",
                transfers=[
                    make_transfer("in", "USDC", "5500", "5500"),
                    make_transfer("in", "variableDebtBasUSDC", "5500", None, verified=False),
                ],
            ),
            make_tx(
                tx_hash="0xbuy_3d",
                chain="base",
                mined_at=(ref_dt - timedelta(days=3) + timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
                operation_type="trade",
                app_name="0x",
                transfers=[
                    make_transfer("out", "USDC", "5500", "5500", sender=WALLET, recipient=OTHER),
                    make_transfer("in", "cbBTC", "0.1", "5500"),
                ],
            ),
        ]

        parsed = parse_raw_transactions(raw_txs, DEFAULT_ASSET_GROUPS, {})
        _, ledger, _, lending_contracts = calculate_portfolio(parsed, {WALLET}, {}, include_gas=False)

        # Текущее состояние: 1.1 BTC по $60,000 = $66,000, долг $5,500 -> NAV = $60,500
        live_qty = {"BTC": Decimal("1.1")}
        spot = {"BTC": Decimal("60000")}
        debt_summary = {
            "gross_assets_usd": Decimal("66000"),
            "total_debt_usd": Decimal("5500"),
            "net_equity_usd": Decimal("60500"),
        }
        price_charts = {
            "BTC": {
                "points": [
                    [int(t_365d.timestamp()), 40000.0],
                    [int(t_30d.timestamp()), 50000.0],
                    [int(t_7d.timestamp()), 52000.0],
                    [int(t_24h.timestamp()), 58000.0],
                    [int(ref_dt.timestamp()), 60000.0],
                ]
            }
        }

        perf = calculate_period_performance(
            selected_bases=["BTC"],
            ledger=ledger,
            txs=parsed,
            live_qty=live_qty,
            spot_prices=spot,
            debt_summary=debt_summary,
            discovered_lending_contracts=lending_contracts,
            price_charts=price_charts,
            ref_dt=ref_dt,
        )
        rows = {r["label"]: r for r in perf["portfolio_rows"]}

        # За 24ч: сделок не было, 1.1 BTC вырос с $58k до $60k -> PnL = +$2,200, свои вводы = $0
        self.assertEqual(rows["24ч"]["net_own_flow"], Decimal("0"))
        self.assertEqual(rows["24ч"]["pnl_usd"], Decimal("2200"))

        # За 7д: было 1.0 BTC по $52k (NAV_0 = $52,000), заняли $5,500 и купили 0.1 BTC за $5,500 -> свои вводы = $0!
        # PnL = 1.0 * ($60k - $52k) + 0.1 * ($60k - $55k) = $8,000 + $500 = +$8,500!
        self.assertEqual(rows["7д"]["net_own_flow"], Decimal("0"))
        self.assertEqual(rows["7д"]["nav_0"], Decimal("52000"))
        self.assertEqual(rows["7д"]["pnl_usd"], Decimal("8500"))
        self.assertAlmostEqual(float(rows["7д"]["ret_pct"]), 8500 / 52000 * 100, places=2)

        # Проверяем TTL-кеширование update_price_charts_cache: повторный вызов сразу не делает API-запросов
        calls: list[str] = []
        client = ZerionClient(api_key="test_key")

        def fake_chart_get(url: str) -> dict:
            calls.append(url)
            return {"data": {"attributes": {"points": [[int(ref_dt.timestamp()), 60000.0]]}}}

        client._get_json = fake_chart_get  # type: ignore[method-assign]
        charts_1, changed_1 = update_price_charts_cache(
            client, ["BTC"], {"BTC": "wbtc-id"}, {}, force_refresh=False
        )
        self.assertTrue(changed_1)
        self.assertEqual(len(calls), 2)  # year + day

        charts_2, changed_2 = update_price_charts_cache(
            client, ["BTC"], {"BTC": "wbtc-id"}, charts_1, force_refresh=False
        )
        self.assertFalse(changed_2)
        self.assertEqual(len(calls), 2)  # 0 новых запросов благодаря TTL-кешу!

    def test_live_positions_aggregation(self) -> None:
        raw_positions = [
            {
                "attributes": {
                    "position_type": "wallet",
                    "protocol": None,
                    "price": 90000,
                    "value": 90000,
                    "quantity": {"numeric": "1.0"},
                    "fungible_info": {"symbol": "cbBTC", "implementations": []},
                },
                "relationships": {"chain": {"data": {"id": "base"}}},
            },
            {
                "attributes": {
                    "position_type": "deposit",
                    "protocol": "morpho",
                    "price": 90000,
                    "value": 45000,
                    "quantity": {"numeric": "0.5"},
                    "fungible_info": {"symbol": "cirBTC", "implementations": []},
                },
                "relationships": {"chain": {"data": {"id": "arc"}}},
            },
        ]
        live_qty, spot, breakdown = summarize_live_positions(
            raw_positions, DEFAULT_ASSET_GROUPS, {}
        )
        self.assertEqual(live_qty["BTC"], Decimal("1.5"))
        self.assertEqual(spot["BTC"], Decimal("90000"))
        self.assertEqual(len(breakdown), 2)

    def test_zap_lp_dust_refund_not_counted_as_full_dex_buy(self) -> None:
        raw_txs = [
            # 1. Нормальная DEX-покупка 0.02 cbBTC за 2000 USDC
            make_tx(
                tx_hash="0xzap_1_real_buy",
                chain="base",
                mined_at="2025-09-24T11:34:15Z",
                operation_type="trade",
                transfers=[
                    make_transfer("out", "USDC", "2000", "2000", sender=WALLET, recipient=OTHER, chain="base"),
                    make_transfer("in", "cbBTC", "0.02", "2000", chain="base", price_usd="100000"),
                ],
                fee_usd="0.10",
            ),
            # 2. Долив 600 USDC через Zap-контракт в существующую LP-позицию со сдачей 0.00001015 cbBTC ($1.16)
            make_tx(
                tx_hash="0xzap_2_btc_dust",
                chain="base",
                mined_at="2025-09-24T17:32:47Z",
                operation_type="trade",
                transfers=[
                    make_transfer("out", "USDC", "600", "599.78", sender=WALLET, recipient=OTHER, chain="base"),
                    make_transfer("in", "cbBTC", "0.00001015", "1.16", chain="base", price_usd="114285"),
                ],
                fee_usd="0.08",
            ),
            # 3. Долив 500 USDC через Zap со сдачей 12 wei WETH (value=0, но price известен)
            make_tx(
                tx_hash="0xzap_3_eth_wei_dust",
                chain="base",
                mined_at="2025-09-24T18:00:00Z",
                operation_type="trade",
                transfers=[
                    make_transfer("out", "USDC", "500", "499.80", sender=WALLET, recipient=OTHER, chain="base"),
                    make_transfer("in", "WETH", "0.000000000000000012", "0", chain="base", price_usd="4626.86"),
                ],
                fee_usd="0.05",
            ),
            # 4. Обычная DEX-покупка ETH, где у токена нет цены Zerion (value=None, price=None) — берем other_out_usd
            make_tx(
                tx_hash="0xzap_4_no_price_real_buy",
                chain="base",
                mined_at="2025-09-24T19:00:00Z",
                operation_type="trade",
                transfers=[
                    make_transfer("out", "USDC", "1000", "1000", sender=WALLET, recipient=OTHER, chain="base"),
                    make_transfer("in", "ETH", "0.25", None, chain="base"),
                ],
                fee_usd="0.20",
            ),
        ]

        parsed = parse_raw_transactions(raw_txs, DEFAULT_ASSET_GROUPS, {})
        states, ledger, _, _ = calculate_portfolio(
            txs=parsed,
            user_wallets={WALLET},
            overrides={},
            include_gas=True,
        )

        btc = states["BTC"]
        self.assertEqual(btc.quantity, Decimal("0.02001015"))
        # Себестоимость: 2000 + 0.10 (газ покупки) + 1.16 (рыночная цена сдачи, без $599.78 и без $0.08 газа LP)
        self.assertEqual(btc.total_cost_usd, Decimal("2001.26"))
        self.assertEqual(btc.total_gas_usd, Decimal("0.10"))

        eth = states["ETH"]
        self.assertAlmostEqual(float(eth.total_cost_usd), 1000.20, places=6)
        self.assertEqual(eth.total_gas_usd, Decimal("0.20"))

        by_hash = {r.tx_hash: r for r in ledger}
        self.assertEqual(by_hash["0xzap_1_real_buy"].action, "DEX_BUY")
        self.assertEqual(by_hash["0xzap_2_btc_dust"].action, "ZAP_DUST")
        self.assertEqual(by_hash["0xzap_2_btc_dust"].usd_amount, Decimal("1.16"))
        self.assertEqual(by_hash["0xzap_2_btc_dust"].gas_usd, Decimal("0"))
        self.assertEqual(by_hash["0xzap_3_eth_wei_dust"].action, "ZAP_DUST")
        self.assertLess(by_hash["0xzap_3_eth_wei_dust"].usd_amount, Decimal("0.01"))
        self.assertEqual(by_hash["0xzap_4_no_price_real_buy"].action, "DEX_BUY")
        self.assertEqual(by_hash["0xzap_4_no_price_real_buy"].usd_amount, Decimal("1000.20"))

    def test_zerion_client_rate_limit_pacing_and_429_backoff(self) -> None:
        import io
        import urllib.error
        from unittest.mock import patch

        client = ZerionClient(
            api_key="test_key",
            min_request_interval=0.65,
            chart_request_interval=1.1,
        )

        clock = [100.0]
        sleeps: list[float] = []

        def fake_monotonic() -> float:
            return clock[0]

        def fake_sleep(sec: float) -> None:
            sleeps.append(round(sec, 3))
            clock[0] += sec

        class FakeResp:
            def __init__(self, payload: bytes):
                self._payload = payload

            def read(self) -> bytes:
                return self._payload

            def __enter__(self) -> "FakeResp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

        call_count = [0]

        def fake_urlopen(req: object, timeout: int = 30) -> FakeResp:
            call_count[0] += 1
            if call_count[0] == 3:
                raise urllib.error.HTTPError(
                    url="https://api.zerion.io/v1/fungibles/btc/charts/day",
                    code=429,
                    msg="Too Many Requests",
                    hdrs={"Retry-After": "2.5"},
                    fp=io.BytesIO(b"rate limit"),
                )
            return FakeResp(b'{"data": []}')

        with (
            patch("calc_avg_price.time.monotonic", side_effect=fake_monotonic),
            patch("calc_avg_price.time.sleep", side_effect=fake_sleep),
            patch("calc_avg_price.urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            # 1-й запрос: без паузы
            client._get_json("https://api.zerion.io/v1/wallets/0x1/positions/")
            self.assertEqual(sleeps, [])

            # 2-й запрос (chart): должен выдержать chart_request_interval = 1.1с
            client._get_json("https://api.zerion.io/v1/fungibles/eth/charts/day")
            self.assertEqual(sleeps, [1.1])

            # 3-й запрос (chart): пауза 1.1с -> HTTP 429 с Retry-After: 2.5 -> пауза 2.5с -> retry без двойного ожидания
            client._get_json("https://api.zerion.io/v1/fungibles/btc/charts/day")
            self.assertEqual(sleeps, [1.1, 1.1, 2.5])
            self.assertGreaterEqual(client._request_interval, 1.2)
            self.assertGreaterEqual(client._chart_interval, 1.2)

            # 4-й запрос после 429 уже идёт с увеличенной паузой >= 1.2с
            client._get_json("https://api.zerion.io/v1/fungibles/sol/charts/day")
            self.assertEqual(len(sleeps), 4)
            self.assertGreaterEqual(sleeps[-1], 1.2)

    def test_pending_canonical_l2_bridge_accounting_and_completion(self) -> None:
        op_bridge = "0x4200000000000000000000000000000000000010"
        arb_sys = "0x0000000000000000000000000000000000000064"
        zero_addr = "0x0000000000000000000000000000000000000000"

        # 1. Купили 10 ETH по $2,000 ($20,000), затем отправили 4 WETH с Celo через OP Stack L2StandardBridge
        # и 1 ETH с Arbitrum через ArbSys — оба вывода ещё в пути (не заклеймлены на Ethereum).
        ref_dt = datetime(2026, 12, 16, 14, 0, 0, tzinfo=timezone.utc)
        raw_txs = [
            make_tx(
                tx_hash="0xbuy_eth",
                chain="celo",
                mined_at="2026-11-01T10:00:00Z",
                operation_type="trade",
                app_name="0x",
                transfers=[
                    make_transfer("out", "USDT", "20000", "20000", sender=WALLET, recipient=OTHER, chain="celo"),
                    make_transfer("in", "WETH", "10.0", "20000", chain="celo"),
                ],
            ),
            make_tx(
                tx_hash="0xcelo_l2_burn",
                chain="celo",
                mined_at="2026-12-16T11:50:00Z",
                operation_type="burn",
                sent_to=op_bridge,
                transfers=[
                    make_transfer("out", "WETH", "4.0", "5600", sender=WALLET, recipient=zero_addr, chain="celo"),
                ],
                fee_usd="0.05",
            ),
            make_tx(
                tx_hash="0xarb_l2_eth_exit",
                chain="arbitrum",
                mined_at="2026-12-16T12:00:00Z",
                operation_type="send",
                sent_to=arb_sys,
                transfers=[
                    make_transfer("out", "ETH", "1.0", "1400", sender=WALLET, recipient=arb_sys, chain="arbitrum"),
                ],
                fee_usd="0.10",
            ),
            # Также незавершённый вывод 500 USDC через OP Stack мост
            make_tx(
                tx_hash="0xbase_usdc_exit",
                chain="base",
                mined_at="2026-12-16T12:10:00Z",
                operation_type="burn",
                sent_to=op_bridge,
                transfers=[
                    make_transfer("out", "USDC", "500", "500", sender=WALLET, recipient=zero_addr, chain="base"),
                ],
            ),
        ]

        parsed = parse_raw_transactions(raw_txs, DEFAULT_ASSET_GROUPS, {})
        states, ledger, _, lending_contracts = calculate_portfolio(
            txs=parsed,
            user_wallets={WALLET},
            overrides={},
            include_gas=True,
            ref_dt=ref_dt,
        )
        pending = collect_pending_canonical_bridges(parsed, overrides={}, ref_dt=ref_dt)

        # Себестоимость и остаток 10 ETH сохранены (плюс $0.15 газа), действия — BRIDGE_PENDING (не SEND_OUT)
        self.assertEqual(states["ETH"].quantity, Decimal("10.0"))
        self.assertEqual(states["ETH"].total_cost_usd, Decimal("20000.15"))
        actions = {r.tx_hash: r.action for r in ledger}
        self.assertEqual(actions["0xcelo_l2_burn"], "BRIDGE_PENDING")
        self.assertEqual(actions["0xarb_l2_eth_exit"], "BRIDGE_PENDING")
        self.assertEqual(len(pending), 3)

        # Проверяем NAV и live_qty: на кошельках Zerion видит только оставшиеся 5 ETH по $1,500 ($7,500) + долг $2,000
        raw_positions = [
            {
                "attributes": {
                    "position_type": "wallet",
                    "protocol": None,
                    "price": 1500,
                    "value": 7500,
                    "quantity": {"numeric": "5.0"},
                    "fungible_info": {"symbol": "WETH", "implementations": []},
                },
                "relationships": {"chain": {"data": {"id": "celo"}}},
            },
            {
                "attributes": {
                    "position_type": "loan",
                    "protocol": "Aave V3",
                    "price": 1,
                    "value": 2000,
                    "quantity": {"numeric": "2000"},
                    "fungible_info": {"symbol": "USDC", "implementations": []},
                },
                "relationships": {"chain": {"data": {"id": "arbitrum"}}},
            },
        ]
        spot = {"ETH": Decimal("1500")}
        debt_summary = summarize_debt_and_leverage(
            parsed, raw_positions, lending_contracts, spot_prices=spot, pending_bridges=pending
        )
        # Gross = $7,500 (on-chain) + 5 ETH * $1,500 ($7,500) + $500 USDC = $15,500; NAV = $15,500 - $2,000 = $13,500
        self.assertEqual(debt_summary["in_transit_assets_usd"], Decimal("8000"))
        self.assertEqual(debt_summary["gross_assets_usd"], Decimal("15500"))
        self.assertEqual(debt_summary["asset_values_usd"], {"ETH": Decimal("15000"), "USDC": Decimal("500")})
        self.assertEqual(debt_summary["net_equity_usd"], Decimal("13500"))

        # Проверяем динамику за 24ч: цена ETH выросла с $1,400 до $1,500 -> PnL на ВСЕ 10 ETH = +$1,000, свои вводы = $0!
        live_qty = {"ETH": Decimal("10.0")}  # 5 on-chain + 5 pending
        price_charts = {
            "ETH": {
                "points": [
                    [int((ref_dt - timedelta(days=1)).timestamp()), 1400.0],
                    [int(ref_dt.timestamp()), 1500.0],
                ]
            }
        }
        perf = calculate_period_performance(
            selected_bases=["ETH"],
            ledger=ledger,
            txs=parsed,
            live_qty=live_qty,
            spot_prices=spot,
            debt_summary=debt_summary,
            discovered_lending_contracts=lending_contracts,
            price_charts=price_charts,
            ref_dt=ref_dt,
        )
        row_24h = {r["label"]: r for r in perf["portfolio_rows"]}["24ч"]
        self.assertEqual(row_24h["net_own_flow"], Decimal("0"))
        self.assertEqual(row_24h["pnl_usd"], Decimal("1000"))

        # 2. Через 12 дней (> 8д, но <= 30д) все три вывода заклеймлены на Ethereum -> автоматически закрываются без дублей
        ref_after_claim = datetime(2026, 12, 28, 15, 0, 0, tzinfo=timezone.utc)
        raw_txs_claimed = raw_txs + [
            make_tx(
                tx_hash="0xeth_claim_celo",
                chain="ethereum",
                mined_at="2026-12-28T12:00:00Z",
                operation_type="receive",
                transfers=[make_transfer("in", "WETH", "4.0", "6000", chain="ethereum")],
            ),
            make_tx(
                tx_hash="0xeth_claim_arb",
                chain="ethereum",
                mined_at="2026-12-28T12:05:00Z",
                operation_type="receive",
                transfers=[make_transfer("in", "ETH", "1.0", "1500", chain="ethereum")],
            ),
            make_tx(
                tx_hash="0xeth_claim_usdc",
                chain="ethereum",
                mined_at="2026-12-28T12:10:00Z",
                operation_type="receive",
                transfers=[make_transfer("in", "USDC", "500", "500", chain="ethereum")],
            ),
        ]
        parsed_claimed = parse_raw_transactions(raw_txs_claimed, DEFAULT_ASSET_GROUPS, {})
        states_c, ledger_c, _, _ = calculate_portfolio(
            txs=parsed_claimed, user_wallets={WALLET}, overrides={}, include_gas=True, ref_dt=ref_after_claim
        )
        pending_c = collect_pending_canonical_bridges(parsed_claimed, overrides={}, ref_dt=ref_after_claim)
        self.assertEqual(pending_c, [])
        self.assertEqual(states_c["ETH"].quantity, Decimal("10.0"))
        self.assertEqual(states_c["ETH"].total_cost_usd, Decimal("20000.15"))
        actions_c = {r.tx_hash: r.action for r in ledger_c}
        self.assertEqual(actions_c["0xeth_claim_celo"], "BRIDGE")
        self.assertEqual(actions_c["0xeth_claim_arb"], "BRIDGE")
        self.assertNotIn("0xcelo_l2_burn", actions_c)

        # 3. Просроченный (> 30д) неклеймленный вывод перестаёт считаться pending и трактуется как SEND_OUT
        ref_expired = datetime(2027, 2, 1, 12, 0, 0, tzinfo=timezone.utc)
        states_exp, ledger_exp, _, _ = calculate_portfolio(
            txs=parsed, user_wallets={WALLET}, overrides={}, include_gas=True, ref_dt=ref_expired
        )
        pending_exp = collect_pending_canonical_bridges(parsed, overrides={}, ref_dt=ref_expired)
        self.assertEqual(pending_exp, [])
        self.assertEqual(states_exp["ETH"].quantity, Decimal("5.0"))
        actions_exp = {r.tx_hash: r.action for r in ledger_exp}
        self.assertEqual(actions_exp["0xcelo_l2_burn"], "SEND_OUT")
        self.assertEqual(actions_exp["0xarb_l2_eth_exit"], "SEND_OUT")

    def test_parse_cgs_config(self) -> None:
        default_cfg = parse_cgs_config({})
        self.assertEqual(default_cfg["target_ltv_pct"], Decimal("50"))
        self.assertEqual(default_cfg["min_hf"], Decimal("1.3"))
        self.assertEqual(default_cfg["target_hf"], Decimal("1.5"))
        self.assertEqual(default_cfg["gm_triggers_pct"], [Decimal("7"), Decimal("15"), Decimal("30")])
        self.assertEqual(default_cfg["liquidation_thresholds"], {})

        custom_cfg = parse_cgs_config(
            {
                "cgs": {
                    "target_ltv_pct": 45,
                    "min_hf": 1.35,
                    "target_hf": 1.6,
                    "gm_triggers_pct": [30, 7, 15],
                    "liquidation_thresholds": {
                        "arc:Morpho": 86,
                        "arbitrum:Aave V3": 0.80,
                    },
                }
            }
        )
        self.assertEqual(custom_cfg["target_ltv_pct"], Decimal("45"))
        self.assertEqual(custom_cfg["gm_triggers_pct"], [Decimal("7"), Decimal("15"), Decimal("30")])
        self.assertEqual(custom_cfg["liquidation_thresholds"]["arc:morpho"], Decimal("0.86"))
        self.assertEqual(custom_cfg["liquidation_thresholds"]["arbitrum:aave v3"], Decimal("0.80"))

        with self.assertRaises(ValueError):
            parse_cgs_config({"cgs": {"min_hf": 1.6, "target_hf": 1.5}})
        with self.assertRaises(ValueError):
            parse_cgs_config({"cgs": {"target_ltv_pct": 100}})
        with self.assertRaises(ValueError):
            parse_cgs_config({"cgs": {"liquidation_thresholds": {"arc:morpho": 120}}})

    def test_cgs_zones_hf_and_gm_fifo_layers(self) -> None:
        gm_pool_addr = "0x70d95587d40a2caf56bd97485ab3eec10bee6336"
        raw_txs = [
            # 1. Первый GM-депозит: 1000 USDC -> 500 GM при ETH = $3000
            make_tx(
                tx_hash="0xgm_dep_1_send",
                chain="arbitrum",
                mined_at="2026-08-01T10:00:00Z",
                operation_type="send",
                transfers=[
                    make_transfer("out", "USDC", "1000", "1000", chain="arbitrum", sender=WALLET, recipient=OTHER),
                    make_transfer("out", "ETH", "0.0003", "0.90", chain="arbitrum", sender=WALLET, recipient=OTHER),
                ],
            ),
            make_tx(
                tx_hash="0xgm_dep_1_recv",
                chain="arbitrum",
                mined_at="2026-08-01T10:00:03Z",
                operation_type="receive",
                transfers=[
                    make_transfer("in", "GM", "500", None, address=gm_pool_addr, chain="arbitrum", verified=False),
                    make_transfer("in", "ETH", "0.0001", "0.30", chain="arbitrum"),
                ],
            ),
            # 2. Второй GM-депозит: 2000 USDC -> 1000 GM при ETH = $2500
            make_tx(
                tx_hash="0xgm_dep_2_send",
                chain="arbitrum",
                mined_at="2026-09-18T12:00:00Z",
                operation_type="send",
                transfers=[
                    make_transfer("out", "USDC", "2000", "2000", chain="arbitrum", sender=WALLET, recipient=OTHER),
                    make_transfer("out", "ETH", "0.0003", "0.75", chain="arbitrum", sender=WALLET, recipient=OTHER),
                ],
            ),
            make_tx(
                tx_hash="0xgm_dep_2_recv",
                chain="arbitrum",
                mined_at="2026-09-18T12:00:02Z",
                operation_type="receive",
                transfers=[
                    make_transfer("in", "GM", "1000", None, address=gm_pool_addr, chain="arbitrum", verified=False),
                    make_transfer("in", "ETH", "0.0001", "0.25", chain="arbitrum"),
                ],
            ),
            # 3. Частичный выкуп 800 GM: полностью закрывает слой 1 (500 GM) и 300 GM из слоя 2 -> остаётся 700 GM слоя 2
            make_tx(
                tx_hash="0xgm_red_send",
                chain="arbitrum",
                mined_at="2026-11-20T16:00:00Z",
                operation_type="send",
                transfers=[
                    make_transfer("out", "GM", "800", None, address=gm_pool_addr, chain="arbitrum", sender=WALLET, recipient=OTHER, verified=False),
                    make_transfer("out", "ETH", "0.0003", "0.50", chain="arbitrum", sender=WALLET, recipient=OTHER),
                ],
            ),
            make_tx(
                tx_hash="0xgm_red_recv",
                chain="arbitrum",
                mined_at="2026-11-20T16:00:04Z",
                operation_type="receive",
                transfers=[
                    make_transfer("in", "WETH", "0.5", "800", chain="arbitrum"),
                    make_transfer("in", "USDC", "800", "800", chain="arbitrum"),
                    make_transfer("in", "ETH", "0.0001", "0.16", chain="arbitrum"),
                ],
            ),
        ]
        raw_txs[1]["attributes"]["sent_from"] = OTHER
        raw_txs[3]["attributes"]["sent_from"] = OTHER
        raw_txs[5]["attributes"]["sent_from"] = OTHER

        def make_pos(chain: str, proto: str | None, ptype: str, sym: str, qty: str, val: str, price: str, pool_addr: str = "", name: str = "") -> dict:
            return {
                "attributes": {
                    "position_type": ptype,
                    "protocol": proto,
                    "name": name or (proto or "Asset"),
                    "pool_address": pool_addr or None,
                    "price": float(price),
                    "value": float(val),
                    "quantity": {"numeric": qty},
                    "fungible_info": {"symbol": sym, "implementations": []},
                },
                "relationships": {"chain": {"data": {"id": chain}}},
            }

        raw_positions = [
            # Growth: Morpho Arc (LTV 70%, LT=86% -> HF=1.2286 < 1.3 -> CRIT)
            make_pos("arc", "Morpho", "deposit", "cirBTC", "0.2", "10000", "50000"),
            make_pos("arc", "Morpho", "loan", "USDC", "7000", "7000", "1"),
            # Growth: Aave Ethereum (LTV 45%, WETH + XAUt -> OK)
            make_pos("ethereum", "Aave V3", "deposit", "WETH", "4", "6000", "1500"),
            make_pos("ethereum", "Aave V3", "deposit", "XAUt", "1", "4000", "4000"),
            make_pos("ethereum", "Aave V3", "loan", "USDC", "4500", "4500", "1"),
            # Yield GM: GMX V2 WETH/USDC ($1,200 total)
            make_pos("arbitrum", "GMX V2", "deposit", "WETH", "0.4", "600", "1500", pool_addr=gm_pool_addr, name="GMX V2 WETH/USDC Pool"),
            make_pos("arbitrum", "GMX V2", "deposit", "USDC", "600", "600", "1", pool_addr=gm_pool_addr, name="GMX V2 WETH/USDC Pool"),
            # Yield CLMM: Uniswap V3 volatile pair ($1,000 total: обе половины в Yield LP)
            make_pos("base", "Uniswap V3", "deposit", "WETH", "0.333333", "500", "1500", pool_addr="0xclmm1"),
            make_pos("base", "Uniswap V3", "deposit", "USDC", "500", "500", "1", pool_addr="0xclmm1"),
            # Stability: свободный USDC ($800) + стейбловый пул Curve ($1,200)
            make_pos("arbitrum", None, "wallet", "USDC", "800", "800", "1"),
            make_pos("ethereum", "Curve", "deposit", "USDT", "1200", "1200", "1", pool_addr="0xcurve_stable"),
            # Кошелёк / Прочее: 0.2 ETH ($300)
            make_pos("ethereum", None, "wallet", "ETH", "0.2", "300", "1500"),
        ]

        parsed = parse_raw_transactions(raw_txs, DEFAULT_ASSET_GROUPS, {})
        spot = {"BTC": Decimal("50000"), "ETH": Decimal("1500"), "GOLD": Decimal("4000")}
        debt_summary = summarize_debt_and_leverage(
            parsed, raw_positions, set(), spot_prices=spot, symbol_map=DEFAULT_ASSET_GROUPS, contract_map={}
        )
        cgs_cfg = parse_cgs_config({})
        cgs = summarize_cgs(
            txs=parsed,
            raw_positions=raw_positions,
            debt_summary=debt_summary,
            spot_prices=spot,
            symbol_map=DEFAULT_ASSET_GROUPS,
            contract_map={},
            cgs_config=cgs_cfg,
        )

        # 1. Зоны суммируются строго в Gross Assets ($24,500)
        z = cgs["zones"]
        self.assertEqual(z["growth_usd"], Decimal("20000"))
        self.assertEqual(z["yield_gm_usd"], Decimal("1200"))
        self.assertEqual(z["yield_lp_usd"], Decimal("1000"))
        self.assertEqual(z["stability_wallet_usd"], Decimal("800"))
        self.assertEqual(z["stability_defi_usd"], Decimal("1200"))
        self.assertEqual(z["wallet_other_usd"], Decimal("300"))
        self.assertEqual(
            z["growth_usd"] + z["yield_total_usd"] + z["stability_total_usd"] + z["wallet_other_usd"],
            debt_summary["gross_assets_usd"],
        )

        # 2. Рынки отсортированы по HF: Morpho первый (CRIT), Aave Ethereum второй (OK)
        self.assertEqual(len(cgs["market_risks"]), 2)
        m_morpho, m_aave = cgs["market_risks"]
        self.assertEqual(m_morpho["chain"], "arc")
        self.assertEqual(m_morpho["status"], "CRIT")
        # HF = 10000 * 0.86 / 7000 = 1.22857...; repay to HF 1.5 = 7000 - 8600/1.5 = 1266.67
        self.assertAlmostEqual(float(m_morpho["est_hf"]), 8600 / 7000, places=4)
        self.assertAlmostEqual(float(m_morpho["repay_to_target_hf"]), 7000 - 8600 / 1.5, places=2)
        self.assertEqual(m_morpho["repay_to_target_ltv"], Decimal("2000"))
        self.assertEqual(m_aave["status"], "OK")
        self.assertEqual(m_aave["repay_to_target_hf"], Decimal("0"))
        self.assertEqual(m_aave["repay_to_target_ltv"], Decimal("0"))

        # 3. GM FIFO: остался только слой 2 (700 GM из 1000 GM, вход $1400, ETH $2500 -> $1500 = -40%, все 3 триггера сработали)
        self.assertEqual(len(cgs["gm_pools"]), 1)
        pool = cgs["gm_pools"][0]
        self.assertEqual(pool["total_gm_qty"], Decimal("700"))
        self.assertEqual(pool["underlying_base"], "ETH")
        self.assertEqual(len(pool["layers"]), 1)
        layer = pool["layers"][0]
        self.assertEqual(layer["opened_at"], "2026-09-18")
        self.assertEqual(layer["gm_qty_rem"], Decimal("700"))
        self.assertEqual(layer["cost_usd_rem"], Decimal("1400"))
        self.assertEqual(layer["entry_price"], Decimal("2500"))
        self.assertEqual(layer["price_change_pct"], Decimal("-40"))
        self.assertTrue(all(t["hit"] for t in layer["triggers"]))

        # 4. Проверяем рендер в stdout
        buf = StringIO()
        with redirect_stdout(buf):
            print_cgs_summary(cgs)
        out = buf.getvalue()
        self.assertIn("АНАЛИТИКА CAPITAL GROWTH SYSTEM (CGS)", out)
        self.assertIn("arc / Morpho", out)
        self.assertIn("!! HF<1.3", out)
        self.assertIn("GMX V2 WETH/USDC Pool", out)
        self.assertIn("слой 2026-09-18: 700.00 GM", out)


if __name__ == "__main__":
    unittest.main()
