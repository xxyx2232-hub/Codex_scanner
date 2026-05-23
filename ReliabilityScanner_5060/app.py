import json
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


def rsi(closes: list[float], n: int = 14) -> float | None:
    if len(closes) < n + 1:
        return None
    gains, losses = 0.0, 0.0
    for i in range(-n, 0):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    if losses == 0:
        return 100.0
    rs = gains / max(losses, 1e-9)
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


@dataclass
class Signal:
    side: str
    score: float
    confidence: float
    reasons: list[str]


class Scanner:
    def __init__(self):
        self.settings = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        self.client = HubClient(port=int(self.settings.get("DATAHUB_PORT", 4999)))
        self.lock = threading.Lock()
        self.account = json.loads(ACCOUNT_FILE.read_text(encoding="utf-8"))
        self.signals = json.loads(SIGNAL_FILE.read_text(encoding="utf-8"))

    def save(self):
        ACCOUNT_FILE.write_text(json.dumps(self.account, ensure_ascii=False, indent=2), encoding="utf-8")
        SIGNAL_FILE.write_text(json.dumps(self.signals, ensure_ascii=False, indent=2), encoding="utf-8")

    def score_signal(self, snap: dict[str, Any]) -> Signal | None:
        c4h = normalize_candles(snap.get("candles_4h", []))[-80:]
        if len(c4h) < 55:
            return None

        closes = [x[4] for x in c4h]
        vols = [x[5] for x in c4h]
        close = closes[-1]
        open_ = c4h[-1][1]
        ema50 = sma(closes, 50)
        atrv = atr(c4h, int(self.settings.get("ATR_PERIOD", 14)))
        rsiv = rsi(closes, 14)
        if ema50 is None or atrv is None or atrv <= 0 or rsiv is None:
            return None

        body = abs(close - open_)
        rng = max(c4h[-1][2] - c4h[-1][3], 1e-9)
        body_ratio = body / rng
        vol_ma20 = sma(vols, 20)
        vol_burst = bool(vol_ma20 and vols[-1] > vol_ma20 * 1.5)
        breakout_up = close > max(x[2] for x in c4h[-20:-1])
        breakout_dn = close < min(x[3] for x in c4h[-20:-1])

        long_score, short_score = 0.0, 0.0
        reasons_long: list[str] = []
        reasons_short: list[str] = []

        if close > ema50:
            long_score += 1
            reasons_long.append("close>ema50")
        elif close < ema50:
            short_score += 1
            reasons_short.append("close<ema50")

        if body_ratio >= 0.6:
            if close >= open_:
                long_score += 1
                reasons_long.append("body_ratio_up")
            else:
                short_score += 1
                reasons_short.append("body_ratio_dn")

        if rsiv > 58:
            long_score += 1
            reasons_long.append("rsi_up")
        elif rsiv < 42:
            short_score += 1
            reasons_short.append("rsi_dn")

        if vol_burst:
            if close >= open_:
                long_score += 1
                reasons_long.append("vol_burst_up")
            else:
                short_score += 1
                reasons_short.append("vol_burst_dn")

        if breakout_up:
            long_score += 1
            reasons_long.append("breakout_up")
        if breakout_dn:
            short_score += 1
            reasons_short.append("breakout_dn")

        entry_threshold = float(self.settings.get("ENTRY_THRESHOLD", 4.0))
        min_conf = float(self.settings.get("MIN_CONFIDENCE", 0.62))

        if long_score == short_score:
            return None

        side = "long" if long_score > short_score else "short"
        score = max(long_score, short_score)
        if score < entry_threshold:
            return None

        confidence = min(0.95, 0.5 + score / 10)
        if confidence < min_conf:
            return None

        reasons = reasons_long if side == "long" else reasons_short
        return Signal(side=side, score=score, confidence=confidence, reasons=reasons)


scanner = Scanner()
app = Flask(__name__)


def scan_once():
    with scanner.lock:
        symbols = list(scanner.settings.get("SYMBOLS", []))
    for sym in symbols:
        try:
            snap = scanner.client.get_snapshot(sym)
            sig = scanner.score_signal(snap)
            if not sig:
                continue
            event = {
                "t": dt_str(),
                "stage": "candidate",
                "dir": sig.side,
                "score": sig.score,
                "confidence": sig.confidence,
                "reasons": sig.reasons,
            }
            with scanner.lock:
                arr = scanner.signals.setdefault(sym, [])
                prev = arr[-1] if arr else None
                if not prev or prev.get("dir") != event["dir"] or prev.get("score") != event["score"]:
                    arr.append(event)
                scanner.signals[sym] = arr[-200:]
                scanner.save()
        except Exception as exc:
            with scanner.lock:
                scanner.signals.setdefault("_errors", []).append({"t": dt_str(), "symbol": sym, "err": str(exc)})
                scanner.signals["_errors"] = scanner.signals["_errors"][-100:]
                scanner.save()


def loop():
    while True:
        scan_once()
        with scanner.lock:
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
    t = threading.Thread(target=loop, daemon=True)
    t.start()
    app.run(host="0.0.0.0", port=int(scanner.settings.get("PORT", 5060)))
