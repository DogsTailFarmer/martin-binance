"""
Cyclic grid strategy based on martingale
"""
__author__ = "Jerry Fedorenko"
__copyright__ = "Copyright © 2021-2025 Jerry Fedorenko aka VM"
__license__ = "MIT"
__version__ = "3.2.7"
__maintainer__ = "Jerry Fedorenko"
__contact__ = 'https://github.com/DogsTailFarmer'
##################################################################
import asyncio
import logging
import sys
import gc
import statistics
from decimal import Decimal, ROUND_HALF_EVEN, ROUND_FLOOR, ROUND_CEILING, ROUND_HALF_DOWN, ROUND_HALF_UP
import math
import aiosqlite
from apscheduler.schedulers.asyncio import AsyncIOScheduler
import pymannkendall as mk
from pathlib import Path
import traceback
import shlex

import orjson
from datetime import datetime, timezone
import os
import psutil
import numpy as np
import ctypes
import ctypes.util

from typing import Dict, Optional, Tuple

from martin_binance import DB_FILE, KLINES_INIT, HEARTBEAT, __version__ as release_ver
from martin_binance.db_utils import db_management, save_to_db
from martin_binance.strategy_base import StrategyBase, __version__ as msb_ver
from martin_binance.lib import (
    Ticker,
    FundsEntry,
    OrderBook,
    Style,
    any2str,
    OrderUpdate,
    Orders,
    f2d,
    solve,
    tasks_manage,
)
from martin_binance.params import *  # NOSONAR python:S2208
from martin_binance.backup import BACKUP_REGISTRY, DecimalStr, init_dynamic_model, save2json, load_state

scheduler = AsyncIOScheduler()
logging.getLogger("apscheduler.executors.default").setLevel(logging.CRITICAL)

O_DEC: DecimalStr = Decimal('0')
TICKER_UPDATE_TIMEOUT = 600
VERSION = f"{release_ver} + {HEAD_VERSION} + {__version__} + {msb_ver}"


def get_mode_details(mode):
    mode_mapping = {
        'T': ("Trade", Style.B_WHITE),
        'TC': ("Trade & Collect", Style.B_RED),
        'S': ("Simulate", Style.GREEN)
    }
    return mode_mapping.get(mode, ("Unknown Mode", Style.RESET))


def malloc_trim(trim_type: int = 0):
    ctypes.CDLL(ctypes.util.find_library('c')).malloc_trim(trim_type)


