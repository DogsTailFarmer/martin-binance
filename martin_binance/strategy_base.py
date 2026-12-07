"""
martin-binance base class and methods definitions
"""
__author__ = "Jerry Fedorenko"
__copyright__ = "Copyright © 2021-2025 Jerry Fedorenko aka VM"
__license__ = "MIT"
__version__ = "3.2.7"
__maintainer__ = "Jerry Fedorenko"
__contact__ = "https://github.com/DogsTailFarmer"

import asyncio
import aiofiles
import aiosqlite
import logging
import os
import random
import time
import traceback
from abc import ABCMeta, abstractmethod
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from shutil import rmtree, copy, make_archive
from typing import Optional
from collections import deque

import orjson
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from colorama import init as color_init
from tqdm import tqdm

from exchanges_wrapper import martin as mr, Status, GRPCError

from martin_binance import LAST_STATE_PATH, BACKTEST_PATH, HEARTBEAT, KLINES_INIT, ORDER_TIMEOUT
from martin_binance.backtest.exchange_simulator import Account as backTestAccount
from martin_binance.backtest.optimizer import OPTIMIZER, PARAMS_FLOAT
from martin_binance.client import Trade
from martin_binance.lib import (
    Candle, TradingCapabilityManager, Ticker, FundsEntry, OrderBook, Style, any2str, PrivateTrade, Order,
    Orders, convert_from_minute, OrderUpdate, Klines, tasks_manage, tasks_cancel,
    parse_bytes_response
)
from martin_binance.params import *  # NOSONAR python:S2208
from martin_binance.telegram_proxy.tlg_client import TlgClient

if MODE == 'S':
    logger = logging.getLogger('logger_S')
else:
    logger = logging.getLogger(f'logger.{__name__}')

color_init()

RATE_LIMITER = HEARTBEAT * (60 if GRID_ONLY else 10)
KLINES_LIM = 100  # Number of candles must be <= 1000
CANCEL_ALL_ORDERS = True  # Ask about cancel all active orders before start strategy and par.LOAD_LAST_STATE = 0
TRADES_LIST_LIMIT = 500
WRITE_INTERVAL = 60  # Disk write interval in seconds
TRY_LIMIT = 10
PYARROW_BATCH_BUFFER_SIZE = 20480  # Rows
ORDER_BOOK_PRKT = "order_book.parquet"
TICKER_PRKT = "ticker.parquet"
MS_ORDER_ID = 'ms.order_id'
MS_ORDERS = 'ms.orders'
O_DEC = Decimal()
SAVE_TRADE_QUEUE = asyncio.Queue()

TLG_CHAT_ID = TELEGRAM_CONFIG['chat_id']
TLG_DELAY = TELEGRAM_CONFIG['heartbeat']
for bot in TELEGRAM_CONFIG['Bots']:
    if ID_EXCHANGE in bot['id_exchange']:
        TLG_TOKEN = bot['token']
        break


async def refresh_t_asset(connection_db, key, value, used):
    await connection_db.execute(
        'DELETE FROM t_asset\
         WHERE id_exchange=:id_exchange\
         AND currency=:currency\
         AND use=:use',
        {'id_exchange': ID_EXCHANGE, 'currency': key, 'use': used}
    )
    await connection_db.execute(
        'INSERT into t_asset values(?, ?, ?, ?, ?)',
        (ID_EXCHANGE, key, float(value), used, int(time.time()))
    )


