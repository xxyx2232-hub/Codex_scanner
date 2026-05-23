import atexit
import json
import os
import socket
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, request, send_file

from hub_client import HubClient

BASE = Path(__file__).resolve().parent
SETTINGS_FILE = BASE / "settings.json"
ACCOUNT_FILE = BASE / "paper_account.json"
SIGNAL_FILE = BASE / "signal_history.json"
HTML_FILE = BASE / "reliability_scanner.html"
PID_FILE = BASE / "scanner.pid"


def utc_ts() -> float:
    return time.time()


def dt_str(ts: float | None = None) -> str:
    if ts is None:
        ts = utc_ts()
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def sma(xs: list[float], n: int) -> float | None:
    if len(xs) < n or n <= 0:
        return None
    return sum(xs[-n:]) / n


def atr(candles: list[list[float]], n: int = 14) -> float | None:
    if len(candles) < n + 1:
        return None
    trs: list[float] = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i][2], candles[i][3], candles[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sma(trs, n)


def rsi_wilder(closes: list[float], n: int = 14) -> float | None:
    if len(closes) < n + 1:
        return None
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    avg_gain = sum(gains[:n]) / n
    avg_loss = sum(losses[:n]) / n
    for i in range(n, len(gains)):
        avg_gain = (avg_gain * (n - 1) + gains[i]) / n
        avg_loss = (avg_loss * (n - 1) + losses[i]) / n
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / max(avg_loss, 1e-12)
    return 100 - 100 / (1 + rs)


def normalize_candles(raw: list[Any]) -> list[list[float]]:
    out: list[list[float]] = []
    for row in raw:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        try:
            out.append([float(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])])
        except (TypeError, ValueError):
            continue
    return out


def acquire_port_lock(port: int):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("0.0.0.0", port))
    except OSError as exc:
        raise RuntimeError(f"Port {port} already in use: {exc}")
    return sock


@dataclass
class Signal:
    side: str
    score: float
    confidence: float
    reasons: list[str]
    atr: float
    price: float


