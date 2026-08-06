#!/usr/bin/env python3

import hashlib
import secrets
import signal
import sys
import threading
import time
from pathlib import Path

import requests
import yaml
import zmq
from flask import Flask, jsonify, render_template_string, request
from prometheus_client import Counter, Gauge, start_http_server


CONFIG_FILE = Path(__file__).with_name("config.yaml")

BITAXE_URL = "http://192.168.188.31"
BITCOIN_ZMQ_URL = "tcp://127.0.0.1:28332"
REQUEST_TIMEOUT_SECONDS = 10
METRICS_PORT = 9101
WEB_PORT = 9102


def load_solo_percent() -> int:
    try:
        with CONFIG_FILE.open("r", encoding="utf-8") as file:
            config = yaml.safe_load(file) or {}

        value = int(config.get("strategy", {}).get("solo_probability", 20))

        if not 0 <= value <= 100:
            raise ValueError("solo_probability must be between 0 and 100")

        return value
    except Exception as error:
        print(f"⚠️ Config konnte nicht gelesen werden: {error}")
        return 20


def save_solo_percent(value: int) -> None:
    try:
        with CONFIG_FILE.open("r", encoding="utf-8") as file:
            config = yaml.safe_load(file) or {}
    except FileNotFoundError:
        config = {}

    config.setdefault("strategy", {})
    config["strategy"]["solo_probability"] = value

    with CONFIG_FILE.open("w", encoding="utf-8") as file:
        yaml.safe_dump(config, file, sort_keys=False)


SOLO_PERCENT = load_solo_percent()


# Prometheus Metrics
BLOCKS_TOTAL = Counter(
    "stratumpilot_blocks_total",
    "Number of Bitcoin blocks processed by StratumPilot",
)

DECISIONS_TOTAL = Counter(
    "stratumpilot_decisions_total",
    "Number of strategy decisions",
    ["mode"],
)

POOL_SWITCHES_TOTAL = Counter(
    "stratumpilot_pool_switches_total",
    "Number of successful live pool switches",
    ["mode"],
)

SWITCH_ERRORS_TOTAL = Counter(
    "stratumpilot_switch_errors_total",
    "Number of failed pool switching attempts",
)

API_ERRORS_TOTAL = Counter(
    "stratumpilot_api_errors_total",
    "Number of Bitaxe API errors",
)

CURRENT_MODE = Gauge(
    "stratumpilot_current_mode",
    "Current pool mode: 0=primary pool, 1=solo fallback",
)

LAST_RANDOM_ROLL = Gauge(
    "stratumpilot_last_random_roll",
    "Last random strategy value from 0 to 99",
)

LAST_BLOCK_TIMESTAMP = Gauge(
    "stratumpilot_last_block_timestamp_seconds",
    "Unix timestamp of the last processed Bitcoin block",
)

LAST_BLOCK_SIZE = Gauge(
    "stratumpilot_last_block_size_bytes",
    "Size of the last processed Bitcoin block",
)

BITAXE_UPTIME = Gauge(
    "stratumpilot_bitaxe_uptime_seconds",
    "Bitaxe uptime reported by its API",
)

STRATUMPILOT_START_TIME = Gauge(
    "stratumpilot_start_time_seconds",
    "Unix timestamp when StratumPilot started",
)



running = True
web_app = Flask(__name__)

