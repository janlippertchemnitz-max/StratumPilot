#!/usr/bin/env python3

import hashlib
import secrets
import signal
import sys
import time

import requests
import zmq


BITAXE_URL = "http://192.168.188.31"
BITCOIN_ZMQ_URL = "tcp://127.0.0.1:28332"

SOLO_PERCENT = 20
REQUEST_TIMEOUT_SECONDS = 10


running = True


def stop_program(signum, frame):
    global running
    running = False
    print("\n🛑 Strategy Manager wird beendet …")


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


def switch_pool(use_fallback: bool) -> None:
    response = requests.patch(
        f"{BITAXE_URL}/api/system",
        json={"useFallbackStratum": 1 if use_fallback else 0},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()


def apply_strategy(raw_block: bytes) -> None:
    block_hash = get_block_hash(raw_block)

    # Zufallszahl von 0 bis 99:
    # 0 bis 19 = Solo, 20 bis 99 = Braiins
    roll = secrets.randbelow(100)
    use_solo = roll < SOLO_PERCENT
    desired_mode = "SOLO / CKPool" if use_solo else "POOL / Braiins"

    print("=" * 70)
    print("📦 Neuer Bitcoin Block erkannt")
    print(f"🔗 Block Hash: {block_hash}")
    print(f"📏 Blockgröße: {len(raw_block):,} Bytes")
    print(f"🎲 Zufallswert: {roll} → Ziel: {desired_mode}")

    try:
        before = get_bitaxe_info()
        currently_fallback = bool(before.get("isUsingFallbackStratum", 0))
        uptime_before = before.get("uptimeSeconds", "?")

        if currently_fallback == use_solo:
            print(f"✅ Bitaxe ist bereits im gewünschten Modus: {desired_mode}")
            print(f"⏱️ Uptime: {uptime_before} Sekunden")
            return

        print(f"🔄 Wechsle live auf: {desired_mode}")
        switch_pool(use_solo)

        # Dem Stratum Client kurz Zeit für die neue Verbindung geben
        time.sleep(5)

        after = get_bitaxe_info()
        actual_fallback = bool(after.get("isUsingFallbackStratum", 0))
        uptime_after = after.get("uptimeSeconds", "?")
        scriptsig = after.get("scriptsig", "unbekannt")

        if actual_fallback == use_solo:
            print(f"✅ Poolwechsel erfolgreich: {desired_mode}")
            print(f"⏱️ Uptime: {uptime_before} → {uptime_after} Sekunden")
            print(f"🧾 Scriptsig: {scriptsig}")
        else:
            print("⚠️ Der gewünschte Poolstatus wurde noch nicht bestätigt")
            print(f"   Erwartet Fallback: {int(use_solo)}")
            print(f"   Tatsächlich: {int(actual_fallback)}")

    except requests.RequestException as error:
        print(f"❌ Bitaxe API Fehler: {error}")
    except ValueError as error:
        print(f"❌ Ungültige API Antwort: {error}")


def run_test() -> int:
    print("🧪 Testmodus gestartet")
    roll = secrets.randbelow(100)
    use_solo = roll < SOLO_PERCENT
    desired_mode = "SOLO / CKPool" if use_solo else "POOL / Braiins"

    print(f"🎲 Zufallswert: {roll} → Ziel: {desired_mode}")

    try:
        before = get_bitaxe_info()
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
        actual_fallback = bool(after.get("isUsingFallbackStratum", 0))
        uptime_after = after.get("uptimeSeconds", "?")
        scriptsig = after.get("scriptsig", "unbekannt")

        if actual_fallback == use_solo:
            print(f"✅ Test erfolgreich: {desired_mode}")
            print(f"⏱️ Uptime: {uptime_before} → {uptime_after} Sekunden")
            print(f"🧾 Scriptsig: {scriptsig}")
            return 0

        print("❌ Test fehlgeschlagen: Poolstatus stimmt nicht")
        return 1

    except requests.RequestException as error:
        print(f"❌ Bitaxe API Fehler: {error}")
        return 1


def main() -> int:
    signal.signal(signal.SIGINT, stop_program)
    signal.signal(signal.SIGTERM, stop_program)

    context = zmq.Context()
    socket = context.socket(zmq.SUB)

    socket.setsockopt(zmq.SUBSCRIBE, b"rawblock")
    socket.setsockopt(zmq.RCVTIMEO, 1000)
    socket.connect(BITCOIN_ZMQ_URL)

    print("🟢 Bitcoin Strategy Manager gestartet")
    print(f"📡 ZMQ: {BITCOIN_ZMQ_URL}")
    print(f"⛏️ Bitaxe: {BITAXE_URL}")
    print(f"🎯 Strategie: {SOLO_PERCENT} % Solo, {100 - SOLO_PERCENT} % Braiins")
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
        print("👋 Strategy Manager beendet")

    return 0


if __name__ == "__main__":
    if "--test" in sys.argv:
        sys.exit(run_test())
    sys.exit(main())
