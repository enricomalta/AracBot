# main.py
import logging
import argparse
import math
from datetime import datetime, timedelta, timezone
import time
import pandas as pd
from typing import Optional

from config.settings import settings
from data.database import DatabaseManager
from data.api_client import APIClient
from patterns import PatternRecognitionBot
from ml.validator import PatternMLValidator
from risk.risk_manager import RiskManager
from utils.helpers import setup_logging
from utils.watchdog import BotWatchdog, InactivityDetector
from news.news_sentiment_manager import NewsSentimentManager
from data.market_data_collector import AdvancedMarketDataCollector
from ml.prediction_tracker import PredictionTracker
from ml.feature_engineering import FeatureEngineer

class AdvancedBitcoinPatternTracker:
    def __init__(self):
        log_level_name = str(settings.LOG_LEVEL).upper()
        log_level = getattr(logging, log_level_name, logging.INFO)
        setup_logging(log_level)
        self.logger = logging.getLogger(__name__)
        
        # Initialize components - compartilhar instância do database
        self.db = DatabaseManager()
        self.api_client = APIClient(db_manager=self.db)  # Passar db_manager
        self.pattern_bot = PatternRecognitionBot()
        self.ml_validator = PatternMLValidator()
        self.risk_manager = RiskManager()
        
        # Sentiment Analysis (with kill switch)
        if settings.SENTIMENT_ENABLED:
            self.sentiment_manager = NewsSentimentManager(database_manager=self.db)
            self.logger.info("Sentiment analysis ENABLED (RSS feeds: Google News, CoinDesk, Cointelegraph)")
        else:
            self.sentiment_manager = None
            self.logger.info("Sentiment analysis DISABLED (kill switch activated)")
        
        # ========== NOVOS COMPONENTES PARA MODO LIVE ==========
        self.market_collector = AdvancedMarketDataCollector(self.db)
        self.logger.info("Market data collector initialized")
        
        self.prediction_tracker = PredictionTracker(self.db)
        self.logger.info("Prediction tracker initialized")
        
        
        # Trading state
        self.active_positions = []  # Lista de posições abertas
        self.capital = settings.INITIAL_CAPITAL
        
        # Load ML models
        self._load_ml_models()
    
    def _load_ml_models(self):
        """Loads the immutable model bundle; Functions must never write models."""
        if not self.ml_validator.load_models():
            self.logger.warning("ML bundle unavailable; continuing with rule-based analysis.")

    def run_serverless_cycle(self) -> dict:
        """Runs one bounded hourly analysis. It contains no sleep or infinite loop."""
        now = datetime.now(timezone.utc)
        result = {"started_at": now.isoformat(), "price": None, "suggestions": [], "sales": [], "prediction_id": None}

        current_klines = self.api_client.fetch_klines(settings.SYMBOL, '1m', limit=1)
        if current_klines is None or current_klines.empty:
            raise RuntimeError("Binance did not return a current candle")
        current_price = float(current_klines["close"].iloc[-1])
        result["price"] = current_price

        # Persisted positions replace the old in-memory active_positions list.
        result["sales"] = self._close_persisted_positions(current_price)

        market_data = self.market_collector.save_all_market_data(settings.SYMBOL)
        sources = market_data.get("sources", {})
        oi_ratio = (sources.get("open_interest") or {}).get("oi_current", 1.0)
        funding_rate = (sources.get("funding_rate") or {}).get("funding_rate", 0.0)
        sentiment_score = 0.0
        if self.sentiment_manager:
            try:
                sentiment_score = self.sentiment_manager.get_current_market_sentiment(hours=24, max_news=20).get("score", 0.0)
            except Exception as exc:
                self.logger.warning("Sentiment collection failed: %s", exc)

        historical = self.api_client.fetch_klines(settings.SYMBOL, "1h", limit=100)
        if historical is None or len(historical) < settings.ANALYSIS_WINDOW_CANDLES:
            raise RuntimeError(
                f"Insufficient hourly candles for analysis: got "
                f"{0 if historical is None else len(historical)}, need at least "
                f"{settings.ANALYSIS_WINDOW_CANDLES} (detector and indicator warm-up minimums; "
                f"see docs/ARAC01_BACKEND_STABILIZATION.md)"
            )
        self.db.save_price_data(historical, settings.SYMBOL, "1h")

        features: dict = {}
        feature_df = FeatureEngineer().create_technical_features(historical)
        if not feature_df.empty:
            row = feature_df.iloc[-1]
            def finite_feature(key):
                value = row.get(key, 0)
                return float(value) if pd.notna(value) and math.isfinite(float(value)) else 0.0

            features = {key: finite_feature(key) for key in (
                "rsi_14", "rsi_21", "macd", "macd_hist", "bb_position", "atr", "adx", "obv",
                "volatility_10", "volume_ratio", "returns_5", "returns_10"
            )}
            features.update({"sentiment_score": sentiment_score, "oi_ratio": oi_ratio, "funding_rate": funding_rate})

        # Analysis window sized by detector requirements (docs/ARAC01_BACKEND_
        # STABILIZATION.md): head_shoulders needs 51 candles, triangles 44,
        # flags 36, double top/bottom 31 and MACD features 34. Signals found
        # deep in the window are persisted as telemetry context; only signals
        # detected within SIGNAL_FRESHNESS_CANDLES of the newest candle may
        # become trade suggestions, so historical patterns are never treated
        # as current opportunities.
        analysis_window = historical.tail(settings.ANALYSIS_WINDOW_CANDLES)
        signals = self.pattern_bot.analyze_market(analysis_window) or []
        window_len = len(analysis_window)
        for signal in signals:
            confidence = float(signal.get("confidence", 0))
            pattern = signal.get("pattern", "unknown")
            signal_type = signal.get("signal", "unknown").lower()
            signal_index = int(signal.get("index", -1))
            if 0 <= signal_index < window_len:
                signal_timestamp = analysis_window.iloc[signal_index]["timestamp"].to_pydatetime()
                signal_price = float(signal.get("price", current_price) or current_price)
                market_context = analysis_window.iloc[max(0, signal_index - 9):signal_index + 1].to_dict()
            else:
                # Defensive fallback for malformed detector output.
                signal_timestamp = now
                signal_price = current_price
                market_context = historical.tail(10).to_dict()
            self.db.save_signal_for_analysis({"timestamp": signal_timestamp, "pattern": pattern, "confidence": confidence,
                                              "signal": signal_type, "price": signal_price,
                                              "market_data": market_context})
            # No signal is allowed to buy by itself. A buy becomes a durable human-review suggestion.
            if signal_type != "buy" or confidence < settings.MIN_CONFIDENCE:
                continue
            # Freshness guard: a pattern completed long ago is historical
            # context, not a current opportunity.
            signal_lag = window_len - 1 - max(signal_index, 0)
            if signal_lag > settings.SIGNAL_FRESHNESS_CANDLES:
                continue
            position_size = self.risk_manager.calculate_position_size(confidence, 0.02, pattern)
            if position_size <= 0:
                continue
            entry_price = current_price
            quantity = round(position_size / entry_price, 6)
            if quantity <= 0:
                continue
            suggestion = {"dedupe_key": f"{settings.SYMBOL}:{pattern}:buy:{signal_timestamp.isoformat()}", "symbol": settings.SYMBOL,
                          "pattern": pattern, "confidence": confidence, "entry_price": entry_price,
                          "position_size": position_size, "quantity": quantity,
                          "stop_loss": self.risk_manager.calculate_stop_loss(entry_price, "buy", 0.02),
                          "take_profit": self.risk_manager.calculate_take_profit(entry_price, "buy", pattern),
                          "context": {"signal": signal, "features": features, "sentiment_score": sentiment_score,
                                      "oi_ratio": oi_ratio, "funding_rate": funding_rate}}
            suggestion_id = self.db.create_purchase_suggestion(suggestion)
            if suggestion_id:
                suggestion["id"] = suggestion_id
                self._notify_webhook("purchase_suggestion", suggestion)
                result["suggestions"].append(suggestion)

        prediction = self._predict_direction(current_price, features, sentiment_score)
        if features:
            result["prediction_id"] = self.prediction_tracker.create_prediction(
                timeframe="24h", prediction_type="direction", predicted_direction=prediction["direction"],
                target_price=prediction["target_price"], confidence=prediction["confidence"], model_type="ensemble",
                features_dict=features, sentiment_score=sentiment_score, oi_ratio=oi_ratio, funding_rate=funding_rate)
        result["completed_at"] = datetime.now(timezone.utc).isoformat()
        return result

    def _close_persisted_positions(self, current_price: float) -> list[dict]:
        sales = []
        for position in self.db.get_open_positions():
            reason = "stop_loss" if current_price <= position["stop_loss"] else ("take_profit" if current_price >= position["take_profit"] else None)
            if not reason:
                continue
            if not settings.ENABLE_LIVE_TRADING:
                self.logger.warning("Exit for position %s detected but live trading is disabled", position["id"])
                continue
            claimed = self.db.claim_position_for_exit(position["id"])
            if not claimed:
                continue
            try:
                order = self.api_client.place_market_order(claimed["symbol"], "SELL", float(claimed["quantity"]))
                if not order or "orderId" not in order:
                    raise RuntimeError(f"Automatic sale failed for position {claimed['id']}")
                closed = self.db.close_position(claimed["id"], current_price, str(order["orderId"]), reason)
            except Exception:
                self.db.release_position_exit(claimed["id"])
                raise
            if closed:
                self.db.save_trade_result({"timestamp": claimed["created_at"], "pattern": claimed["pattern"], "signal_type": "buy",
                    "entry_price": claimed["entry_price"], "position_size": claimed["position_size"], "profit": closed["profit_loss"],
                    "result": "win" if closed["profit_loss"] > 0 else "loss", "exit_reason": reason})
                self._notify_webhook("sale", closed)
                sales.append(closed)
        return sales

    def _notify_webhook(self, event: str, data: dict) -> None:
        if not settings.ALERT_WEBHOOK_URL:
            return
        import requests
        if event == "purchase_suggestion":
            content = f"🟢 SUGESTÃO DE COMPRA #{data['id']}: {data['quantity']:.6f} {data['symbol']} @ ${data['entry_price']:,.2f} | stop ${data['stop_loss']:,.2f} | alvo ${data['take_profit']:,.2f}"
        else:
            content = f"🔴 VENDA AUTOMÁTICA #{data['id']}: {data['quantity']:.6f} {data['symbol']} @ ${data['exit_price']:,.2f} | P&L ${data['profit_loss']:,.2f} | {data['exit_reason']}"
        try:
            requests.post(settings.ALERT_WEBHOOK_URL, json={"event": event, "content": content, "data": data}, timeout=10).raise_for_status()
        except Exception as exc:
            self.logger.error("Webhook notification failed: %s", exc)
    
    def run_paper_trading(self, duration_hours: int = 1):
        """Executa paper trading (simulação) realista com dados históricos"""
        self.logger.info(f"Starting realistic paper trading simulation for {duration_hours} hours...")
        
        # Buscar dados históricos para simulação realista
        end_date = datetime.now()
        start_date = end_date - timedelta(hours=duration_hours + 24)  # +24h para buffer
        
        self.logger.info(f"Fetching historical data from {start_date} to {end_date}")
        historical_data = self.api_client.get_historical_data(
            settings.SYMBOL, '1h', start_date, end_date
        )
        
        if historical_data is None or len(historical_data) < 20:  # Reduzido de 100 para 20
            self.logger.error("Failed to fetch sufficient historical data for realistic simulation")
            return
        
        self.logger.info(f"Fetched {len(historical_data)} historical candles for simulation")
        
        capital = settings.INITIAL_CAPITAL
        trades = []
        active_trade = None  # Trade pendente
        simulation_index = 10  # Começar após dados suficientes para análise (reduzido de 50)
        
        print(f"Realistic paper trading simulation")
        print(f"Initial capital: ${capital:.2f}")
        print(f"Using {len(historical_data)} historical candles")
        
        self.logger.info(f"Starting realistic paper trading simulation")
        self.logger.info(f"Initial capital: ${capital:.2f}")
        logging.getLogger().handlers[0].flush()
        
        while simulation_index < len(historical_data) - 1:
            current_data = historical_data.iloc[:simulation_index + 1]  # Dados até agora
            
            # Verificar trade ativo
            if active_trade:
                current_price = historical_data.iloc[simulation_index]['close']
                
                # Verificar se atingiu stop loss ou take profit
                if active_trade['signal_type'] == 'buy':
                    if current_price <= active_trade['stop_loss']:
                        # Stop loss atingido
                        exit_price = active_trade['stop_loss']
                        if active_trade['entry_price'] != 0:
                            profit = (exit_price - active_trade['entry_price']) / active_trade['entry_price'] * active_trade['position_size']
                        else:
                            self.logger.error(f"Entry price is zero for trade: {active_trade}")
                            profit = 0
                        result = 'loss'
                    elif current_price >= active_trade['take_profit']:
                        # Take profit atingido
                        exit_price = active_trade['take_profit']
                        if active_trade['entry_price'] != 0:
                            profit = (exit_price - active_trade['entry_price']) / active_trade['entry_price'] * active_trade['position_size']
                        else:
                            self.logger.error(f"Entry price is zero for trade: {active_trade}")
                            profit = 0
                        result = 'win'
                    else:
                        # Trade ainda ativo
                        simulation_index += 1
                        continue
                else:  # sell
                    if current_price >= active_trade['stop_loss']:
                        # Stop loss atingido
                        exit_price = active_trade['stop_loss']
                        if active_trade['entry_price'] != 0:
                            profit = (active_trade['entry_price'] - exit_price) / active_trade['entry_price'] * active_trade['position_size']
                        else:
                            self.logger.error(f"Entry price is zero for trade: {active_trade}")
                            profit = 0
                        result = 'loss'
                    elif current_price <= active_trade['take_profit']:
                        # Take profit atingido
                        exit_price = active_trade['take_profit']
                        if active_trade['entry_price'] != 0:
                            profit = (active_trade['entry_price'] - exit_price) / active_trade['entry_price'] * active_trade['position_size']
                        else:
                            self.logger.error(f"Entry price is zero for trade: {active_trade}")
                            profit = 0
                        result = 'win'
                    else:
                        # Trade ainda ativo
                        simulation_index += 1
                        continue
                
                # Fechar trade
                capital += profit
                trade = {
                    'timestamp': str(historical_data.iloc[simulation_index]['timestamp']),
                    'pattern': active_trade['pattern'],
                    'signal_type': active_trade['signal_type'],
                    'entry_price': active_trade['entry_price'],
                    'exit_price': exit_price,
                    'position_size': active_trade['position_size'],
                    'profit': profit,
                    'result': result,
                    'duration_candles': simulation_index - active_trade['entry_index']
                }
                trades.append(trade)
                
                print(f"Closed trade: {active_trade['pattern']} {active_trade['signal_type']} "
                      f"entry ${active_trade['entry_price']:.2f}, exit ${exit_price:.2f}, "
                      f"profit ${profit:.2f}, capital now ${capital:.2f}")
                
                self.logger.info(f"Closed trade: {active_trade['pattern']} {active_trade['signal_type']} "
                                 f"entry ${active_trade['entry_price']:.2f}, exit ${exit_price:.2f}, "
                                 f"profit ${profit:.2f}, capital now ${capital:.2f}")
                logging.getLogger().handlers[0].flush()
                
                active_trade = None
                simulation_index += 1
                continue
            
            # Procurar novos sinais se não há trade ativo
            if len(current_data) >= 20:  # Mantém 20 para dados limitados
                signals = self.pattern_bot.analyze_market(current_data)
                
                if signals:
                    # Salvar sinais para análise
                    for s in signals:
                        signal_data = {
                            'timestamp': str(historical_data.iloc[simulation_index]['timestamp']),
                            'pattern': s['pattern'],
                            'confidence': s.get('confidence', 0),
                            'signal': s.get('signal', 'unknown'),
                            'price': s.get('price', historical_data.iloc[simulation_index]['close']),
                            'market_data': current_data.tail(10).to_dict()
                        }
                        self.db.save_signal_for_analysis(signal_data)
                
                # Tentar abrir trade com primeiro sinal válido
                for signal in signals:
                    if signal['confidence'] >= settings.MIN_CONFIDENCE:
                        # Atualizar capital no RiskManager
                        self.risk_manager.update_capital(capital)
                        
                        entry_price = historical_data.iloc[simulation_index]['close']
                        try:
                            position_size = self.risk_manager.calculate_position_size(
                                signal['confidence'], 0.02, signal['pattern']
                            )
                        except Exception as e:
                            self.logger.error(f"Erro ao calcular position_size: {str(e)}")
                            self.logger.error(f"Parâmetros: confidence={signal['confidence']}, risk=0.02, pattern={signal['pattern']}")
                            position_size = 0
                        
                        if position_size > 0:
                            stop_loss = self.risk_manager.calculate_stop_loss(
                                entry_price, signal['signal'], 0.02
                            )
                            take_profit = self.risk_manager.calculate_take_profit(
                                entry_price, signal['signal'], signal['pattern']
                            )
                            
                            # Abrir trade
                            active_trade = {
                                'pattern': signal['pattern'],
                                'signal_type': signal['signal'],
                                'entry_price': entry_price,
                                'stop_loss': stop_loss,
                                'take_profit': take_profit,
                                'position_size': position_size,
                                'entry_index': simulation_index
                            }
                            
                            print(f"Opened trade: {signal['pattern']} {signal['signal']} "
                                  f"at ${entry_price:.2f}, stop ${stop_loss:.2f}, target ${take_profit:.2f}")
                            
                            self.logger.info(f"Opened trade: {signal['pattern']} {signal['signal']} "
                                             f"at ${entry_price:.2f}, stop ${stop_loss:.2f}, target ${take_profit:.2f}")
                            logging.getLogger().handlers[0].flush()
                            
                            break  # Só 1 trade por vez
            
            simulation_index += 1
        
        # Fechar trade ativo se chegou ao fim
        if active_trade:
            exit_price = historical_data.iloc[-1]['close']
            if active_trade['signal_type'] == 'buy':
                if active_trade['entry_price'] != 0:
                    profit = (exit_price - active_trade['entry_price']) / active_trade['entry_price'] * active_trade['position_size']
                else:
                    self.logger.error(f"Entry price is zero for final trade: {active_trade}")
                    profit = 0
            else:
                if active_trade['entry_price'] != 0:
                    profit = (active_trade['entry_price'] - exit_price) / active_trade['entry_price'] * active_trade['position_size']
                else:
                    self.logger.error(f"Entry price is zero for final trade: {active_trade}")
                    profit = 0
            
            capital += profit
            result = 'win' if profit > 0 else 'loss'
            
            trade = {
                'timestamp': str(historical_data.iloc[-1]['timestamp']),
                'pattern': active_trade['pattern'],
                'signal_type': active_trade['signal_type'],
                'entry_price': active_trade['entry_price'],
                'exit_price': exit_price,
                'position_size': active_trade['position_size'],
                'profit': profit,
                'result': result,
                'duration_candles': len(historical_data) - 1 - active_trade['entry_index']
            }
            trades.append(trade)
            
            print(f"Closed final trade: {active_trade['pattern']} {active_trade['signal_type']} "
                  f"entry ${active_trade['entry_price']:.2f}, exit ${exit_price:.2f}, "
                  f"profit ${profit:.2f}, capital now ${capital:.2f}")
        
        # Resumo final
        winning_trades = [t for t in trades if t['result'] == 'win']
        total_profit = sum(t['profit'] for t in trades)
        win_rate = f"{len(winning_trades)/len(trades)*100:.1f}%" if trades else "0%"
        avg_duration = f"{sum(t['duration_candles'] for t in trades)/len(trades):.1f}" if trades else "0"
        
        summary = f"""
=== REALISTIC PAPER TRADING RESULTS ===
Total Trades: {len(trades)}
Winning Trades: {len(winning_trades)}
Win Rate: {win_rate}
Total Profit: ${total_profit:.2f}
Final Capital: ${capital:.2f}
Average Trade Duration: {avg_duration} candles
"""
        print(summary)
        self.logger.info(summary)
        logging.getLogger().handlers[0].flush()
        
    def retrain_ml_with_collected_data(self, retrain_days=None):
        """Retreina modelos ML com dados de sinais coletados"""
        self.logger.info("Retraining ML models with collected signal data...")
        
        # Buscar sinais coletados
        collected_signals = self.db.get_collected_signals()

        # Filtrar janela de treinamento (dias)
        if retrain_days is None:
            retrain_days = settings.RETRAIN_WINDOW_DAYS

        if retrain_days and retrain_days > 0 and not collected_signals.empty:
            collected_signals['timestamp'] = pd.to_datetime(collected_signals['timestamp'], errors='coerce')
            cutoff = datetime.now() - timedelta(days=retrain_days)
            collected_signals = collected_signals[collected_signals['timestamp'] >= cutoff]
            self.logger.info(
                f"Retrain window applied: last {retrain_days} days (cutoff: {cutoff.strftime('%Y-%m-%d %H:%M:%S')})"
            )
        
        if collected_signals.empty:
            self.logger.warning("No collected signals found for retraining")
            return
        
        self.logger.info(f"Found {len(collected_signals)} collected signals for retraining")

        # Resumo para evitar spam de log e facilitar auditoria dos dados
        try:
            collected_signals['timestamp'] = collected_signals['timestamp'].astype(str)
            min_ts = collected_signals['timestamp'].min()
            max_ts = collected_signals['timestamp'].max()
            self.logger.info(f"Collected signals period: {min_ts} -> {max_ts}")

            by_pattern = (
                collected_signals.groupby(['pattern', 'signal'])
                .size()
                .reset_index(name='count')
                .sort_values('count', ascending=False)
            )
            for _, row in by_pattern.iterrows():
                self.logger.info(
                    f"Pattern summary: {row['pattern']} ({row['signal']}) -> {int(row['count'])} signals"
                )

            sample = collected_signals.tail(5)
            for _, signal in sample.iterrows():
                self.logger.info(
                    f"Sample signal: {signal['timestamp']} | {signal['pattern']} "
                    f"({signal['signal']}) conf {signal['confidence']:.2f} at ${signal['price']:.2f}"
                )
        except Exception as e:
            self.logger.warning(f"Could not generate retrain summary: {e}")
        
        # TODO: Implementar retreinamento real
        self.logger.info("ML retraining completed (placeholder)")
    
    def run_live_monitoring(self, duration_hours: int = 24):
        """Deprecated compatibility wrapper: daemon monitoring was removed."""
        self.logger.warning("Continuous monitoring was removed; running one serverless cycle instead.")
        return self.run_serverless_cycle()

        """Executa monitoramento ao vivo do mercado"""
        self.logger.info(f"Starting live monitoring for {duration_hours} hours...")
        
        end_time = datetime.now() + timedelta(hours=duration_hours)
        last_check = datetime.now() - timedelta(minutes=10)  # Forçar primeira verificação
        last_sentiment_check = datetime.now() - timedelta(minutes=60)  # Atualizar sentimento a cada hora
        current_market_sentiment = None
        
        # Rastrear sinais já detectados para evitar duplicatas
        detected_signals = set()  # Usar tupla (pattern, timestamp_key) como chave
        
        print(f"🚀 Starting Bitcoin Pattern Tracker - Live Monitoring")
        print(f"⏰ Duration: {duration_hours} hours (until {end_time.strftime('%Y-%m-%d %H:%M:%S')})")
        print(f"📊 Symbol: {settings.SYMBOL}")
        print(f"🔄 Check interval: {settings.CHECK_INTERVAL} seconds")
        
        # Status do sentiment analysis
        if settings.SENTIMENT_ENABLED:
            print(f"📰 Sentiment Analysis: ✅ ENABLED (will check news hourly)")
        else:
            print(f"📰 Sentiment Analysis: ❌ DISABLED (kill switch activated)")
        
        # print("=" * 60)
        
        try:
            while datetime.now() < end_time:
                current_time = datetime.now()
                
                # Atualizar sentimento de mercado a cada hora (se habilitado)
                if settings.SENTIMENT_ENABLED and (current_time - last_sentiment_check).total_seconds() >= 3600:  # 1 hora
                    print(f"\n📰 Updating market sentiment...")
                    current_market_sentiment = self.sentiment_manager.get_current_market_sentiment(
                        hours=24, max_news=50
                    )
                    print(self.sentiment_manager.get_recent_news_summary())
                    last_sentiment_check = current_time
                
                # Verificar se é hora de fazer análise
                if (current_time - last_check).total_seconds() >= settings.CHECK_INTERVAL:
                    print(f"\n🔍 [{current_time.strftime('%H:%M:%S')}] Checking for patterns...")
                    
                    # Buscar apenas dados recentes do mercado (últimas 48 horas)
                    # Focar em dados frescos para detectar padrões atuais
                    print(f"  📡 Fetching fresh market data from API...")
                    historical_data = self.api_client.fetch_klines(
                        settings.SYMBOL, '1h',
                        start_time=(current_time - timedelta(hours=48)).isoformat(),  # Apenas 48h recentes
                        end_time=current_time.isoformat(),
                        limit=50  # Suficiente para análise de padrões recentes
                    )
                    
                    if historical_data is not None and len(historical_data) >= 20:
                        # Log para verificar se os dados estão atualizados
                        latest_price = historical_data.iloc[-1]['close']
                        latest_timestamp = historical_data.iloc[-1]['timestamp']
                        print(f"  📊 Latest data: {latest_timestamp} | Price: ${latest_price:.2f}")
                        
                        # Analisar padrões apenas nos dados mais recentes (últimas 24 velas = 24h)
                        # Isso garante que estamos analisando movimento de mercado atual
                        recent_data = historical_data.tail(24)  # Focar nas últimas 24 horas
                        print(f"  📊 Analyzing {len(recent_data)} recent candles (last 24h)")
                        
                        signals = self.pattern_bot.analyze_market(recent_data)
                        print(f"  🔍 Pattern analysis completed, checking {len(signals)} signals")
                        
                        if signals:
                            print(f"📈 Found {len(signals)} potential signals in recent data:")
                            for sig in signals[:3]:  # Mostrar primeiros 3 sinais para debug
                                print(f"    - {sig.get('pattern', 'unknown')} ({sig.get('signal', 'unknown')}) conf {sig.get('confidence', 0):.2f} at index {sig.get('index', -1)}")
                            
                            # Filtrar sinais válidos e verificar se são realmente novos
                            valid_signals = []
                            for signal in signals:
                                confidence = signal.get('confidence', 0)
                                if confidence >= settings.MIN_CONFIDENCE:
                                    # Verificar se o sinal é realmente recente (nos últimos dados)
                                    signal_index = signal.get('index', 0)
                                    if signal_index >= len(recent_data) - 5:  # Apenas sinais das últimas 5 velas
                                        pattern = signal.get('pattern', 'unknown')
                                        
                                        # Criar chave única baseada no padrão e timestamp exato da vela
                                        try:
                                            signal_timestamp = recent_data.iloc[signal_index]['timestamp']
                                            signal_key = (pattern, signal_timestamp.strftime('%Y-%m-%d %H:%M'))
                                            
                                            # Verificar se já detectamos este sinal específico
                                            if signal_key not in detected_signals:
                                                valid_signals.append(signal)
                                                detected_signals.add(signal_key)
                                                print(f"    🔍 Signal timestamp: {signal_timestamp}")
                                        except (IndexError, AttributeError) as e:
                                            print(f"    ⚠️ Error processing signal timestamp: {e}")
                                            # Fallback se não conseguir timestamp
                                            current_minute = current_time.replace(second=0, microsecond=0)
                                            signal_key = (pattern, current_minute.strftime('%Y-%m-%d %H:%M'))
                                            if signal_key not in detected_signals:
                                                valid_signals.append(signal)
                                                detected_signals.add(signal_key)
                            
                            if valid_signals:
                                for signal in valid_signals:
                                    confidence = signal.get('confidence', 0)
                                    pattern = signal.get('pattern', 'unknown')
                                    signal_type = signal.get('signal', 'unknown')
                                    
                                    print(f"  ✅ FRESH {pattern.upper()} signal ({signal_type}) - Confidence: {confidence:.2f}")
                                    
                                    # Salvar sinal para análise
                                    signal_data = {
                                        'timestamp': str(current_time),
                                        'pattern': pattern,
                                        'confidence': confidence,
                                        'signal': signal_type,
                                        'price': recent_data.iloc[-1]['close'],
                                        'market_data': recent_data.tail(10).to_dict()
                                    }
                                    self.db.save_signal_for_analysis(signal_data)
                                    
                                    # Executar trade ao vivo se não há posições abertas
                                    if not self.active_positions and settings.API_KEY and settings.API_SECRET:
                                        # Verificar sentimento antes de executar trade (se habilitado)
                                        if settings.SENTIMENT_ENABLED and self.sentiment_manager:
                                            trade_decision = self.sentiment_manager.should_trade(
                                                signal_type=signal_type,
                                                current_sentiment=current_market_sentiment
                                            )
                                            
                                            if trade_decision['should_trade']:
                                                # Ajustar confiança baseado no sentimento
                                                adjusted_confidence = min(1.0, confidence + trade_decision['confidence_adjustment'])
                                                print(f"  💡 Sentiment analysis: {trade_decision['reason']}")
                                                print(f"  📊 Adjusted confidence: {confidence:.2f} -> {adjusted_confidence:.2f}")
                                                
                                                self._execute_live_trade(signal, recent_data.iloc[-1]['close'], adjusted_confidence)
                                            else:
                                                print(f"  🚫 Trade blocked by sentiment analysis: {trade_decision['reason']}")
                                                self.logger.info(f"Trade blocked by sentiment: {trade_decision['reason']}")
                                        else:
                                            # Sentiment desabilitado - executar trade normalmente
                                            self._execute_live_trade(signal, recent_data.iloc[-1]['close'], confidence)
                                    elif not settings.API_KEY:
                                        print("  ⚠️  API keys not configured - running in monitoring mode only")
                                    
                                    self.logger.info(f"Valid signal detected: {pattern} ({signal_type}) conf {confidence:.2f}")
                            else:
                                print("  ❌ No fresh signals detected in recent market data")
                        else:
                            print("  📊 No patterns detected in recent market data")
                    else:
                        if historical_data is not None:
                            print(f"  ⚠️  Insufficient data for analysis ({len(historical_data)} records, need 20+)")
                        else:
                            print("  ❌ No market data available")
                    
                    # Verificar posições abertas para possível fechamento
                    self._check_and_close_positions(recent_data.iloc[-1]['close'])
                    
                    last_check = current_time
                
                # Pequena pausa para não sobrecarregar CPU
                time.sleep(1)
                
                # Verificar se ainda há tempo
                if datetime.now() >= end_time:
                    break
                    
        except KeyboardInterrupt:
            print("\n⏹️  Monitoring interrupted by user")
            self.logger.info("Live monitoring interrupted by user")
        except Exception as e:
            print(f"\n❌ Error during live monitoring: {str(e)}")
            self.logger.error(f"Live monitoring failed: {str(e)}")
        
        print(f"\n🏁 Live monitoring completed at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        self.logger.info("Live monitoring completed")
    
    def run_backtest(self, days: int = 30, start_date_str: str = None, end_date_str: str = None):
        """Executa backtest com dados históricos"""
        self.logger.info(f"Running backtest...")
        
        if start_date_str and end_date_str:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d %H:%M:%S')
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d %H:%M:%S')
        else:
            end_date = datetime.now().replace(minute=0, second=0, microsecond=0)
            start_date = (end_date - timedelta(days=days)).replace(minute=0, second=0, microsecond=0)
        
        self.logger.info(f"Fetching data from {start_date} to {end_date}")
        historical_data = self.api_client.get_historical_data(
            settings.SYMBOL, '1h', start_date, end_date
        )
        
        self.logger.info(f"Fetched {len(historical_data) if historical_data is not None else 0} data points")
        
        if historical_data is not None:
            from analysis.backtester import Backtester
            backtester = Backtester(db_manager=self.db)
            results = backtester.run_backtest(historical_data)
            
            if 'error' in results:
                self.logger.error(f"Backtest Error: {results['error']}")
                return None
            
            self.logger.info("=== BACKTEST RESULTS ===")
            self.logger.info(f"Total Trades: {results['total_trades']}")
            self.logger.info(f"Winning Trades: {results['winning_trades']}")
            self.logger.info(f"Losing Trades: {results['losing_trades']}")
            self.logger.info(f"Win Rate: {results['win_rate']:.2%}")
            self.logger.info(f"Total Return: ${results['total_return']:.2f}")
            self.logger.info(f"Return %: {results['return_percent']:.2f}%")
            self.logger.info(f"Sharpe Ratio: {results['sharpe_ratio']:.2f}")
            self.logger.info(f"Max Drawdown: {results['max_drawdown']:.2f}%")
            self.logger.info(f"Profit Factor: {results['profit_factor']:.2f}")
            self.logger.info(f"Average Trade Return: ${results['avg_trade_return']:.2f}")
            self.logger.info(f"Final Capital: ${results['final_capital']:.2f}")
            
            self.logger.info("=== PERFORMANCE BY PATTERN ===")
            for pattern, metrics in results['by_pattern'].items():
                self.logger.info(f"{pattern}:")
                self.logger.info(f"  Count: {metrics['count']}")
                self.logger.info(f"  Win Rate: {metrics['win_rate']:.2%}")
                self.logger.info(f"  Avg Profit: ${metrics['avg_profit']:.2f}")
                self.logger.info(f"  Total Profit: ${metrics['total_profit']:.2f}")
            
            # print("========================")
            
            return results
        else:
            self.logger.error("Failed to fetch historical data for backtest")
            return None
    
    def show_performance_report(self):
        """Mostra relatório de performance"""
        from analysis.performance import PerformanceAnalyzer
        performance_analyzer = PerformanceAnalyzer(self.db)
        report = performance_analyzer.generate_performance_report()
        print(report)
        
        # Generate charts
        performance_analyzer.plot_performance_charts()
    
    def _execute_live_trade(self, signal: dict, current_price: float, confidence: float):
        """Legacy hook deliberately disabled: signals may never place a buy."""
        self.logger.warning(
            "Direct order from signal blocked. Create a trade_suggestion and use /api/approve-purchase instead."
        )
        return

        """Executa um trade ao vivo baseado no sinal"""
        try:
            # Calcular tamanho da posição
            self.risk_manager.update_capital(self.capital)
            position_size = self.risk_manager.calculate_position_size(
                confidence, 0.02, signal['pattern']
            )
            
            if position_size <= 0:
                print(f"  ❌ Position size too small: ${position_size:.2f}")
                return
            
            # Calcular stop loss e take profit
            stop_loss = self.risk_manager.calculate_stop_loss(current_price, signal['signal'], 0.02)
            take_profit = self.risk_manager.calculate_take_profit(current_price, signal['signal'], signal['pattern'])
            
            # Para ordens limit, usar preço ligeiramente melhor
            if signal['signal'] == 'buy':
                order_price = current_price * 0.999  # 0.1% melhor
                quantity = position_size / order_price
            else:  # sell (short)
                order_price = current_price * 1.001  # 0.1% pior
                quantity = position_size / order_price
            
            # Arredondar quantidade para precisão do BTC (6 casas decimais)
            quantity = round(quantity, 6)
            
            print(f"  📈 Executing {signal['signal'].upper()} order: {quantity:.6f} BTC at ${order_price:.2f}")
            print(f"  🎯 Stop Loss: ${stop_loss:.2f}, Take Profit: ${take_profit:.2f}")
            
            # Colocar ordem limit
            order_result = self.api_client.place_order(
                settings.SYMBOL, 
                signal['signal'], 
                'LIMIT', 
                quantity, 
                price=order_price
            )
            
            if order_result and 'orderId' in order_result:
                # Registrar posição aberta
                position = {
                    'order_id': order_result['orderId'],
                    'pattern': signal['pattern'],
                    'signal': signal['signal'],
                    'entry_price': order_price,
                    'quantity': quantity,
                    'stop_loss': stop_loss,
                    'take_profit': take_profit,
                    'confidence': confidence,
                    'timestamp': datetime.now(),
                    'status': 'pending'  # aguardando execução
                }
                self.active_positions.append(position)
                print(f"  ✅ Order placed successfully! Order ID: {order_result['orderId']}")
            else:
                print("  ❌ Failed to place order")
                
        except Exception as e:
            print(f"  ❌ Error executing trade: {str(e)}")
            self.logger.error(f"Trade execution failed: {str(e)}")
    
    def _check_and_close_positions(self, current_price: float):
        """Verifica posições abertas e fecha se necessário"""
        positions_to_remove = []
        
        for position in self.active_positions:
            try:
                # Verificar se atingiu stop loss ou take profit
                if position['signal'] == 'buy':
                    if current_price <= position['stop_loss']:
                        # Stop loss atingido
                        self._close_position(position, current_price, 'stop_loss')
                        positions_to_remove.append(position)
                    elif current_price >= position['take_profit']:
                        # Take profit atingido
                        self._close_position(position, current_price, 'take_profit')
                        positions_to_remove.append(position)
                else:  # sell
                    if current_price >= position['stop_loss']:
                        # Stop loss atingido (preço subiu)
                        self._close_position(position, current_price, 'stop_loss')
                        positions_to_remove.append(position)
                    elif current_price <= position['take_profit']:
                        # Take profit atingido (preço caiu)
                        self._close_position(position, current_price, 'take_profit')
                        positions_to_remove.append(position)
                        
            except Exception as e:
                self.logger.error(f"Error checking position: {str(e)}")
        
        # Remover posições fechadas
        for pos in positions_to_remove:
            self.active_positions.remove(pos)

    def _close_position(self, position: dict, exit_price: float, reason: str):
        """Fecha uma posição"""
        try:
            # Calcular P&L
            if position['signal'] == 'buy':
                profit_loss = (exit_price - position['entry_price']) / position['entry_price'] * position['quantity'] * position['entry_price']
            else:  # sell
                profit_loss = (position['entry_price'] - exit_price) / position['entry_price'] * position['quantity'] * position['entry_price']
            
            self.capital += profit_loss
            
            print(f"  🔒 Closed {position['signal'].upper()} position: Entry ${position['entry_price']:.2f}, Exit ${exit_price:.2f}")
            print(f"  💰 P&L: ${profit_loss:.2f}, New Capital: ${self.capital:.2f}")
            
            # Salvar no banco para análise
            trade_data = {
                'timestamp': str(position['timestamp']),
                'pattern': position['pattern'],
                'signal_type': position['signal'],
                'entry_price': position['entry_price'],
                'exit_price': exit_price,
                'position_size': position['quantity'] * position['entry_price'],
                'profit': profit_loss,
                'result': 'win' if profit_loss > 0 else 'loss',
                'exit_reason': reason
            }
            self.db.save_trade_result(trade_data)
            
        except Exception as e:
            self.logger.error(f"Error closing position: {str(e)}")

    def run_live_with_predictions(self, collect_days: int = 30, prediction_horizon: str = '24h', 
                                  update_interval: int = 60):
        """Deprecated compatibility wrapper: Vercel executes one cycle per job."""
        self.logger.warning("Continuous prediction loop was removed; running one serverless cycle instead.")
        return self.run_serverless_cycle()

        """Executa modo LIVE com geração de previsões estruturadas"""
        self.logger.info(f"[LIVE] Starting LIVE MODE with Predictions")
        self.logger.info(f"Collection days: {collect_days}")
        self.logger.info(f"Prediction horizon: {prediction_horizon}")
        self.logger.info(f"Update interval: {update_interval} minutes")
        
        # Carregar histórico inicial
        if collect_days > 0:
            self.logger.info(f"[DATA] Loading {collect_days} days of historical data...")
            end_date = datetime.now()
            start_date = end_date - timedelta(days=collect_days)
            
            historical_data = self.api_client.get_historical_data(
                settings.SYMBOL, '1h', start_date, end_date
            )
            
            if historical_data is not None and len(historical_data) > 20:
                self.logger.info(f"[OK] Loaded {len(historical_data)} historical candles")
                self.logger.info(f"[ML] Training ML models with historical data...")
                self.ml_validator.train_models(historical_data)
                self.ml_validator.save_models()
                self.logger.info(f"[OK] ML models trained and saved")
            else:
                self.logger.warning("Could not load sufficient historical data")
        
        # Inicializar watchdog para detectar travamentos
        watchdog = BotWatchdog(timeout_minutes=90, check_interval=30)
        inactivity_detector = InactivityDetector(expected_cycle_interval_minutes=update_interval)
        
        def on_watchdog_timeout():
            """Callback quando watchdog detecta travamento"""
            self.logger.critical("WATCHDOG ALERT: Bot appears to be frozen! Check for stuck threads.")
        
        watchdog.start(on_timeout_callback=on_watchdog_timeout)
        
        # Loop principal
        cycle = 0
        try:
            while True:
                inactivity_detector.mark_cycle_start()
                cycle += 1
                timestamp = datetime.now()
                
                self.logger.info(f"{'='*70}")
                self.logger.info(f"Cycle #{cycle} - {timestamp.strftime('%Y-%m-%d %H:%M:%S')}")
                self.logger.info(f"{'='*70}")
                
                try:
                    # ========== 1. Obter preço atual ==========
                    current_klines = self.api_client.fetch_klines(settings.SYMBOL, '1m', limit=1)
                    
                    if current_klines is None or len(current_klines) == 0:
                        self.logger.warning("Could not fetch current price, retrying in 5 minutes...")
                        time.sleep(300)
                        continue
                    
                    current_price = float(current_klines['close'].iloc[-1])
                    self.logger.info(f"[PRICE] Current price: ${current_price:,.2f}")
                    
                    # ========== 2. Coletar dados avançados com timeout ==========
                    self.logger.info(f"[DATA] Collecting advanced market data...")
                    
                    # Usar timeout para evitar travamento
                    import threading
                    market_data = {'sources': {}}
                    
                    def collect_market_data():
                        nonlocal market_data
                        try:
                            market_data = self.market_collector.save_all_market_data(settings.SYMBOL)
                        except Exception as e:
                            self.logger.error(f"Error collecting market data: {e}")
                    
                    # Executar coleta em thread com timeout de 20 segundos
                    thread = threading.Thread(target=collect_market_data, daemon=True)
                    thread.start()
                    thread.join(timeout=20)
                    
                    if thread.is_alive():
                        self.logger.warning("Market data collection timed out after 20s, using empty data")
                    
                    self.logger.info(f"[OK] Collected {len(market_data['sources'])} data sources")
                    
                    # Extrair valores
                    sentiment_score = 0.0
                    oi_ratio = 1.0
                    funding_rate = 0.0
                    
                    if 'open_interest' in market_data['sources'] and market_data['sources']['open_interest']:
                        oi_ratio = market_data['sources']['open_interest'].get('oi_current', 1.0)
                    
                    if 'funding_rate' in market_data['sources'] and market_data['sources']['funding_rate']:
                        funding_rate = market_data['sources']['funding_rate'].get('funding_rate', 0.0)
                    
                    # Sentimento
                    if self.sentiment_manager:
                        try:
                            sentiment_result = self.sentiment_manager.get_current_market_sentiment(
                                hours=24, max_news=20
                            )
                            sentiment_score = sentiment_result.get('score', 0.0)
                            self.logger.info(f"[SENT] Sentiment: {sentiment_result['label']} "
                                           f"(score: {sentiment_score:.2f})")
                        except Exception as e:
                            self.logger.warning(f"Could not fetch sentiment: {e}")
                    
                    # ========== 3. Criar features ==========
                    self.logger.info(f"[FEAT] Creating technical features...")
                    
                    hist_data = self.api_client.fetch_klines(settings.SYMBOL, '1h', limit=100)
                    features_dict = {}
                    
                    if hist_data is not None and len(hist_data) > 20:
                        fe = FeatureEngineer()
                        features_df = fe.create_technical_features(hist_data)
                        
                        if not features_df.empty:
                            latest_row = features_df.iloc[-1]
                            features_dict = {
                                'rsi_14': float(latest_row.get('rsi_14', 0)),
                                'rsi_21': float(latest_row.get('rsi_21', 0)),
                                'macd': float(latest_row.get('macd', 0)),
                                'macd_hist': float(latest_row.get('macd_hist', 0)),
                                'bb_position': float(latest_row.get('bb_position', 0)),
                                'atr': float(latest_row.get('atr', 0)),
                                'adx': float(latest_row.get('adx', 0)),
                                'obv': float(latest_row.get('obv', 0)),
                                'volatility_10': float(latest_row.get('volatility_10', 0)),
                                'volume_ratio': float(latest_row.get('volume_ratio', 0)),
                                'returns_5': float(latest_row.get('returns_5', 0)),
                                'returns_10': float(latest_row.get('returns_10', 0)),
                                'sentiment_score': sentiment_score,
                                'oi_ratio': oi_ratio,
                                'funding_rate': funding_rate
                            }
                            self.logger.info(f"[OK] Created {len(features_dict)} features")

                        # Coletar sinais de padrões também neste modo live
                        signals = self.pattern_bot.analyze_market(hist_data.tail(24))
                        if signals:
                            collected = 0
                            for s in signals:
                                try:
                                    signal_data = {
                                        'timestamp': str(timestamp),
                                        'pattern': s.get('pattern', 'unknown'),
                                        'confidence': s.get('confidence', 0),
                                        'signal': s.get('signal', 'unknown'),
                                        'price': s.get('price', current_price),
                                        'market_data': hist_data.tail(10).to_dict()
                                    }
                                    self.db.save_signal_for_analysis(signal_data)
                                    collected += 1
                                except Exception as e:
                                    self.logger.warning(f"Could not save live signal: {e}")

                            self.logger.info(f"[SIG] Collected {collected} pattern signals for retraining")
                        else:
                            self.logger.info("[SIG] No pattern signals detected this cycle")
                    
                    # ========== 4. Gerar previsões ==========
                    self.logger.info(f"[PRED] Generating predictions...")
                    
                    for horizon in [prediction_horizon]:
                        try:
                            prediction = self._predict_direction(current_price, features_dict, sentiment_score)
                            
                            if prediction and features_dict:
                                pred_id = self.prediction_tracker.create_prediction(
                                    timeframe=horizon,
                                    prediction_type='direction',
                                    predicted_direction=prediction['direction'],
                                    target_price=prediction['target_price'],
                                    confidence=prediction['confidence'],
                                    model_type='ensemble',
                                    features_dict=features_dict,
                                    sentiment_score=sentiment_score,
                                    oi_ratio=oi_ratio,
                                    funding_rate=funding_rate
                                )
                                
                                direction_symbol = "UP" if prediction['direction'] == 'up' else "DOWN"
                                self.logger.info(
                                    f"[{direction_symbol}] [{horizon:5s}] {prediction['direction'].upper():8s} -> "
                                    f"${prediction['target_price']:,.2f} ({prediction['confidence']:.0%} conf) [ID: {pred_id}]"
                                )
                        
                        except Exception as e:
                            self.logger.error(f"Error generating prediction for {horizon}: {e}")
                    
                    # ========== 5. Validar previsões expiradas ==========
                    self.logger.info(f"[VAL] Validating expired predictions...")
                    
                    pending = self.prediction_tracker.get_pending_predictions()
                    if pending:
                        self.logger.info(f"Found {len(pending)} predictions to validate")
                        
                        for pred in pending:
                            try:
                                actual_direction = 'up' if current_price > pred['target_price'] else 'down'
                                error_pct = abs(current_price - pred['target_price']) / pred['target_price'] * 100 if pred['target_price'] > 0 else 0
                                
                                self.prediction_tracker.validate_prediction(
                                    prediction_id=pred['id'],
                                    actual_direction=actual_direction,
                                    actual_price=current_price,
                                    error_percent=error_pct
                                )
                            except Exception as e:
                                self.logger.error(f"Error validating prediction #{pred['id']}: {e}")
                    
                    # ========== 6. Relatório diário ==========
                    if cycle % 24 == 0:
                        self.logger.info(f"\n{'='*70}")
                        self.logger.info(f"[REPORT] DAILY PREDICTION REPORT")
                        self.logger.info(f"{'='*70}")
                        try:
                            self.prediction_tracker.print_accuracy_report()
                        except Exception as e:
                            self.logger.error(f"Error printing report: {e}")
                    
                    # ========== Marcar ciclo como completo e aguardar ==========
                    inactivity_detector.mark_cycle_end()
                    watchdog.mark_activity()
                    
                    self.logger.info(f"[WAIT] Next update in {update_interval} minutes...")
                    time.sleep(update_interval * 60)
                    
                except KeyboardInterrupt:
                    self.logger.info("\n[STOP] Live mode interrupted by user")
                    break
                except Exception as e:
                    self.logger.error(f"Error in cycle: {e}", exc_info=True)
                    self.logger.info("Retrying in 5 minutes...")
                    time.sleep(300)
        
        except KeyboardInterrupt:
            self.logger.info("\n[STOP] Live mode stopped")
        except Exception as e:
            self.logger.error(f"Fatal error in live mode: {e}", exc_info=True)
        finally:
            watchdog.stop()

    def run_full_history_ml(self, horizon: str = '24h',
                            min_train_size: int = 1000,
                            retrain_every: int = 24,
                            start_date_str: Optional[str] = None,
                            end_date_str: Optional[str] = None):
        """Executa treino/avaliação walk-forward em toda série histórica disponível."""
        start_date = None
        end_date = None

        if start_date_str:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d %H:%M:%S')
        if end_date_str:
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d %H:%M:%S')

        from analysis.full_history_ml import FullHistoryMLEvaluator
        evaluator = FullHistoryMLEvaluator(
            api_client=self.api_client,
            db_manager=self.db,
            logger=self.logger
        )

        result = evaluator.run(
            symbol=settings.SYMBOL,
            timeframe='1h',
            horizon=horizon,
            start_date=start_date,
            end_date=end_date,
            min_train_size=min_train_size,
            retrain_every=retrain_every
        )

        self.logger.info("=== FULL HISTORY ML RESULTS ===")
        self.logger.info(f"Run ID: {result['run_id']}")
        self.logger.info(f"Recipe Hash: {result['recipe_hash'][:16]}")
        self.logger.info(f"Total Predictions: {result['total_predictions']}")
        self.logger.info(f"Correct Predictions: {result['correct_predictions']}")
        self.logger.info(f"Accuracy: {result['accuracy']:.2%}")
        self.logger.info(f"Period: {result['start_timestamp']} -> {result['end_timestamp']}")

        return result
    
    def _predict_direction(self, current_price: float, features: dict, sentiment: float) -> dict:
        """Prediz direção baseada em padrões e ML"""
        try:
            direction = 'sideways'
            confidence = 0.5
            target_price = current_price
            
            # Extrat features
            rsi = features.get('rsi_14', 50)
            macd_hist = features.get('macd_hist', 0)
            bb_pos = features.get('bb_position', 0.5)
            
            signals = []
            
            # RSI signal
            if rsi < 30:
                signals.append(('up', 0.7))
            elif rsi > 70:
                signals.append(('down', 0.7))
            
            # MACD signal
            if macd_hist > 0:
                signals.append(('up', 0.6))
            elif macd_hist < 0:
                signals.append(('down', 0.6))
            
            # Bollinger Bands signal
            if bb_pos < 0.2:
                signals.append(('up', 0.5))
            elif bb_pos > 0.8:
                signals.append(('down', 0.5))
            
            # Sentiment signal
            if sentiment > 0.3:
                signals.append(('up', 0.5))
            elif sentiment < -0.3:
                signals.append(('down', 0.5))
            
            # Aggregate signals
            if signals:
                up_signals = sum(conf for d, conf in signals if d == 'up')
                down_signals = sum(conf for d, conf in signals if d == 'down')
                
                if up_signals > down_signals:
                    direction = 'up'
                    confidence = min(up_signals / len(signals), 0.95)
                    target_price = current_price * 1.01
                elif down_signals > up_signals:
                    direction = 'down'
                    confidence = min(down_signals / len(signals), 0.95)
                    target_price = current_price * 0.99
                else:
                    direction = 'sideways'
                    confidence = 0.5
                    target_price = current_price
            
            return {
                'direction': direction,
                'target_price': target_price,
                'confidence': max(confidence, 0.5)
            }
        
        except Exception as e:
            self.logger.error(f"Error in prediction: {e}")
            return {
                'direction': 'sideways',
                'target_price': current_price,
                'confidence': 0.5
            }

def main():
    parser = argparse.ArgumentParser(description='Advanced Bitcoin Pattern Tracker')
    parser.add_argument('--mode', choices=['live', 'backtest', 'report', 'paper', 'retrain', 'full-ml'], 
                       default='live', help='Execution mode')
    parser.add_argument('--duration', type=int, default=24,
                       help='Kept for paper-trading compatibility')
    parser.add_argument('--backtest-days', type=int, default=30,
                       help='Number of days for backtest')
    parser.add_argument('--start-date', type=str, 
                       help='Start date for backtest (YYYY-MM-DD HH:MM:SS)')
    parser.add_argument('--end-date', type=str,
                       help='End date for backtest (YYYY-MM-DD HH:MM:SS)')
    
    # ========== NOVOS ARGUMENTOS PARA MODO LIVE COM PREVISÕES ==========
    parser.add_argument('--collect-days', type=int, default=30,
                       help='Days of historical data to collect (default: 30)')
    parser.add_argument('--prediction-horizon', type=str, default='24h',
                       choices=['1h', '4h', '24h'],
                       help='Primary prediction horizon (default: 24h)')
    parser.add_argument('--update-interval', type=int, default=60,
                       help='Update interval in minutes (default: 60)')
    parser.add_argument('--retrain-days', type=int, default=None,
                       help='Training window in days for retrain mode (default: RETRAIN_WINDOW_DAYS env or 30)')
    parser.add_argument('--full-ml-horizon', type=str, default='24h',
                       choices=['1h', '4h', '24h'],
                       help='Prediction horizon for full history ML mode')
    parser.add_argument('--full-ml-min-train-size', type=int, default=1000,
                       help='Minimum train samples before first walk-forward prediction')
    parser.add_argument('--full-ml-retrain-every', type=int, default=24,
                       help='Retrain model every N predictions in full history ML mode')
    
    args = parser.parse_args()
    
    tracker = AdvancedBitcoinPatternTracker()
    
    try:
        if args.mode == 'live':
            # Serverless local smoke test: one bounded cycle, never a daemon.
            tracker.run_serverless_cycle()
        elif args.mode == 'backtest':
            tracker.run_backtest(args.backtest_days, args.start_date, args.end_date)
        elif args.mode == 'report':
            tracker.show_performance_report()
        elif args.mode == 'paper':
            tracker.run_paper_trading(args.duration)
        elif args.mode == 'retrain':
            tracker.retrain_ml_with_collected_data(retrain_days=args.retrain_days)
        elif args.mode == 'full-ml':
            tracker.run_full_history_ml(
                horizon=args.full_ml_horizon,
                min_train_size=args.full_ml_min_train_size,
                retrain_every=args.full_ml_retrain_every,
                start_date_str=args.start_date,
                end_date_str=args.end_date
            )
    
    except KeyboardInterrupt:
        tracker.logger.info("Execution interrupted by user")
    except Exception as e:
        tracker.logger.error("Execution failed: %s", e, exc_info=True)

if __name__ == "__main__":
    main()