WEB_PAGE = """
<!doctype html>
<html lang="de">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>StratumPilot</title>
  <style>
    body {
      margin: 0;
      background: #0b1118;
      color: #edf2f7;
      font-family: Arial, sans-serif;
    }
    .wrap {
      max-width: 760px;
      margin: 40px auto;
      padding: 20px;
    }
    .card {
      background: #151d26;
      border: 1px solid #2b3745;
      border-radius: 16px;
      padding: 28px;
      margin-bottom: 20px;
    }
    h1 { margin-top: 0; font-size: 36px; }
    h2 { margin-bottom: 8px; }
    .value {
      font-size: 72px;
      font-weight: bold;
      text-align: center;
      margin: 20px 0;
    }
    input[type=range] {
      width: 100%;
      accent-color: #f7931a;
    }
    button {
      width: 100%;
      border: 0;
      border-radius: 10px;
      padding: 15px;
      margin-top: 20px;
      background: #f7931a;
      color: #111;
      font-size: 18px;
      font-weight: bold;
      cursor: pointer;
    }
    button:hover { filter: brightness(1.08); }
    .status {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 12px;
    }
    .metric {
      background: #0f151d;
      padding: 16px;
      border-radius: 10px;
    }
    .label { color: #95a3b3; font-size: 13px; }
    .metric-value { font-size: 24px; margin-top: 6px; }
    #message { text-align: center; min-height: 24px; margin-top: 14px; }
  </style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <h1>🚀 StratumPilot</h1>
    <p>Solo-Wahrscheinlichkeit direkt ändern. Die Änderung gilt sofort.</p>

    <div class="value"><span id="value">{{ solo_percent }}</span>%</div>

    <input
      id="slider"
      type="range"
      min="0"
      max="100"
      value="{{ solo_percent }}"
      oninput="document.getElementById('value').textContent=this.value"
    >

    <button onclick="saveConfig()">Speichern und sofort anwenden</button>
    <div id="message"></div>
  </div>

  <div class="card">
    <h2>Live-Status</h2>
    <div class="status">
      <div class="metric">
        <div class="label">Aktueller Modus</div>
        <div class="metric-value" id="mode">Lädt …</div>
      </div>
      <div class="metric">
        <div class="label">Bitaxe Uptime</div>
        <div class="metric-value" id="uptime">Lädt …</div>
      </div>
    </div>
  </div>
</div>

<script>
async function saveConfig() {
  const value = Number(document.getElementById("slider").value);
  const message = document.getElementById("message");

  const response = await fetch("/api/config", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({solo_probability: value})
  });

  const data = await response.json();

  if (response.ok) {
    message.textContent = "✅ Gespeichert: " + data.solo_probability + "% Solo";
  } else {
    message.textContent = "❌ " + (data.error || "Fehler");
  }
}

async function refreshStatus() {
  try {
    const response = await fetch("/api/status");
    const data = await response.json();

    document.getElementById("mode").textContent =
      data.is_solo ? "SOLO" : "POOL";

    const hours = (data.uptime_seconds / 3600).toFixed(1);
    document.getElementById("uptime").textContent = hours + " h";
  } catch {
    document.getElementById("mode").textContent = "Offline";
    document.getElementById("uptime").textContent = "–";
  }
}

refreshStatus();
setInterval(refreshStatus, 5000);
</script>
</body>
</html>
"""


@web_app.get("/")
def web_index():
    return render_template_string(
        WEB_PAGE,
        solo_percent=SOLO_PERCENT,
    )


@web_app.post("/api/config")
def web_save_config():
    global SOLO_PERCENT

    data = request.get_json(silent=True) or {}

    try:
        value = int(data["solo_probability"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "Ungültiger Wert"}), 400

    if not 0 <= value <= 100:
        return jsonify({"error": "Wert muss zwischen 0 und 100 liegen"}), 400

    save_solo_percent(value)
    SOLO_PERCENT = value

    print(f"🎛️ Strategie über GUI geändert: {value} % Solo")

    return jsonify({
        "status": "ok",
        "solo_probability": SOLO_PERCENT,
    })


@web_app.get("/api/status")
def web_status():
    try:
        info = get_bitaxe_info()

        return jsonify({
            "is_solo": bool(info.get("isUsingFallbackStratum", 0)),
            "uptime_seconds": info.get("uptimeSeconds", 0),
            "solo_probability": SOLO_PERCENT,
        })
    except requests.RequestException as error:
        return jsonify({"error": str(error)}), 503


def start_web_interface() -> None:
    thread = threading.Thread(
        target=lambda: web_app.run(
            host="0.0.0.0",
            port=WEB_PORT,
            debug=False,
            use_reloader=False,
        ),
        daemon=True,
    )
    thread.start()


