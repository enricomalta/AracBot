# data/api_client.py
import requests
import pandas as pd
import time
import logging
import hmac
import hashlib
from datetime import datetime, timedelta
from urllib.parse import urlencode
from typing import Optional
from config.settings import settings
from data.database import DatabaseManager
from utils.request_helper import RobustRequestSession

logger = logging.getLogger(__name__)

class APIClient:
    def __init__(self, db_manager=None):
        self.base_url = settings.BINANCE_API_URL
        self.market_data_urls = list(dict.fromkeys([self.base_url, *settings.BINANCE_API_FALLBACK_URLS]))
        self.db = db_manager
        # Usar session robusta com retry automático
        self.session = RobustRequestSession(max_retries=3, timeout=10, thread_timeout=15)
        
    def fetch_klines(self, symbol: str, interval: str, limit: int = 500, 
                    start_time: str = None, end_time: str = None) -> pd.DataFrame:
        """
        Busca dados de klines da Binance API com retry automático
        """
        try:
            params = {
                'symbol': symbol,
                'interval': interval,
                'limit': limit
            }
            
            if start_time:
                params['startTime'] = self._parse_timestamp(start_time)
            if end_time:
                params['endTime'] = self._parse_timestamp(end_time)
            
            # A network/provider can block one Binance hostname while allowing
            # another official public market-data endpoint. Do not use these
            # fallbacks for authenticated trading requests.
            for url in self.market_data_urls:
                response = self.session.get_with_timeout(url, params=params, timeout=10)
                if response is None:
                    logger.warning("Market-data endpoint unavailable: %s", url)
                    continue
                data = response.json()
                df = self._parse_klines_data(data)
                logger.debug("Fetched %s candles from %s", len(df), url)
                return df
            logger.error("All Binance market-data endpoints failed for %s: %s", symbol, self.market_data_urls)
            return None
            
        except Exception as e:
            logger.error(f"Error fetching klines for {symbol}: {e}")
            return None
    
    def _parse_klines_data(self, data: list) -> pd.DataFrame:
        """Parse dos dados de klines para DataFrame"""
        columns = [
            'timestamp', 'open', 'high', 'low', 'close', 'volume',
            'close_time', 'quote_asset_volume', 'number_of_trades',
            'taker_buy_base_asset_volume', 'taker_buy_quote_asset_volume', 'ignore'
        ]
        
        df = pd.DataFrame(data, columns=columns)
        
        # Converter tipos
        df['timestamp'] = pd.to_datetime(
            df['timestamp'],
            unit='ms',
            utc=True
        )
        for col in ['open', 'high', 'low', 'close', 'volume']:
            df[col] = df[col].astype(float)
        
        return df[['timestamp', 'open', 'high', 'low', 'close', 'volume']]
    
    def _parse_timestamp(self, timestamp_str: str) -> int:
        """Converte timestamp para milissegundos UTC."""

        if isinstance(timestamp_str, (int, float)):
            return int(timestamp_str)

        dt = pd.to_datetime(timestamp_str, utc=True)

        return int(dt.timestamp() * 1000)
    
    def fetch_multiple_timeframes(self, symbol: str, timeframes: list = None) -> dict:
        """Busca dados para múltiplos timeframes"""
        if timeframes is None:
            timeframes = settings.TIMEFRAMES
        
        timeframe_data = {}
        for tf in timeframes:
            try:
                data = self.fetch_klines(symbol, tf, limit=100)
                if data is not None:
                    timeframe_data[tf] = data
                time.sleep(0.1)  # Rate limiting
            except Exception as e:
                logger.error(f"Error fetching {tf} data: {e}")
        
        return timeframe_data
    
    def get_historical_data(
        self,
        symbol: str,
        timeframe: str,
        start_date: datetime,
        end_date: datetime
    ) -> pd.DataFrame:
        """
        Busca dados históricos completos da Binance.

        Diferente de uma chamada simples a fetch_klines(), esta função
        utiliza paginação para superar o limite de 1000 candles por requisição.
        """

        # Quantidade aproximada esperada para timeframes em horas.
        timeframe_hours = {
            "1m": 1 / 60,
            "3m": 3 / 60,
            "5m": 5 / 60,
            "15m": 15 / 60,
            "30m": 30 / 60,
            "1h": 1,
            "2h": 2,
            "4h": 4,
            "6h": 6,
            "8h": 8,
            "12h": 12,
            "1d": 24,
        }

        interval_hours = timeframe_hours.get(timeframe)

        if interval_hours is not None:
            expected_points = int(
                (end_date - start_date).total_seconds()
                / 3600
                / interval_hours
            )
        else:
            expected_points = 0

        cached_data = pd.DataFrame()

        # ---------------------------------------------------------
        # 1. Tentar cache
        # ---------------------------------------------------------
        if self.db is not None:
            try:
                cached_data = self.db.get_price_data(
                    symbol,
                    timeframe,
                    start_date,
                    end_date
                )

                if (
                    not cached_data.empty
                    and expected_points > 0
                    and len(cached_data) >= expected_points * 0.9
                ):
                    logger.info(
                        "Using cached data for %s %s (%s records)",
                        symbol,
                        timeframe,
                        len(cached_data)
                    )

                    cached_data = (
                        cached_data
                        .sort_values("timestamp")
                        .drop_duplicates(subset=["timestamp"])
                        .reset_index(drop=True)
                    )

                    return cached_data

            except Exception as exc:
                logger.warning(
                    "Database cache unavailable: %s",
                    exc
                )

        # ---------------------------------------------------------
        # 2. Buscar histórico completo com paginação
        # ---------------------------------------------------------
        logger.info(
            "Fetching historical data from Binance for %s %s: %s -> %s",
            symbol,
            timeframe,
            start_date,
            end_date
        )

        print(
            f"Fetching historical data from Binance "
            f"({start_date} -> {end_date})"
        )

        df = self.get_full_historical_data(
            symbol=symbol,
            timeframe=timeframe,
            start_date=start_date,
            end_date=end_date,
            limit_per_request=1000
        )

        # ---------------------------------------------------------
        # 3. Validar resultado
        # ---------------------------------------------------------
        if df is not None and not df.empty:
            df = (
                df
                .sort_values("timestamp")
                .drop_duplicates(subset=["timestamp"])
                .reset_index(drop=True)
            )

            logger.info(
                "Historical data ready: %s candles (%s -> %s)",
                len(df),
                df["timestamp"].iloc[0],
                df["timestamp"].iloc[-1]
            )

            # Proteção contra retorno parcial inesperado
            if expected_points > 0:
                coverage = len(df) / expected_points

                if coverage < 0.9:
                    logger.warning(
                        "Historical dataset may be incomplete: "
                        "%s/%s candles (%.1f%% coverage)",
                        len(df),
                        expected_points,
                        coverage * 100
                    )

            return df

        # ---------------------------------------------------------
        # 4. Fallback para cache
        # ---------------------------------------------------------
        if not cached_data.empty:
            logger.warning(
                "API fetch failed, using cached data (%s records)",
                len(cached_data)
            )

            return (
                cached_data
                .sort_values("timestamp")
                .drop_duplicates(subset=["timestamp"])
                .reset_index(drop=True)
            )

        logger.error(
            "Could not obtain historical data for %s %s",
            symbol,
            timeframe
        )

        return None

    def get_full_historical_data(self, symbol: str, timeframe: str,
                                 start_date: Optional[datetime] = None,
                                 end_date: Optional[datetime] = None,
                                 limit_per_request: int = 1000) -> pd.DataFrame:
        """Coleta série histórica completa via paginação da API."""
        if start_date is None:
            start_date = datetime(2017, 8, 17, 0, 0, 0)
        if end_date is None:
            end_date = datetime.now()

        all_batches = []
        current_start = pd.to_datetime(start_date, utc=True)
        end_ts = pd.to_datetime(end_date, utc=True)

        logger.info(
            f"Fetching full historical data for {symbol} {timeframe} from "
            f"{current_start} to {end_ts}"
        )

        while current_start < end_ts:
            batch = self.fetch_klines(
                symbol=symbol,
                interval=timeframe,
                limit=limit_per_request,
                start_time=current_start.isoformat(),
                end_time=end_ts.isoformat()
            )

            if batch is None or batch.empty:
                logger.warning("No more data returned from API during pagination")
                break

            batch = batch.sort_values('timestamp').drop_duplicates(subset=['timestamp'])
            all_batches.append(batch)

            last_ts = pd.to_datetime(batch['timestamp'].iloc[-1])
            if last_ts <= current_start:
                logger.warning("Pagination stopped to avoid loop (non-increasing timestamp)")
                break

            logger.info(
                f"Fetched batch with {len(batch)} rows "
                f"({batch['timestamp'].iloc[0]} -> {batch['timestamp'].iloc[-1]})"
            )

            if len(batch) < limit_per_request or last_ts >= end_ts:
                break

            current_start = last_ts + timedelta(milliseconds=1)
            time.sleep(0.05)

        if not all_batches:
            return None

        full_df = pd.concat(all_batches, ignore_index=True)
        full_df = full_df.sort_values('timestamp').drop_duplicates(subset=['timestamp'])

        if not full_df.empty:
            if self.db is not None:
                try:
                    self.db.save_price_data(
                        full_df,
                        symbol,
                        timeframe
                    )
                except Exception as e:
                    logger.warning(
                        f"Could not cache full historical dataset: {e}"
                    )

        logger.info(f"Full historical dataset ready: {len(full_df)} rows")
        return full_df
    
    def _generate_signature(self, params: dict) -> str:
        """Gera assinatura HMAC-SHA256 para requisições autenticadas"""
        query_string = urlencode(params)
        signature = hmac.new(
            settings.API_SECRET.encode('utf-8'),
            query_string.encode('utf-8'),
            hashlib.sha256
        ).hexdigest()
        return signature
    
    def _make_authenticated_request(self, method: str, endpoint: str, params: dict = None) -> dict:
        """Faz requisição autenticada para API de trading"""
        if not settings.API_KEY or not settings.API_SECRET:
            logger.error("API keys not configured")
            return None
        
        if params is None:
            params = {}
        
        # Adicionar timestamp
        params['timestamp'] = int(time.time() * 1000)
        
        # Gerar assinatura
        signature = self._generate_signature(params)
        params['signature'] = signature
        
        headers = {
            'X-MBX-APIKEY': settings.API_KEY
        }
        
        trade_base_url = settings.BINANCE_DEMO_TRADE_URL if settings.USE_DEMO else settings.BINANCE_TRADE_URL
        url = f"{trade_base_url}{endpoint}"
        
        try:
            if method.upper() == 'GET':
                response = self.session.get(url, params=params, headers=headers, timeout=10)
            elif method.upper() == 'POST':
                response = self.session.post(url, params=params, headers=headers, timeout=10)
            else:
                logger.error(f"Unsupported HTTP method: {method}")
                return None
            
            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.error(f"Authenticated request failed: {e}")
            return None
    
    def get_account_balance(self) -> dict:
        """Obtém saldo da conta"""
        return self._make_authenticated_request('GET', '/account')
    
    def place_order(self, symbol: str, side: str, order_type: str, quantity: float, 
                   price: float = None, stop_price: float = None) -> dict:
        """Coloca uma ordem de compra/venda"""
        params = {
            'symbol': symbol,
            'side': side.upper(),
            'type': order_type.upper(),
            'quantity': quantity
        }
        
        if price:
            params['price'] = price
        if stop_price:
            params['stopPrice'] = stop_price
        
        return self._make_authenticated_request('POST', '/order', params)

    def place_market_order(self, symbol: str, side: str, quantity: float) -> dict:
        """Places an immediate order; used only after explicit approval or exit rules."""
        return self.place_order(symbol, side, 'MARKET', quantity)
    
    def get_open_orders(self, symbol: str = None) -> list:
        """Obtém ordens abertas"""
        params = {}
        if symbol:
            params['symbol'] = symbol
        return self._make_authenticated_request('GET', '/openOrders', params)
    
    def cancel_order(self, symbol: str, order_id: int) -> dict:
        """Cancela uma ordem"""
        params = {
            'symbol': symbol,
            'orderId': order_id
        }
        return self._make_authenticated_request('DELETE', '/order', params)