class StrategyBase(metaclass=ABCMeta):
    def __init__(self):
        self.session = None
        self.client = None
        self.exchange = str()
        self.symbol = str()
        self.stub = mr.MartinStub
        self.client_id = int()
        self.info_symbol = {}
        self.base_asset = str()
        self.quote_asset = str()
        self.ticker = {}
        self.funds = {}
        self.order_book = {}
        self.order_id = int(datetime.now().strftime("%f%S%M"))
        self.trades = []  # List of trades associated with strategy (limit = TRADES_LIST_LIMIT)
        self.orders = Orders()  # + Strategy grid orders pool
        self.tcm = None  # TradingCapabilityManager
        self.last_state: bool = False
        self.rate_limiter = RATE_LIMITER
        self.start_time_ms = int(time.time() * 1000)
        self.send_request = None
        self.for_request = None
        self.wss_fire_up = False
        self.backtest = {}
        self.delay_ordering_s = 0.5
        self.bulk_orders_cancel = {}
        self.session_root = None
        self.state_file = None
        self.operational_status = False
        self.tasks = set()
        #
        self.time_operational = {'ts': 0.0, 'diff': 0.0, 'new': 0.0}  # - See get_time()
        self.account = None
        self.get_buffered_funds_last_time = self.get_time()
        self.status_time: Optional[int] = None  # + Last time sending status message
        self.tlg_header = ''  # - Header for Telegram message
        self.tlg_client = None
        self.start_collect: Optional[bool | int] = None
        self.s_mode_break = None
        self.backtest_process = None
        # Init in reset_backtest_vars()
        self.s_ticker = None
        self.s_order_book = None
        self.klines = None
        self.candles = None
        self.grid_buy = None
        self.grid_sell = None
        #
        if MODE in ('TC', 'S'):
            self.reset_backtest_vars()
        #
        self.cycle_time: datetime = datetime.now(timezone.utc).replace(tzinfo=None)  # + Cycle start time
        self.command: Optional[str] = None  # + External input command from Telegram
        self.connection_db = None  # - Connection to .db
        self._save_pending = False  # Deferred backup readiness flag

    def __call__(self):
        return self

    def reset_backtest_vars(self):
        self.s_ticker: dict[str, pq.ParquetWriter | list] = {'pylist': []}
        self.s_order_book: dict[str, pq.ParquetWriter | list] = {'pylist': []}
        self.klines = {}  # KLines snapshot
        self.candles = {}
        for i in KLINES_INIT:
            self.candles.update({f"pylist_{i.value}": []})
        self.grid_buy = {}
        self.grid_sell = {}

    def reset_vars(self):
        self.account = None
        self.ticker = {}
        self.funds = {}
        self.order_book = {}
        self.order_id = int(datetime.now().strftime("%f%S%M"))
        self.trades = []  # List of trades associated with strategy (limit = TRADES_LIST_LIMIT)
        self.orders.clear()  # Grid orders associated with strategy
        self.get_buffered_funds_last_time = self.get_time()
        self.rate_limiter = RATE_LIMITER
        self.start_time_ms = int(time.time() * 1000)
        self.backtest = {}
        self.bulk_orders_cancel = {}
        self.time_operational = {'ts': 0.0, 'diff': 0.0, 'new': 0.0}

    def update_vars(self, _session):
        self.client = _session.client
        self.stub = _session.stub
        self.client_id = _session.client.client_id if _session.client else None
        self.exchange = _session.client.exchange if _session.client else None
        self.send_request = _session.send_request
        self.for_request = _session.for_request

    def get_trading_capability_manager(self) -> TradingCapabilityManager:
        return self.tcm

    def get_first_currency(self) -> str:
        return self.info_symbol.get('baseAsset')

    def get_second_currency(self) -> str:
        return self.info_symbol.get('quoteAsset')

    def get_buffered_ticker(self) -> Ticker:
        return Ticker(self.ticker)

    def get_buffered_funds(self) -> dict[str, FundsEntry]:
        if self.get_time() - self.get_buffered_funds_last_time > self.rate_limiter:
            tasks_manage(self.tasks, self.buffered_funds(print_info=False))
            self.get_buffered_funds_last_time = self.get_time()
        return {self.base_asset: FundsEntry(self.funds[self.base_asset]),
                self.quote_asset: FundsEntry(self.funds[self.quote_asset])}

    def get_buffered_order_book(self) -> OrderBook:
        return OrderBook(self.order_book, _tcm=self.tcm)

    def get_buffered_completed_trades(self) -> list[PrivateTrade]:
        return self.trades

    @staticmethod
    def get_buffered_recent_candles(
            candle_size_in_minutes: int | str,
            number_of_candles: int = 50,
            include_current_building_candle: bool = False
    ) -> list[Candle]:
        if isinstance(candle_size_in_minutes, int):
            size = convert_from_minute(candle_size_in_minutes)
        else:
            size = candle_size_in_minutes

        kline = Klines.get_kline(size)

        if not kline:
            return []

        if include_current_building_candle:
            return kline[-number_of_candles:] if len(kline) > number_of_candles else kline

        available_closed_candles = kline[:-1]
        if len(available_closed_candles) > number_of_candles:
            return available_closed_candles[-number_of_candles:]
        return available_closed_candles

    def get_time(self) -> float:
        to = self.time_operational
        current_time = time.time()

        if not to['new']:
            return current_time

        t_diff = to['diff']
        diff = current_time - t_diff if t_diff else 0.0
        last = max(to['new'], to['ts'] + diff)
        to['diff'] = current_time
        to['ts'] = last
        return last

    async def transfer_to(self, symbol: str, amount: str, email=None):  # NOSONAR S7503
        if MODE in ('T', 'TC'):
            if email:
                await self.transfer2sub(email, symbol, amount)
            else:
                await self.transfer2master(symbol, amount)

    async def place_limit_order(self, buy: bool, amount: Decimal, price: Decimal, bulk_mode: bool) -> int:
        self.order_id += 1
        self.message_log(f"Send order id:{self.order_id} for {'BUY' if buy else 'SELL'}"
                         f" {any2str(amount)} by {any2str(price)} = {any2str(amount * price)}",
                         color=Style.B_YELLOW)
        if bulk_mode:
            tasks_manage(self.tasks, self.create_limit_order(self.order_id, buy, any2str(amount), any2str(price)))
        else:
            await self.create_limit_order(self.order_id, buy, any2str(amount), any2str(price))
        return self.order_id

    def message_log(self, msg: str, log_level=logging.INFO, tlg=False, color=Style.WHITE, tlg_inline=False) -> None:
        if LOGGING:
            if tlg and color == Style.WHITE:
                color = Style.B_WHITE
            if log_level >= logging.ERROR:
                tlg = True
                color = Style.B_RED
            color_msg = color + msg + Style.RESET if color else msg
            if log_level >= LOG_LEVEL:
                if MODE in ('T', 'TC'):
                    print(f"{datetime.now().strftime('%d/%m %H:%M:%S')} {color_msg}")
                else:
                    tqdm.write(f"{datetime.fromtimestamp(self.get_time()).strftime('%H:%M:%S.%f')[:-3]} {color_msg}")
            if MODE in ('T', 'TC'):
                logger.log(log_level, msg)
                self.status_time = self.get_time()
                if tlg and self.tlg_client:
                    tasks_manage(
                        self.tasks,
                        self.tlg_client.post_message(msg, inline_buttons=tlg_inline and TLG_INLINE)
                    )
        elif log_level >= logging.ERROR:
            logger.log(log_level, msg)

    def trade_not_exist(self, _order_id: int, _trade_id: int) -> bool:
        return all(
            trade.order_id != _order_id or trade.id != _trade_id for trade in self.trades
        )

    def order_trades_sum(self, _order_id: int) -> Decimal:
        saved_filled_quantity = Decimal()
        for _trade in self.trades:
            if _trade.order_id == _order_id:
                saved_filled_quantity += _trade.amount
        return saved_filled_quantity

    def remove_from_trades_lists(self, _order_id) -> None:
        self.trades[:] = [i for i in self.trades if i.order_id != _order_id]

    async def backtest_control(self):
        """
        Managing backtest and optimization cycles
        """
        while self.start_collect is None:
            await asyncio.sleep(HEARTBEAT)
        delay = HEARTBEAT * 30  # 1 min
        ts = time.time()
        restart = False
        _prm_best = {}
        prm_best = {}
        _res = None
        while True:
            await asyncio.sleep(delay)
            try:
                if self.operational_status and self.start_collect and time.time() - ts > SAVE_PERIOD:
                    self.start_collect = False
                    self.session_data_handler()
                    self.reset_backtest_vars()
                    if SELF_OPTIMIZATION and self.command != 'stopped':
                        _ts = datetime.now(timezone.utc).replace(tzinfo=None)
                        storage_name = self.session_root / "_study.db"
                        try:
                            self.backtest_process = await asyncio.create_subprocess_exec(
                                OPTIMIZER,
                                f"{ID_EXCHANGE}_{self.symbol}",
                                self.session_root / Path(PARAMS).name,
                                str(N_TRIALS),
                                f"sqlite:///{storage_name}",
                                orjson.dumps(prm_best or _prm_best),
                                f"{ID_EXCHANGE}_{SYMBOL}_S.log",
                                stdout=asyncio.subprocess.PIPE
                            )
                            stdout, _ = await self.backtest_process.communicate()
                        except Exception as ex:
                            self.message_log(f"Backtest process: {ex}", log_level=logging.ERROR)
                        else:
                            _res = stdout.splitlines()
                        if _res:
                            try:
                                # noinspection PyTypeChecker
                                prm_best = orjson.loads(_res[0])
                            except orjson.JSONDecodeError:
                                self.message_log(f"Backtest control: response {_res}", log_level=logging.ERROR)
                        #
                        self.backtest_process = None
                        storage_name.replace(storage_name.with_name('study.db'))
                        if prm_best:
                            if '_value' in prm_best:
                                _prm_best = dict(prm_best)
                                self.message_log(
                                    f"Updating parameters from backtest,"
                                    f" predicted value {prm_best.pop('_value')} -> {prm_best.pop('new_value')}",
                                    color=Style.B_WHITE,
                                    tlg=LOG_LEVEL == logging.DEBUG
                                )
                                for key, value in prm_best.items():
                                    self.message_log(f"{key}: {globals().get(key)} -> {value}")
                                    if isinstance(value, int) or key in PARAMS_FLOAT:
                                        globals()[key] = value
                                    else:
                                        globals()[key] = Decimal(f"{value}")
                            else:
                                continue
                        # noinspection PyTypeChecker
                        l_m = str(
                            datetime.now(timezone.utc).replace(tzinfo=None) - _ts + timedelta(seconds=SAVE_PERIOD)
                        ).rsplit('.')[0]
                        self.message_log(
                            f"Strategy parameters are optimal now. Optimization cycle duration {l_m}",
                            color=Style.B_WHITE,
                            tlg=LOG_LEVEL == logging.DEBUG
                        )
                        restart = True
                    else:
                        break

                if restart and self.stable_state_backtest():
                    restart = False
                    # Refresh klines init
                    try:
                        for i in KLINES_INIT:
                            res = await self.send_request(
                                self.stub.fetch_klines, mr.FetchKlinesRequest,
                                symbol=self.symbol,
                                interval=i.value,
                                limit=KLINES_LIM
                            )
                            self.klines[i.value] = parse_bytes_response(res)
                    except Exception as ex:
                        restart = True
                        self.message_log(f"FetchKlines: {ex}", log_level=logging.WARNING)
                        continue

                    self.parquet_declare(Path(self.session_root, "raw"))
                    # Save current strategy state for backtesting
                    self.save_strategy_state(self.state_file)                    #
                    self.start_collect = True
                    ts = time.time()
                    self.message_log("Start data collect", tlg=LOG_LEVEL == logging.DEBUG)
            except (asyncio.CancelledError, KeyboardInterrupt):
                break
            except Exception as err:
                self.message_log(f"Backtest control: {err}", log_level=logging.ERROR)
                self.message_log(f"Exception traceback: {traceback.format_exc()}", log_level=logging.DEBUG)
                break
        self.message_log("Backtest data collect and optimize session ended", log_level=logging.WARNING, tlg=True)

    def session_data_handler(self):
        """
        Save raw data for back testing and session snapshot for compare.
        """
        # Finalize ticker file
        if _ticker := self.s_ticker['pylist']:
            # noinspection PyArgumentList
            self.s_ticker['writer'].write_batch(
                pa.RecordBatch.from_pylist(mapping=_ticker)
            )
            self.s_ticker['pylist'].clear()
        self.s_ticker['writer'].close()

        # Finalize order_book file
        if _order_book := self.s_order_book['pylist']:
            # noinspection PyArgumentList
            self.s_order_book['writer'].write_batch(
                pa.RecordBatch.from_pylist(mapping=_order_book)
            )
            self.s_order_book['pylist'].clear()
        self.s_order_book['writer'].close()

        # Save klines snapshot
        if _klines := self.klines:
            Path(self.session_root, "raw/klines.json").write_bytes(orjson.dumps(_klines))

        # Finalize candles files
        for i in KLINES_INIT:
            if _candles := self.candles[f"pylist_{i.value}"]:
                # noinspection PyArgumentList
                self.candles[f"writer_{i.value}"].write_batch(
                    pa.RecordBatch.from_pylist(mapping=_candles)
                )
                self.candles[f"pylist_{i.value}"].clear()
            self.candles[f"writer_{i.value}"].close()

        if SAVE_DS:
            session_data = self.session_root / "snapshot"
            session_data.mkdir(parents=True, exist_ok=True)
            if self.grid_sell:
                df_grid_sell = pd.DataFrame.from_dict(self.grid_sell, orient='index')
                df_grid_sell.index = pd.to_datetime(df_grid_sell.index, unit='ms')
                df_grid_sell.to_pickle(session_data / "sell.pkl")
            if self.grid_buy:
                df_grid_buy = pd.DataFrame.from_dict(self.grid_buy, orient='index')
                df_grid_buy.index = pd.to_datetime(df_grid_buy.index, unit='ms')
                df_grid_buy.to_pickle(session_data / "buy.pkl")

        make_archive(str(self.session_root / "raw_bak"), 'zip', self.session_root, 'raw')
        self.message_log(f"Stream data for backtesting saved to {self.session_root}")

    def parquet_declare(self, raw_path):
        """
        pyarrow and parquet declare
        """
        schema = pa.schema([("key", pa.int64()), ("row", pa.binary())])
        self.s_ticker['writer'] = pq.ParquetWriter(Path(raw_path, TICKER_PRKT), schema=schema)
        self.s_order_book['writer'] = pq.ParquetWriter(Path(raw_path, ORDER_BOOK_PRKT), schema=schema)
        for i in KLINES_INIT:
            self.candles[f"writer_{i.value}"] = pq.ParquetWriter(Path(
                raw_path, f"candles_{i.value}.parquet"), schema=schema
            )

    async def back_test_handler(self):
        # Test result handler
        s_profit = SESSION_RESULT['profit'] = f"{self.get_sum_profit()}"
        s_free = SESSION_RESULT['free'] = f"{self.get_free_assets(mode='free', backtest=True)[2]}"
        if LOGGING:
            print(f"Session profit: {s_profit}, free: {s_free}, total: {float(s_profit) + float(s_free)}")
            test_time = datetime.now(timezone.utc).replace(tzinfo=None) - self.cycle_time
            original_time = (self.backtest['ticker_index_last'] - self.backtest['ticker_index_first']) / 1000
            original_time = timedelta(seconds=original_time)
            print(f"Original time: {original_time}, test time: {test_time}, x = {original_time / test_time:.2f}")
        if SAVE_DS:
            self._back_test_handler_ext()

        self.session.channel.close()
        await tasks_cancel(self.tasks, name='wss', log_out=LOGGING)
        asyncio.get_event_loop().stop()

    def _back_test_handler_ext(self):
        timestamp_str = datetime.now().strftime('%m%d-%H-%M-%S')
        session_path = Path(BACKTEST_PATH) / f"{ID_EXCHANGE}_{self.symbol}_{timestamp_str}"
        session_path.mkdir(parents=True, exist_ok=True)

        if self.account.ticker:
            ds_ticker = pd.Series(self.account.ticker, dtype=float)
            ds_ticker.index = pd.to_datetime(ds_ticker.index, unit='ms')
            ds_ticker.to_pickle(session_path / "ticker.pkl")

        if self.account.grid_sell:
            df_grid_sell = pd.DataFrame.from_dict(self.account.grid_sell, orient='index', dtype=float)
            df_grid_sell.index = pd.to_datetime(df_grid_sell.index, unit='ms')
            df_grid_sell.to_pickle(session_path / "sell.pkl")

        if self.account.grid_buy:
            df_grid_buy = pd.DataFrame.from_dict(self.account.grid_buy, orient='index', dtype=float)
            df_grid_buy.index = pd.to_datetime(df_grid_buy.index, unit='ms')
            df_grid_buy.to_pickle(session_path / "buy.pkl")

        copy(PARAMS, session_path / Path(PARAMS).name)

        if LOGGING:
            print(f"Session data saved to: {session_path}")

    async def heartbeat(self, _session):
        try_count = 0
        continue_restore = True

        async def continue_delay():
            nonlocal continue_restore
            continue_restore = False
            delay = random.randint(10, 30) * try_count  # NOSONAR python:S2245
            self.message_log(f"Try restore WSS connection after {delay} seconds...")
            await asyncio.sleep(delay)
            continue_restore = True

        last_exec_time = time.time()
        self.scheduler_start()
        while True:
            try:
                if MODE in ('T', 'TC'):
                    if self._save_pending:
                        self._save_pending = False
                        self.save_strategy_state(LAST_STATE_FILE)

                    if (
                        not self.wss_fire_up
                        and self.operational_status
                        and (time.time() - last_exec_time > HEARTBEAT * 30)
                    ):
                        last_exec_time = time.time()
                        try:
                            res = await self.send_request(
                                self.stub.check_stream,
                                mr.MarketRequest,
                                symbol=self.symbol
                            )
                        except UserWarning as ex:
                            self.wss_fire_up = True
                            self.message_log(f"{ex}", log_level=logging.WARNING)
                        except Exception as ex:
                            self.message_log(f"Exception on check WSS: {ex}", log_level=logging.ERROR)
                        else:
                            if not res.success:
                                self.message_log(f"Not active WSS for {self.symbol} on {self.exchange},"
                                                 f" restart request sent", log_level=logging.WARNING)
                                self.wss_fire_up = True
                    #
                    if self.wss_fire_up and continue_restore:
                        self.operational_status = False
                        try:
                            if self.session.client:
                                self.update_vars(self.session)
                                await self.send_request(
                                    self.stub.stop_stream,
                                    mr.MarketRequest,
                                    symbol=self.symbol
                                )
                                await self.wss_init(rerise=True)
                        except UserWarning:
                            try_count += 1
                            tasks_manage(self.tasks, continue_delay())
                        except Exception as ex:
                            self.message_log(f"Exception on fire up WSS: {ex}", log_level=logging.WARNING)
                        else:
                            try_count = 0
                            self.wss_fire_up = False
                await asyncio.sleep(HEARTBEAT)
            except (KeyboardInterrupt, asyncio.CancelledError):
                break

    async def save_asset(self):
        """
        Update account asset list and value in t_asset
        """
        balances = []
        funding_wallet = []
        assets = {}
        assets_fw = {}
        while self.connection_db is None:
            await asyncio.sleep(HEARTBEAT)
        delay = 600  # 10 min
        max_use_update = 25 * 60  # 25 min if the row has not been updated that the instance is down
        while True:
            if not self.operational_status:
                await asyncio.sleep(HEARTBEAT * 30)
                continue
            try:
                res = await self.send_request(self.stub.fetch_account_information, mr.OpenClientConnectionId)
            except (asyncio.CancelledError, KeyboardInterrupt):
                break
            except Exception as _ex:
                self.message_log(f"Exception save_asset: {_ex}", log_level=logging.WARNING)
            else:
                if res:
                    balances = parse_bytes_response(res)
                # Refresh actual balance
                default_balance = {'free': '0.0', 'locked': '0.0'}

                if self.exchange == 'binance' and Decimal(FEE_BNB["target_amount"]) and \
                        not (FEE_FIRST and FEE_SECOND) and (FEE_MAKER or FEE_TAKER):

                    await self.fee_generate_bnb_request(balances, self.connection_db, default_balance)

                balance_f = next(
                    (item for item in balances if item["asset"] == self.base_asset),
                    default_balance
                ).copy()
                balance_f.pop('asset', None)

                balance_s = next(
                    (item for item in balances if item["asset"] == self.quote_asset),
                    default_balance
                ).copy()
                balance_s.pop('asset', None)

                self.funds = {
                    self.base_asset: balance_f,
                    self.quote_asset: balance_s
                }
                # Get asset balances from Funding Wallet
                funding_wallet.clear()
                assets_fw.clear()
                if self.exchange not in ('bitfinex', 'huobi'):
                    try:
                        res = await self.send_request(self.stub.fetch_funding_wallet, mr.FetchFundingWalletRequest)
                    except (asyncio.CancelledError, KeyboardInterrupt):
                        break
                    except Exception as _ex:
                        self.message_log(f"FetchFundingWallet: {_ex}", log_level=logging.WARNING)
                    else:
                        funding_wallet = parse_bytes_response(res)
                    for fw in funding_wallet:
                        assets_fw[fw['asset']] = Decimal(fw['free']) + Decimal(fw['locked']) + Decimal(fw['freeze'])
                # Create list of cumulative asset from SPOT and Funding wallet
                assets.clear()
                for balance in balances:
                    if self.exchange != 'bitfinex':
                        total = assets_fw.pop(balance['asset'], O_DEC)
                    else:
                        total = O_DEC
                    total += Decimal(balance['free']) + Decimal(balance['locked'])
                    assets[balance['asset']] = float(total)

                try:
                    await self.connection_db.execute('BEGIN')
                    await self.connection_db.execute(
                        'DELETE FROM t_asset WHERE timestamp<:timestamp',
                        {'timestamp': time.time() - max_use_update}
                    )
                    for key, value in assets_fw.items():
                        await refresh_t_asset(self.connection_db, key, value, used=0)
                    for key, value in assets.items():
                        await refresh_t_asset(self.connection_db, key, value, used=0)
                    await self.connection_db.commit()
                except aiosqlite.Error as err:
                    self.message_log(f"Refresh t_asset: {err}")
                    await self.connection_db.rollback()

            await asyncio.sleep(delay)

    # noinspection unresolved-references
    async def fee_generate_bnb_request(self, balances, connection_db, default_balance):
        bnb = next((item for item in balances if item["asset"] == 'BNB'), default_balance)['free']
        _price = await self.send_request(
            self.stub.fetch_symbol_price_ticker,
            mr.MarketRequest,
            symbol=FEE_BNB['symbol'].replace('/', '')
        )
        price = _price.to_pydict()['price']
        if (Decimal(bnb) * Decimal(price) <=
                max(self.tcm.min_notional, Decimal(FEE_BNB['target_amount']))):
            bot_id = f"{EXCHANGE[FEE_BNB['id_exchange']]}, {FEE_BNB['symbol']}"
            try:
                cursor = await connection_db.execute(
                    'SELECT max(message_id), text_in\
                     FROM t_control \
                     WHERE bot_id=:bot_id',
                    {'bot_id': bot_id}
                )
                row = await cursor.fetchone()
                await cursor.close()
            except aiosqlite.Error as err:
                row = None
                self.message_log(f"SELECT from t_control: {err}")

            if row and (row[0] is None or FEE_BNB['email'] not in row[1]):
                msg = orjson.dumps(['BNB_request', FEE_BNB]).decode()
                try:
                    await connection_db.execute(
                        'insert into t_control values(?,?,?,?)',
                        ((row[0] or 0) + 1, msg, bot_id, None)
                    )
                    await connection_db.commit()
                except aiosqlite.Error as err:
                    self.message_log(f"INSERT into t_control: {err}", log_level=logging.ERROR)
                else:
                    self.message_log(f"BNB request was generated from {bot_id} to {FEE_BNB['email']}",
                                     color=Style.BLUE)

    @staticmethod
    async def raise_keyboard_interrupt():
        raise KeyboardInterrupt

    async def ask_exit(self):
        self.message_log("Got signal for exit", color=Style.MAGENTA)
        self.operational_status = False
        self.s_mode_break = True
        if self.backtest_process:
            self.backtest_process.terminate()
            self.message_log("Backtest process was terminated", color=Style.GREEN)
        await asyncio.sleep(HEARTBEAT)
        if MODE in ('T', 'TC'):
            try:
                await self.send_request(self.stub.stop_stream, mr.MarketRequest, symbol=self.symbol)
            except Exception as ex:
                self.message_log(f"ask_exit: {ex}", log_level=logging.WARNING)

            self.session.channel.close()
            await tasks_cancel(self.tasks, name='wss', log_out=LOGGING)

            if MODE == 'TC' and self.start_collect:
                # Save stream data for backtesting
                self.start_collect = False
                self.session_data_handler()

            self.save_strategy_state(LAST_STATE_FILE)
            self.message_log(f"Last state saved to {LAST_STATE_FILE}", log_level=logging.INFO)

            await SAVE_TRADE_QUEUE.put(None)
            await SAVE_TRADE_QUEUE.join()

            if self.tlg_client:
                await self.tlg_client.close()

            self.scheduler_stop()
            tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            [task.cancel() for task in tasks]
            try:
                async with asyncio.timeout(HEARTBEAT * 5):
                    await asyncio.gather(*tasks, return_exceptions=True)
            except TimeoutError:
                self.message_log("Task cancel timed out")

            if LOGGING:
                print(f"Cancelling {len(tasks)} outstanding tasks")
            await self.stop()

    async def fetch_order(self, _id: int, _client_order_id: str = None, _filled_update_call=False):
        try:
            res = await self.send_request(
                self.stub.fetch_order,
                mr.FetchOrderRequest,
                symbol=self.symbol,
                order_id=_id,
                client_order_id=_client_order_id,
                filled_update_call=_filled_update_call
            )
            result = res.to_pydict()
        except Exception as _ex:
            self.message_log(f"Exception in fetch_order: {_ex}", log_level=logging.ERROR)
            return {}

        self.message_log(f"For order {_id}({_client_order_id}) fetched status is {result.get('status')}",
                         log_level=logging.INFO, color=Style.GREEN)
        if result:
            return result
        self.message_log(f"Can't get status for order {_id}({_client_order_id})", log_level=logging.WARNING)
        return {}

    async def on_funds_update(self):
        if MODE in ('T', 'TC'):
            try:
                base_asset = self.base_asset
                quote_asset = self.quote_asset
                funds_update_handler = self.on_funds_update_handler

                async for _funds in self.for_request(
                        self.stub.on_funds_update, mr.OnFundsUpdateRequest,
                        symbol=self.symbol,
                        base_asset=base_asset,
                        quote_asset=quote_asset
                ):
                    funds = orjson.loads(_funds.event)
                    if base_asset in funds or quote_asset in funds:
                        await funds_update_handler(funds)
            except Exception as ex:
                self.message_log(f"Exception on WSS, on_funds_update loop closed: {ex}", log_level=logging.WARNING)
                self.message_log(f"Exception traceback: {traceback.format_exc()}", log_level=logging.DEBUG)
                self.wss_fire_up = True
            else:
                self.message_log("WSS: on_funds_update loop closed", log_level=logging.DEBUG)
        else:
            funds = {}
            _funds = self.account.funds.get_funds()
            [funds.update({d.get('asset'): {'free': d.get('free'), 'locked': d.get('locked')}}) for d in _funds]
            await self.on_funds_update_handler(funds)

    async def on_funds_update_handler(self, funds):
        self.funds.update(funds)
        funds = {self.base_asset: FundsEntry(self.funds[self.base_asset]),
                 self.quote_asset: FundsEntry(self.funds[self.quote_asset])}
        await self.on_new_funds(funds)
        self.get_buffered_funds_last_time = self.get_time()

    async def loop_ds(self, ds, ticker=False):
        while not self.start_collect:
            await asyncio.sleep(0.010)

        batches = ds.iter_batches(PYARROW_BATCH_BUFFER_SIZE)
        index_prev = 0
        accumulated_delay = 0.0

        for batch in batches:
            for row in batch.to_pylist():
                index = row.pop('key') / 1000
                if ticker:
                    self.time_operational['new'] = index
                    delay = index - index_prev if index_prev else 0
                    index_prev = index
                else:
                    delay = index - self.get_time()

                if delay > 0:
                    accumulated_delay += (delay / XTIME)

                if accumulated_delay >= 0.001:
                    await asyncio.sleep(accumulated_delay)
                    accumulated_delay = 0.0

                yield orjson.loads(row['row'])

                if self.s_mode_break:
                    break
            else:
                continue
            break

        if accumulated_delay > 0:
            await asyncio.sleep(accumulated_delay)

        if ticker:
            self.backtest['ticker_index_last'] = index_prev * 1000

    async def aiter_candles(self, _klines: dict[str, Klines], _i: str):
        self.s_mode_break = None
        async for row in self.loop_ds(self.backtest[f"candles_{_i}"]):
            # noinspection unresolved-references
            _klines.get(_i).refresh(row)
            # noinspection PyUnreachableCode
            if self.s_mode_break:
                break
        self.message_log(f"Backtest candles *** {_i} *** timeSeries ended")

    def open_orders_snapshot(self, ts=None):
        orders_buy = {}
        orders_sell = {}

        for order in self.orders:
            if order.buy:
                orders_buy[order.id] = order.price
            else:
                orders_sell[order.id] = order.price

        timestamp = ts or int(time.time() * 1000)
        self.grid_buy[timestamp] = orders_buy
        self.grid_sell[timestamp] = orders_sell

    async def cancel_order(self, order_id: int, cancel_all=False):
        _fetch_order = False
        try:
            if MODE in ('T', 'TC'):
                if cancel_all:
                    if order_id not in self.bulk_orders_cancel:
                        res = await self.send_request(
                            self.stub.cancel_all_orders,
                            mr.MarketRequest,
                            symbol=self.symbol
                        )
                        if res:
                            for v in orjson.loads(res.result):
                                self.bulk_orders_cancel.update({v['orderId']: v})
                    result = self.bulk_orders_cancel.pop(order_id, None)
                else:
                    res = await self.send_request(
                        self.stub.cancel_order,
                        mr.CancelOrderRequest,
                        symbol=self.symbol,
                        order_id=order_id
                    )
                    result = res.to_pydict()
            else:
                result = self.account.cancel_order(order_id=order_id, ts=int(self.get_time() * 1000))
        except GRPCError as ex:
            _fetch_order = True
            self.message_log(f"Exception on cancel order {order_id}: {ex.status.name}, {ex.message}")
        except UserWarning as ex:
            _fetch_order = True
            self.message_log(f"Exception on cancel order call for {order_id}: {ex}", log_level=logging.WARNING)
        except Exception as ex:
            _fetch_order = True
            self.message_log(f"Exception on cancel order call for {order_id}: {ex}", log_level=logging.ERROR)
            self.message_log(f"Exception traceback: {traceback.format_exc()}", log_level=logging.DEBUG)
        else:
            if result:
                if float(result.get('executedQty', '0')):
                    self.message_log(f"Order {order_id} was (partially) filled")
                    _fetch_order = True
                elif result.get('status') == 'CANCELED':
                    await self.cancel_order_handler(order_id, cancel_all)
            else:
                self.message_log(f"Cancel order {order_id}: Warning, not result getting")
                _fetch_order = True
        finally:
            if MODE in ('T', 'TC') and _fetch_order:
                res = await self.fetch_order(order_id, _filled_update_call=True)
                if res.get('status') in ('CANCELED', 'EXPIRED_IN_MATCH'):
                    await self.cancel_order_handler(order_id, cancel_all)
                elif res.get('status') == 'FILLED':
                    await self.on_cancel_order_error_string(order_id, "Not deleted, it was FILLED")
                else:
                    await self.on_cancel_order_error_string(order_id, "Not deleted, I'll try later")

    async def cancel_order_handler(self, _id, cancel_all):
        self.message_log(f"Cancel order {_id} success", color=Style.GREEN)
        await self.on_cancel_order_success(_id, cancel_all=cancel_all)
        if MODE == 'TC' and SAVE_DS and self.start_collect:
            self.open_orders_snapshot()
        elif MODE == 'S':
            await self.on_funds_update()

    async def transfer2master(self, symbol: str, amount: str):
        try:
            res = await self.send_request(
                self.stub.transfer_to_master,
                mr.MarketRequest,
                symbol=symbol,
                amount=amount
            )
        except GRPCError as ex:
            status_code = ex.status
            self.message_log(f"Exception transfer {symbol} to main account: {status_code.name}, {ex.message}")
        except Exception as _ex:
            self.message_log(f"Exception transfer {symbol} to main account: {_ex}")
        else:
            if res.success:
                self.message_log(f"Sent {amount} {symbol} to main account", log_level=logging.INFO)
            else:
                self.message_log(f"Not sent {amount} {symbol} to main account\n,{res.result}",
                                 log_level=logging.WARNING)

    async def transfer2sub(self, email: str, symbol: str, amount: str):
        try:
            res = await self.send_request(
                self.stub.transfer_to_sub,
                mr.MarketRequest,
                symbol=symbol,
                amount=amount,
                data=email
            )
        except GRPCError as ex:
            status_code = ex.status
            self.message_log(f"Exception transfer {symbol} to subaccount: {status_code.name}, {ex.message}")
        except Exception as _ex:
            self.message_log(f"Exception transfer {symbol} to subaccount: {_ex}")
        else:
            if res.success:
                self.message_log(f"Sent {amount} {symbol} to subaccount {email}", log_level=logging.INFO)
            else:
                self.message_log(f"Not sent {amount} {symbol} to subaccount {email}\n,{res.result}",
                                 log_level=logging.WARNING)

    async def buffered_funds(self, print_info: bool = True):
        try:
            if MODE in ('T', 'TC'):
                res = await self.send_request(self.stub.fetch_account_information, mr.OpenClientConnectionId)
                balances = parse_bytes_response(res)
            else:
                balances = self.account.funds.get_funds()
        except UserWarning as _ex:
            self.message_log(f"UserWarning: {_ex}", log_level=logging.DEBUG)
        except Exception as _ex:
            self.message_log(f"Exception buffered_funds: {_ex}", log_level=logging.WARNING)
        else:
            balance_f = next(
                (item for item in balances if item["asset"] == self.base_asset),
                {'asset': self.base_asset, 'free': '0.0', 'locked': '0.0'}
            )
            balance_s = next(
                (item for item in balances if item["asset"] == self.quote_asset),
                {'asset': self.quote_asset, 'free': '0.0', 'locked': '0.0'}
            )
            funds = {self.base_asset: {'free': balance_f['free'], 'locked': balance_f['locked']},
                     self.quote_asset: {'free': balance_s['free'], 'locked': balance_s['locked']}}
            self.funds = funds
            if print_info and LOGGING:
                self.message_log("=" * 64)
                self.message_log(f"Base asset balance: {balance_f}")
                self.message_log(f"Quote asset balance: {balance_s}")
                self.message_log("=" * 64)
            else:
                funds = {self.base_asset: FundsEntry(self.funds[self.base_asset]),
                         self.quote_asset: FundsEntry(self.funds[self.quote_asset])}
                await self.on_new_funds(funds)

    async def get_exchange_info(self, _request, _symbol):
        """
        Refresh trading rules for pair every 10 mins
        """
        while True:
            try:
                _exchange_info_symbol = await _request(self.stub.fetch_exchange_info_symbol,
                                                       mr.MarketRequest,
                                                       symbol=_symbol)
            except Exception as _ex:
                self.message_log(f"Exception get_exchange_info: {_ex}")
            else:
                self.info_symbol = _exchange_info_symbol.to_pydict()
                self.tcm = TradingCapabilityManager(self.info_symbol)
                if MODE == 'S':
                    break
            await asyncio.sleep(600)

    async def buffered_candle(self):
        Klines.klines_lim = KLINES_LIM
        klines = {}
        klines_from_file = {}
        kline = []
        if MODE == 'S':
            klines_from_file = orjson.loads(Path(self.session_root, "raw/klines.json").read_bytes())

        for i in KLINES_INIT:
            if MODE in ('T', 'TC'):
                try:
                    res = await self.send_request(
                        self.stub.fetch_klines, mr.FetchKlinesRequest,
                        symbol=self.symbol,
                        interval=i.value,
                        limit=KLINES_LIM
                    )
                except Exception as ex:
                    self.message_log(f"FetchKlines: {ex}", log_level=logging.WARNING)
                    raise UserWarning
                if res:
                    kline = parse_bytes_response(res)
                    if MODE == 'TC' and (self.start_collect or self.start_collect is None):
                        self.klines[i.value] = kline
            else:
                kline = klines_from_file.get(i.value, [])

            kline_i = Klines(i.value)
            for candle in kline:
                kline_i.refresh(candle)
            klines[i.value] = kline_i

        if len(klines) == len(KLINES_INIT):
            tasks_manage(self.tasks, self.on_klines_update(klines), name='wss')
        else:
            self.message_log("Init buffered candle failed. try one else...", log_level=logging.WARNING)
            await asyncio.sleep(random.uniform(1, 5))
            self.wss_fire_up = True

    async def on_klines_update(self, _klines: dict[str, Klines]):
        _intervals = list(_klines.keys())
        if MODE in ('T', 'TC'):
            try:
                get_kline = _klines.get
                async for res in self.for_request(self.stub.on_klines_update, mr.FetchKlinesRequest,
                                                  symbol=self.symbol,
                                                  intervals=orjson.dumps(_intervals)):

                    # noinspection unresolved-references
                    get_kline(res.interval).refresh(orjson.loads(res.candle))

                    if MODE == 'TC' and (self.start_collect or self.start_collect is None):
                        if len(self.candles[f"pylist_{res.interval}"]) > PYARROW_BATCH_BUFFER_SIZE:
                            # noinspection PyArgumentList
                            self.candles[f"writer_{res.interval}"].write_batch(
                                pa.RecordBatch.from_pylist(mapping=self.candles[f"pylist_{res.interval}"])
                            )
                            self.candles[f"pylist_{res.interval}"].clear()

                        self.candles[f"pylist_{res.interval}"].append(
                            {"key": int(time.time() * 1000), "row": res.candle}
                        )
            except Exception as ex:
                self.message_log(f"Exception on WSS, on_klines_update loop closed: {ex}", log_level=logging.WARNING)
                self.message_log(f"Exception traceback: {traceback.format_exc()}", log_level=logging.DEBUG)
                self.wss_fire_up = True
            else:
                self.message_log("WSS: on_klines_update loop closed", log_level=logging.DEBUG)
        else:
            for i in _intervals:
                tasks_manage(self.tasks, self.aiter_candles(_klines, i), name='wss')

    async def create_limit_order(self, _id: int, buy: bool, amount: str, price: str) -> None:
        _fetch_order = False
        msg = None
        try:
            if MODE in ('T', 'TC'):
                ts = time.time()
                res = await self.send_request(
                    self.stub.create_limit_order, mr.CreateLimitOrderRequest,
                    symbol=self.symbol,
                    buy_side=buy,
                    quantity=amount,
                    price=price,
                    new_client_order_id=_id
                )
                result = res.to_pydict()
                self.delay_ordering_s = time.time() - ts
            else:
                await asyncio.sleep(self.delay_ordering_s / XTIME)
                result = self.account.create_order(
                    symbol=self.symbol,
                    client_order_id=str(_id),
                    buy=buy,
                    amount=amount,
                    price=price,
                    lt=int(self.get_time() * 1000)
                )
        except GRPCError as ex:
            status_code = ex.status
            msg = f"Create order {_id}: {status_code.name}, {ex.message}"
            if status_code in (Status.FAILED_PRECONDITION, Status.DEADLINE_EXCEEDED):
                await self.on_place_order_error(_id, msg)
            else:
                _fetch_order = True
        except Exception as _ex:
            _fetch_order = True
            msg = f"Exception creating order {_id}: {_ex}"
        else:
            if result:
                await self.create_order_handler(_id, result)
            else:
                _fetch_order = True
                msg = f"Creating order {_id}: no result getting"
        finally:
            if MODE in ('T', 'TC') and _fetch_order:
                await asyncio.sleep(HEARTBEAT)
                await self.fetch_created_order(_id, msg)

    async def fetch_created_order(self, _id, msg):
        res = await self.fetch_order(0, str(_id), _filled_update_call=True)
        if res.get('status') in ('NEW', 'PARTIALLY_FILLED', 'FILLED'):
            await self.create_order_handler(_id, res)
        else:
            await self.on_place_order_error(_id, msg)

    async def create_order_handler(self, _id, result):
        if self.order_init_exist(_id):
            order = Order(result)
            self.orders.update(order)
            self.message_log(
                f"Order placed {order.id}({result.get('clientOrderId') or _id}) for {result.get('side')}"
                f" {any2str(order.amount)} by {any2str(order.price)} = {any2str(order.amount * order.price)}",
                color=Style.GREEN)

            await self.on_place_order_success(_id, order.id)

            if MODE == 'S':
                await self.on_funds_update()
            elif MODE == 'TC' and self.start_collect:
                executed_qty = Decimal(result['executedQty'])
                cummulative_quote_qty = Decimal(result['cummulativeQuoteQty'])
                if executed_qty > 0 and self.s_ticker['pylist']:
                    s_tic = self.s_ticker['pylist'].pop()
                    s_tic_row = orjson.loads(s_tic['row'])
                    s_tic_row['lastPrice'] = str(cummulative_quote_qty / executed_qty)
                    s_tic['row'] = orjson.dumps(s_tic_row)
                    self.s_ticker['pylist'].append(s_tic)
                if SAVE_DS:
                    self.open_orders_snapshot()

    async def on_balance_update(self):
        try:
            async for res in self.for_request(self.stub.on_balance_update, mr.MarketRequest, symbol=self.symbol):
                _res = orjson.loads(res.event)
                await SAVE_TRADE_QUEUE.put(
                    ['TRANSFER',
                     _res["event_time"],
                     _res["asset"],
                     _res["balance_delta"]]
                )
                await self.on_balance_update_ex(_res)
        except Exception as ex:
            self.message_log(f"Exception on WSS, on_balance_update loop closed: {ex}", log_level=logging.WARNING)
            # self.message_log(f"Exception traceback: {traceback.format_exc()}", log_level=logging.DEBUG)
            self.wss_fire_up = True
        else:
            self.message_log("WSS: on_balance_update loop closed", log_level=logging.DEBUG)

    async def on_order_update(self):
        try:
            update_handler = self.on_order_update_handler
            async for event in self.for_request(self.stub.on_order_update, mr.MarketRequest, symbol=self.symbol):
                # Only for registered orders on own pair
                ed = orjson.loads(event.result)
                await update_handler(ed)
        except Exception as ex:
            self.message_log(f"Exception on WSS, on_order_update loop closed: {ex}", log_level=logging.WARNING)
            # self.message_log(f"Exception traceback: {traceback.format_exc()}", log_level=logging.DEBUG)
            self.wss_fire_up = True
        else:
            self.message_log("WSS: on_order_update loop closed", log_level=logging.DEBUG)

    async def on_order_update_handler(self, ed):
        if self.symbol != ed['symbol']:
            return
        if not self.orders.exist(ed['order_id']) and ed["client_order_id"].isnumeric():
            _ed = {
                "symbol": ed['symbol'],
                "orderId": ed['order_id'],
                "orderListId": -1,
                "clientOrderId": ed["client_order_id"],
                "transactTime": ed["transaction_time"],
                "price": ed['order_price'],
                "origQty": ed['order_quantity'],
                "executedQty": ed["cumulative_filled_quantity"],
                "cummulativeQuoteQty": ed["quote_asset_transacted"],
                "status": ed['order_status'],
                "timeInForce": ed['time_in_force'],
                "type": ed['order_type'],
                "side": ed['side'],
                "workingTime": ed['order_creation_time'],
                "selfTradePreventionMode": "NONE"
            }
            await self.create_order_handler(int(ed["client_order_id"]), _ed)

        if not Decimal(ed["cumulative_filled_quantity"]):
            return

        if ed['order_status'] == 'PARTIALLY_FILLED':
            # Update order in orders dict
            _order = {
                "orderId": ed['order_id'],
                "price": ed['order_price'],
                "origQty": ed['order_quantity'],
                "executedQty": ed['cumulative_filled_quantity'],
                "type": ed['order_type'],
                "side": ed['side'],
                "transactTime": ed['transaction_time'],
            }
            self.orders.update(Order(_order))

        if self.trade_not_exist(ed["order_id"], ed["trade_id"]):
            self._on_order_update_handler_ext(ed)
            if MODE in ('T', 'TC'):
                await SAVE_TRADE_QUEUE.put(
                    ["TRADE" if ed['is_maker_side'] else "TRADE_BY_MARKET",
                     ed["transaction_time"],
                     ed["side"],
                     ed["order_id"],
                     ed["client_order_id"],
                     ed["trade_id"],
                     ed["order_quantity"],
                     ed["order_price"],
                     ed["cumulative_filled_quantity"],
                     ed["quote_asset_transacted"],
                     ed["last_executed_quantity"],
                     ed["last_executed_price"]]
                )

        if MODE == 'TC' and self.start_collect and self.s_ticker['pylist']:
            s_tic = self.s_ticker['pylist'].pop()
            s_tic_row = orjson.loads(s_tic['row'])
            s_tic_row['lastPrice'] = ed['last_executed_price']
            if ed['order_status'] == 'PARTIALLY_FILLED':
                s_tic_row['Qty'] = ed['last_executed_quantity']
            s_tic['row'] = orjson.dumps(s_tic_row)
            self.s_ticker['pylist'].append(s_tic)
            if SAVE_DS:
                self.open_orders_snapshot()

    def _on_order_update_handler_ext(self, ed):
        trade = {
            "qty": ed['last_executed_quantity'],
            "isBuyer": ed['side'] == 'BUY',
            "isMaker": ed['is_maker_side'],
            "id": ed['trade_id'],
            "orderId": ed['order_id'],
            "price": ed['last_executed_price'],
            "commission": ed['commission_amount'],
            "commissionAsset": ed['commission_asset'],
            "time": ed['transaction_time'],
        }
        self.trades.append(PrivateTrade(trade))
        # noinspection PyStatementEffect
        self.trades[-TRADES_LIST_LIMIT:]
        if ed['order_status'] == 'FILLED' and self.order_trades_sum(ed['order_id']) < Decimal(ed['order_quantity']):
            self.message_log(f"Order: {ed['order_id']} was missed partially filling event", log_level=logging.INFO)
            ed['order_status'] = 'PARTIALLY_FILLED'
        tasks_manage(self.tasks, self.on_order_update_ex(OrderUpdate(ed, self.trades)))

    async def on_ticker_update(self):
        """
        row = {'openPrice': '26923.97000000', 'lastPrice': '26882.51000000', 'closeTime': 1684572464013}
        :return:
        """
        if MODE in ('T', 'TC'):
            try:
                on_new_ticker = self.on_new_ticker

                async for _ticker in self.for_request(
                        self.stub.on_ticker_update,
                        mr.MarketRequest,
                        symbol=self.symbol
                ):
                    self.ticker = {
                        'openPrice': _ticker.open_price,
                        'lastPrice': _ticker.last_price,
                        'closeTime': _ticker.close_time
                    }

                    await on_new_ticker(Ticker(self.ticker))
                    #
                    if MODE == 'TC' and self.start_collect:
                        ts = int(time.time() * 1000)
                        self.ticker |= {'delay': self.delay_ordering_s, 'Qty': "0"}
                        if len(self.s_ticker['pylist']) > PYARROW_BATCH_BUFFER_SIZE:
                            # noinspection PyArgumentList
                            self.s_ticker['writer'].write_batch(
                                pa.RecordBatch.from_pylist(mapping=self.s_ticker['pylist'])
                            )
                            self.s_ticker['pylist'].clear()
                        self.s_ticker['pylist'].append({"key": ts, "row": orjson.dumps(self.ticker)})
                        if SAVE_DS:
                            self.open_orders_snapshot(ts=ts)
            except KeyboardInterrupt:
                pass  # user interrupt
            except Exception as ex:
                self.message_log(f"Exception on WSS, on_ticker_update loop closed: {ex}", log_level=logging.WARNING)
                self.message_log(f"Exception traceback: {traceback.format_exc()}", log_level=logging.DEBUG)
                self.wss_fire_up = True
            else:
                self.message_log("WSS: on_ticker_update loop closed", log_level=logging.DEBUG)
        else:
            if LOGGING:
                pbar = tqdm(total=self.backtest['ticker'].metadata.num_rows)
            self.s_mode_break = None
            async for row in self.loop_ds(self.backtest['ticker'], ticker=True):
                self.delay_ordering_s = row.pop('delay', 0)
                self.ticker = row
                await self.on_new_ticker(Ticker(row))
                res = self.account.on_ticker_update(row, int(self.get_time() * 1000))
                for _res in res:
                    await self.on_order_update_handler(_res)
                    await self.on_funds_update()
                if LOGGING:
                    # noinspection PyUnboundLocalVariable
                    pbar.update()
                # noinspection PyUnreachableCode
                if self.s_mode_break:
                    break
            if LOGGING:
                pbar.close()
            self.message_log("Backtest *** ticker *** timeSeries ended")
            self.s_mode_break = True
            await self.back_test_handler()

    async def on_order_book_update(self):
        if MODE in ('T', 'TC'):
            try:
                async for _order_book in self.for_request(
                        self.stub.on_order_book_update,
                        mr.MarketRequest,
                        symbol=self.symbol
                ):
                    self.order_book = order_book_prepare(_order_book)
                    self.on_new_order_book(OrderBook(self.order_book))
                    if MODE == 'TC' and self.start_collect:
                        self.order_book['bids'] = self.order_book['bids'][:1]
                        self.order_book['asks'] = self.order_book['asks'][:1]
                        if len(self.s_order_book['pylist']) > PYARROW_BATCH_BUFFER_SIZE:
                            # noinspection PyArgumentList
                            self.s_order_book['writer'].write_batch(
                                pa.RecordBatch.from_pylist(mapping=self.s_order_book['pylist'])
                            )
                            self.s_order_book['pylist'].clear()
                        self.s_order_book['pylist'].append(
                            {"key": int(time.time() * 1000), "row": orjson.dumps(self.order_book)}
                        )
            except KeyboardInterrupt:
                pass  # user interrupt
            except Exception as ex:
                self.message_log(f"Exception on WSS, on_order_book_update loop closed: {ex}", log_level=logging.WARNING)
                self.message_log(f"Exception traceback: {traceback.format_exc()}", log_level=logging.DEBUG)
                self.wss_fire_up = True
            else:
                self.message_log("WSS: on_order_book_update loop closed", log_level=logging.DEBUG)
        else:
            self.s_mode_break = None
            async for row in self.loop_ds(self.backtest['order_book']):
                self.order_book = row
                self.on_new_order_book(OrderBook(row))
                # noinspection PyUnreachableCode
                if self.s_mode_break:
                    break
            self.message_log("Backtest *** order_book *** timeSeries ended")

    async def buffered_orders(self):
        exch_orders = []
        diff_id = set()
        restore = False
        while True:
            if not self.operational_status:
                await asyncio.sleep(HEARTBEAT)
                continue
            try:
                _orders = await self.send_request(self.stub.fetch_open_orders, mr.MarketRequest, symbol=self.symbol)
                if _orders is None:
                    raise UserWarning("Can't fetch open orders")

                self.rate_limiter = max(self.rate_limiter, _orders.rate_limiter)

                orders = list(map(orjson.loads, _orders.orders))
                [exch_orders.append(int(_o['orderId'])) for _o in orders]

                if restore:
                    self.message_log("Restore saved state after lost connection to host", color=Style.GREEN)

                # noinspection PyUnreachableCode
                if self.last_state:
                    self.message_log(
                        "Restore saved state after restart",
                        color=Style.GREEN,
                        tlg=not GRID_ONLY
                    )
                    await self.restore_strategy_state()

                for order in orders:
                    _id = int(order['orderId'])
                    if (order.get('status') == 'PARTIALLY_FILLED' and
                            self.order_trades_sum(_id) < Decimal(order['executedQty'])):
                        diff_id.add(_id)

                # Missed fill events
                diff_id.update(self.orders.keys(delay=1000).difference(exch_orders))

                if diff_id:
                    diff_id_list = list(diff_id)
                    tp_id = self.orders.tp_order_id
                    if tp_id in diff_id_list:
                        diff_id_list.remove(tp_id)
                        diff_id_list.insert(0, tp_id)

                    self.message_log(f"Perhaps was missed event for order(s): {diff_id_list},"
                                     f" checking it", log_level=logging.WARNING, tlg=False)
                    for _id in diff_id_list:
                        res = await self.fetch_order(_id, _filled_update_call=True)
                        if res.get('status') in ('CANCELED', 'EXPIRED_IN_MATCH'):
                            await self.cancel_order_handler(_id, cancel_all=False)

                if self.last_state and MODE == 'TC':
                    self.save_strategy_state(self.state_file)
                    self.start_collect = True
                exch_orders.clear()
                diff_id.clear()
                self.last_state = False
                restore = False

            except (asyncio.CancelledError, KeyboardInterrupt):
                break
            except UserWarning as ex_2:
                self.message_log(f"Exception buffered_orders 2: {ex_2}", log_level=logging.WARNING)
                restore = True
            except GRPCError as ex_3:
                status_code = ex_3.status
                self.message_log(f"Exception buffered_orders 3: {status_code.name}, {ex_3.message}",
                                 log_level=logging.WARNING, color=Style.B_RED, tlg=True)
                if status_code == Status.RESOURCE_EXHAUSTED:
                    # Decrease requests frequency
                    self.rate_limiter += HEARTBEAT * 5
                    self.message_log(f"Trying set RATE_LIMITER to {self.rate_limiter}s", log_level=logging.WARNING)
                    await asyncio.sleep(ORDER_TIMEOUT)
                    try:
                        res = await self.send_request(
                            self.stub.reset_rate_limit,
                            mr.OpenClientConnectionId,
                            rate_limiter=self.rate_limiter
                        )
                        if res and res.success:
                            self.message_log(f"RATE_LIMITER was set to {self.rate_limiter}s", log_level=logging.INFO)
                    except Exception as ex_4:
                        self.message_log(f"Exception buffered_orders 4: Set RATE_LIMITER failed: {ex_4}",
                                         log_level=logging.WARNING)
                else:
                    if status_code == Status.OUT_OF_RANGE:
                        self.wss_fire_up = True
                    restore = True
            except Exception as ex_5:
                self.message_log(f"Exception buffered_orders 5: {ex_5}", log_level=logging.ERROR)
                self.message_log(traceback.format_exc(), log_level=logging.DEBUG)
                restore = True
            await asyncio.sleep(self.rate_limiter)

    async def wss_wait_init(self):
        try_count = 0
        while not self.operational_status:
            try_count += 1
            if try_count > TRY_LIMIT:
                await self.session.restart_session()
                self.wss_fire_up = True
                while self.wss_fire_up and try_count:
                    try_count -= 1
                    await asyncio.sleep(HEARTBEAT)
                self.message_log("WSS session init timeout", log_level=logging.WARNING)
                break
            await asyncio.sleep(HEARTBEAT * 2)
            try:
                res = await self.send_request(self.stub.check_stream, mr.MarketRequest, symbol=self.symbol)
            except Exception as ex_1:
                self.message_log(f"Exception on Check WSS: {ex_1}", log_level=logging.WARNING)
            else:
                if res.success:
                    self.operational_status = True
                    self.message_log("WSS started")
                else:
                    self.message_log("WSS not active", log_level=logging.WARNING)

    async def wss_declare(self):
        # Market stream
        await self.buffered_candle()
        tasks_manage(self.tasks, self.on_ticker_update(), name='wss')
        tasks_manage(self.tasks, self.on_order_book_update(), name='wss')
        if MODE in ('T', 'TC'):
            # User Stream
            tasks_manage(self.tasks, self.on_funds_update(), name='wss')
            tasks_manage(self.tasks, self.on_order_update(), name='wss')
            tasks_manage(self.tasks, self.on_balance_update(), name='wss')

    async def wss_init(self, rerise=False):
        if self.client_id:
            self.message_log(f"Init WSS, client_id: {self.client_id}")
            await tasks_cancel(self.tasks, name='wss-', log_out=LOGGING)
            await asyncio.sleep(HEARTBEAT)
            try:
                await self.wss_declare()
                # WSS start
                market_stream_count = 5
                '''
                These values directly depend on the number of market ws streams used in the strategy and declared above
                '''
                await self.send_request(self.stub.start_stream,
                                        mr.StartStreamRequest,
                                        symbol=self.symbol,
                                        market_stream_count=market_stream_count)
            except UserWarning:
                self.message_log("Start WSS failed, retry", log_level=logging.WARNING)
                self.wss_fire_up = True
                if rerise:
                    raise
            else:
                await self.wss_wait_init()
        else:
            self.message_log("Init WSS failed, retry", log_level=logging.WARNING)
            await asyncio.sleep(random.randint(HEARTBEAT, HEARTBEAT * 5))  # NOSONAR python:S2245
            self.wss_fire_up = True

    async def tlg_get_command(self):
        while True:
            try:
                command = await self.tlg_client.get_update()
            except Exception as ex:
                self.message_log(f"Can't get command from Tlg proxy, trying later: {ex}", log_level=logging.WARNING)
                command = None
                await asyncio.sleep(TLG_DELAY * 10)
            if command:
                if command == 'exit':
                    raise SystemExit(1)
                self.command = command
                self._save_pending = True
            await asyncio.sleep(TLG_DELAY)

    async def main(self, _symbol):  # NOSONAR
        active_orders = []
        exch_orders_ids = []
        try:
            if self.session is None:
                self.symbol = _symbol
                if len(EXCHANGE) > ID_EXCHANGE:
                    account_name = EXCHANGE[ID_EXCHANGE]
                else:
                    print(f"ID_EXCHANGE = {ID_EXCHANGE} not in list. See readme 'Add new exchange'")
                    raise SystemExit(1)
                self.session = Trade(
                    account_name=account_name,
                    rate_limiter=self.rate_limiter,
                    symbol=_symbol
                )
                #
                await self.session.get_client()
                self.update_vars(self.session)
                # noinspection PyTypeChecker
                send_request = self.session.send_request
                if LOGGING:
                    print(f"main.account_name: {account_name}")  # lgtm [py/clear-text-logging-sensitive-data]
                    print(f"main.exchange: {self.exchange}")
                    print(f"main.client_id: {self.client_id}")
                    print(f"main.srv_version: {self.session.client.srv_version}")
                #
                if MODE in ('T', 'TC'):
                    # Try load last strategy state from saved files
                    self.last_state = self.load_strategy_state(LAST_STATE_FILE, probe=True)
                    # Check and Cancel ALL ACTIVE ORDER
                    try:
                        _active_orders = await send_request(
                            self.stub.fetch_open_orders,
                            mr.MarketRequest,
                            symbol=_symbol
                        )
                    except Exception as ex:
                        self.message_log(f"Can't get active orders: {ex}")
                    else:
                        active_orders = list(map(orjson.loads, _active_orders.orders))
                        for order in active_orders:
                            self.message_log(f"Order: {order['orderId']}({order['clientOrderId']}),"
                                             f" side: {order['side']},"
                                             f" amount: {any2str(order['origQty'])},"
                                             f" price:{any2str(order['price'])},"
                                             f" status: {order['status']}")
                    if CANCEL_ALL_ORDERS and active_orders and not LOAD_LAST_STATE:
                        answer = await asyncio.to_thread(
                            input,
                            'Are you want cancel all active order for this pair? Y:\n'
                        )
                        if answer.lower() == 'y':
                            self.last_state = False
                            try:
                                res = await send_request(
                                    self.stub.cancel_all_orders,
                                    mr.MarketRequest,
                                    symbol=_symbol
                                )
                                cancel_orders = orjson.loads(res.result)
                                self.message_log('Before start was canceled orders:')
                                for i in cancel_orders:
                                    self.message_log(f"Order: {i['orderId']}, side:{i['side']},"
                                                     f" amount:{any2str(i['origQty'])},"
                                                     f" price:{any2str(i['price'])},"
                                                     f" status:{i['status']}")
                                self.message_log("=" * 64)
                            except GRPCError as ex:
                                self.message_log(f"Exception on cancel All order: {ex.status.name}, {ex.message}")
                        else:
                            [exch_orders_ids.append(int(_o['orderId'])) for _o in active_orders]
                # Init section
                tasks_manage(self.tasks, self.get_exchange_info(send_request, _symbol))
                while not self.info_symbol:
                    await asyncio.sleep(0.1)
                if LOGGING:
                    filters = self.info_symbol.get('filters')
                    for _filter in filters:
                        self.message_log(f"{filters.get(_filter).pop('filterType')}: {filters.get(_filter)}")
                # init Strategy class var
                self.base_asset = self.info_symbol.get('baseAsset')
                self.quote_asset = self.info_symbol.get('quoteAsset')
                if MODE in ('T', 'TC'):
                    # region Get and processing Order book
                    _order_book = await self.send_request(
                        self.stub.fetch_order_book,
                        mr.MarketRequest,
                        symbol=_symbol
                    )
                    self.order_book = order_book_prepare(_order_book)
                    if not self.order_book['bids'] or not self.order_book['asks']:
                        _price = await self.send_request(
                            self.stub.fetch_symbol_price_ticker,
                            mr.MarketRequest,
                            symbol=_symbol
                        )
                        price = _price.to_pydict()
                        self.message_log(f"Not bids or asks for pair {price.get('symbol')},"
                                         f" last known price is {price.get('price')}")
                        amount = self.info_symbol['filters']['lotSize']['minQty']
                        self.order_book['bids'] = self.order_book['bids'] or [[price['price'], amount]]
                        self.order_book['asks'] = self.order_book['asks'] or [[price['price'], amount]]
                    # endregion
                    _ticker = await self.send_request(
                        self.stub.fetch_ticker_price_change_statistics,
                        mr.MarketRequest,
                        symbol=_symbol
                    )
                    self.ticker = _ticker.to_pydict()
                #
                if MODE in ('TC', 'S'):
                    self.session_root = Path(BACKTEST_PATH, f"{ID_EXCHANGE}_{self.symbol}")
                    self.state_file = self.session_root / "saved_state.json"
                    raw_path = self.session_root / "raw"
                    if MODE == 'TC':
                        BACKTEST_PATH.mkdir(parents=True, exist_ok=True)
                        rmtree(self.session_root, ignore_errors=True)
                        self.session_root.mkdir(parents=True, exist_ok=True)
                        raw_path.mkdir(parents=True, exist_ok=True)
                        #
                        copy(PARAMS, Path(self.session_root, Path(PARAMS).name))
                        self.parquet_declare(raw_path)
            #
            else:
                # Init class atr for reuse in next backtest cycle
                raw_path = self.session_root / "raw"
                self.reset_vars()
                self.reset_vars_ex()
            #
            if MODE == 'S':
                self.account = backTestAccount(SAVE_DS)
                self.account.funds.base = {
                    'asset': self.base_asset,
                    'free': AMOUNT_FIRST,
                    'locked': Decimal()
                }
                self.account.funds.quote = {
                    'asset': self.quote_asset,
                    'free': AMOUNT_SECOND,
                    'locked': Decimal()
                }
                self.account.fee_maker = FEE_MAKER
                self.account.fee_taker = FEE_TAKER
                # ticker
                # noinspection PyUnboundLocalVariable
                self.backtest['ticker'] = pq.ParquetFile(Path(raw_path, TICKER_PRKT))
                ticker_first_row = next(self.backtest['ticker'].iter_batches(batch_size=1)).to_pylist()[0]
                self.ticker = orjson.loads(ticker_first_row['row'])
                self.backtest['ticker_index_first'] = ticker_first_row['key']
                # order_book
                self.backtest['order_book'] = pq.ParquetFile(Path(raw_path, ORDER_BOOK_PRKT))
                self.order_book = orjson.loads(
                    next(self.backtest['order_book'].iter_batches(batch_size=1)).to_pylist()[0]['row']
                )
                # candles
                for i in KLINES_INIT:
                    self.backtest[f"candles_{i.value}"] = pq.ParquetFile(Path(raw_path, f"candles_{i.value}.parquet"))

            await self.buffered_funds()

            restore_state = False
            if self.last_state:
                if not LOAD_LAST_STATE:
                    answer = await asyncio.to_thread(
                        input,
                        'Restore saved state after restart? Y:\n'
                    )
                    if answer.lower() == 'y':
                        restore_state = True
                else:
                    restore_state = True

                if not restore_state:
                    self.last_state = False

            is_backtest_with_state = (
                    not self.last_state
                    and MODE not in ('T', 'TC')
                    and self.load_strategy_state(self.state_file, probe=True)
            )

            check_funds = not (restore_state or is_backtest_with_state)
            await self.init(check_funds=check_funds)

            if self.last_state:
                self.message_log("Load saved state after restart", color=Style.GREEN)
                self.load_strategy_state(LAST_STATE_FILE)
                [self.trades.append(PrivateTrade(trade)) for trade in load_from_csv()]

                if self.command == "stopped":
                    await asyncio.to_thread(
                        input,
                        'Saved state was "stopped". Press Enter for continue or Ctrl-Z for Cancel\n'
                    )
                    self.command = None
            else:
                if MODE in ('T', 'TC'):
                    if GRID_ONLY and LOAD_LAST_STATE:
                        pass  # Auto start
                    else:
                        await asyncio.to_thread(
                            input,
                            'Press Enter for Start or Ctrl-Z for Cancel\n'
                        )
                else:
                    # Set initial local time from backtest data
                    self.time_operational['new'] = self.backtest['ticker_index_first'] / 1000
                    self.get_buffered_funds_last_time = self.get_time()
                    self.start_time_ms = int(self.get_time() * 1000)
                    self.cycle_time = datetime.now(timezone.utc).replace(tzinfo=None)

                    await self.wss_declare()

                    if is_backtest_with_state:
                        self.load_strategy_state(self.state_file)
                        self.cycle_time = datetime.now(timezone.utc).replace(tzinfo=None)
                        self.restore_state_before_backtesting_ex()
                        self.start_collect = True
                    else:
                        tasks_manage(self.tasks, self.start())

            if MODE in ('T', 'TC'):
                if TLG_SERVICE:
                    self.tlg_client = TlgClient(self.tlg_header, TLG_TOKEN, TLG_CHAT_ID)
                    tasks_manage(
                        self.tasks,
                        self.tlg_client.connect(send_init_message=(not GRID_ONLY or LOG_LEVEL == logging.DEBUG))
                    )
                    tasks_manage(self.tasks, self.tlg_get_command())
                await self.wss_init()
                tasks_manage(self.tasks, save_to_csv())
                tasks_manage(self.tasks, self.buffered_orders(), add_done_callback=False)
                if self.session.client.real_market and SAVE_ASSET:
                    tasks_manage(self.tasks, self.save_asset(), add_done_callback=False)
                if MODE == 'TC':
                    tasks_manage(self.tasks, self.backtest_control(), add_done_callback=False)
                if not self.last_state:
                    tasks_manage(self.tasks, self.start())

            tasks_manage(self.tasks, self.heartbeat(self.session), add_done_callback=False)

        except (KeyboardInterrupt, SystemExit):  # NOSONAR
            # noinspection PyProtectedMember, PyUnresolvedReferences
            os._exit(1)

    # region AbstractMethod
    @abstractmethod
    def restore_state_before_backtesting_ex(self, *args, **kwargs):
        raise NotImplementedError

    @abstractmethod
    def save_strategy_state(self, *args, **kwargs):
        raise NotImplementedError

    @abstractmethod
    async def stop(self):
        raise NotImplementedError

    @abstractmethod
    async def on_new_funds(self, *args, **kwargs):
        raise NotImplementedError

    @abstractmethod
    async def on_cancel_order_error_string(self, *args, **kwargs):
        raise NotImplementedError

    @abstractmethod
    async def on_cancel_order_success(self, *args, **kwargs):
        raise NotImplementedError

    @abstractmethod
    async def on_place_order_error(self, *args):
        raise NotImplementedError

    @abstractmethod
    def order_init_exist(self, *args, **kwargs):
        raise NotImplementedError

    @abstractmethod
    async def on_place_order_success(self, *args):
        raise NotImplementedError

    @abstractmethod
    async def on_balance_update_ex(self, *args):
        raise NotImplementedError

    @abstractmethod
    async def on_order_update_ex(self, *args):
        raise NotImplementedError

    @abstractmethod
    async def on_new_ticker(self, *args, **kwargs):
        raise NotImplementedError

    @abstractmethod
    def get_sum_profit(self):
        raise NotImplementedError

    @abstractmethod
    def get_free_assets(self, *args, **kwargs):
        raise NotImplementedError

    @abstractmethod
    def on_new_order_book(self, *args, **kwargs):
        raise NotImplementedError

    @abstractmethod
    async def restore_strategy_state(self):
        raise NotImplementedError

    @abstractmethod
    def load_strategy_state(self, *args, **kwargs):
        raise NotImplementedError

    @abstractmethod
    async def start(self, *args, **kwargs):
        raise NotImplementedError

    @abstractmethod
    async def init(self, *args, **kwargs):
        raise NotImplementedError

    @abstractmethod
    def reset_vars_ex(self):
        raise NotImplementedError

    @abstractmethod
    def scheduler_start(self):
        raise NotImplementedError

    @abstractmethod
    def scheduler_stop(self):
        raise NotImplementedError

    @abstractmethod
    def stable_state_backtest(self):
        raise NotImplementedError

    # endregion