def stop_program(signum, frame):
    global running
    running = False
    print("\n🛑 StratumPilot wird beendet …")


def get_block_hash(raw_block: bytes) -> str:
    """Berechnet den Bitcoin Block Hash aus den Rohdaten."""
    first_hash = hashlib.sha256(raw_block).digest()
    second_hash = hashlib.sha256(first_hash).digest()
    return second_hash[::-1].hex()


def get_bitaxe_info() -> dict:
    response = requests.get(
        f"{BITAXE_URL}/api/system/info",
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def update_bitaxe_metrics(info: dict) -> None:
    current_fallback = int(bool(info.get("isUsingFallbackStratum", 0)))
    CURRENT_MODE.set(current_fallback)

    uptime = info.get("uptimeSeconds")
    if isinstance(uptime, (int, float)):
        BITAXE_UPTIME.set(uptime)


def switch_pool(use_fallback: bool) -> None:
    response = requests.patch(
        f"{BITAXE_URL}/api/system",
        json={"useFallbackStratum": 1 if use_fallback else 0},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()


def apply_strategy(raw_block: bytes) -> None:
    block_hash = get_block_hash(raw_block)
    block_size = len(raw_block)

    roll = secrets.randbelow(100)
    use_solo = roll < SOLO_PERCENT
    mode_label = "solo" if use_solo else "pool"
    desired_mode = "SOLO / CKPool" if use_solo else "POOL / Braiins"

    BLOCKS_TOTAL.inc()
    DECISIONS_TOTAL.labels(mode=mode_label).inc()
    LAST_RANDOM_ROLL.set(roll)
    LAST_BLOCK_TIMESTAMP.set(time.time())
    LAST_BLOCK_SIZE.set(block_size)

    print("=" * 70)
    print("📦 Neuer Bitcoin Block erkannt")
    print(f"🔗 Block Hash: {block_hash}")
    print(f"📏 Blockgröße: {block_size:,} Bytes")
    print(f"🎲 Zufallswert: {roll} → Ziel: {desired_mode}")

    try:
        before = get_bitaxe_info()
        update_bitaxe_metrics(before)

        currently_fallback = bool(before.get("isUsingFallbackStratum", 0))
        uptime_before = before.get("uptimeSeconds", "?")

        if currently_fallback == use_solo:
            print(f"✅ Bitaxe ist bereits im gewünschten Modus: {desired_mode}")
            print(f"⏱️ Uptime: {uptime_before} Sekunden")
            return

        print(f"🔄 Wechsle live auf: {desired_mode}")
        switch_pool(use_solo)

        time.sleep(5)

        after = get_bitaxe_info()
        update_bitaxe_metrics(after)

        actual_fallback = bool(after.get("isUsingFallbackStratum", 0))
        uptime_after = after.get("uptimeSeconds", "?")
        scriptsig = after.get("scriptsig", "unbekannt")

        if actual_fallback == use_solo:
            POOL_SWITCHES_TOTAL.labels(mode=mode_label).inc()

            print(f"✅ Poolwechsel erfolgreich: {desired_mode}")
            print(f"⏱️ Uptime: {uptime_before} → {uptime_after} Sekunden")
            print(f"🧾 Scriptsig: {scriptsig}")
        else:
            SWITCH_ERRORS_TOTAL.inc()

            print("⚠️ Der gewünschte Poolstatus wurde nicht bestätigt")
            print(f"   Erwartet Fallback: {int(use_solo)}")
            print(f"   Tatsächlich: {int(actual_fallback)}")

    except requests.RequestException as error:
        API_ERRORS_TOTAL.inc()
        print(f"❌ Bitaxe API Fehler: {error}")
    except ValueError as error:
        API_ERRORS_TOTAL.inc()
        print(f"❌ Ungültige API Antwort: {error}")


def run_test() -> int:
    print("🧪 Testmodus gestartet")

    roll = secrets.randbelow(100)
    use_solo = roll < SOLO_PERCENT
    mode_label = "solo" if use_solo else "pool"
    desired_mode = "SOLO / CKPool" if use_solo else "POOL / Braiins"

    LAST_RANDOM_ROLL.set(roll)
    DECISIONS_TOTAL.labels(mode=mode_label).inc()

    print(f"🎲 Zufallswert: {roll} → Ziel: {desired_mode}")

    try:
        before = get_bitaxe_info()
        update_bitaxe_metrics(before)

        currently_fallback = bool(before.get("isUsingFallbackStratum", 0))
        uptime_before = before.get("uptimeSeconds", "?")

        if currently_fallback == use_solo:
            print(f"✅ Bitaxe ist bereits im gewünschten Modus: {desired_mode}")
            print(f"⏱️ Uptime: {uptime_before} Sekunden")
            return 0

        print(f"🔄 Wechsle live auf: {desired_mode}")
        switch_pool(use_solo)
        time.sleep(5)

        after = get_bitaxe_info()
        update_bitaxe_metrics(after)

        actual_fallback = bool(after.get("isUsingFallbackStratum", 0))
        uptime_after = after.get("uptimeSeconds", "?")
        scriptsig = after.get("scriptsig", "unbekannt")

        if actual_fallback == use_solo:
            POOL_SWITCHES_TOTAL.labels(mode=mode_label).inc()

            print(f"✅ Test erfolgreich: {desired_mode}")
            print(f"⏱️ Uptime: {uptime_before} → {uptime_after} Sekunden")
            print(f"🧾 Scriptsig: {scriptsig}")
            return 0

        SWITCH_ERRORS_TOTAL.inc()
        print("❌ Test fehlgeschlagen: Poolstatus stimmt nicht")
        return 1

    except requests.RequestException as error:
        API_ERRORS_TOTAL.inc()
        print(f"❌ Bitaxe API Fehler: {error}")
        return 1


def main() -> int:
    signal.signal(signal.SIGINT, stop_program)
    signal.signal(signal.SIGTERM, stop_program)

    STRATUMPILOT_START_TIME.set(time.time())

    start_web_interface()
    print(f"🎛️ Weboberfläche: http://0.0.0.0:{WEB_PORT}")

    start_http_server(METRICS_PORT, addr="0.0.0.0")
    print(f"📊 Prometheus Metrics: http://0.0.0.0:{METRICS_PORT}/metrics")

    try:
        initial_info = get_bitaxe_info()
        update_bitaxe_metrics(initial_info)
    except (requests.RequestException, ValueError) as error:
        API_ERRORS_TOTAL.inc()
        print(f"⚠️ Bitaxe Status beim Start nicht abrufbar: {error}")

    context = zmq.Context()
    socket = context.socket(zmq.SUB)

    socket.setsockopt(zmq.SUBSCRIBE, b"rawblock")
    socket.setsockopt(zmq.RCVTIMEO, 1000)
    socket.connect(BITCOIN_ZMQ_URL)

    print("🟢 StratumPilot gestartet")
    print(f"📡 ZMQ: {BITCOIN_ZMQ_URL}")
    print(f"⛏️ Bitaxe: {BITAXE_URL}")
    print(f"🎯 Strategie: {SOLO_PERCENT} % Solo, {100 - SOLO_PERCENT} % Pool")
    print("🟢 Warte auf den nächsten Bitcoin Block …")

    try:
        while running:
            try:
                message = socket.recv_multipart()
            except zmq.Again:
                continue

            if len(message) < 2:
                print(f"⚠️ Unerwartete ZMQ Nachricht mit {len(message)} Teilen")
                continue

            topic = message[0]
            raw_block = message[1]

            if topic != b"rawblock":
                continue

            apply_strategy(raw_block)

    finally:
        socket.close(linger=0)
        context.term()
        print("👋 StratumPilot beendet")

    return 0


if __name__ == "__main__":
    if "--test" in sys.argv:
        start_http_server(METRICS_PORT, addr="0.0.0.0")
        sys.exit(run_test())

    sys.exit(main())