class Scanner:
    def __init__(self):
        self.settings = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        self.client = HubClient(port=int(self.settings.get("DATAHUB_PORT", 4999)))
        self.lock = threading.Lock()
        self.account = json.loads(ACCOUNT_FILE.read_text(encoding="utf-8"))
        self.signals = json.loads(SIGNAL_FILE.read_text(encoding="utf-8"))
        self.port_lock = None

    def save(self):
        ACCOUNT_FILE.write_text(json.dumps(self.account, ensure_ascii=False, indent=2), encoding="utf-8")
        SIGNAL_FILE.write_text(json.dumps(self.signals, ensure_ascii=False, indent=2), encoding="utf-8")

    def score_signal(self, snap: dict[str, Any]) -> Signal | None:
        c4h = normalize_candles(snap.get("candles_4h", []))[-120:]
        if len(c4h) < 55:
            return None
        closes = [x[4] for x in c4h]
        vols = [x[5] for x in c4h]
        close, open_ = closes[-1], c4h[-1][1]
        ema50 = sma(closes, 50)
        atrv = atr(c4h, int(self.settings.get("ATR_PERIOD", 14)))
        rsiv = rsi_wilder(closes, 14)
        if ema50 is None or atrv is None or atrv <= 0 or rsiv is None:
            return None

        body_ratio = abs(close - open_) / max(c4h[-1][2] - c4h[-1][3], 1e-9)
        vol_ma20 = sma(vols, 20)
        vol_burst = bool(vol_ma20 and vols[-1] > vol_ma20 * 1.5)
        breakout_up = close > max(x[2] for x in c4h[-20:-1])
        breakout_dn = close < min(x[3] for x in c4h[-20:-1])

        long_score, short_score, rl, rs = 0.0, 0.0, [], []
        if close > ema50:
            long_score += 1; rl.append("close>ema50")
        elif close < ema50:
            short_score += 1; rs.append("close<ema50")
        if body_ratio >= 0.6:
            if close >= open_:
                long_score += 1; rl.append("body_up")
            else:
                short_score += 1; rs.append("body_dn")
        if rsiv > 58:
            long_score += 1; rl.append("rsi_up")
        elif rsiv < 42:
            short_score += 1; rs.append("rsi_dn")
        if vol_burst:
            if close >= open_:
                long_score += 1; rl.append("vol_burst_up")
            else:
                short_score += 1; rs.append("vol_burst_dn")
        if breakout_up:
            long_score += 1; rl.append("breakout_up")
        if breakout_dn:
            short_score += 1; rs.append("breakout_dn")

        if long_score == short_score:
            return None
        side = "long" if long_score > short_score else "short"
        score = max(long_score, short_score)
        if score < float(self.settings.get("ENTRY_THRESHOLD", 4.0)):
            return None
        confidence = min(0.95, 0.5 + score / 10)
        if confidence < float(self.settings.get("MIN_CONFIDENCE", 0.62)):
            return None
        return Signal(side=side, score=score, confidence=confidence, reasons=(rl if side == "long" else rs), atr=atrv, price=close)

    def _equity(self):
        bal = float(self.account.get("balance", 0.0))
        unreal = 0.0
        for p in self.account.get("positions", {}).values():
            unreal += float(p.get("unrealized_pnl", 0.0))
        return bal + unreal

    def _update_metrics(self):
        trades = self.account.get("trades", [])
        if not trades:
            return
        wins = [t for t in trades if t.get("pnl", 0) > 0]
        losses = [t for t in trades if t.get("pnl", 0) < 0]
        gp = sum(t.get("pnl", 0) for t in wins)
        gl = abs(sum(t.get("pnl", 0) for t in losses))
        eq = self._equity()
        peak = max(float(self.account.get("peak_equity", eq)), eq)
        self.account["peak_equity"] = peak
        dd = 0 if peak <= 0 else (peak - eq) / peak * 100
        self.account.setdefault("metrics", {}).update({
            "win_rate": len(wins) / len(trades) if trades else 0.0,
            "profit_factor": (gp / gl) if gl > 0 else (999.0 if gp > 0 else 0.0),
            "max_drawdown_pct": max(float(self.account.get("metrics", {}).get("max_drawdown_pct", 0.0)), dd),
            "expectancy": sum(t.get("pnl", 0) for t in trades) / len(trades),
            "retracement_rate": sum(max(0, t.get("mfe", 0)-t.get("pnl", 0)) for t in trades) / max(1e-9, sum(max(0, t.get("mfe", 0)) for t in trades)),
        })

    def _open_position(self, symbol: str, sig: Signal):
        positions = self.account.setdefault("positions", {})
        if symbol in positions:
            return
        if len(positions) >= int(self.settings.get("MAX_POSITIONS", 4)):
            return
        eq = self._equity()
        max_single = float(self.settings.get("MAX_SINGLE_PCT", 0.08))
        margin = eq * max_single
        if margin <= 0:
            return
        lev = 2
        size = (margin * lev) / max(sig.price, 1e-9)
        sl_mult = float(self.settings.get("SL_ATR", 1.2))
        tp_mult = float(self.settings.get("TP_ATR", 2.6))
        sl = sig.price - sig.atr * sl_mult if sig.side == "long" else sig.price + sig.atr * sl_mult
        tp = sig.price + sig.atr * tp_mult if sig.side == "long" else sig.price - sig.atr * tp_mult
        positions[symbol] = {
            "symbol": symbol, "side": sig.side, "entry_price": sig.price, "size": size, "margin": margin,
            "leverage": lev, "sl": sl, "tp": tp, "atr": sig.atr, "open_ts": utc_ts(), "stage": "EARLY_VALIDATION",
            "peak_pnl": 0.0, "unrealized_pnl": 0.0, "partial_taken": False, "break_even": False,
            "launch_conf": sig.confidence, "launch_score": sig.score
        }
        self.signals.setdefault(symbol, []).append({"t": dt_str(), "stage": "launch", "dir": sig.side, "score": sig.score, "confidence": sig.confidence})

    def _close_position(self, symbol: str, pos: dict, price: float, reason: str):
        pnl = (price - pos["entry_price"]) * pos["size"] if pos["side"] == "long" else (pos["entry_price"] - price) * pos["size"]
        self.account["balance"] = float(self.account.get("balance", 0.0)) + pnl
        trade = {
            "symbol": symbol, "side": pos["side"], "entry_price": pos["entry_price"], "exit_price": price,
            "size": pos["size"], "margin": pos["margin"], "leverage": pos["leverage"], "pnl": pnl,
            "open_ts": pos["open_ts"], "close_ts": utc_ts(), "close_reason": reason, "mfe": pos.get("peak_pnl", 0.0),
            "profit_velocity": pnl / max((utc_ts() - pos["open_ts"]) / 3600, 1e-9)
        }
        self.account.setdefault("trades", []).append(trade)
        self.account["positions"].pop(symbol, None)
        self.signals.setdefault(symbol, []).append({"t": dt_str(), "stage": "exit", "dir": pos["side"], "reason": reason, "pnl": pnl})

    def _manage_position(self, symbol: str, pos: dict, price: float, c4h: list[list[float]]):
        pnl = (price - pos["entry_price"]) * pos["size"] if pos["side"] == "long" else (pos["entry_price"] - price) * pos["size"]
        pos["unrealized_pnl"] = pnl
        pos["peak_pnl"] = max(float(pos.get("peak_pnl", 0.0)), pnl)
        atrv = pos.get("atr", 0.0)
        hold_h = (utc_ts() - pos["open_ts"]) / 3600

        # lifecycle
        if hold_h >= 2 and pos["stage"] == "EARLY_VALIDATION": pos["stage"] = "TREND"
        if pnl > atrv * pos["size"] and pos["stage"] in ["EARLY_VALIDATION", "TREND"]: pos["stage"] = "EXPANSION"
        if hold_h > float(self.settings.get("TIME_STOP_HOURS", 30)) * 0.6 and pnl > 0 and pos["stage"] == "EXPANSION": pos["stage"] = "DECAY"

        # hard stop
        if (pos["side"] == "long" and price <= pos["sl"]) or (pos["side"] == "short" and price >= pos["sl"]):
            self._close_position(symbol, pos, price, "Hard Stop")
            return

        # time stop
        if hold_h > float(self.settings.get("TIME_STOP_HOURS", 30)):
            self._close_position(symbol, pos, price, "Time Stop")
            return

        # breakeven
        if not pos.get("break_even") and pnl >= float(self.settings.get("BREAKEVEN_R", 1.0)) * atrv * pos["size"]:
            pos["sl"] = pos["entry_price"]
            pos["break_even"] = True

        # partial take
        if (not pos.get("partial_taken")) and pnl >= float(self.settings.get("PARTIAL_TAKE_R", 1.8)) * atrv * pos["size"]:
            close_pct = float(self.settings.get("PARTIAL_CLOSE_PCT", 0.5))
            close_size = pos["size"] * close_pct
            part_pnl = ((price - pos["entry_price"]) if pos["side"] == "long" else (pos["entry_price"] - price)) * close_size
            self.account["balance"] += part_pnl
            pos["size"] -= close_size
            pos["partial_taken"] = True
            self.signals.setdefault(symbol, []).append({"t": dt_str(), "stage": "partial", "pnl": part_pnl})

        # trailing stop
        trail = float(self.settings.get("TRAIL_ATR", 1.6)) * atrv
        if pos["side"] == "long":
            pos["sl"] = max(pos["sl"], price - trail)
            if price >= pos["tp"]:
                self._close_position(symbol, pos, price, "Target Exit")
        else:
            pos["sl"] = min(pos["sl"], price + trail)
            if price <= pos["tp"]:
                self._close_position(symbol, pos, price, "Target Exit")

        # decay velocity
        lookback = int(self.settings.get("DECAY_LOOKBACK", 8))
        if len(c4h) > lookback + 2 and pnl > 0:
            recent_move = abs(c4h[-1][4] - c4h[-lookback][4])
            prev_move = abs(c4h[-lookback][4] - c4h[-2 * lookback][4]) if len(c4h) > 2 * lookback else recent_move
            if prev_move > 0 and recent_move / prev_move < float(self.settings.get("DECAY_VELOCITY_DROP", 0.7)):
                self._close_position(symbol, pos, price, "Decay Exit")

    def run_cycle(self):
        symbols = list(self.settings.get("SYMBOLS", []))
        for sym in symbols:
            try:
                snap = self.client.get_snapshot(sym)
                c4h = normalize_candles(snap.get("candles_4h", []))
                if not c4h:
                    continue
                price = float(snap.get("price") or c4h[-1][4])
                pos = self.account.setdefault("positions", {}).get(sym)
                if pos:
                    self._manage_position(sym, pos, price, c4h)
                else:
                    sig = self.score_signal(snap)
                    if sig:
                        last = (self.signals.get(sym) or [{}])[-1]
                        if last.get("stage") == "candidate" and last.get("dir") == sig.side and utc_ts() - datetime.strptime(last["t"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp() < 3600:
                            continue
                        self.signals.setdefault(sym, []).append({"t": dt_str(), "stage": "candidate", "dir": sig.side, "score": sig.score, "confidence": sig.confidence, "reasons": sig.reasons})
                        self._open_position(sym, sig)
            except Exception as exc:
                self.signals.setdefault("_errors", []).append({"t": dt_str(), "symbol": sym, "err": str(exc)})
                self.signals["_errors"] = self.signals["_errors"][-200:]
        self._update_metrics()
        self.account["equity"] = self._equity()
        self.save()


scanner = Scanner()
app = Flask(__name__)


def loop():
    while True:
        with scanner.lock:
            scanner.run_cycle()
            sleep_sec = float(scanner.settings.get("SCAN_INTERVAL_SEC", 15))
        time.sleep(max(3.0, sleep_sec))


@app.get("/")
def home():
    return send_file(HTML_FILE)


@app.get("/api/state")
def state():
    with scanner.lock:
        return jsonify({"settings": scanner.settings, "account": scanner.account, "signals": scanner.signals})


@app.post("/api/settings")
def update_settings():
    patch = request.json or {}
    if not isinstance(patch, dict):
        return jsonify({"ok": False, "error": "invalid payload"}), 400
    with scanner.lock:
        scanner.settings.update(patch)
        SETTINGS_FILE.write_text(json.dumps(scanner.settings, ensure_ascii=False, indent=2), encoding="utf-8")
    return jsonify({"ok": True})


if __name__ == "__main__":
    port = int(scanner.settings.get("PORT", 5060))
    scanner.port_lock = acquire_port_lock(port)
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    atexit.register(lambda: PID_FILE.unlink(missing_ok=True))
    t = threading.Thread(target=loop, daemon=True)
    t.start()
    app.run(host="0.0.0.0", port=port)