async def save_to_csv() -> None:
    file_name = Path(LAST_STATE_PATH, f"{ID_EXCHANGE}_{SYMBOL}.csv")

    existing_lines = deque(maxlen=TRADES_LIST_LIMIT)
    if file_name.exists() and file_name.stat().st_size > 0:
        async with aiofiles.open(file_name, mode="r", encoding="utf-8") as fr:
            lines = [line.strip() for line in await fr.readlines() if line.strip()]
            existing_lines.extend(lines)

    has_unsaved_changes = False

    async def disk_flusher():
        nonlocal has_unsaved_changes
        while True:
            await asyncio.sleep(WRITE_INTERVAL)
            if has_unsaved_changes:
                async with aiofiles.open(file_name, mode="w", newline='', encoding="utf-8") as _fw:
                    await _fw.write("\n".join(existing_lines) + "\n")
                has_unsaved_changes = False

    flusher_task = asyncio.create_task(disk_flusher())

    try:
        while True:
            row_data = await SAVE_TRADE_QUEUE.get()

            if row_data is None:  # Graceful Shutdown
                SAVE_TRADE_QUEUE.task_done()
                break

            existing_lines.append(",".join(str(x) for x in row_data))
            has_unsaved_changes = True
            SAVE_TRADE_QUEUE.task_done()

    finally:
        flusher_task.cancel()
        if has_unsaved_changes:
            try:
                async with aiofiles.open(file_name, mode="w", newline='', encoding="utf-8") as fw:
                    await fw.write("\n".join(existing_lines) + "\n")
                print("The trade logger successfully flushed remaining data to disk.")
            except Exception as e:
                print(f"Error during final flush: {e}")

    print("The trade logger successfully saved all data and shut down")


def load_from_csv() -> list:
    file_name = Path(LAST_STATE_PATH, f"{ID_EXCHANGE}_{SYMBOL}.csv")
    trades = []

    if file_name.exists() and file_name.stat().st_size > 0:
        with open(file_name, 'r', encoding='utf-8') as f:
            for line in f:
                values = line.strip().split(',')
                if len(values) == 12:
                    trade = {
                        "time": values[1],
                        "isBuyer": values[2] == 'BUY',
                        "isMaker": values[0] == 'TRADE',
                        "orderId": values[3],
                        "id": values[5],
                        "qty": values[10],
                        "price": values[11],
                    }
                    trades.append(trade)

    return trades


def order_book_prepare(_order_book) -> dict:
    raw_bids = _order_book.bids
    raw_asks = _order_book.asks
    return {
        "lastUpdateId": _order_book.last_update_id,
        "bids": [orjson.loads(v) for v in raw_bids],
        "asks": [orjson.loads(v) for v in raw_asks]
    }