# noinspection unresolved-references
class Strategy(StrategyBase):
    def __init__(self, call_super=True):
        if call_super:
            super().__init__()
        if LOGGING:
            print(f"Init Strategy, ver: {VERSION}")
        self.cycle_buy = not START_ON_BUY if REVERSE else START_ON_BUY  # + Direction (Buy/Sell) for current cycle
        self.orders_init = Orders()  # - List of initial grid orders
        self.orders_hold = Orders()  # + List of grid orders for later place
        self.orders_save = Orders()  # + Save for the time of cancellation
        # Take profit variables
        self.tp_wait_id: Optional[int] = None  # +
        self.tp_order_hold = {}  # - Save unreleased take profit order
        self.tp_hold = False  # - Flag for replace take profit order
        self.tp_cancel = False  # - Wanted cancel tp order after successes place and Start()
        self.tp_cancel_from_grid_handler = False  # -
        self.tp_hold_additional = False  # - Need place TP after placed additional grid orders
        self.tp_target = O_DEC  # + Target amount for TP that will be placed
        self.tp_amount = O_DEC  # + Initial depo for active TP
        self.tp_part_amount_first = O_DEC  # + Sum partially filled TP
        self.tp_part_amount_second = O_DEC  # + Sum partially filled TP
        self.part_profit_first = O_DEC  # +
        self.part_profit_second = O_DEC  # +
        self.tp_was_filled = ()  # - Exist incomplete processing filled TP
        #
        self.sum_amount_first = O_DEC  # Sum buy/sell in first currency for current cycle
        self.sum_amount_second = O_DEC  # Sum buy/sell in second currency for current cycle
        self.part_amount: Dict[int, Tuple[DecimalStr, DecimalStr]] = {}  # +
        #
        self.deposit_first = O_DEC  # + Calculated operational deposit
        self.deposit_second = O_DEC  # + Calculated operational deposit
        self.sum_profit_first = O_DEC  # + Sum profit from start
        self.sum_profit_second = O_DEC  # + Sum profit from start
        self.cycle_buy_count = 0  # + Count for buy cycle
        self.cycle_sell_count = 0  # + Count for sale cycle
        self.shift_grid_threshold: Optional[DecimalStr] = None  # +
        self.f_currency = ''  # - First currency name
        self.s_currency = ''  # - Second currency name
        self.last_shift_time = None  # -
        self.avg_rate = O_DEC  # - Flow average rate for trading pair
        #
        self.grid_hold = {}  # - Save for later create grid orders
        self.cancel_grid_hold = False  # - Hold start if exist not accepted grid order(s)
        self.initial_first = O_DEC  # + Use if balance replenishment delay
        self.initial_second = O_DEC  # + Use if balance replenishment delay
        self.initial_reverse_first = O_DEC  # + Use if balance replenishment delay
        self.initial_reverse_second = O_DEC  # + Use if balance replenishment delay
        self.wait_refunding_for_start = False  # -
        #
        self.cancel_grid_order_id = None  # - id individual canceled grid order
        self.cancel_order_id = None  # - Exist canceled not confirmed order
        self.cycle_time_reverse: Optional[datetime] = datetime.now(timezone.utc).replace(tzinfo=None)  # +
        self.first_run = True  # -
        self.grid_only_restart = 0  # - Time to restart GRID_ONLY mode
        self.grid_remove: Optional[bool] = None  # + Flag when starting cancel grid orders
        self.last_ticker_update = 0  # -
        self.martin = O_DEC  # + Operational increment volume of orders in the grid
        self.order_q: Optional[int] = None  # + Adaptive order quantity for grid
        self.order_q_limit = None  # - Adaptive limit of placed orders
        self.over_price = O_DEC  # + Adaptive over price
        self.pr_db = None  # - Process for save data to .db
        self.profit_first = O_DEC  # + Cycle profit
        self.profit_second = O_DEC  # + Cycle profit
        self.queue_to_db = asyncio.Queue() if MODE != 'S' else None  # - Queue for save data to .db
        self.restart = None  # - Set after execute take profit order and restart cycle
        self.reverse = REVERSE  # + Current cycle is Reverse
        self.reverse_hold: bool = False  # + Exist unreleased reverse state
        self.reverse_init_amount = REVERSE_INIT_AMOUNT if REVERSE else O_DEC  # + Actual amount of initial cycle
        self.reverse_price: Optional[DecimalStr] = None  # + Price when execute last grid order and hold reverse cycle
        self.reverse_target_amount = REVERSE_TARGET_AMOUNT if REVERSE else O_DEC  # + Amount for reverse cycle
        self.restore_orders: bool = False  # + Flag when was filled grid order during grid cancellation
        self.round_base = '1.0123456789'  # - Round pattern for 0.00000 = 0.00
        self.round_quote = '1.0123456789'  # - Round pattern for 0.00000 = 0.00
        self.start_after_shift: bool = False  # + Flag set before shift, clear after place grid
        self.start_reverse_time = None  # -
        self.tp_part_free: bool = False  # + Can use TP part amount for converting to grid orders
        self.ts_grid_update = self.get_time()  # - When updated grid
        self.wait_wss_refresh = {}  # -
        self.place_grid_part_after_tp = True  # -
        self.started_balance_detail: Tuple[DecimalStr, ...] = ()  # + (base, quote, rate)
        self.adx_di_avg_delta = []  # -
        self.trade_control_is_waiting_state = False  # -
        self.sum_fee_f = self.sum_fee_s = O_DEC  # -
        self.StateResponse = init_dynamic_model(self, BACKUP_REGISTRY)
        #
        scheduler.add_job(self.event_processing, "interval",  seconds=5)
        scheduler.add_job(self.event_update_tp, 'cron', minute='*', second='15')
        scheduler.add_job(self.event_exec_command, "interval",  seconds=2)
        if not GRID_ONLY:
            scheduler.add_job(self.event_grid_update, "interval", minutes=5)
            scheduler.add_job(self.event_di, 'cron', minute='*', second='25')
        if MODE in ('T', 'TC'):
            scheduler.add_job(self.event_export_operational_status, 'cron', minute='*', jitter=25)
            scheduler.add_job(self.event_get_external_command, "interval", seconds=30)
            scheduler.add_job(self.event_report, "interval", seconds=6)
            if GRID_ONLY:
                scheduler.add_job(self.event_grid_only_release, 'cron', minute='*', second='45')

    @staticmethod
    def auto_save_state(func):
        """Decorator for automatic saving after method execution"""

        async def wrapper(self, *args, **kwargs):
            self._save_pending = False  # skipcq: PYL-W0212
            result = await func(self, *args, **kwargs)
            self._save_pending = True  # skipcq: PYL-W0212
            return result

        return wrapper

    async def init(self, check_funds=True) -> None:
        self.message_log('Start Init section')
        if COLLECT_ASSETS and GRID_ONLY:
            init_params_error = 'COLLECT_ASSETS and GRID_ONLY: one only allowed'
        elif PROFIT_MAX and PROFIT_MAX < PROFIT + FEE_TAKER:
            init_params_error = 'PROFIT_MAX'
        elif USE_ALL_FUND and START_ON_BUY and AMOUNT_FIRST:
            init_params_error = 'USE_ALL_FUND and (AMOUNT_FIRST and START_ON_BUY): one only allowed'
        elif not USE_ALL_FUND and START_ON_BUY and not AMOUNT_SECOND:
            init_params_error = 'Set the value AMOUNT_SECOND or set USE_ALL_FUND'
        elif not USE_ALL_FUND and not START_ON_BUY and not AMOUNT_FIRST:
            init_params_error = 'Set the value AMOUNT_FIRST or set USE_ALL_FUND'
        else:
            init_params_error = None
        if init_params_error:
            self.message_log(f"Incorrect value for {init_params_error}", log_level=logging.ERROR)
            raise SystemExit(1)
        tcm = self.get_trading_capability_manager()
        self.f_currency = self.get_first_currency()
        self.s_currency = self.get_second_currency()
        self.tlg_header = f"{EXCHANGE[ID_EXCHANGE]}, {self.f_currency}/{self.s_currency}"
        self.message_log(f"{self.tlg_header}", color=Style.B_WHITE)
        if MODE == 'S':
            self.profit_first = self.profit_second = O_DEC
            self.sum_profit_first = self.sum_profit_second = O_DEC
            self.part_profit_first = self.part_profit_second = O_DEC
        else:
            await self.start_process()
            if not GRID_ONLY_EXIT:
                await db_management(EXCHANGE)
        self.status_time = int(self.get_time())
        self.over_price = OVER_PRICE
        self.order_q = self.order_q_limit = ORDER_Q
        self.martin = (MARTIN + 100) / 100
        if not check_funds:
            self.first_run = False
        if GRID_ONLY:
            self.message_log(f"Mode for {'Buy' if self.cycle_buy else 'Sell'} {self.f_currency} by grid orders"
                             f" placement ON",
                             color=Style.B_WHITE)

        mode_message, mode_color = get_mode_details(MODE)
        self.message_log(f"This is {mode_message} mode", color=mode_color)

        if MODE == 'TC' and SELF_OPTIMIZATION:
            self.message_log("Auto update parameters mode!", log_level=logging.WARNING, color=Style.B_RED)
        # Calculate round float multiplier
        self.round_base = ROUND_BASE or str(tcm.round_amount(f2d(1.123456789), ROUND_FLOOR))
        self.round_quote = ROUND_QUOTE or str(Decimal(self.round_base) *
                                              Decimal(str(tcm.round_price(f2d(1.123456789), ROUND_FLOOR))))
        self.message_log(f"Round pattern, for base: {self.round_base}, quote: {self.round_quote}")
        self.deposit_first = self.round_truncate(AMOUNT_FIRST, base=True)
        self.deposit_second = self.round_truncate(AMOUNT_SECOND, base=False)
        if last_price := self.get_buffered_ticker().last_price:
            self.message_log(f"Last ticker price: {last_price}")
            self.avg_rate = last_price

            if not self.started_balance_detail and MODE in ('T', 'TC') and not GRID_ONLY:
                self.started_balance_detail = self.get_free_assets()[:2] + (self.avg_rate,)

            if self.first_run and check_funds:
                if self.cycle_buy:
                    ds = self.get_buffered_funds().get(self.s_currency, O_DEC)
                    ds = ds.available if ds else O_DEC
                    if USE_ALL_FUND:
                        self.deposit_second = self.round_truncate(ds, base=False)
                    elif START_ON_BUY and AMOUNT_FIRST:
                        self.message_log(f"Keep {self.f_currency} level at {AMOUNT_FIRST}"
                                         f" by {AMOUNT_SECOND} {self.s_currency} tranche",
                                         color=Style.B_WHITE)
                    elif self.deposit_second > ds:
                        self.message_log('Not enough second coin for Buy cycle!', color=Style.B_RED)
                        raise SystemExit(1)
                else:
                    df = self.get_buffered_funds().get(self.f_currency, O_DEC)
                    df = df.available if df else O_DEC
                    if USE_ALL_FUND:
                        self.deposit_first = self.round_truncate(df, base=True)
                    elif self.deposit_first > df:
                        self.message_log('Not enough first coin for Sell cycle!', color=Style.B_RED)
                        raise SystemExit(1)
        else:
            self.message_log("Can't get actual price, initialization checks stopped", log_level=logging.CRITICAL)
            raise SystemExit(1)

    def save_strategy_state(self, file_path: Path) -> None:
        """
        Gathers all registered attributes, validates them via StateResponse,
        and atomic-writes them to the disk using custom formatting.
        """
        try:
            current_data = {attr: getattr(self, attr) for attr in BACKUP_REGISTRY}
            model_instance = self.StateResponse.model_validate(current_data)
            save2json(model_instance, file_path)
        except Exception as e:
            self.message_log(f"Critical error while saving state: {e}", tlg=True)

    def scheduler_start(self):
        scheduler.start()

    def scheduler_stop(self):
        if scheduler.running:
            scheduler.shutdown(wait=True)

    async def event_export_operational_status(self):
        ts = self.get_time()
        if ts - self.last_ticker_update > TICKER_UPDATE_TIMEOUT:
            self.wss_fire_up = True
            self.message_log("WSS timeout, sending restart request", log_level=logging.DEBUG)

        has_grid_hold_timeout = ts - self.grid_hold.get('timestamp', ts) > HOLD_TP_ORDER_TIMEOUT
        has_tp_order_hold_timeout = ts - self.tp_order_hold.get('timestamp', ts) > HOLD_TP_ORDER_TIMEOUT

        if self.stable_state(alarm_mode=True) or has_grid_hold_timeout or has_tp_order_hold_timeout:
            order_buy, order_sell, order_hold = self.get_orders_status()
            try:
                await self.queue_to_db.put(
                    {
                        'ID_EXCHANGE': ID_EXCHANGE,
                        'f_currency': self.f_currency,
                        's_currency': self.s_currency,
                        'cycle_buy': self.cycle_buy,
                        'reverse': self.reverse,
                        'order_buy': order_buy,
                        'order_sell': order_sell,
                        'order_hold': order_hold,
                        'cycle_time': int(self.get_time() - self.cycle_time.timestamp()),
                        'destination': 't_orders'
                    }
                )
            except asyncio.CancelledError:  # NOSONAR S7497
                self.message_log("Event export_operational_status was cancelled")

    async def event_get_external_command(self):
        try:
            try:
                cursor_analytic = await self.connection_db.execute(
                    'SELECT max(message_id), text_in, bot_id \
                     FROM t_control \
                     WHERE bot_id=:bot_id',
                    {'bot_id': self.tlg_header}
                )
                row = await cursor_analytic.fetchone()
                await cursor_analytic.close()
            except aiosqlite.Error as err:
                row = None
                self.message_log(f"SELECT from t_control: {err}")

            if row and row[0] and 'BNB_request' in row[1]:
                params = orjson.loads(row[1])[1]

                volume = any2str(
                    max(
                        Decimal(params['tranche_volume']),
                        self.get_trading_capability_manager().min_notional
                    ) / self.get_buffered_ticker().last_price
                )

                async def critical_transaction():
                    await self.transfer_to('BNB', volume, params['email'])
                    try:
                        await self.connection_db.execute(
                            'UPDATE t_control \
                             SET apply = 1 \
                             WHERE message_id=:message_id',
                            {'message_id': row[0]}
                        )
                        await self.connection_db.commit()
                    except aiosqlite.Error as ex:
                        self.message_log(f"UPDATE t_control: {ex}")

                await asyncio.shield(critical_transaction())

        except asyncio.CancelledError:  # NOSONAR S7497
            self.message_log("Event get_external_command was cancelled")

    def event_di(self):
        if self.command == 'stopped':
            return

        k_sum = 0.0
        diff_sum = 0.0

        for tf in KLINES_INIT:
            try:
                adx_data = self.adx(tf.value, TC_ADX_DATA_LIMIT, TC_ADX_PERIOD)
            except (ZeroDivisionError, statistics.StatisticsError) as e:
                self.message_log(f"No data for ADX analysis on {tf.name} timeframe, {e}", log_level=logging.DEBUG)
                continue
            except Exception as e:
                self.message_log(f"ADX {tf.name}: {e}", log_level=logging.ERROR)
                continue
            else:
                k = TC_K.get(tf.value, 0.0)
                k_sum += k
                adx_absolute = adx_data.get('adx', 0.0)

                if adx_absolute < TC_ADX_TREND_THRESHOLD:
                    diff = 0.0
                else:
                    diff = adx_data.get('+DI', 0.0) - adx_data.get('-DI', 0.0)

                diff_sum += k * diff

        if k_sum:
            self.adx_di_avg_delta.append(diff_sum / k_sum)
            self.adx_di_avg_delta = self.adx_di_avg_delta[-TC_ADX_DATA_LIMIT:]

    async def event_exec_command(self):
        if self.command == 'stopped' and type(self.start_collect) is int:
            if self.start_collect < 5:
                self.start_collect += 1
            else:
                self.start_collect = False
        if self.command == 'restart':
            self.command = None
            try:
                await asyncio.sleep(HEARTBEAT)
                await asyncio.shield(self.stop())
            except asyncio.CancelledError:  # NOSONAR S7497
                self.message_log("Event exec_command was cancelled, but stop() finished. Restarting...")
            finally:
                self.save_strategy_state(LAST_STATE_FILE)
                self.message_log(f"Last state saved to {LAST_STATE_FILE}", log_level=logging.INFO)
                safe_args = [shlex.quote(arg) for arg in sys.argv]
                cmd_args = [sys.executable] + safe_args + ["1"]
                os.execv(sys.executable, cmd_args)

    async def event_report(self):  # NOSONAR S7503
        is_time_for_report_update = STATUS_DELAY and (self.get_time() - self.status_time) / 60 > STATUS_DELAY
        if self.command == 'status' or is_time_for_report_update:
            if self.command == 'status':
                self.command = None
            last_price = self.get_buffered_ticker().last_price
            ticker_update = int(self.get_time()) - self.last_ticker_update
            ct = str(datetime.now(timezone.utc).replace(tzinfo=None) - self.cycle_time).rsplit('.')[0]
            if self.command == 'stopped':
                self.message_log("Strategy stopped. Need manual action", tlg=True)
            elif self.grid_hold or self.tp_order_hold:
                funds = self.get_buffered_funds()
                fund_f = funds.get(self.f_currency, O_DEC)
                fund_f = fund_f.available if fund_f else O_DEC
                fund_s = funds.get(self.s_currency, O_DEC)
                fund_s = fund_s.available if fund_s else O_DEC
                if self.grid_hold.get('timestamp'):
                    time_diff = int(self.get_time() - self.grid_hold['timestamp'])
                    self.message_log(f"Exist unreleased grid orders for\n"
                                     f"{'Buy' if self.cycle_buy else 'Sell'} cycle with"
                                     f" {self.grid_hold['depo']}"
                                     f" {self.s_currency if self.cycle_buy else self.f_currency} depo.\n"
                                     f"Available first: {fund_f} {self.f_currency}\n"
                                     f"Available second: {fund_s} {self.s_currency}\n"
                                     f"Last ticker price: {last_price}\n"
                                     f"WSS status: {ticker_update}s\n"
                                     f"From start {ct}\n"
                                     f"Delay: {time_diff} sec", tlg=True)
                elif self.tp_order_hold.get('timestamp'):
                    time_diff = int(self.get_time() - self.tp_order_hold['timestamp'])
                    if time_diff > HOLD_TP_ORDER_TIMEOUT:
                        self.message_log(f"Exist hold TP order on {self.tp_order_hold['amount']}"
                                         f" {self.f_currency if self.cycle_buy else self.s_currency}\n"
                                         f"Available first:{fund_f} {self.f_currency}\n"
                                         f"Available second:{fund_s} {self.s_currency}\n"
                                         f"Last ticker price: {last_price}\n"
                                         f"WSS status: {ticker_update}s\n"
                                         f"From start {ct}\n"
                                         f"Delay: {time_diff} sec", tlg=True)
            else:
                order_buy, order_sell, order_hold = self.get_orders_status()
                command = bool(self.command in ('end', 'stop'))
                if GRID_ONLY:
                    header = (f"{'Buy' if self.cycle_buy else 'Sell'} assets Grid only mode\n"
                              f"{('Waiting funding for convert' + chr(10)) if self.grid_only_restart else ''}"
                              f"{self.get_free_assets()[3]}"
                              )
                else:
                    header = (f"Complete {self.cycle_buy_count} buy cycle and {self.cycle_sell_count} sell cycle\n"
                              f"For all cycles profit:\n"
                              f"First: {any2str(self.sum_profit_first)}\n"
                              f"Second: {any2str(self.sum_profit_second)}\n"
                              f"Summary: {self.get_sum_profit()}\n"
                              f"{self.get_free_assets(mode='free')[3]}\n"
                              f"{self.get_started_balance_diff()}"
                              )

                if self.trade_control_is_waiting_state:
                    state_msg = '*** Trade conditions waiting state ***'
                elif self.shift_grid_threshold:
                    state_msg = '*** Shift grid mode ***'
                else:
                    state_msg = '* **  **  ** *'

                self.message_log(f"{header}\n"
                                 f"{state_msg}\n"
                                 f"{'Buy' if self.cycle_buy else 'Sell'}{' Reverse' if self.reverse else ''}"
                                 f"{' Hold reverse' if self.reverse_hold else ''} "
                                 f"{MODE}{'-SO' if MODE == 'TC' and SELF_OPTIMIZATION else ''}-cycle with"
                                 f" {order_buy} buy and {order_sell} sell active orders.\n"
                                 f"{order_hold or 'No'} hold grid orders\n"
                                 f"Over price: {self.over_price:.2f}%\n"
                                 f"Last ticker price: {last_price}\n"
                                 f"ver: {VERSION}\n"
                                 f"From start {ct}\n"
                                 f"WSS status: {ticker_update}s\n"
                                 f"{'-   ***   ***   ***   -' if self.command == 'stop' else ''}\n"
                                 f"{'Waiting for end of cycle for manual action' if command else ''}",
                                 tlg=True)

    def get_orders_status(self) -> tuple[int, int, int]:
        return *self.orders.get_counts_by_side(), len(self.orders_hold)

    async def event_processing(self):
        if self.wait_wss_refresh and self.get_time() - self.wait_wss_refresh['timestamp'] > SHIFT_GRID_DELAY:
            await self.place_grid(self.wait_wss_refresh['buy_side'],
                                  self.wait_wss_refresh['depo'],
                                  self.reverse_target_amount,
                                  self.wait_wss_refresh['allow_grid_shift'],
                                  self.wait_wss_refresh['additional_grid'],
                                  self.wait_wss_refresh['grid_update'])
        if self.wait_refunding_for_start or self.tp_order_hold or self.grid_hold:
            self.get_buffered_funds()
        if self.reverse_hold:
            if self.start_reverse_time:
                if self.get_time() - self.start_reverse_time > 2 * SHIFT_GRID_DELAY:
                    last_price = self.get_buffered_ticker().last_price
                    if self.cycle_buy:
                        price_diff = 100 * (self.reverse_price - last_price) / self.reverse_price
                    else:
                        price_diff = 100 * (last_price - self.reverse_price) / self.reverse_price
                    if price_diff > ADX_PRICE_THRESHOLD:
                        # Reverse
                        self.cycle_buy = not self.cycle_buy
                        self.command = 'stop' if REVERSE_STOP else None
                        self.reverse = True
                        self.reverse_hold = False
                        self.sum_amount_first = self.tp_part_amount_first
                        self.sum_amount_second = self.tp_part_amount_second
                        self.tp_part_amount_first = self.tp_part_amount_second = O_DEC
                        self.message_log('Release Hold reverse cycle', color=Style.B_WHITE)
                        await self.start()
            else:
                self.start_reverse_time = self.get_time()

    async def event_update_tp(self):
        if tp_order := self.orders.get_by_id(self.orders.tp_order_id):
            if (
                ADAPTIVE_TRADE_CONDITION
                and self.stable_state()
                and self.get_time() * 1000 - tp_order.timestamp > TP_REFRESH
                and not self.tp_part_amount_first
            ):
                self.message_log("Update TP order", color=Style.B_WHITE)
                try:
                    await asyncio.shield(self.place_profit_order())
                except asyncio.CancelledError:  # NOSONAR S7497
                    self.message_log("Event update_tp was cancelled, but finished")

    async def event_grid_only_release(self):
        if self.grid_only_restart and self.get_time() > self.grid_only_restart:
            ff, fs, _, _ = self.get_free_assets()
            if USE_ALL_FUND:
                if self.check_min_amount(
                        amount=(fs / self.avg_rate) if self.cycle_buy else ff,
                        for_tp=False
                ):
                    self.message_log("Grid Only mode Refresh", color=Style.B_WHITE)
                    self.grid_remove = True
                    await self.cancel_grid(cancel_all=True)
                    while self.grid_remove or self.cancel_grid_hold:
                        await asyncio.sleep(HEARTBEAT)
                    await self.start()
                elif GRID_ONLY_EXIT:
                    self.message_log("Exit from sell asset cycle after time limit", color=Style.B_WHITE)
                    tasks_manage(self.tasks, self.raise_keyboard_interrupt(), add_done_callback=False)
            elif AMOUNT_FIRST and START_ON_BUY:
                if ff < AMOUNT_FIRST and fs > AMOUNT_SECOND:
                    self.save_init_assets(ff, fs)
                    await self.start()

    def _alarm_stable_conditions(self):
        """
        Checks the alarm conditions for stability in both live and backtest modes.
        """
        return (
            self.grid_remove is None
            and not GRID_ONLY
            and not self.tp_hold
            and not self.tp_order_hold
            and not self.tp_wait_id
            and not self.orders_init
        )

    def _common_stable_conditions(self):
        """
        Checks the common conditions for stability in both live and backtest modes.
        """
        return (
            self._alarm_stable_conditions()
            and not self.start_after_shift
            and self.operational_status
            and self.command != 'stopped'
        )

    def stable_state(self, alarm_mode=False):
        """
        Checks if the system is in a stable state for live trading.
        """
        return (
            (self._alarm_stable_conditions() if alarm_mode else self._common_stable_conditions())
            and self.shift_grid_threshold is None
            and not self.reverse_hold
            and not self.trade_control_is_waiting_state
        )

    def stable_state_backtest(self):
        """
        Checks if the system is in a stable state for backtesting.
        """
        return (
            self._common_stable_conditions()
            and not self.part_amount
            and not self.tp_part_amount_first
            and not self.trade_control_is_waiting_state
        )

    def load_strategy_state(self, file_path: Path, probe: bool = False) -> bool:
        """
        Loads the backup file on startup, falls back to .bak if corrupted,
        and fully restores all 46 strategy attributes with proper types.
        """
        saved_state = load_state(file_path, self.StateResponse, probe)

        if saved_state:
            if probe:
                return True

            for attr in BACKUP_REGISTRY:
                if hasattr(saved_state, attr):
                    setattr(self, attr, getattr(saved_state, attr))

            self.debug_output()
            self.message_log("All strategy parameters have been successfully loaded", tlg=True)
            return True

        self.message_log("The state file is missing or corrupt, created new one", tlg=True)
        return False

    async def restore_strategy_state(self) -> None:
        self.first_run = False
        #
        if self.command == 'stopped':
            self.message_log("Restore, strategy stopped. Need manual action", tlg=True)
            return
        self.last_shift_time = self.get_time()
        self.avg_rate = self.get_buffered_ticker().last_price
        #

        not_grid = (
            not self.orders.exist_grids()
            and not self.orders_hold
            and not self.orders_save
            and not self.orders_init
        )

        if self.grid_remove:
            self.message_log("Restore, continue cancel grid orders", tlg=True)
            await self.cancel_grid()
        elif not self.orders.exist_grids() and self.orders_hold:
            self.message_log("Restore, no grid orders, place from hold now", tlg=True)
            await self.place_grid_part()
        elif not self.orders.tp_order_id and not self.tp_wait_id and self.check_min_amount():
            self.message_log("Place TP", tlg=not GRID_ONLY)
            await self.place_profit_order()
        elif not_grid:
            self.message_log("Restore, Restart", tlg=not GRID_ONLY)
            await self.start()
        elif self.orders_init:
            for order_id in self.orders_init.keys():
                self.message_log("Restore, wait grid orders", tlg=True)
                await self.fetch_created_order(order_id, "Grid order event was missed into reload")
        elif GRID_ONLY and self.orders.exist_grids():
            self.grid_only_restart = self.get_time() + GRID_ONLY_DELAY

        if self.tp_wait_id:
            self.message_log("Restore, wait TP order", tlg=True)
            await self.fetch_created_order(self.tp_wait_id, "TP order event was missed into reload")
        elif not self.orders.tp_order_id and self.stable_state() and not GRID_ONLY:
            self.message_log("Restore, no TP order, create", tlg=True)
            await self.place_profit_order()

    async def export_cycle_result(self):
        if MODE not in ('T', 'TC'):
            return

        if self.cycle_buy:
            df, ds = O_DEC, self.deposit_second
        else:
            df, ds = self.deposit_first, O_DEC

        if self.reverse:
            ff = self.initial_reverse_first
            fs = self.initial_reverse_second
        else:
            ff = self.initial_first
            fs = self.initial_second

        ct = datetime.now(timezone.utc).replace(tzinfo=None) - self.cycle_time
        ct = ct.total_seconds()
        data_to_db = {
            'ID_EXCHANGE': ID_EXCHANGE,
            'f_currency': self.f_currency,
            's_currency': self.s_currency,
            'f_funds': ff,
            's_funds': fs,
            'avg_rate': self.avg_rate,
            'cycle_buy': self.cycle_buy,
            'f_depo': df,
            's_depo': ds,
            'f_profit': self.profit_first,
            's_profit': self.profit_second,
            'PRICE_SHIFT': PRICE_SHIFT,
            'PROFIT': PROFIT,
            'order_q': self.order_q,
            'MARTIN': MARTIN,
            'LINEAR_GRID_K': LINEAR_GRID_K,
            'ADAPTIVE_TRADE_CONDITION': ADAPTIVE_TRADE_CONDITION,
            'KBB': KBB,
            'over_price': self.over_price,
            'cycle_time': ct,
            'destination': 't_funds'
        }
        self.message_log('Send data to .db t_funds')
        await self.queue_to_db.put(data_to_db)

    async def start(self) -> None:
        self.message_log('Start')
        if self.command == 'stopped':
            self.message_log('Strategy stopped, waiting manual action')
            return
        if self.trade_control_is_waiting_state:
            self.message_log('Waiting for favorable trading conditions', log_level=logging.WARNING)
            return

        # Cancel take profit order in all state
        self.tp_order_hold.clear()
        self.tp_hold = False
        self.tp_was_filled = ()
        if self.orders.tp_order_id:
            self.tp_cancel = True
            if not self.cancel_order_id:
                self.cancel_order_id = self.orders.tp_order_id
                await self.cancel_order(self.orders.tp_order_id)
            return
        if self.tp_wait_id:
            # Wait tp order and cancel in on_cancel_order_success and restart
            self.tp_cancel = True
            return
        # Save initial funds and cycle statistics to .db for external analytics
        ff, fs, _, _ = self.get_free_assets(mode='available')
        if self.first_run:
            self.save_init_assets(ff, fs)
        if self.restart:
            # Check refunding before restart
            if self.cycle_buy:
                go_trade = fs >= (self.initial_reverse_second if self.reverse else self.initial_second)
            else:
                go_trade = ff >= (self.initial_reverse_first if self.reverse else self.initial_first)
            if go_trade:
                self.save_init_assets(ff, fs)
                if not GRID_ONLY and MODE in ('T', 'TC') and COLLECT_ASSETS:
                    _fw, _sw = await self.collect_assets()
                    ff -= _fw
                    fs -= _sw
                    if self.exchange in ('binance', 'huobi'):
                        _fw -= self.sum_fee_f
                        _sw -= self.sum_fee_s
                    self.profit_first += _fw
                    self.profit_second += _sw
            else:
                self.first_run = False
                self.wait_refunding_for_start = True
                self.message_log(f"Wait refunding for start, having now: first: {ff}, second: {fs}")
                return
        self.wait_refunding_for_start = False
        # Checking for optimal trading conditions
        self.trade_control_is_waiting_state = True
        tasks_manage(self.tasks, self.trade_control())
        while self.trade_control_is_waiting_state:
            await asyncio.sleep(HEARTBEAT)
        #
        self.avg_rate = self.get_buffered_ticker().last_price
        if self.first_run or MODE in ('T', 'TC'):
            self.cycle_time = datetime.now(timezone.utc).replace(tzinfo=None)

        if GRID_ONLY:
            ff, fs, _, _ = self.get_free_assets()
            c1 = (self.cycle_buy and self.deposit_second < fs) or (not self.cycle_buy and self.deposit_first < ff)
            c2 = self.check_min_amount(
                amount=(fs / self.avg_rate) if self.cycle_buy else ff,
                for_tp=False
            )

            if USE_ALL_FUND and (not self.start_after_shift or c1):
                if self.cycle_buy:
                    self.deposit_second = fs
                else:
                    self.deposit_first = ff
                self.save_init_assets(ff, fs)
                self.grid_only_restart = self.get_time() + GRID_ONLY_DELAY
            elif START_ON_BUY and AMOUNT_FIRST:
                if not self.check_min_amount(amount=self.deposit_second / self.avg_rate, for_tp=False):
                    self.deposit_first = self.round_truncate(AMOUNT_FIRST, base=True)
                    self.deposit_second = self.round_truncate(AMOUNT_SECOND, base=False)

            if c1 and self.orders.exist_grids() and c2:
                self.grid_remove = True
                await self.cancel_grid(cancel_all=True)

            c3 = START_ON_BUY and AMOUNT_FIRST and (ff >= AMOUNT_FIRST or fs < AMOUNT_SECOND)

            if c3 or not c2:
                if self.first_run:
                    self.message_log("Grid only mode started", tlg=True)
                    self.first_run = False
                self.grid_only_restart = self.get_time() + GRID_ONLY_DELAY
                self.message_log("Waiting for conditions for conversion", color=Style.B_WHITE)
                self.message_log(f"Number of unreachable objects collected by GC: {gc.collect(generation=2)}")
                malloc_trim()
                return

        if not self.first_run and not self.start_after_shift and not self.reverse and not GRID_ONLY:
            self.message_log(f"Complete {self.cycle_buy_count} buy cycle and {self.cycle_sell_count} sell cycle\n"
                             f"For all cycles profit:\n"
                             f"First: {self.sum_profit_first}\n"
                             f"Second: {self.sum_profit_second}\n"
                             f"Summary: {self.get_sum_profit()}\n")

        #
        memory = psutil.virtual_memory()
        swap = psutil.swap_memory()
        if VPS_NAME != 'DEVELOP':
            total_used_percent = 100 * float(swap.used + memory.used) / (swap.total + memory.total)
            if total_used_percent > 85:
                self.message_log(f"For {VPS_NAME} critical memory availability, end", tlg=True)
                self.command = 'end'
            elif total_used_percent > 75:
                self.message_log(f"For {VPS_NAME} low memory availability, stop after end of cycle", tlg=True)
                self.command = 'stop'
        if self.command == 'end' or (self.command == 'stop' and
                                     (not self.reverse or (self.reverse and REVERSE_STOP))):
            self.command = 'stopped'
            self.operational_status = False
            self.start_collect = 1
            self.message_log('Stop, waiting manual action', tlg=True)
            return

        self.message_log(f"Number of unreachable objects collected by GC: {gc.collect(generation=2)}")
        malloc_trim()
        if self.first_run or self.restart:
            self.message_log(f"Initial first: {ff}, second: {fs}", color=Style.B_WHITE)
        self.restart = None
        # Init variable
        self.profit_first = self.profit_second = O_DEC
        self.over_price = OVER_PRICE
        self.order_q = self.order_q_limit = ORDER_Q
        self.place_grid_part_after_tp = True
        self.sum_fee_f = self.sum_fee_s = O_DEC
        #
        start_cycle_output = not self.start_after_shift or self.first_run
        if self.cycle_buy:
            amount = self.deposit_second - (O_DEC if GRID_ONLY else self.sum_amount_second)
            if start_cycle_output:
                self.message_log(f"Start Buy{' Reverse' if self.reverse else ''}"
                                 f" {'asset' if GRID_ONLY else 'cycle'} with {amount} {self.s_currency} depo\n"
                                 f"{'' if GRID_ONLY else self.get_free_assets(mode='free')[3]}", tlg=True)
        else:
            amount = self.deposit_first - (O_DEC if GRID_ONLY else self.sum_amount_first)
            if start_cycle_output:
                self.message_log(f"Start Sell{' Reverse' if self.reverse else ''}"
                                 f" {'asset' if GRID_ONLY else 'cycle'} with {amount} {self.f_currency} depo\n"
                                 f"{'' if GRID_ONLY else self.get_free_assets(mode='free')[3]}", tlg=True)
        #
        if self.reverse:
            self.message_log(f"For Reverse cycle target return amount: {self.reverse_target_amount}",
                             color=Style.B_WHITE)
        self.debug_output()
        if MODE in ('TC', 'S') and self.start_collect is None:
            self.start_collect = True
        self.first_run = False
        await self.place_grid(self.cycle_buy, amount, self.reverse_target_amount)

    async def stop(self) -> None:
        self.message_log('Stop')
        if self.queue_to_db:
            await self.queue_to_db.put({'stop_signal': True})
        if self.connection_db:
            try:
                await self.connection_db.execute(
                    "DELETE FROM t_orders\
                     WHERE id_exchange=:id_exchange\
                     AND f_currency=:f_currency\
                     AND s_currency=:s_currency",
                    {'id_exchange': ID_EXCHANGE, 'f_currency': self.f_currency, 's_currency': self.s_currency}
                )
                await self.connection_db.commit()
            except aiosqlite.Error as err:
                self.message_log(f"DELETE from t_order: {err}")
            await self.connection_db.close()
        self.connection_db = None

    def init_warning(self, _amount_first_grid: Decimal):
        if self.cycle_buy:
            depo = self.deposit_second
        else:
            depo = self.deposit_first
        if ADAPTIVE_TRADE_CONDITION:
            if self.first_run and self.order_q < 3:
                self.message_log(f"Depo amount {depo} not enough to set the grid with 3 or more orders",
                                 log_level=logging.ERROR)
                raise SystemExit(1)
            _amount_first_grid = (_amount_first_grid * self.avg_rate) if self.cycle_buy else _amount_first_grid
            if _amount_first_grid > 80 * depo / 100:
                self.message_log(f"Recommended size of the first grid order {_amount_first_grid:f} too large for"
                                 f" a small deposit {self.deposit_second}", log_level=logging.ERROR)
                if self.first_run:
                    raise SystemExit(1)
            if _amount_first_grid > 20 * depo / 100:
                self.message_log(f"Recommended size of the first grid order {_amount_first_grid:f} it is rather"
                                 f" big for a small deposit"
                                 f" {self.deposit_second if self.cycle_buy else self.deposit_first}",
                                 log_level=logging.WARNING)
        else:
            first_order_vlm = depo * 1 * (1 - self.martin) / (1 - self.martin ** ORDER_Q)

            first_order_vlm = (first_order_vlm / self.avg_rate) if self.cycle_buy else first_order_vlm

            if first_order_vlm < _amount_first_grid:
                self.message_log(f"Depo amount {depo}{self.s_currency} not enough for {ORDER_Q} orders",
                                 color=Style.B_RED)
                if self.first_run:
                    raise SystemExit(1)

    def get_started_balance_diff(self):
        msg = str()
        if MODE in ('T', 'TC'):
            started_balance = self.round_truncate(
                self.started_balance_detail[0] * self.started_balance_detail[2] + self.started_balance_detail[1],
                base=False
            )
            balance_diff = self.get_free_assets()[2] - started_balance
            balance_diff_percent = (
                    100 * balance_diff / started_balance
            ).quantize(Decimal("1.0123"), rounding=ROUND_FLOOR)
            msg = f"Balance diff: {balance_diff_percent}%"
        return msg

    async def trade_control(self):
        if not TRADE_CONTROL or GRID_ONLY or not self.cycle_buy:
            self.trade_control_is_waiting_state = False
            return

        first_iteration = True
        tlg = False
        last_diff = 0
        while True:
            if self.adx_di_avg_delta:
                last_diff = self.adx_di_avg_delta[-1]
                if first_iteration:
                    self.message_log(f"Weighted average multi-frame directional index: {last_diff}")
                if last_diff > 0:
                    break

            if first_iteration:
                tlg = not self.start_after_shift
                self.message_log(
                    'Waiting for optimal trading conditions',
                    tlg=tlg,
                    color=Style.YELLOW
                )
                first_iteration = False


            adx_len = len(self.adx_di_avg_delta)

            if adx_len >= 5:
                data_snapshot = self.adx_di_avg_delta.copy()
                result = mk.original_test(data_snapshot)
                self.message_log(f"Last DI diff: {last_diff}, Trend: {result.trend}")
                if result.h and result.z > 0 and last_diff > -TC_DI_DIFF:
                    break
            else:
                self.message_log(f"Not enough data for analysis: {adx_len} < 5, collecting it")

            await asyncio.sleep(60)

        self.trade_control_is_waiting_state = False
        self.message_log('The conditions are favorable, trading are continue', tlg=tlg, color=Style.GREEN)

    def save_init_assets(self, ff, fs):
        if self.reverse:
            self.initial_reverse_first = ff
            self.initial_reverse_second = fs
        else:
            self.initial_first = ff
            self.initial_second = fs

    async def start_process(self):
        # Init analytic
        self.connection_db = await aiosqlite.connect(DB_FILE)
        tasks_manage(self.tasks, save_to_db(self.queue_to_db))

    ##############################################################
    # Technical analysis
    ##############################################################

    def atr(self, interval: int = 14):
        """
        Average True Range
        :param interval:
        :return:
        """
        high = []
        low = []
        close = []
        tr_arr = []
        candle = self.get_buffered_recent_candles(candle_size_in_minutes=15,
                                                  number_of_candles=interval + 1,
                                                  include_current_building_candle=True)
        for i in candle:
            high.append(i.high)
            low.append(i.low)
            close.append(i.close)
        n = 1
        while n <= len(high) - 1:
            i = max(high[n] - low[n], abs(high[n] - close[n - 1]), abs(low[n] - close[n - 1]))
            if i:
                tr_arr.append(i)
            n += 1
        # noinspection PyTypeChecker
        return f2d(statistics.geometric_mean(tr_arr))

    def adx(self, adx_candle_size_in_minutes: int, adx_number_of_candles: int, adx_period: int) -> Dict[str, float]:
        """
        Average Directional Index
        Math from https://blog.quantinsti.com/adx-indicator-python/
        Test data
        high = [90, 95, 105, 120, 140, 165, 195, 230, 270, 315, 365]
        low = [82, 85, 93, 106, 124, 147, 175, 208, 246, 289, 337]
        close = [87, 87, 97, 114, 133, 157, 186, 223, 264, 311, 350]
        ##############################################################
        """
        high = []
        low = []
        close = []
        candles = self.get_buffered_recent_candles(
            candle_size_in_minutes=adx_candle_size_in_minutes,
            number_of_candles=adx_number_of_candles,
            include_current_building_candle=True
        )

        if len(candles) < (adx_period * 2):
            return {'adx': 0.0, '+DI': 0.0, '-DI': 0.0}

        for i in candles:
            high.append(i.high)
            low.append(i.low)
            close.append(i.close)
        dm_pos = []
        dm_neg = []
        tr_arr = []
        dm_pos_smooth = []
        dm_neg_smooth = []
        tr_smooth = []
        di_pos = []
        di_neg = []
        dx = []
        n = 1
        n_max = len(high) - 1
        while n <= n_max:
            m_pos = high[n] - high[n - 1]
            m_neg = low[n - 1] - low[n]
            _m_pos = 0
            _m_neg = 0
            if m_pos and m_pos > m_neg:
                _m_pos = m_pos
            if m_neg and m_neg > m_pos:
                _m_neg = m_neg
            dm_pos.append(_m_pos)
            dm_neg.append(_m_neg)
            tr = max(high[n], close[n - 1]) - min(low[n], close[n - 1])
            tr_arr.append(tr)
            if n == adx_period:
                dm_pos_smooth.append(sum(dm_pos))
                dm_neg_smooth.append(sum(dm_neg))
                tr_smooth.append(sum(tr_arr))
            if n > adx_period:
                dm_pos_smooth.append((dm_pos_smooth[-1] - dm_pos_smooth[-1] / adx_period) + _m_pos)
                dm_neg_smooth.append((dm_neg_smooth[-1] - dm_neg_smooth[-1] / adx_period) + _m_neg)
                tr_smooth.append((tr_smooth[-1] - tr_smooth[-1] / adx_period) + tr)
            if n >= adx_period:
                # Calculate +DI, -DI and DX
                di_pos.append(100 * dm_pos_smooth[-1] / tr_smooth[-1])
                di_neg.append(100 * dm_neg_smooth[-1] / tr_smooth[-1])
                dx.append(100 * abs(di_pos[-1] - di_neg[-1]) / abs(di_pos[-1] + di_neg[-1]))
            n += 1
        _adx = statistics.mean(dx[len(dx) - adx_period::])
        return {'adx': _adx, '+DI': di_pos[-1], '-DI': di_neg[-1]}

    def bollinger_band(self, candle_size_in_minutes: int, number_of_candles: int) -> Dict[str, Decimal]:
        # Bottom BB as sma-kb*stdev
        # Top BB as sma+kt*stdev
        # For Buy cycle over_price as 100*(Ticker.last_price - bbb) / Ticker.last_price
        # For Sale cycle over_price as 100*(tbb - Ticker.last_price) / Ticker.last_price
        candle_close = []
        candle = self.get_buffered_recent_candles(candle_size_in_minutes=candle_size_in_minutes,
                                                  number_of_candles=number_of_candles,
                                                  include_current_building_candle=True)
        for i in candle:
            candle_close.append(i.close)
        # print(f"bollinger_band.candle_close: {candle_close}")
        sma = statistics.mean(candle_close)
        st_dev = statistics.stdev(candle_close)
        # print('sma={}, st_dev={}'.format(sma, st_dev))
        tbb = sma + KBB * st_dev
        bbb = sma - KBB * st_dev
        min_price = self.get_trading_capability_manager().get_minimal_price_change()
        bbb = max(bbb, min_price)
        # self.message_log(f"bollinger_band: tbb={tbb:f}, bbb={bbb:f}", log_level=logging.DEBUG)
        return {'tbb': f2d(tbb), 'bbb': f2d(bbb)}

    ##############################################################
    # supplementary methods
    ##############################################################
    async def collect_assets(self) -> tuple:
        ff, fs, _, _ = self.get_free_assets(mode='free')
        tcm = self.get_trading_capability_manager()
        if ff >= f2d(tcm.min_qty):
            self.message_log(f"Sending {ff} {self.f_currency} to main account", color=Style.UNDERLINE)
            await self.transfer_to(self.f_currency, any2str(ff))
        else:
            ff = O_DEC
        if fs >= f2d(tcm.min_notional):
            self.message_log(f"Sending {fs} {self.s_currency} to main account", color=Style.UNDERLINE)
            await self.transfer_to(self.s_currency, any2str(fs))
        else:
            fs = O_DEC
        return ff, fs

    def get_sum_profit(self):
        return self.round_truncate(self.sum_profit_first * self.avg_rate + self.sum_profit_second, base=False)

    def debug_output(self):
        self.message_log(f"\n"
                         f"! =======================================\n"
                         f"! debug output: ver: {self.client.srv_version}: {VERSION}\n"
                         f"! trade_id: {self.session.trade_id}\n"
                         f"! reverse: {self.reverse}\n"
                         f"! Cycle Buy: {self.cycle_buy}\n"
                         f"! deposit_first: {self.deposit_first}, deposit_second: {self.deposit_second}\n"
                         f"! initial_first: {self.initial_first}, initial_second: {self.initial_second}\n"
                         f"! initial_reverse_first: {self.initial_reverse_first},"
                         f" initial_reverse_second: {self.initial_reverse_second}\n"
                         f"! sum_amount_first: {self.sum_amount_first}, sum_amount_second: {self.sum_amount_second}\n"
                         f"! part_amount: {self.part_amount}\n"
                         f"! reverse_init_amount: {self.reverse_init_amount}\n"
                         f"! reverse_target_amount: {self.reverse_target_amount}\n"
                         f"! tp_part_amount_first: {self.tp_part_amount_first},"
                         f" tp_part_amount_second: {self.tp_part_amount_second}\n"
                         f"! part_profit_first: {self.part_profit_first},"
                         f" part_profit_second: {self.part_profit_second}\n"
                         f"! profit_first: {self.profit_first}, profit_second: {self.profit_second}\n"
                         f"! sum_profit_first: {self.sum_profit_first}, sum_profit_second: {self.sum_profit_second}\n"
                         f"! command: {self.command}\n"
                         f"! Profit: {self.get_sum_profit()}\n"
                         f"! ======================================",
                         log_level=logging.DEBUG)

    def get_free_assets(self, ff: Decimal = None, fs: Decimal = None, mode: str = 'total', backtest=False) -> tuple:
        """
        Get free asset for current trade pair
        :param fs:
        :param ff:
        :param mode: 'total', 'available', 'reserved', 'free'
        :param backtest: bool
        :return: (ff, fs, ft, free_asset: str)
        """
        if ff is None or fs is None:
            funds = self.get_buffered_funds()
            _ff = funds.get(self.f_currency, O_DEC)
            _fs = funds.get(self.s_currency, O_DEC)
            ff = O_DEC
            fs = O_DEC
            if _ff and _fs:
                if mode == 'total':
                    ff = _ff.total_for_currency
                    fs = _fs.total_for_currency
                elif mode == 'available':
                    ff = _ff.available
                    fs = _fs.available
                elif mode == 'free':
                    if self.orders.tp_order_id or self.tp_wait_id:
                        ff = _ff.available
                        fs = _fs.available
                    else:
                        ff = max(O_DEC, _ff.available - self.sum_amount_first)
                        fs = max(O_DEC, _fs.available - self.sum_amount_second)
                elif mode == 'reserved':
                    ff = _ff.reserved
                    fs = _fs.reserved
        #
        if mode == 'free':
            if self.cycle_buy:
                if backtest:
                    ff = self.initial_reverse_first if self.reverse else self.initial_first
                    fs = (self.initial_reverse_second if self.reverse else self.initial_second) - self.deposit_second
                else:
                    fs -= (self.deposit_second - self.sum_amount_second)
            else:
                if backtest:
                    fs = self.initial_reverse_second if self.reverse else self.initial_second
                    ff = (self.initial_reverse_first if self.reverse else self.initial_first) - self.deposit_first
                else:
                    ff -= (self.deposit_first - self.sum_amount_first)
        ff = self.round_truncate(ff, base=True)
        fs = self.round_truncate(fs, base=False)
        ft = self.round_truncate(ff * self.avg_rate + fs, base=False)
        return ff, fs, ft, f"{mode.capitalize()}: First: {ff}, Second: {fs}"

    def round_truncate(self, _x: Decimal, base: bool = None, fee=False, _rounding=ROUND_FLOOR) -> Decimal:
        if fee:
            round_pattern = "1.01234567"
        else:
            round_pattern = self.round_base if base else self.round_quote
        return _x.quantize(Decimal(round_pattern), rounding=_rounding)

    def round_fee(self, fee, amount, base):
        return self.round_truncate(fee * amount / 100, base=base, fee=True, _rounding=ROUND_CEILING)

    def depo_unused(self):
        if self.cycle_buy:
            _depo = self.deposit_second - self.sum_amount_second
        else:
            _depo = self.deposit_first - self.sum_amount_first
        return _depo

    ##############################################################
    # strategy function
    ##############################################################
    async def place_grid(self,
                         buy_side: bool,
                         depo: Decimal,
                         reverse_target_amount: Decimal,
                         allow_grid_shift: bool = True,
                         additional_grid: bool = False,
                         grid_update: bool = False) -> None:
        self.message_log(f"place_grid: buy_side: {buy_side}, depo: {depo},"
                         f" reverse_target_amount: {reverse_target_amount},"
                         f" allow_grid_shift: {allow_grid_shift},"
                         f" additional_grid: {additional_grid},"
                         f" grid_update: {grid_update}", log_level=logging.DEBUG)
        self.grid_hold.clear()
        self.last_shift_time = None
        self.wait_wss_refresh = {}
        funds = self.get_buffered_funds()
        if buy_side:
            currency = self.s_currency
            fund = funds.get(currency, O_DEC)
            fund = fund.available if fund else O_DEC
        else:
            currency = self.f_currency
            fund = funds.get(currency, O_DEC)
            fund = fund.available if fund else O_DEC
        if depo <= fund:
            tcm = self.get_trading_capability_manager()
            last_executed_grid_price = self.avg_rate if grid_update else O_DEC
            if buy_side:
                best_price = self.get_buffered_order_book().bids[0].price
                _price = min(best_price, last_executed_grid_price or best_price)
                base_price = _price - PRICE_SHIFT * _price / 100
                amount_min = tcm.get_min_buy_amount(base_price)
            else:
                best_price = self.get_buffered_order_book().asks[0].price
                _price = max(best_price, last_executed_grid_price or best_price)
                base_price = _price + PRICE_SHIFT * _price / 100
                amount_min = tcm.get_min_sell_amount(base_price)
            min_delta = tcm.get_minimal_price_change()
            base_price = tcm.round_price(base_price, ROUND_HALF_EVEN)
            # Adjust min_amount order quantity per fee
            _f, _s = self.fee_for_grid(amount_min, amount_min * self.avg_rate, by_market=True, print_info=False)
            if _f != amount_min:
                amount_min += amount_min - _f
            elif _s != amount_min * self.avg_rate:
                amount_min += (amount_min * self.avg_rate - _s) / self.avg_rate
            amount_min = self.round_truncate(amount_min, base=True, _rounding=ROUND_CEILING)
            #
            if ADAPTIVE_TRADE_CONDITION or self.reverse or additional_grid:
                try:
                    amount_first_grid = self.set_trade_conditions(buy_side,
                                                                  depo,
                                                                  base_price,
                                                                  reverse_target_amount,
                                                                  min_delta,
                                                                  amount_min,
                                                                  additional_grid=additional_grid,
                                                                  grid_update=grid_update)
                except statistics.StatisticsError as ex:
                    self.message_log(
                        f"Can't set trade conditions: {ex}, waiting for WSS data update",
                        log_level=logging.WARNING
                    )
                    self.wait_wss_refresh = {
                              'buy_side': buy_side,
                              'depo': depo,
                              'allow_grid_shift': allow_grid_shift,
                              'additional_grid': additional_grid,
                              'grid_update': grid_update,
                              'timestamp': self.get_time()
                    }
                    return
                except Exception as ex:
                    self.message_log(f"Can't set trade conditions: {ex}", log_level=logging.ERROR)
                    self.message_log(f"Exception traceback: {traceback.format_exc()}", log_level=logging.DEBUG)
                    return
            else:
                self.over_price = OVER_PRICE
                self.order_q = ORDER_Q
                amount_first_grid = amount_min
            if self.order_q > 1:
                self.message_log(f"For{' Reverse' if self.reverse else ''} {'Buy' if buy_side else 'Sell'}"
                                 f" cycle set {self.order_q} orders for {float(self.over_price):.4f}% over price",
                                 tlg=False)
            else:
                self.message_log(f"For{' Reverse' if self.reverse else ''} {'Buy' if buy_side else 'Sell'}"
                                 f" cycle set {self.order_q} order{' for additional grid' if additional_grid else ''}",
                                 tlg=False)
            #
            if self.first_run:
                self.init_warning(amount_first_grid)
            #
            if self.order_q == 1:
                if self.reverse:
                    price = (depo / reverse_target_amount) if buy_side else (reverse_target_amount / depo)
                else:
                    price = base_price
                price = tcm.round_price(price, ROUND_HALF_EVEN)
                amount = self.round_truncate((depo / price) if buy_side else depo, base=True, _rounding=ROUND_FLOOR)
                orders = [(0, amount, price)]
            else:
                params = {'buy_side': buy_side,
                          'depo': depo,
                          'base_price': base_price,
                          'amount_first_grid': amount_first_grid,
                          'min_delta': min_delta,
                          'amount_min': amount_min}
                grid_calc = self.calc_grid(self.over_price, calc_avg_amount=False, log_out=True, **params)
                orders = grid_calc['orders']
                total_grid_amount_f = grid_calc['total_grid_amount_f']
                total_grid_amount_s = grid_calc['total_grid_amount_s']
                self.message_log(f"Total grid amount: first: {total_grid_amount_f}, second: {total_grid_amount_s}",
                                 log_level=logging.INFO, color=Style.CYAN)
            #
            _bulk_mode = False
            for order in orders:
                i, amount, price = order
                # create order for grid
                if i < GRID_MAX_COUNT:
                    waiting_order_id = await self.place_limit_order(buy_side, amount, price, bulk_mode=_bulk_mode)
                    self.orders_init.append_order(waiting_order_id, buy_side, amount, price)
                    _bulk_mode = True
                else:
                    self.orders_hold.append_order(i, buy_side, amount, price)
            #

            if allow_grid_shift:
                volatility_pct = self.calc_dynamic_volatility_pct(base_price, for_shift=True)
                adaptive_shift_pct = max(PRICE_SHIFT, volatility_pct)
                shift_amount = adaptive_shift_pct * base_price / Decimal('100')

                if buy_side:
                    self.shift_grid_threshold = base_price + shift_amount
                else:
                    self.shift_grid_threshold = base_price - shift_amount

                self.message_log(f"Shift grid threshold: {any2str(self.shift_grid_threshold)}")
            #
            self.start_after_shift = False
        else:
            self.grid_hold = {'buy_side': buy_side,
                              'depo': depo,
                              'reverse_target_amount': reverse_target_amount,
                              'allow_grid_shift': allow_grid_shift,
                              'additional_grid': additional_grid,
                              'grid_update': grid_update,
                              'timestamp': self.get_time()}
            self.message_log(f"Hold grid for {'Buy' if buy_side else 'Sell'} cycle with {depo} {currency} depo."
                             f" Available funds is {fund} {currency}", tlg=False)
        if self.tp_hold_additional:
            self.tp_hold = False
            self.tp_hold_additional = False
            self.message_log("Replace take profit order after place additional grid orders")
            await self.place_profit_order()

    def calc_dynamic_volatility_pct(self, base_price: Decimal, for_shift: bool = False) -> Decimal:
        """
        Calculates the dynamic volatility percentage.
        For OVER_PRICE, it selects the maximum of BB and ATR (capital protection).
        For SHIFT, it selects the minimum of BB and ATR (increased sensitivity to shifts)
        """
        if for_shift:
            candle_size = BB_CANDLE_SIZE_SHIFT
            num_candles = BB_NUMBER_OF_CANDLES_SHIFT
            atr_coef = K_ATR_SHIFT
            look_upstairs = self.cycle_buy  # Погоня за ценой
        else:
            candle_size = BB_CANDLE_SIZE_COVERAGE
            num_candles = BB_NUMBER_OF_CANDLES_COVERAGE
            atr_coef = K_ATR
            look_upstairs = not self.cycle_buy  # Защита от падения/роста

        over_price_bb = None
        over_price_atr = None

        try:
            bb = self.bollinger_band(candle_size, num_candles)
            if look_upstairs:
                over_price_bb = 100 * (bb.get('tbb') - base_price) / base_price
            else:
                over_price_bb = 100 * (base_price - bb.get('bbb')) / base_price
        except Exception as ex:
            self.message_log(f"Can't get BB values ({candle_size}m): {ex}", logging.WARNING)

        try:
            atr_absolute = self.atr(interval=14)
            atr_pct = (atr_absolute / base_price) * Decimal('100') if base_price else O_DEC
            over_price_atr = atr_pct * atr_coef
        except Exception as ex:
            self.message_log(f"Can't get ATR value: {ex}", logging.WARNING)

        if over_price_bb and over_price_atr:
            func = min if for_shift else max
            volatility_pct = func(over_price_bb, over_price_atr)
            indicator_winner = "BOLLINGER" if volatility_pct == over_price_bb else "ATR"

        elif over_price_bb:
            indicator_winner, volatility_pct = "BOLLINGER", over_price_bb

        elif over_price_atr:
            indicator_winner, volatility_pct = "ATR", over_price_atr

        else:
            return O_DEC

        purpose = "SHIFT (MIN mode)" if for_shift else "OVER_PRICE (MAX mode)"

        self.message_log(
            f"Dynamic hybrid volatility for {purpose} ({candle_size}m) set by"
            f" {indicator_winner}: {float(volatility_pct):.4f}%",
            log_level=logging.DEBUG
        )

        return volatility_pct

    def calc_grid(self, over_price: Decimal, calc_avg_amount=True, log_out=False, **kwargs):
        if isinstance(over_price, np.ndarray):
            over_price = Decimal(str(over_price[0]))

        buy_side = kwargs.get('buy_side')
        depo = kwargs.get('depo')
        base_price = kwargs.get('base_price')
        amount_first_grid = kwargs.get('amount_first_grid')
        min_delta = kwargs.get('min_delta')
        amount_min = kwargs.get('amount_min')

        tcm = self.get_trading_capability_manager()
        delta_price = over_price * base_price / (100 * (self.order_q - 1))
        price_prev = base_price
        avg_amount = O_DEC
        total_grid_amount_f = total_grid_amount_s = O_DEC
        rounding = ROUND_CEILING
        last_order_pass = False
        price_k = 1
        orders = []

        if FEE_FIRST and not buy_side:
            fee = self.fee_for_grid(depo, O_DEC, print_info=False)[0] - depo
            depo -= fee
            if log_out:
                self.message_log(f"The deposit has been adjusted: -{fee} = {depo}")
        elif FEE_SECOND and buy_side:
            fee = self.fee_for_grid(O_DEC, depo, print_info=False)[1] - depo
            depo -= fee
            if log_out:
                self.message_log(f"The deposit has been adjusted: -{fee} = {depo}")

        depo_i = depo

        for i in range(self.order_q):
            if self.reverse:
                k_divider = float(self.order_q + LINEAR_GRID_K)
                price_k = f2d(math.log(i + 1, max(2.0, k_divider)))
            elif LINEAR_GRID_K >= 0:
                price_k = f2d(1 - math.log(self.order_q - i, self.order_q + LINEAR_GRID_K))

            if self.reverse:
                if buy_side:
                    price = base_price - (over_price * base_price / 100) * price_k
                else:
                    price = base_price + (over_price * base_price / 100) * price_k
            else:
                if buy_side:
                    price = base_price - i * delta_price * price_k
                else:
                    price = base_price + i * delta_price * price_k

            price = tcm.round_price(price, ROUND_HALF_EVEN)

            if buy_side and i and price_prev - price < min_delta:
                price = price_prev - min_delta
            elif not buy_side and i and price - price_prev < min_delta:
                price = price_prev + min_delta

            if buy_side:
                price = max(price, tcm.get_min_price())
            else:
                price = min(price, tcm.get_max_price())

            price_prev = price
            exchange_min_volume = amount_min * (price if buy_side else 1)

            if i == 0:
                amount_0 = depo_i * self.martin ** i * (self.martin - 1) / (self.martin ** self.order_q - 1)
                if self.reverse:
                    target_min_first_order = depo_i * FR_SIZE
                    min_safe_remains = exchange_min_volume * (self.order_q - 1)

                    if target_min_first_order < exchange_min_volume:
                        amount = max(amount_0, exchange_min_volume)
                    elif (depo_i - target_min_first_order) < min_safe_remains:
                        max_possible_first_order = depo_i - min_safe_remains
                        amount = max(amount_0, max_possible_first_order)
                    else:
                        amount = max(amount_0, target_min_first_order)
                else:
                    amount = max(amount_0, amount_first_grid * (price if buy_side else 1))

            elif i < self.order_q - 1:
                rem_orders = self.order_q - i
                amount = depo_i * (self.martin - 1) / (self.martin ** rem_orders - 1)
                amount = max(amount, exchange_min_volume)
            else:
                amount_last_grid = depo - (total_grid_amount_s if buy_side else total_grid_amount_f)
                amount = max(O_DEC, amount_last_grid)
                rounding = ROUND_FLOOR

            if buy_side:
                amount /= price

            amount = self.round_truncate(amount, base=True, _rounding=rounding)

            if i < self.order_q - 1:
                depo_i -= amount * price if buy_side else amount

            total_grid_amount_f += amount
            total_grid_amount_s += amount * price

            if i == self.order_q - 2:
                amount_last_grid = depo - (total_grid_amount_s if buy_side else total_grid_amount_f)

                if amount_last_grid < exchange_min_volume:
                    total_grid_amount_f -= amount
                    total_grid_amount_s -= amount * price

                    amount += amount_last_grid / (price if buy_side else 1)
                    amount = self.round_truncate(amount, base=True, _rounding=ROUND_FLOOR)

                    total_grid_amount_f += amount
                    total_grid_amount_s += amount * price
                    last_order_pass = True

            if buy_side:
                avg_amount += amount
            else:
                avg_amount += amount * price

            if not calc_avg_amount:
                orders.append((i, amount, price))

            if last_order_pass:
                break

        if calc_avg_amount:
            return float(avg_amount)

        return {
            'total_grid_amount_f': total_grid_amount_f,
            'total_grid_amount_s': total_grid_amount_s,
            'orders': orders
        }

    async def event_grid_update(self):
        if not self.orders:
            await self.place_grid_part()
            return

        if self.reverse or self.shift_grid_threshold or self.start_after_shift:
            return

        do_it = False
        delta = O_DEC
        has_active_orders = bool(self.orders.exist_grids() or self.orders_hold)

        if ADAPTIVE_TRADE_CONDITION and self.stable_state() and not self.part_amount and has_active_orders:
            current_deposit = self.deposit_second if self.cycle_buy else self.deposit_first
            depo_remaining = self.depo_unused() / current_deposit

            if depo_remaining >= f2d(0.35):
                try:
                    bb = self.bollinger_band(BB_CANDLE_SIZE_IN_MINUTES, BB_NUMBER_OF_CANDLES)
                except Exception as ex:
                    self.message_log(f"Can't get BB in grid update: {ex}", log_level=logging.INFO)
                else:
                    last_price = self.orders_hold.get_last().price if self.orders_hold else self.orders.get_last().price
                    predicted_price = bb.get('bbb') if self.cycle_buy else bb.get('tbb')

                    if self.cycle_buy:
                        delta = Decimal('100') * (last_price - predicted_price) / last_price
                    else:
                        delta = Decimal('100') * (predicted_price - last_price) / last_price

                    atr_pct = (self.atr(interval=14) / last_price) * Decimal('100') if last_price else O_DEC
                    min_trigger_threshold = max(f2d(1.0), atr_pct * Decimal('0.5'))
                    max_trigger_threshold = f2d(-2.0) * min_trigger_threshold

                    if delta > O_DEC:
                        do_it = delta > min_trigger_threshold
                    else:
                        do_it = delta < max_trigger_threshold

        if do_it:
            self.message_log(f"Update grid orders, BB limit difference: {float(delta):.4f}%", color=Style.B_WHITE)
            try:
                await asyncio.shield(self.grid_update())
            except asyncio.CancelledError:  # NOSONAR S7497
                self.message_log("Event grid_update was cancelled, but finished")

    async def place_profit_order(self, by_market=False, after_error=False) -> None:
        if not GRID_ONLY and self.check_min_amount():
            self.tp_order_hold.clear()
            if self.tp_wait_id or self.cancel_order_id or self.tp_was_filled:
                # Waiting confirm or cancel old or processing ending and replace it
                self.tp_hold = True
                self.message_log('Waiting finished TP order for replace', color=Style.B_WHITE)
            elif self.orders.tp_order_id:
                # Cancel take profit order, place new
                self.tp_hold = True
                self.cancel_order_id = self.orders.tp_order_id
                self.message_log('Hold take profit order, replace existing', color=Style.B_WHITE)
                await self.cancel_order(self.orders.tp_order_id)
            else:
                buy_side = not self.cycle_buy
                tp = self.calc_profit_order(buy_side, by_market=by_market)
                price = tp.get('price')
                amount = tp.get('amount')
                profit = tp.get('profit')
                target = tp.get('target')
                # Check funds available
                funds = self.get_buffered_funds()
                if buy_side:
                    fund = funds.get(self.s_currency, O_DEC)
                    fund = fund.available if fund else O_DEC
                else:
                    fund = funds.get(self.f_currency, O_DEC)
                    fund = fund.available if fund else O_DEC
                if buy_side and amount * price > fund:
                    self.tp_order_hold = {'buy_side': buy_side,
                                          'amount': amount * price,
                                          'by_market': by_market,
                                          'timestamp': self.get_time()}
                    self.message_log(f"Hold TP order for Buy {amount} {self.f_currency} by {price},"
                                     f" wait {amount * price} {self.s_currency}, exist: {any2str(fund)}")
                elif not buy_side and amount > fund:
                    self.tp_order_hold = {'buy_side': buy_side,
                                          'amount': amount,
                                          'by_market': by_market,
                                          'timestamp': self.get_time()}
                    self.message_log(f"Hold TP order for Sell {amount} {self.f_currency}"
                                     f" by {price}, exist {any2str(fund)}")
                else:
                    self.message_log(f"Create {'Buy' if buy_side else 'Sell'} take profit order,"
                                     f" vlm: {amount}, price: {price}, profit (incl.fee): {profit}%")
                    self.tp_target = target
                    self.tp_wait_id = await self.place_limit_order_check(
                        buy_side, amount, price, bulk_mode=True, check=after_error
                    )
        elif self.orders.tp_order_id and self.tp_cancel:
            self.cancel_order_id = self.orders.tp_order_id
            self.message_log('Try cancel TP, then Start', color=Style.B_WHITE)
            await self.cancel_order(self.orders.tp_order_id)

    def set_trade_conditions(self,
                             buy_side: bool,
                             depo: Decimal,
                             base_price: Decimal,
                             reverse_target_amount: Decimal,
                             delta_min: Decimal,
                             amount_min: Decimal,
                             additional_grid: bool = False,
                             grid_update: bool = False) -> Decimal:
        tcm = self.get_trading_capability_manager()
        step_size = tcm.get_minimal_amount_change()
        depo_c = (depo / base_price) if buy_side else depo

        if not additional_grid and not grid_update and not GRID_ONLY and 0 < PROFIT_MAX < 100:
            try:
                profit_max = min(PROFIT_MAX, max(PROFIT, 100 * self.atr() / self.get_buffered_ticker().last_price))
            except statistics.StatisticsError as ex:
                self.message_log(f"Can't get ATR value: {ex}, use default PROFIT value", logging.WARNING)
                profit_max = PROFIT
            self.message_log(f"Profit max for first order set {float(profit_max):f}%", logging.DEBUG)
            k_m = 1 - profit_max / 100
            amount_first_grid = max(amount_min, (step_size * base_price / ((1 / k_m) - 1)) / base_price)
            amount_first_grid = self.round_truncate(amount_first_grid, base=True, _rounding=ROUND_CEILING)
            if amount_first_grid >= depo_c:
                raise UserWarning(f"Amount first grid order: {amount_first_grid} is greater than depo:"
                                  f" {float(depo_c):f}. Increase depo amount or PROFIT parameter.")
        else:
            amount_first_grid = amount_min

        if self.reverse:
            over_price = self.calc_over_price(buy_side,
                                              depo,
                                              base_price,
                                              reverse_target_amount,
                                              delta_min,
                                              amount_first_grid,
                                              amount_min)
        else:
            over_price = self.calc_dynamic_volatility_pct(base_price, for_shift=False)

            self.over_price = max(over_price, OVER_PRICE)

        order_q = int(self.over_price * ORDER_Q / OVER_PRICE)
        amnt_2 = amount_min * self.martin

        if self.reverse:
            rem_depo = depo_c * (Decimal('1.0') - FR_SIZE)

            if rem_depo > O_DEC and amount_min > O_DEC:
                q_max = int(math.log(1 + rem_depo * (self.martin - 1) / amount_min, self.martin)) + 1
                q_max = max(q_max, 2)
            else:
                q_max = 2
        else:
            q_max = int(
                math.log(1 + (depo_c - amount_first_grid) * self.martin * (self.martin - 1) / amnt_2, self.martin)
            )

        self.message_log(f"set_trade_conditions: buy_side: {buy_side}, depo: {float(depo):f},"
                         f" base_price: {base_price}, reverse_target_amount: {reverse_target_amount},"
                         f" amount_min: {amount_min}, step_size: {step_size}, delta_min: {delta_min},"
                         f" amount_first_grid: {amount_first_grid:f}, coarse overprice: {float(self.over_price):f}",
                         logging.DEBUG)

        while q_max > ORDER_Q or (GRID_ONLY and q_max > 1):
            delta_price = self.over_price * base_price / (100 * (q_max - 1))

            if self.reverse:
                k_divider = float(q_max + LINEAR_GRID_K)
                price_k_prev = f2d(math.log(q_max - 1, max(2.0, k_divider)))
                price_k_last = f2d(math.log(q_max, max(2.0, k_divider)))

                total_range = self.over_price * base_price / 100
                delta = total_range * (price_k_last - price_k_prev)
            else:
                if LINEAR_GRID_K >= 0:
                    price_k = f2d(1 - math.log(q_max - 1, q_max + LINEAR_GRID_K))
                else:
                    price_k = 1
                delta = delta_price * price_k

            if delta > delta_min:
                break
            q_max -= 1

        self.order_q = max(q_max if order_q > q_max else order_q, 1)

        if self.reverse and self.order_q > 1:
            over_price = self.calc_over_price(buy_side,
                                              depo,
                                              base_price,
                                              reverse_target_amount,
                                              delta_min,
                                              amount_first_grid,
                                              amount_min,
                                              over_price)
            self.over_price = max(over_price, OVER_PRICE)

        return amount_first_grid

    def set_profit(self, tp_amount: Decimal, amount: Decimal, by_market: bool) -> Decimal:
        """
        Calculation of the adaptive Take-Profit percentage based on ATR and Bollinger Bands
        """
        fee = FEE_TAKER if by_market else FEE_MAKER
        avg_price_fee = self.sum_amount_second / self.sum_amount_first

        try:
            atr_absolute = self.atr(interval=14)
            atr_rel = atr_absolute * Decimal('0.30')
            bb = self.bollinger_band(15, 20)

            if self.cycle_buy:
                predicted_atr = avg_price_fee + atr_rel
                tbb = bb.get('tbb', O_DEC)
                predicted_price = min(predicted_atr, tbb)
                profit = 100 * (predicted_price * amount - tp_amount) / tp_amount
            else:
                predicted_atr = avg_price_fee - atr_rel
                bbb = bb.get('bbb', O_DEC)
                predicted_price = max(predicted_atr, bbb)
                profit = 100 * (amount / predicted_price - tp_amount) / tp_amount
        except Exception as ex:
            self.message_log(
                f"Set profit indicator exception: {ex}, use default profit rate",
                log_level=logging.WARNING
            )
            return PROFIT + fee

        profit = min(max(profit, PROFIT + fee), PROFIT_MAX)
        return profit.quantize(Decimal("0.0001"), rounding=ROUND_CEILING)

    def calc_profit_order(self, buy_side: bool, by_market=False, log_output=True) -> Dict[str, Decimal]:
        """
        Calculation based on amount value
        :param buy_side: for take profit order, inverse to current cycle
        :param by_market:
        :param log_output:
        :return:
        """
        tcm = self.get_trading_capability_manager()
        step_size_f = tcm.get_minimal_amount_change()
        if buy_side:
            # Calculate target amount for first
            tp_amount = self.sum_amount_first
            profit = self.set_profit(tp_amount, self.sum_amount_second, by_market)
            target_amount_first = tp_amount + profit * tp_amount / 100
            if target_amount_first - tp_amount < step_size_f:
                target_amount_first = tp_amount + step_size_f
            target_amount_first = self.round_truncate(target_amount_first, base=True, _rounding=ROUND_CEILING)
            amount = target = target_amount_first
            # Calculate depo amount in second
            amount_s = self.round_truncate(self.sum_amount_second, base=False, _rounding=ROUND_HALF_DOWN)
            price = tcm.round_price(amount_s / target_amount_first, ROUND_FLOOR)
        else:
            step_size_s = self.round_truncate((step_size_f * self.avg_rate), base=False, _rounding=ROUND_CEILING)
            # Calculate target amount for second
            tp_amount = self.sum_amount_second
            profit = self.set_profit(tp_amount, self.sum_amount_first, by_market)
            target_amount_second = tp_amount + profit * tp_amount / 100
            if target_amount_second - tp_amount < step_size_s:
                target_amount_second = tp_amount + step_size_s
            target_amount_second = self.round_truncate(target_amount_second, base=False, _rounding=ROUND_CEILING)
            # Calculate depo amount in first
            amount = self.round_truncate(self.sum_amount_first, base=True, _rounding=ROUND_FLOOR)
            price = tcm.round_price(target_amount_second / amount, ROUND_HALF_UP)
            target = amount * price
        # Calc real margin for TP
        profit = (100 * (target - tp_amount) / tp_amount).quantize(Decimal("1.0123"), rounding=ROUND_FLOOR)
        if log_output:
            self.tp_amount = tp_amount
            self.message_log(f"Calc TP: depo: {self.tp_amount},"
                             f" target {'first' if buy_side else 'second'}: {target},"
                             f" buy_side: {buy_side}, by_market: {by_market}",
                             log_level=logging.DEBUG)
        return {'price': price, 'amount': amount, 'profit': profit, 'target': target}

    def calc_over_price(self,
                        buy_side: bool,
                        depo: Decimal,
                        base_price: Decimal,
                        reverse_target_amount: Decimal,
                        min_delta: Decimal,
                        amount_first_grid: Decimal,
                        amount_min: Decimal,
                        over_price_previous: Decimal = O_DEC) -> Decimal:
        """
        Calculate over price for depo refund after Reverse cycle
        """

        if buy_side:
            over_price_coarse = 100 * (base_price - (depo / reverse_target_amount)) / base_price
        else:
            over_price_coarse = 100 * ((reverse_target_amount / depo) - base_price) / base_price

        if self.order_q > 1 and over_price_coarse > 0:
            params = {
                'buy_side': buy_side,
                'depo': depo,
                'base_price': base_price,
                'amount_first_grid': amount_first_grid,
                'min_delta': min_delta,
                'amount_min': amount_min
            }

            over_price, msg = solve(self.calc_grid, reverse_target_amount, over_price_coarse, **params)

            if over_price == O_DEC:
                self.message_log(f"{msg}, we use an multiplayer coarse over price", log_level=logging.WARNING)
                over_price = max(over_price_previous, over_price_coarse * 3)
            else:
                self.message_log(msg)
        else:
            over_price = over_price_coarse
        return over_price

    def _calculate_fee(self,
                       amount_first: Decimal,
                       amount_second: Decimal,
                       by_market: bool,
                       is_buy: bool,
                       order_type: str) -> tuple[Decimal, Decimal, str]:
        fee = FEE_TAKER if by_market else FEE_MAKER

        if FEE_FIRST:
            if is_buy:
                amount_first -= self.round_fee(fee, amount_first, base=True)
                log_msg = f"{order_type} First - fee: {any2str(amount_first)}"
            else:
                amount_first += self.round_fee(fee, amount_first, base=True)
                log_msg = f"{order_type} First + fee: {any2str(amount_first)}"
        elif FEE_SECOND:
            if is_buy:
                amount_second += self.round_fee(fee, amount_second, base=False)
                log_msg = f"{order_type} Second + fee: {any2str(amount_second)}"
            else:
                amount_second -= self.round_fee(fee, amount_second, base=False)
                log_msg = f"{order_type} Second - fee: {any2str(amount_second)}"
        else:
            if is_buy:
                amount_first -= self.round_fee(fee, amount_first, base=True)
                log_msg = f"{order_type} Hybrid First - fee: {any2str(amount_first)}"
            else:
                amount_second -= self.round_fee(fee, amount_second, base=False)
                log_msg = f"{order_type} Hybrid Second - fee: {any2str(amount_second)}"

        return (self.round_truncate(amount_first, fee=True),
                self.round_truncate(amount_second, fee=True),
                log_msg)

    def fee_for_grid(self,
                     amount_first: Decimal,
                     amount_second: Decimal,
                     by_market: bool = False,
                     print_info: bool = True) -> tuple[Decimal, Decimal]:
        """
        Calculate trade amount with Fee for grid order for both currency
        """
        amount_first, amount_second, message = self._calculate_fee(
            amount_first, amount_second, by_market, self.cycle_buy, "For grid order"
        )
        if print_info and message:
            self.message_log(message, log_level=logging.INFO)
        return amount_first, amount_second

    def fee_for_tp(self,
                   amount_first: Decimal,
                   amount_second: Decimal,
                   by_market: bool = False,
                   log_output: bool = True) -> tuple[Decimal, Decimal]:
        """
        Calculate trade amount with Fee for take profit order for both currency
        """
        amount_first, amount_second, log_text = self._calculate_fee(
            amount_first, amount_second, by_market, not self.cycle_buy, "Take profit order"
        )
        if log_output and log_text:
            self.message_log(log_text, log_level=logging.INFO)
        return amount_first, amount_second

    @auto_save_state
    async def after_filled_tp(self, one_else_grid: bool = False):
        """
        After filling take profit order calculate profit, deposit and restart or place additional TP
        """
        # noinspection PyTupleAssignmentBalance
        try:
            amount_first, amount_second, by_market = self.tp_was_filled  # skipcq: PYL-W0632
        except ValueError:
            self.message_log("Not data for TP handling", log_level=logging.WARNING)
            return
        self.message_log(f"after_filled_tp: amount_first: {float(amount_first):f},"
                         f" amount_second: {float(amount_second):f},"
                         f" by_market: {by_market}, tp_amount: {self.tp_amount}, tp_target: {self.tp_target}"
                         f" one_else_grid: {one_else_grid}", log_level=logging.DEBUG)
        self.debug_output()
        amount_first_fee, amount_second_fee = self.fee_for_tp(amount_first, amount_second, by_market)
        self.sum_fee_f += abs(amount_first - amount_first_fee)
        self.sum_fee_s += abs(amount_second - amount_second_fee)
        # Calculate cycle and total profit, refresh depo
        profit_first = profit_second = O_DEC
        if self.cycle_buy:
            profit_second = self.round_truncate(amount_second_fee - self.tp_amount, base=False)
            profit_reverse = profit_second if self.reverse and self.cycle_buy_count % 2 == 0 else O_DEC
            profit_second -= profit_reverse
            self.profit_second += profit_second
            self.part_profit_second = O_DEC
            self.message_log(f"Cycle profit second {self.profit_second} + {profit_reverse}")
        else:
            profit_first = self.round_truncate(amount_first_fee - self.tp_amount, base=True)
            profit_reverse = profit_first if self.reverse and self.cycle_sell_count % 2 == 0 else O_DEC
            profit_first -= profit_reverse
            self.profit_first += profit_first
            self.part_profit_first = O_DEC
            self.message_log(f"Cycle profit first {self.profit_first} + {profit_reverse}")
        await self.export_cycle_result()
        transfer_sum_amount_first = transfer_sum_amount_second = O_DEC
        if one_else_grid:
            self.message_log("Some grid orders was execute after TP was filled")
            self.tp_was_filled = ()
            if await self.convert_tp(amount_first_fee - profit_first, amount_second_fee - profit_second):
                return
            self.message_log("Transfer filled TP amount to the next cycle")
            transfer_sum_amount_first = self.sum_amount_first
            transfer_sum_amount_second = self.sum_amount_second
        if self.cycle_buy:
            self.deposit_second += self.profit_second - transfer_sum_amount_second
            if self.reverse:
                self.sum_profit_second += profit_reverse
                self.initial_reverse_first += transfer_sum_amount_first
                self.initial_reverse_second += (self.profit_second + profit_reverse - transfer_sum_amount_second)
            else:
                # Take full profit only for non-reverse cycle
                self.sum_profit_second += self.profit_second
                self.initial_first += transfer_sum_amount_first
                self.initial_second += (self.profit_second - transfer_sum_amount_second)
            self.message_log(f"after_filled_tp: new initial_funding:"
                             f" {self.initial_reverse_second if self.reverse else self.initial_second}",
                             log_level=logging.INFO)
            self.cycle_buy_count += 1
        else:
            self.deposit_first += self.profit_first - transfer_sum_amount_first
            if self.reverse:
                self.sum_profit_first += profit_reverse
                self.initial_reverse_first += (self.profit_first + profit_reverse - transfer_sum_amount_first)
                self.initial_reverse_second += transfer_sum_amount_second
            else:
                # Take full account profit only for non-reverse cycle
                self.sum_profit_first += self.profit_first
                self.initial_first += (self.profit_first - transfer_sum_amount_first)
                self.initial_second += transfer_sum_amount_second
            self.message_log(f"after_filled_tp: new initial_funding:"
                             f" {self.initial_reverse_first if self.reverse else self.initial_first}",
                             log_level=logging.INFO)
            self.cycle_sell_count += 1
        if (not self.cycle_buy and self.profit_first < 0) or (self.cycle_buy and self.profit_second < 0):
            self.message_log("Strategy have a negative cycle result, STOP", log_level=logging.CRITICAL)
            self.command = 'end'
            self.tp_was_filled = ()
            self.grid_remove = None
            await self.cancel_grid(cancel_all=True)
        else:
            self.message_log("Restart after filling take profit order", tlg=False)
        self.part_profit_first = self.part_profit_second = O_DEC
        self.restart = True
        self.sum_amount_first = transfer_sum_amount_first
        self.sum_amount_second = transfer_sum_amount_second
        self.part_amount.clear()
        self.tp_part_amount_first = self.tp_part_amount_second = O_DEC
        self.debug_output()
        await self.start()

    @auto_save_state
    async def reverse_after_grid_ending(self):
        self.message_log("Reverse after grid ending:", log_level=logging.DEBUG)
        self.debug_output()
        if self.reverse:
            self.message_log('End reverse cycle', tlg=True)
            self.reverse = False
            self.restart = True
            # Calculate profit and time for Reverse cycle
            self.cycle_time = self.cycle_time_reverse or datetime.now(timezone.utc).replace(tzinfo=None)

            if self.cycle_buy:
                self.profit_first += self.round_truncate(self.sum_amount_first - self.reverse_init_amount +
                                                         self.tp_part_amount_first, base=True)
            else:
                self.profit_second += self.round_truncate(self.sum_amount_second - self.reverse_init_amount +
                                                          self.tp_part_amount_second, base=False)

            await self.export_cycle_result()

            if self.cycle_buy:
                profit_f = self.round_truncate(self.profit_first - self.tp_part_amount_first, base=True)
                self.deposit_first += profit_f
                self.initial_first += profit_f
                self.message_log(f"Reverse cycle profit first {self.profit_first}")
                self.sum_profit_first += self.profit_first
                self.cycle_sell_count += 1
            else:
                profit_s = self.round_truncate(self.profit_second - self.tp_part_amount_second, base=False)
                self.deposit_second += profit_s
                self.initial_second += profit_s
                self.message_log(f"Reverse cycle profit second {self.profit_second}")
                self.sum_profit_second += self.profit_second
                self.cycle_buy_count += 1
            self.cycle_time_reverse = None
            self.reverse_target_amount = O_DEC
            self.reverse_init_amount = O_DEC
            self.initial_reverse_first = self.initial_reverse_second = O_DEC
            self.command = 'stop' if REVERSE_STOP and REVERSE else self.command
            if (self.cycle_buy and self.profit_first < 0) or (not self.cycle_buy and self.profit_second < 0):
                self.message_log("Strategy have a negative cycle result, STOP", log_level=logging.CRITICAL)
                self.command = 'end'
        else:
            trend_up = True
            trend_down = True
            if len(self.adx_di_avg_delta) >= 5:
                result = mk.original_test(self.adx_di_avg_delta)
                self.message_log(
                    f"Trend: {result.trend} {'significant' if result.h else ''}"
                )
                if result.h:
                    if result.z > 0:
                        trend_down = False
                    else:
                        trend_up = False
            self.cycle_time_reverse = self.cycle_time or datetime.now(timezone.utc).replace(tzinfo=None)
            self.start_reverse_time = self.get_time()
            # Calculate target return amount
            tp = self.calc_profit_order(not self.cycle_buy)
            if self.cycle_buy:
                self.deposit_first = self.round_truncate(self.sum_amount_first, base=True) - self.tp_part_amount_first
                self.reverse_target_amount = tp.get('amount') * tp.get('price') - self.tp_part_amount_second
                self.reverse_init_amount = self.sum_amount_second - self.tp_part_amount_second
                self.initial_reverse_first = self.initial_first + self.sum_amount_first
                self.initial_reverse_second = self.initial_second - self.sum_amount_second
                self.message_log(f"Depo for Reverse cycle first: {self.deposit_first}", log_level=logging.DEBUG,
                                 color=Style.B_WHITE)
            else:
                self.deposit_second = (self.round_truncate(self.sum_amount_second, base=False)
                                       - self.tp_part_amount_second)
                self.reverse_target_amount = tp.get('amount') - self.tp_part_amount_first
                self.reverse_init_amount = self.sum_amount_first - self.tp_part_amount_first
                self.initial_reverse_first = self.initial_first - self.sum_amount_first
                self.initial_reverse_second = self.initial_second + self.sum_amount_second
                self.message_log(f"Depo for Reverse cycle second: {self.deposit_second}", log_level=logging.DEBUG,
                                 color=Style.B_WHITE)
            self.message_log(f"Actual depo for initial cycle was: {self.reverse_init_amount}", log_level=logging.DEBUG)
            self.message_log(f"For Reverse cycle set target return amount: {self.reverse_target_amount}"
                             f" with profit: {tp.get('profit')}%", color=Style.B_WHITE)
            self.debug_output()
            self.reverse_price = self.get_buffered_ticker().last_price
            if (self.cycle_buy and trend_down) or (not self.cycle_buy and trend_up):
                self.message_log('Start reverse cycle', tlg=True)
                self.reverse = True
                self.command = 'stop' if REVERSE_STOP else None
            else:
                self.message_log('Hold reverse cycle', color=Style.B_WHITE)
                self.reverse_hold = True
                await self.place_profit_order()
        if not self.reverse_hold:
            # Reverse
            self.cycle_buy = not self.cycle_buy
            self.sum_amount_first = self.tp_part_amount_first
            self.sum_amount_second = self.tp_part_amount_second
            self.tp_part_amount_first = self.tp_part_amount_second = O_DEC
            self.debug_output()
            await self.start()

    async def place_grid_part(self) -> None:
        if self.orders_hold and not self.grid_remove:
            n = len(self.orders) + len(self.orders_init)

            if n < self.order_q_limit:
                self.message_log(f"Place next part of grid orders, hold {len(self.orders_hold)}", color=Style.B_WHITE)
                placed_ids = []
                for i in self.orders_hold:
                    if len(placed_ids) == GRID_MAX_COUNT or len(placed_ids) + n >= self.order_q_limit:
                        break

                    waiting_order_id = await self.place_limit_order_check(
                        i.buy,
                        i.remaining_amount,
                        i.price,
                        bulk_mode=True,
                        check=True
                    )

                    if waiting_order_id:
                        self.orders_init.append_order(waiting_order_id, i.buy, i.amount, i.price)
                        placed_ids.append(i.id)
                    else:
                        break

                # noinspection none-function-assignment
                [self.orders_hold.remove(_id) for _id in placed_ids]  # skipcq: PYL-W0106

    @auto_save_state
    async def grid_only_stop(self) -> None:
        tcm = self.get_trading_capability_manager()
        avg_rate = tcm.round_price(self.sum_amount_second / self.sum_amount_first, ROUND_FLOOR)
        if self.cycle_buy:
            self.message_log(f"End buy asset cycle\n"
                             f"Sell {self.sum_amount_second} {self.s_currency}\n"
                             f"Buy {self.sum_amount_first} {self.f_currency}\n"
                             f"Average rate is {avg_rate}", tlg=True)
        else:
            self.message_log(f"End sell asset cycle\n"
                             f"Buy {self.sum_amount_second} {self.s_currency}\n"
                             f"Sell {self.sum_amount_first} {self.f_currency}\n"
                             f"Average rate is {avg_rate}", tlg=True)
        self.sum_amount_first = self.sum_amount_second = O_DEC
        if USE_ALL_FUND:
            if GRID_ONLY_EXIT:
                self.message_log("Exit from sell asset cycle after time limit", color=Style.B_WHITE)
                tasks_manage(self.tasks, self.raise_keyboard_interrupt(), add_done_callback=False)
                return
            self.grid_only_restart = self.get_time() + GRID_ONLY_DELAY
            self.message_log("Waiting funding for convert", color=Style.B_WHITE)
            return
        if START_ON_BUY and AMOUNT_FIRST:
            self.deposit_second = AMOUNT_SECOND
            self.grid_only_restart = self.get_time()
            self.message_log(f"Keep the level {self.f_currency} at {AMOUNT_FIRST}", color=Style.B_WHITE)
            return
        self.command = 'stop'

    @auto_save_state
    async def grid_handler(self, _amount_first, _amount_second, by_market=False, order_id=None, calc=True) -> None:
        """
        Handler after filling grid order
        """
        if calc:
            # Calculate trade amount with Fee
            amount_first_fee, amount_second_fee = self.fee_for_grid(_amount_first, _amount_second, by_market)
            self.sum_fee_f += abs(_amount_first - amount_first_fee)
            self.sum_fee_s += abs(_amount_second - amount_second_fee)
            # Get partially filled amount
            if order_id:
                part_amount = self.part_amount.pop(order_id, (O_DEC, O_DEC))
            else:
                part_amount = (O_DEC, O_DEC)
            # Calculate cycle sum trading for both currency
            delta_f = amount_first_fee + part_amount[0]
            delta_s = amount_second_fee + part_amount[1]
            self.update_sum_amount(delta_f, delta_s, mode='update')
            if GRID_ONLY:
                # Correct depo and init amount
                if self.cycle_buy:
                    self.deposit_second -= delta_s
                    self.initial_first += delta_f
                    self.initial_second -= delta_s
                else:
                    self.deposit_first -= delta_f
                    self.initial_first -= delta_f
                    self.initial_second += delta_s
        # State
        if not GRID_ONLY:
            if not self.orders_hold and not self.orders_init and not self.orders.exist_grids():
                if not self.orders_save:
                    if self.orders.tp_order_id:
                        self.tp_hold = False
                        self.tp_cancel_from_grid_handler = True
                        if not self.cancel_order_id:
                            self.cancel_order_id = self.orders.tp_order_id
                            await self.cancel_order(self.orders.tp_order_id)
                        return

                    if self.tp_wait_id:
                        self.tp_cancel_from_grid_handler = True
                        return

                    if self.tp_part_amount_first and await self.convert_tp(
                            self.tp_part_amount_first,
                            self.tp_part_amount_second,
                            _update_sum_amount=False):
                        self.message_log("No grid orders after part filled TP, converted TP to grid")
                        self.tp_part_amount_first = self.tp_part_amount_second = O_DEC
                    elif self.tp_was_filled:
                        self.message_log("Was filled TP and all grid orders, converse TP to grid")
                        await self.after_filled_tp(one_else_grid=True)
                    else:
                        await self.reverse_after_grid_ending()
            else:
                self.restore_orders_fire()
                await self.place_grid_part()

                if self.tp_was_filled:
                    await self.after_filled_tp(one_else_grid=True)
                else:
                    await self.place_profit_order(by_market)
        else:
            if not self.orders_hold and not self.orders_init and not self.orders.exist_grids():
                self.shift_grid_threshold = None
                await self.grid_only_stop()

    def restore_orders_fire(self):
        self.cancel_grid_hold = False
        if self.orders_save:
            self.grid_remove = False
            self.bulk_orders_cancel.clear()
            self.restore_orders = True
            self.message_log("Restore canceled grid orders")
        else:
            self.grid_remove = None

    @auto_save_state
    async def convert_tp(
            self,
            _amount_f: Decimal,
            _amount_s: Decimal,
            _update_sum_amount=True,
            replace_tp=True
    ) -> bool:
        self.message_log(f"Converted TP amount to grid: first: {_amount_f}, second: {_amount_s}")
        if _update_sum_amount:
            # Correction sum_amount
            self.update_sum_amount(
                _amount_f if self.cycle_buy else self.tp_amount,
                self.tp_amount if self.cycle_buy else _amount_s
            )
        # Return depo in turnover without loss
        reverse_target_amount = O_DEC
        if self.cycle_buy:
            amount = _amount_s
            if self.reverse:
                reverse_target_amount = self.round_truncate(
                    self.reverse_target_amount * _amount_f / self.reverse_init_amount,
                    base=True,
                    _rounding=ROUND_CEILING
                )
        else:
            amount = _amount_f
            if self.reverse:
                reverse_target_amount = self.round_truncate(
                    self.reverse_target_amount * _amount_s / self.reverse_init_amount,
                    base=False,
                    _rounding=ROUND_CEILING
                )
        self.message_log(f"For additional {'Buy' if self.cycle_buy else 'Sell'}"
                         f"{' Reverse' if self.reverse else ''} grid amount: {amount}")
        if self.check_min_amount(amount=_amount_f):
            self.message_log("Place additional grid orders")
            self.restore_orders_fire()
            if replace_tp:
                self.tp_hold_additional = True
                self.message_log("Replace TP")
            await self.place_grid(self.cycle_buy,
                                  amount,
                                  reverse_target_amount,
                                  allow_grid_shift=False,
                                  additional_grid=True)
            return True
        if _order := self.orders_hold.get_last():
            self.message_log("Small amount was added to last held grid order")
            self.restore_orders_fire()
            delta = (amount / _order.price) if self.cycle_buy else amount
            _order.amount += delta
            _order.remaining_amount += delta
            self.orders_hold.update(_order)
            self.orders_hold.sort(cycle_buy=self.cycle_buy)
            return True

        if _order := self.orders.get_last():
            self.message_log("Small amount was added to last grid order")
            self.restore_orders_fire()
            delta = ((amount / _order.price) if self.cycle_buy else amount)
            self.cancel_grid_order_id = _order.id
            await self.cancel_order(_order.id)
            _order.amount += delta
            _order.remaining_amount += delta
            self.order_id += 1
            _order.id = self.order_id
            self.orders_hold.update(_order)
            self.orders_hold.sort(cycle_buy=self.cycle_buy)
            return True

        self.message_log("Too small for trade and not grid for update", tlg=True)
        return False

    def update_sum_amount(self, _amount_f, _amount_s, mode='correct'):
        if mode == 'correct':
            self.message_log(f"Before Correction: Sum_amount_first: {self.sum_amount_first},"
                             f" Sum_amount_second: {self.sum_amount_second}",
                             color=Style.MAGENTA)
            self.sum_amount_first -= _amount_f
            self.sum_amount_second -= _amount_s
        else:
            self.sum_amount_first += _amount_f
            self.sum_amount_second += _amount_s

        self.message_log(f"Sum_amount_first: {self.sum_amount_first},"
                         f" Sum_amount_second: {self.sum_amount_second}",
                         color=Style.MAGENTA)

    @auto_save_state
    async def cancel_grid(self, cancel_all=False):
        """
        Atomic cancel grid orders. Before start() all grid orders must be confirmed canceled
        """
        if self.grid_remove is None:
            self.grid_remove = True
            if cancel_all:
                self.orders_save.clear()
                self.orders_save.extend(self.orders.get())
            self.message_log("cancel_grid: Started", log_level=logging.DEBUG)
        if self.grid_remove:
            if self.orders_init:
                # Exist not accepted grid order(s), wait msg from exchange
                self.cancel_grid_hold = True
            elif first_order := self.orders.get_first():
                # Sequential removal orders from grid and make this 'atomic'
                # - on_cancel_order_success: save canceled order to orders_save
                if not cancel_all and not self.orders_save.exist(first_order.id):
                    self.orders_save.update(first_order)
                self.message_log(f"cancel_grid order: {first_order.id}", log_level=logging.DEBUG)
                await self.cancel_order(first_order.id, cancel_all=cancel_all)
            else:
                self.orders_save.clear()
                self.orders_hold.clear()
                self.grid_remove = None
                self.message_log("cancel_grid: Ended", log_level=logging.DEBUG)
        else:
            self.grid_remove = None

    @auto_save_state
    async def grid_update(self):
        _depo = self.depo_unused()
        self.message_log(f"Start update (place) grid orders, depo: {_depo}", color=Style.B_WHITE)
        await self.cancel_grid(cancel_all=False)
        while self.grid_remove or self.cancel_grid_hold:
            await asyncio.sleep(HEARTBEAT)

        if self.reverse:
            if self.cycle_buy:
                _reverse_target_amount = self.reverse_target_amount - self.sum_amount_first
            else:
                _reverse_target_amount = self.reverse_target_amount - self.sum_amount_second
        else:
            _reverse_target_amount = O_DEC
        if self.tp_part_amount_first:
            self.tp_part_free = False
            self.message_log(f"Partially filled TP order amount was utilised:"
                             f" first: {self.tp_part_amount_first}, second: {self.tp_part_amount_second}")
            self.tp_part_amount_first = self.tp_part_amount_second = O_DEC
        await self.place_grid(self.cycle_buy,
                              _depo,
                              _reverse_target_amount,
                              allow_grid_shift=False,
                              grid_update=True)

    def check_min_amount(self, amount=O_DEC, price=O_DEC, for_tp=True, by_market=False) -> bool:
        _price = price or self.avg_rate
        if not _price:
            return False
        _amount = amount
        tcm = self.get_trading_capability_manager()
        if self.cycle_buy:
            min_trade_amount = tcm.get_min_sell_amount(_price)
            if not _amount and not GRID_ONLY:
                _amount = self.sum_amount_first if for_tp else (self.deposit_second / _price)
        else:
            min_trade_amount = tcm.get_min_buy_amount(_price)
            if not _amount and not GRID_ONLY:
                if for_tp and self.sum_amount_first:
                    _tp = self.calc_profit_order(not self.cycle_buy, by_market=by_market, log_output=False)
                    if _tp['target'] * _tp['price'] < tcm.min_notional:
                        return False
                    _amount = _tp['amount']
                elif not for_tp:
                    _amount = self.deposit_first
        return self.round_truncate(_amount, base=True) >= min_trade_amount

    async def place_limit_order_check(
            self, buy: bool, amount: Decimal, price: Decimal, bulk_mode: bool, check=False
    ) -> int:
        """
        Before place limit order checking trade conditions and correct price
        """
        if self.command == 'stopped':
            return 0
        _price = price
        if check:
            order_book = self.get_buffered_order_book()
            if buy and order_book.bids:
                price = min(_price, order_book.bids[0].price)
            elif not buy and order_book.asks:
                price = max(_price, order_book.asks[0].price)

        waiting_order_id = await self.place_limit_order(buy, amount, price, bulk_mode=bulk_mode)
        if _price != price:
            self.message_log(f"For order {waiting_order_id} price was updated from {_price} to {price}",
                             log_level=logging.WARNING)
        return waiting_order_id

    ##############################################################
    # public data update methods
    ##############################################################
    async def on_new_ticker(self, ticker: Ticker) -> None:
        # print(f"on_new_ticker:{datetime.fromtimestamp(ticker.timestamp/1000)}: last_price: {ticker.last_price}")
        self.last_ticker_update = int(self.get_time())

        shift_time_elapsed = self.shift_grid_threshold and self.last_shift_time and (
                    self.get_time() - self.last_shift_time > SHIFT_GRID_DELAY)

        if shift_time_elapsed:
            price_above_threshold = self.cycle_buy and ticker.last_price >= self.shift_grid_threshold
            price_below_threshold = not self.cycle_buy and ticker.last_price <= self.shift_grid_threshold
        else:
            price_above_threshold = price_below_threshold = False

        if price_above_threshold or price_below_threshold:
            self.message_log('Shift grid', color=Style.B_WHITE)
            self.shift_grid_threshold = None
            self.start_after_shift = True
            if self.part_amount:
                self.message_log("Grid order was small partially filled, correct depo")
                _k, part_amount = self.part_amount.popitem()
                if self.cycle_buy:
                    part_amount_second = self.round_truncate(part_amount[1], base=False)
                    self.deposit_second += part_amount_second
                    if self.reverse:
                        self.initial_reverse_second += part_amount_second
                    else:
                        self.initial_second += part_amount_second
                    self.message_log(f"New second depo: {self.deposit_second}")
                else:
                    part_amount_first = self.round_truncate(part_amount[0], base=True)
                    self.deposit_first += part_amount_first
                    if self.reverse:
                        self.initial_reverse_first += part_amount_first
                    else:
                        self.initial_first += part_amount_first
                    self.message_log(f"New first depo: {self.deposit_first}")

            await self.cancel_grid(cancel_all=True)
            while self.grid_remove or self.cancel_grid_hold:
                await asyncio.sleep(HEARTBEAT)

            if not self.orders.exist_grids() and not self.orders.tp_order_id and not self.tp_wait_id:
                tasks_manage(self.tasks, self.start())

    def on_new_order_book(self, order_book: OrderBook) -> None:
        # print(f"on_new_order_book: max_bids: {order_book.bids[0].price}, min_asks: {order_book.asks[0].price}")
        pass

    ##############################################################
    # private update methods
    ##############################################################

    @auto_save_state
    async def on_balance_update_ex(self, balance: Dict) -> None:
        asset = balance['asset']
        delta = Decimal(balance['balance_delta'])
        restart = False
        delta = self.round_truncate(
            delta,
            bool(asset == self.f_currency),
            _rounding=ROUND_FLOOR if delta > 0 else ROUND_CEILING
        )
        self.message_log(f"Was {'depositing' if delta > 0 else 'transferring (withdrawing)'} {delta} {asset}",
                         color=Style.UNDERLINE, tlg=True)
        #
        self.debug_output()

        if self.started_balance_detail:
            (first, second, rate) = self.started_balance_detail
            if asset == self.f_currency:
                first += delta
            elif asset == self.s_currency:
                second += delta
            self.started_balance_detail = (max(first, O_DEC), max(second, O_DEC), rate)

        update_grid = False
        if self.cycle_buy:
            if asset == self.s_currency:
                restart = True
                if self.reverse:
                    if delta < 0 and abs(delta) > self.initial_reverse_second - self.deposit_second:
                        self.deposit_second = self.initial_reverse_second + delta
                    elif delta > 0:
                        deposit_add = self.round_truncate(delta / self.reverse_price, base=True)
                        profit = (self.reverse_target_amount - self.reverse_init_amount) / self.reverse_init_amount
                        self.deposit_first += deposit_add
                        self.initial_first += deposit_add
                        self.reverse_init_amount += deposit_add
                        self.deposit_second += delta
                        self.reverse_target_amount = self.round_truncate(
                            self.reverse_init_amount + profit * self.reverse_init_amount,
                            base=True,
                            _rounding=ROUND_CEILING
                            )
                        update_grid = True
                    self.initial_reverse_second += delta
                else:
                    if GRID_ONLY and START_ON_BUY and AMOUNT_FIRST:
                        self.message_log("Deposit is not updated for First asset level control mode")
                    else:
                        if delta < 0 and abs(delta) > self.initial_second - self.deposit_second:
                            self.deposit_second = self.initial_second + delta
                        elif delta > 0:
                            self.deposit_second += delta
                            update_grid = True
                    self.initial_second += delta
            elif asset == self.f_currency:
                if delta > 0 and not GRID_ONLY:
                    self.shift_grid_threshold = None
                    deposit_add = self.round_truncate(delta * self.avg_rate, base=False)
                    self.deposit_second += deposit_add
                    if self.reverse:
                        profit = (self.reverse_target_amount - self.reverse_init_amount) / self.reverse_init_amount
                        self.deposit_first += delta
                        self.initial_first += delta
                        self.initial_reverse_second += deposit_add
                        self.reverse_init_amount += delta
                        self.reverse_target_amount = self.round_truncate(
                            self.reverse_init_amount + profit * self.reverse_init_amount,
                            base=True,
                            _rounding=ROUND_CEILING
                        )
                    else:
                        self.initial_second += deposit_add

                    self.update_sum_amount(-delta, -deposit_add)
                    await self.place_profit_order()
                else:
                    if self.reverse:
                        self.initial_reverse_first += delta
                    else:
                        self.initial_first += delta
        else:
            if asset == self.f_currency:
                restart = True
                if self.reverse:
                    if delta < 0 and abs(delta) > self.initial_reverse_first - self.deposit_first:
                        self.deposit_first = self.initial_reverse_first + delta
                    elif delta > 0:
                        deposit_add = self.round_truncate(delta * self.reverse_price, base=False)
                        profit = (self.reverse_target_amount - self.reverse_init_amount) / self.reverse_init_amount
                        self.deposit_second += deposit_add
                        self.initial_second += deposit_add
                        self.reverse_init_amount += deposit_add
                        self.deposit_first += delta
                        self.reverse_target_amount = self.round_truncate(
                            self.reverse_init_amount + profit * self.reverse_init_amount,
                            base=False,
                            _rounding=ROUND_CEILING
                        )
                        update_grid = True
                    self.initial_reverse_first += delta
                else:
                    if delta < 0 and abs(delta) > self.initial_first - self.deposit_first:
                        self.deposit_first = self.initial_first + delta
                    elif delta > 0:
                        self.deposit_first += delta
                        update_grid = True
                    self.initial_first += delta
            elif asset == self.s_currency:
                if delta > 0 and not GRID_ONLY:
                    self.shift_grid_threshold = None
                    deposit_add = self.round_truncate(delta / self.avg_rate, base=True)
                    self.deposit_first += deposit_add
                    if self.reverse:
                        profit = (self.reverse_target_amount - self.reverse_init_amount) / self.reverse_init_amount
                        self.deposit_second += delta
                        self.initial_second += delta
                        self.initial_reverse_first += deposit_add
                        self.reverse_init_amount += delta
                        self.reverse_target_amount = self.round_truncate(
                            self.reverse_init_amount + profit * self.reverse_init_amount,
                            base=False,
                            _rounding=ROUND_CEILING
                            )
                    else:
                        self.initial_first += deposit_add

                    self.update_sum_amount(-deposit_add, -delta)
                    await self.place_profit_order()
                else:
                    if self.reverse:
                        self.initial_reverse_second += delta
                    else:
                        self.initial_second += delta

        self.debug_output()

        if update_grid and not GRID_ONLY:
            await self.update_grid()
        elif restart and GRID_ONLY and USE_ALL_FUND:
            if self.orders.exist_grids():
                await self.cancel_grid()
                while self.grid_remove or self.cancel_grid_hold:
                    await asyncio.sleep(HEARTBEAT)

            await self.start()

    async def on_new_funds(self, funds: Dict[str, FundsEntry]) -> None:
        ff = funds.get(self.f_currency, O_DEC)
        fs = funds.get(self.s_currency, O_DEC)
        if self.wait_refunding_for_start:
            if self.cycle_buy:
                tf = fs.total_for_currency if fs else O_DEC
                go_trade = tf >= (self.initial_reverse_second if self.reverse else self.initial_second)
            else:
                tf = ff.total_for_currency if ff else O_DEC
                go_trade = tf >= (self.initial_reverse_first if self.reverse else self.initial_first)
            if go_trade:
                self.wait_refunding_for_start = False
                self.message_log("Started after receipt of funds")
                await self.start()
                return
        if self.tp_order_hold:
            if self.tp_order_hold['buy_side']:
                available_fund = fs.available if fs else O_DEC
            else:
                available_fund = ff.available if ff else O_DEC
            if available_fund >= self.tp_order_hold['amount']:
                await self.place_profit_order(by_market=self.tp_order_hold['by_market'])
                return
        if self.grid_hold:
            if self.grid_hold['buy_side']:
                available_fund = fs.available if fs else O_DEC
            else:
                available_fund = ff.available if ff else O_DEC
            if available_fund >= self.grid_hold['depo']:
                await self.place_grid(self.grid_hold['buy_side'],
                                      self.grid_hold['depo'],
                                      self.grid_hold['reverse_target_amount'],
                                      self.grid_hold['allow_grid_shift'],
                                      self.grid_hold['additional_grid'],
                                      self.grid_hold['grid_update'])

    @auto_save_state
    async def on_order_update_ex(self, update: OrderUpdate) -> None:
        # self.message_log(f"Order {update.order_id}: {update.status}", log_level=logging.DEBUG)
        if update.status in ['ADAPTED',
                             'NO_CHANGE',
                             'REAPPEARED',
                             'DISAPPEARED',
                             'CANCELED',
                             'OTHER_CHANGE']:
            return
        #
        self.message_log(f"Order {update.order_id}: {update.status}", color=Style.B_WHITE)
        result_trades = update.resulting_trades
        amount_first = amount_second = O_DEC
        by_market = False
        if update.status == 'PARTIALLY_FILLED':
            # Get last trade row
            if result_trades:
                i = result_trades[-1]
                amount_first = i.amount
                amount_second = i.amount * i.price
                by_market = not bool(i.is_maker)
                self.message_log(f"trade id={i.id}, first: {any2str(i.amount)}, price: {any2str(i.price)},"
                                 f" by_market: {by_market}", log_level=logging.DEBUG)
            else:
                self.message_log(f"No records for {update.order_id}", log_level=logging.WARNING)
        else:
            for i in result_trades:
                # Calculate sum trade amount for both currency
                amount_first += i.amount
                amount_second += i.amount * i.price
                by_market = by_market or not bool(i.is_maker)
                self.message_log(f"trade id={i.id}, first: {any2str(i.amount)}, price: {any2str(i.price)},"
                                 f" by_market: {by_market}", log_level=logging.DEBUG)
        self.avg_rate = amount_second / amount_first
        self.message_log(f"Executed amount: First: {any2str(amount_first)}, Second: {any2str(amount_second)},"
                         f" price: {any2str(self.avg_rate)}")
        if update.status in ('FILLED', 'ADAPTED_AND_FILLED'):
            if self.orders.exist_grid(update.order_id):
                self.orders.remove(update.order_id)
                if not GRID_ONLY:
                    self.shift_grid_threshold = None
                self.ts_grid_update = self.get_time()
                if self.orders_save:
                    self.orders_save.remove(update.order_id)
                    if not self.orders_save:
                        self.restore_orders = False
                await self.grid_handler(
                    _amount_first=amount_first,
                    _amount_second=amount_second,
                    by_market=by_market,
                    order_id=update.order_id
                )
            elif self.orders.tp_order_id == update.order_id:
                # Filled take profit order, restart
                self.orders.remove(update.order_id)
                self.cancel_order_id = None
                self.tp_was_filled = (amount_first, amount_second, by_market)
                if self.reverse_hold:
                    self.cancel_reverse_hold()
                if self.tp_part_amount_first:
                    self.update_sum_amount(- self.tp_part_amount_first, - self.tp_part_amount_second)
                    self.tp_part_free = False
                    self.tp_part_amount_first = self.tp_part_amount_second = O_DEC
                # print(f"on_order_update.was_filled_tp: {self.tp_was_filled}")
                if self.tp_hold:
                    # After place but before execute TP was filled some grid
                    self.tp_hold = False
                    await self.after_filled_tp(one_else_grid=True)
                elif self.tp_cancel_from_grid_handler:
                    self.tp_cancel_from_grid_handler = False
                    await self.grid_handler(O_DEC, O_DEC, by_market=by_market, calc=False)
                else:
                    self.restore_orders = False
                    self.grid_remove = None
                    await self.cancel_grid(cancel_all=True)
                    while self.grid_remove or self.cancel_grid_hold:
                        await asyncio.sleep(HEARTBEAT)
                    await self.after_filled_tp(one_else_grid=False)
            else:
                self.message_log(f"Wild order, do not know it: {update.order_id}", tlg=True)
        elif update.status == 'PARTIALLY_FILLED':
            if self.orders.exist_grid(update.order_id):
                self.message_log("Grid order partially filled", color=Style.B_WHITE)
                self.ts_grid_update = self.get_time()
                amount_first_fee, amount_second_fee = self.fee_for_grid(
                    amount_first, amount_second, by_market, print_info=False
                )
                # Adjusting amount for saved order, if exists
                if _order := self.orders_save.get_by_id(update.order_id):
                    self.orders_save.remove(update.order_id)
                    delta = self.round_truncate(amount_first, base=True, _rounding=ROUND_CEILING)
                    _order.received_amount += delta
                    _order.remaining_amount -= delta
                    self.orders_save.update(_order)

                part_amount_first, part_amount_second = self.part_amount.pop(update.order_id, (O_DEC, O_DEC))
                part_amount_first -= amount_first_fee
                part_amount_second -= amount_second_fee
                self.part_amount[update.order_id] = (part_amount_first, part_amount_second)
                self.message_log(f"Part_amount_first: {part_amount_first},"
                                 f" Part_amount_second: {part_amount_second}", log_level=logging.DEBUG)
                # Get min trade amount
                if self.check_min_amount(amount=self.sum_amount_first + amount_first_fee, by_market=by_market):
                    self.shift_grid_threshold = None
                    await self.grid_handler(
                        _amount_first=amount_first,
                        _amount_second=amount_second,
                        by_market=by_market
                    )
                else:
                    self.update_sum_amount(amount_first_fee, amount_second_fee, mode='update')
                    self.last_shift_time = self.get_time() + 2 * SHIFT_GRID_DELAY
                    self.message_log(
                        "Partially trade too small, It will be taken into account later",
                        color=Style.B_WHITE
                    )
            elif self.orders.tp_order_id == update.order_id:
                self.message_log("Take profit partially filled", color=Style.B_WHITE)
                amount_first_fee, amount_second_fee = self.fee_for_tp(amount_first, amount_second, by_market=by_market)
                # Calculate profit for filled part TP
                _profit_first = _profit_second = O_DEC
                if self.cycle_buy:
                    _, target_fee = self.fee_for_tp(O_DEC, self.tp_target, log_output=False)
                    _profit_second = (target_fee - self.tp_amount) * amount_second_fee / target_fee
                    self.part_profit_second += _profit_second
                    self.message_log(f"Part profit second: {any2str(_profit_second)},"
                                     f" sum={any2str(self.part_profit_second)}",
                                     log_level=logging.DEBUG)
                else:
                    target_fee, _ = self.fee_for_tp(self.tp_target, O_DEC, log_output=False)
                    _profit_first = (target_fee - self.tp_amount) * amount_first_fee / target_fee
                    self.part_profit_first += _profit_first
                    self.message_log(f"Part profit first: {any2str(_profit_first)},"
                                     f" sum={any2str(self.part_profit_first)}",
                                     log_level=logging.DEBUG)
                first_fee_profit = self.round_truncate(amount_first_fee - _profit_first, base=True)
                second_fee_profit = self.round_truncate(amount_second_fee - _profit_second, base=False)
                self.tp_part_amount_first += first_fee_profit
                self.tp_part_amount_second += second_fee_profit
                self.tp_part_free = True
                self.update_sum_amount(first_fee_profit, second_fee_profit)
                if self.reverse_hold:
                    self.start_reverse_time = self.get_time()
                    if await self.convert_tp(self.tp_part_amount_first,
                                             self.tp_part_amount_second,
                                             _update_sum_amount=False,
                                             replace_tp=False):
                        self.tp_part_free = False
                        self.cancel_reverse_hold()
                        self.message_log("Part filled TP was converted to grid")
            else:
                self.message_log(f"Wild order, do not know it: {update.order_id}", tlg=True)

    def cancel_reverse_hold(self):
        self.reverse_hold = False
        self.cycle_time_reverse = None
        self.reverse_target_amount = O_DEC
        self.reverse_init_amount = O_DEC
        self.initial_reverse_first = self.initial_reverse_second = O_DEC
        self.message_log("Cancel hold reverse cycle", color=Style.B_WHITE)

    def order_init_exist(self, client_order_id: int):
        return bool(self.orders_init.exist(client_order_id) or client_order_id == self.tp_wait_id)

    @auto_save_state
    async def on_place_order_success(self, client_order_id: int, order_id: int) -> None:
        # print(f"on_place_order_success.client_order_id: {client_order_id}")
        if self.orders_init.exist(client_order_id):
            self.orders_init.remove(client_order_id)
            if self.orders.p_filled(order_id):
                self.shift_grid_threshold = None
            self.ts_grid_update = self.get_time()
            self.orders.sort(self.cycle_buy)
            if not self.orders_init:
                self.last_shift_time = self.get_time()
                if self.cancel_grid_hold:
                    self.message_log('Continue remove grid orders', color=Style.B_WHITE)
                    self.cancel_grid_hold = False
                    await self.cancel_grid()
                elif GRID_ONLY or not self.shift_grid_threshold:
                    await self.place_grid_part()

                if GRID_ONLY and USE_ALL_FUND:
                    self.grid_only_restart = self.get_time() + GRID_ONLY_DELAY
                if not self.orders_init and not self.orders_hold:
                    if GRID_ONLY and AMOUNT_FIRST:
                        self.grid_only_restart = 0
                    self.message_log('All grid orders have been successfully placed', color=Style.B_WHITE)
        elif client_order_id == self.tp_wait_id:
            self.tp_wait_id = None
            self.orders.tp_order_id = order_id
            if self.tp_hold or self.tp_cancel or self.tp_cancel_from_grid_handler:
                self.cancel_order_id = order_id
                await self.cancel_order(order_id)
            elif self.place_grid_part_after_tp:
                await self.place_grid_part()
        else:
            self.message_log(f"Did not have waiting order {client_order_id}", logging.ERROR)

    @auto_save_state
    async def on_place_order_error(self, client_order_id: int, error: str) -> None:
        self.message_log(f"On place order {client_order_id} error: {error}", logging.ERROR, tlg=True)
        if self.orders_init.exist(client_order_id):
            _order = self.orders_init.get_by_id(client_order_id)
            self.orders_init.remove(client_order_id)
            self.orders_hold.update(_order)
            self.orders_hold.sort(self.cycle_buy)
            self.place_grid_part_after_tp = False
            if self.order_q_limit > GRID_MAX_COUNT:
                self.order_q_limit -= 1
                self.message_log(
                    f'The limit for placed grid orders has been changed to: {self.order_q_limit}',
                    log_level=logging.WARNING
                )
            if self.cancel_grid_hold:
                self.message_log('Continue remove grid orders', color=Style.B_WHITE)
                self.cancel_grid_hold = False
                await self.cancel_grid()
        elif client_order_id == self.tp_wait_id:
            self.tp_wait_id = None
            await self.place_profit_order(after_error=True)

        if 'FAILED_PRECONDITION' in error and 'PERCENT_PRICE_BY_SIDE' not in error:
            self.command = 'stopped'

    @auto_save_state
    async def on_cancel_order_success(self, order_id: int, cancel_all=False) -> None:
        if order_id == self.cancel_grid_order_id:
            self.ts_grid_update = self.get_time()
            self.cancel_grid_order_id = None
            self.message_log(f"Processing updated grid order {order_id}", log_level=logging.INFO)
            self.orders.remove(order_id)
        elif self.orders.exist_grid(order_id):
            self.orders.remove(order_id)
            self.message_log(f"Processing canceled grid order {order_id}", log_level=logging.INFO)
            self.ts_grid_update = self.get_time()
            self.part_amount.pop(order_id, None)
            if self.restore_orders:
                if _order := self.orders_save.get_by_id(order_id):
                    self.orders_save.remove(order_id)
                    if self.check_min_amount(amount=_order.remaining_amount, price=_order.price):
                        self.orders_hold.update(_order)
                    elif _order_saved := self.orders_save.get_last():
                        _order_saved.amount += _order.remaining_amount
                        _order_saved.remaining_amount += _order.remaining_amount
                        self.orders_save.update(_order_saved.id)
                        self.message_log(f"Small restored amount {_order.remaining_amount} was added"
                                         f" to last saved order {_order_saved.id}", tlg=True)
                    elif _order_hold := self.orders_hold.get_last():
                        _order_hold.amount += _order.remaining_amount
                        _order_hold.remaining_amount += _order.remaining_amount
                        self.orders_hold.update(_order_hold)
                        self.message_log(f"Small restored amount {_order.remaining_amount} was added"
                                         f" to last held order {_order_hold.id}", tlg=True)
                    else:
                        self.message_log("Too small restore for trade and not saved or held grid for update", tlg=True)
                if not self.orders_save:
                    self.restore_orders = False
                    self.orders_hold.sort(self.cycle_buy)
                    self.grid_remove = None
                    await self.place_profit_order()
            elif self.grid_remove:
                await self.cancel_grid(cancel_all=cancel_all)
        elif order_id in (self.cancel_order_id, self.orders.tp_order_id):
            self.message_log(f"Processing canceled TP order {order_id}")
            self.cancel_order_id = None
            self.orders.remove(order_id)
            if self.tp_part_amount_first:
                self.message_log(f"Partially filled TP order {order_id} was canceled")
                if self.tp_part_free:
                    await self.convert_tp(
                        self.tp_part_amount_first,
                        self.tp_part_amount_second,
                        _update_sum_amount=False
                    )
                    self.tp_part_free = False
                self.tp_part_amount_first = self.tp_part_amount_second = O_DEC
            # Save part profit
            self.profit_first += self.round_truncate(self.part_profit_first, base=True)
            self.profit_second += self.round_truncate(self.part_profit_second, base=False)
            self.part_profit_first = self.part_profit_second = O_DEC
            if self.tp_hold:
                self.tp_hold = False
                await self.place_profit_order()
                return
            if self.tp_cancel_from_grid_handler:
                self.tp_cancel_from_grid_handler = False
                await self.grid_handler(O_DEC, O_DEC, calc=False)
                return
            if self.tp_cancel:
                # Restart
                self.tp_cancel = False
                await self.start()

    async def on_cancel_order_error_string(self, order_id: int, error: str) -> None:
        if self.cancel_order_id == order_id:
            self.cancel_order_id = None
        self.message_log(f"On cancel order {order_id} {error}", logging.ERROR)
        if self.orders.exist_grid(order_id) and self.grid_remove:
            await asyncio.sleep(np.random.default_rng().integers(HEARTBEAT, HEARTBEAT * 10))  # NOSONAR S6709
            await self.cancel_grid()

    def restore_state_before_backtesting_ex(self):
        self.sum_profit_first = self.sum_profit_second = Decimal()

        if self.reverse:
            if self.cycle_buy:
                free_f = self.initial_reverse_first = Decimal()
                free_s = self.initial_reverse_second = self.deposit_second
            else:
                free_f = self.initial_reverse_first = self.deposit_first
                free_s = self.initial_reverse_second = Decimal()
        else:
            if self.cycle_buy:
                free_f = self.initial_first = Decimal()
                free_s = self.initial_second = self.deposit_second
            else:
                free_f = self.initial_first = self.deposit_first
                free_s = self.initial_second = Decimal()

        self.account.funds.base = {'asset': self.base_asset, 'free': free_f, 'locked': Decimal()}
        self.account.funds.quote = {'asset': self.quote_asset, 'free': free_s, 'locked': Decimal()}

        self.account.restore_state(
            self.symbol,
            self.start_time_ms,
            self.orders.get_list(),
            sum_amount=(self.cycle_buy, self.sum_amount_first, self.sum_amount_second)
        )

    def reset_vars_ex(self):
        self.__init__(call_super=False)
