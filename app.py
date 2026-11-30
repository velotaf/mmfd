from flask import Flask, render_template, jsonify, request
import requests
import threading
import time
import sqlite3
import socket
import json
import tempfile
import shutil
import os
import math
import re
from urllib.parse import urlsplit
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

POWER_CONFIG_PATH = os.path.join(BASE_DIR, "power_config.json")
POOL_CONFIG_PATH = os.path.join(BASE_DIR, "pool_config.json")
DB = os.path.join(BASE_DIR, "mining.db")

app = Flask(__name__)


# ============================================================
# CURRENCY / EXCHANGE RATE MANAGER
# ============================================================

CURRENCY_REFRESH_SECONDS = 300       # Check providers every 5 minutes
CURRENCY_STALE_SECONDS = 15 * 60     # Mark values stale after 15 minutes
CURRENCY_WARNING_SECONDS = 6 * 60 * 60  # Prominent warning after 6 hours

CURRENCY_CACHE = {
    "fiat_rates": {"CAD": 1.0},
    "fiat_updated_at": None,
    "fiat_source": None,
    "fiat_market_date": None,
    "coin_prices": {
        "XMR": {},
        "BTC": {}
    },
    "coin_updated_at": {},
    "coin_source": {},
    "last_attempt": 0
}

CURRENCY_LOCK = threading.Lock()


def _valid_currency_number(value):
    try:
        number = float(value)
        return number if math.isfinite(number) and number > 0 else None
    except (TypeError, ValueError):
        return None


def refresh_currency_cache(force=False):
    now = time.time()

    if not force and now - CURRENCY_CACHE["last_attempt"] < CURRENCY_REFRESH_SECONDS:
        return

    with CURRENCY_LOCK:
        now = time.time()

        if not force and now - CURRENCY_CACHE["last_attempt"] < CURRENCY_REFRESH_SECONDS:
            return

        CURRENCY_CACHE["last_attempt"] = now

        # ----------------------------------------------------
        # FIAT EXCHANGE RATES: FRANKFURTER
        # ----------------------------------------------------
        try:
            response = requests.get(
                "https://api.frankfurter.dev/v1/latest",
                params={"base": "CAD", "symbols": "USD,EUR,GBP"},
                timeout=8
            )
            response.raise_for_status()
            data = response.json()

            if data.get("base") != "CAD":
                raise ValueError("Unexpected Frankfurter base currency")

            new_rates = {"CAD": 1.0}

            for currency in ("USD", "EUR", "GBP"):
                value = _valid_currency_number(data.get("rates", {}).get(currency))
                if value is None:
                    raise ValueError(f"Invalid Frankfurter rate: {currency}")
                new_rates[currency] = value

            CURRENCY_CACHE["fiat_rates"] = new_rates
            CURRENCY_CACHE["fiat_updated_at"] = time.time()
            CURRENCY_CACHE["fiat_source"] = "Frankfurter"
            CURRENCY_CACHE["fiat_market_date"] = data.get("date")

        except Exception as exc:
            print(f"[CURRENCY] Frankfurter unavailable: {exc}")

        # ----------------------------------------------------
        # CRYPTO PRICES: COINGECKO PRIMARY
        # ----------------------------------------------------
        coingecko_ok = set()

        try:
            response = requests.get(
                "https://api.coingecko.com/api/v3/simple/price",
                params={
                    "ids": "monero,bitcoin",
                    "vs_currencies": "cad,usd,eur,gbp"
                },
                timeout=8
            )
            response.raise_for_status()
            data = response.json()

            for symbol, coin_id in (("XMR", "monero"), ("BTC", "bitcoin")):
                quotes = data.get(coin_id, {})
                prices = {}

                for currency in ("cad", "usd", "eur", "gbp"):
                    value = _valid_currency_number(quotes.get(currency))
                    if value is not None:
                        prices[currency.upper()] = value

                if "CAD" in prices:
                    CURRENCY_CACHE["coin_prices"][symbol] = prices
                    CURRENCY_CACHE["coin_updated_at"][symbol] = time.time()
                    CURRENCY_CACHE["coin_source"][symbol] = "CoinGecko"
                    coingecko_ok.add(symbol)

        except Exception as exc:
            print(f"[CURRENCY] CoinGecko unavailable: {exc}")

        # ----------------------------------------------------
        # CRYPTO BACKUP: COINPAPRIKA
        # ----------------------------------------------------
        fiat_rates = CURRENCY_CACHE["fiat_rates"]
        usd_per_cad = fiat_rates.get("USD")

        backup_coins = {
            "XMR": "xmr-monero",
            "BTC": "btc-bitcoin"
        }

        for symbol, coin_id in backup_coins.items():
            if symbol in coingecko_ok:
                continue

            try:
                response = requests.get(
                    f"https://api.coinpaprika.com/v1/tickers/{coin_id}",
                    params={"quotes": "USD"},
                    timeout=8
                )
                response.raise_for_status()
                data = response.json()

                usd_price = _valid_currency_number(
                    data.get("quotes", {}).get("USD", {}).get("price")
                )

                if usd_price is None:
                    raise ValueError(f"Invalid CoinPaprika price for {symbol}")

                if not usd_per_cad:
                    raise ValueError("No CAD/USD exchange rate available")

                cad_price = usd_price / usd_per_cad
                prices = {"USD": usd_price, "CAD": cad_price}

                for currency in ("EUR", "GBP"):
                    rate = fiat_rates.get(currency)
                    if rate:
                        prices[currency] = cad_price * rate

                CURRENCY_CACHE["coin_prices"][symbol] = prices
                CURRENCY_CACHE["coin_updated_at"][symbol] = time.time()
                CURRENCY_CACHE["coin_source"][symbol] = "CoinPaprika"

            except Exception as exc:
                print(f"[CURRENCY] CoinPaprika {symbol} backup unavailable: {exc}")


def get_currency_data():
    refresh_currency_cache()

    now = time.time()
    rates = dict(CURRENCY_CACHE["fiat_rates"])
    metadata = {}

    fiat_updated = CURRENCY_CACHE["fiat_updated_at"]

    for currency in ("CAD", "USD", "EUR", "GBP"):
        updated_at = fiat_updated if currency != "CAD" else fiat_updated
        age = max(0, now - updated_at) if updated_at else None

        metadata[currency] = {
            "source": CURRENCY_CACHE["fiat_source"],
            "updated_at": updated_at,
            "market_date": CURRENCY_CACHE["fiat_market_date"],
            "age_seconds": round(age) if age is not None else None,
            "stale": age is None or age > CURRENCY_STALE_SECONDS,
            "warning": age is None or age > CURRENCY_WARNING_SECONDS
        }

    for symbol in ("XMR", "BTC"):
        prices = CURRENCY_CACHE["coin_prices"].get(symbol, {})
        cad_price = _valid_currency_number(prices.get("CAD"))

        if cad_price:
            rates[symbol] = 1.0 / cad_price

        updated_at = CURRENCY_CACHE["coin_updated_at"].get(symbol)
        age = max(0, now - updated_at) if updated_at else None

        metadata[symbol] = {
            "source": CURRENCY_CACHE["coin_source"].get(symbol),
            "updated_at": updated_at,
            "age_seconds": round(age) if age is not None else None,
            "stale": age is None or age > CURRENCY_STALE_SECONDS,
            "warning": age is None or age > CURRENCY_WARNING_SECONDS
        }

    return {
        "rates": rates,
        "metadata": metadata,
        "last_attempt": CURRENCY_CACHE["last_attempt"]
    }


def load_cpu_miners():
    with open(POWER_CONFIG_PATH) as f:
        cfg = json.load(f)

    return [
        {
            "name": miner["name"],
            "url": miner["url"],
            "telemetry": miner["telemetry"]
        }
        for miner in cfg.get("cpus", [])
    ]

# Database path is defined in BASE_DIR above.
STATUS_WINDOW = 24 * 60 * 60

# These names identify system services in status_history. Miners must not use
# them or their uptime figures would be mixed with the service's own events.
RESERVED_SERVICE_NAMES = {"POOL", "PROXY", "NODE", "TELEMETRY"}


# ============================================================
# DATABASE
# ============================================================

# Pool config path is defined in BASE_DIR above.


def load_pool_config():
    try:
        with open(POOL_CONFIG_PATH, "r") as f:
            config = json.load(f)
        return {
            "wallet": str(config.get("wallet", "")).strip(),
            "gpu_workers": config.get("gpu_workers", [])
        }
    except (OSError, json.JSONDecodeError):
        return {"wallet": "", "gpu_workers": []}


def get_moneroocean_gpu_hashrate():
    config = load_pool_config()
    wallet = config["wallet"]
    workers = config["gpu_workers"]

    if not wallet or not workers:
        return 0.0

    total = 0.0

    for worker in workers:
        url = (
            f"https://api.moneroocean.stream/miner/"
            f"{wallet}/stats/{worker}"
        )

        response = requests.get(url, timeout=8)
        response.raise_for_status()
        data = response.json()

        value = data.get("hash2")
        if value is None:
            raise ValueError(f"hash2 absent pour {worker}")

        total += float(value)

    return total


def init_db():
    conn = sqlite3.connect(DB)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS hashrate_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            miner TEXT,
            hashrate REAL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS gpu_hashrate_history (
            timestamp TEXT PRIMARY KEY,
            hashrate REAL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS status_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            service TEXT NOT NULL,
            status TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_status_history_time
        ON status_history(timestamp)
    """)

    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_status_history_service
        ON status_history(service)
    """)

    cutoff = datetime.fromtimestamp(
        datetime.now().timestamp() - 86400
    ).isoformat()

    conn.execute(
        "DELETE FROM hashrate_history WHERE timestamp < ?",
        (cutoff,)
    )
    conn.execute(
        "DELETE FROM gpu_hashrate_history WHERE timestamp < ?",
        (cutoff,)
    )

    conn.commit()
    conn.close()


# ============================================================
# XMRIG
# ============================================================

def get_miner_data(miner):
    try:
        response = requests.get(
            miner["url"],
            timeout=2
        )

        response.raise_for_status()
        data = response.json()

        hashrate = data.get("hashrate", {})
        results = data.get("results", {})
        cpu = data.get("cpu", {})
        connection = data.get("connection", {})
        hugepages = data.get("hugepages", [])

        total = hashrate.get("total", [0, 0, 0])

        current = total[0] if len(total) > 0 else 0
        h1 = total[1] if len(total) > 1 else 0
        h15 = total[2] if len(total) > 2 else 0

        accepted = results.get("shares_good", 0)
        total_shares = results.get("shares_total", 0)
        rejected = max(0, total_shares - accepted)

        threads = cpu.get(
            "threads",
            data.get("resources", {}).get(
                "hardware_concurrency",
                0
            )
        )

        return {
            "name": miner["name"],
            "online": True,

            # Mining
            "hashrate": current,
            "h1": h1,
            "h15": h15,
            "threads": threads,
            "accepted": accepted,
            "rejected": rejected,
            "uptime": data.get("uptime", 0),
            "hugepages": hugepages,
            "worker_id": data.get("worker_id", ""),
            "cpu": cpu.get("brand", ""),
            "pool": connection.get("pool", ""),

            # Machine telemetry
            "telemetry": get_telemetry(miner)
        }

    except Exception as e:
        print(
            f"{miner['name']} ({miner['url']}) error: {e}"
        )

        return {
            "name": miner["name"],
            "online": False,

            "hashrate": 0,
            "h1": 0,
            "h15": 0,
            "threads": 0,
            "accepted": 0,
            "rejected": 0,
            "uptime": 0,
            "hugepages": [],
            "worker_id": "",
            "cpu": "",
            "pool": "",

            "telemetry": None
        }


# ============================================================
# NODE TELEMETRY :3335
# ============================================================

def get_telemetry(miner):
    telemetry_url = miner.get("telemetry")

    if not telemetry_url:
        return None

    try:
        response = requests.get(
            telemetry_url + "/api/status",
            timeout=3
        )

        response.raise_for_status()

        data = response.json()

        return data

    except Exception as e:
        print(
            f"{miner['name']} telemetry error: {e}"
        )
        return None


# ============================================================
# REBOOT NODE
# ============================================================

def reboot_miner(miner):
    telemetry_url = miner.get("telemetry")

    if not telemetry_url:
        return False, "No telemetry endpoint configured"

    try:
        response = requests.post(
            telemetry_url + "/api/reboot",
            timeout=3
        )

        response.raise_for_status()

        data = response.json()

        return True, data.get(
            "message",
            "Reboot sequence started"
        )

    except Exception as e:
        print(
            f"{miner['name']} reboot error: {e}"
        )

        return False, str(e)


def collect_miners():
    return [
        get_miner_data(miner)
        for miner in load_cpu_miners()
    ]


# ============================================================
# STATUS HISTORY
# ============================================================

def record_status(service, status):
    conn = sqlite3.connect(DB)

    cursor = conn.execute("""
        SELECT status
        FROM status_history
        WHERE service = ?
        ORDER BY id DESC
        LIMIT 1
    """, (service,))

    last = cursor.fetchone()

    if last is None or last[0] != status:
        conn.execute("""
            INSERT INTO status_history
            (timestamp, service, status)
            VALUES (?, ?, ?)
        """, (
            datetime.now().isoformat(),
            service,
            status
        ))

        conn.commit()

    conn.close()


def purge_status_history():
    cutoff = (
        datetime.now()
        - timedelta(seconds=STATUS_WINDOW)
    ).isoformat()

    conn = sqlite3.connect(DB)

    conn.execute("""
        DELETE FROM status_history
        WHERE timestamp < ?
    """, (cutoff,))

    conn.commit()
    conn.close()


# ============================================================
# TCP
# ============================================================

def tcp_check(host, port, timeout=2):
    try:
        sock = socket.create_connection(
            (host, port),
            timeout=timeout
        )

        sock.close()
        return True

    except Exception:
        return False


# ============================================================
# POOL
# ============================================================

def get_pool_endpoint(miners):
    for miner in miners:
        pool = miner.get("pool", "")

        if not pool:
            continue

        pool = pool.strip()

        if pool.startswith("stratum+"):
            pool = pool.split("://", 1)[-1]

        if "://" in pool:
            pool = pool.split("://", 1)[1]

        pool = pool.split("/", 1)[0]

        if ":" in pool:
            host, port = pool.rsplit(":", 1)

            try:
                return host, int(port)

            except ValueError:
                pass

    return None, None


def check_pool(miners):
    host, port = get_pool_endpoint(miners)

    if not host or not port:
        return {
            "status": "UNKNOWN",
            "host": ""
        }

    online = tcp_check(
        host,
        port,
        timeout=3
    )

    return {
        "status": "CONNECTED" if online else "OFFLINE",
        "host": f"{host}:{port}"
    }


# ============================================================
# PROXY
# ============================================================


# Infrastructure configuration
INFRA_CONFIG_PATH = os.path.join(
    BASE_DIR,
    "infrastructure_config.json"
)

INFRA_DEFAULTS = {
    "proxy_host": "127.0.0.1",
    "proxy_port": 3333,
    "node_host": "127.0.0.1",
    "node_port": 18081
}


def load_infrastructure_config():
    config = INFRA_DEFAULTS.copy()

    try:
        if os.path.exists(INFRA_CONFIG_PATH):
            with open(INFRA_CONFIG_PATH, "r") as f:
                saved = json.load(f)

            for key in config:
                if key in saved:
                    config[key] = saved[key]

    except Exception as e:
        print("Infrastructure config error:", e)

    return config


def check_proxy():
    config = load_infrastructure_config()

    host = config["proxy_host"]
    port = int(config["proxy_port"])

    online = tcp_check(host, port, timeout=2)

    return {
        "status": "CONNECTED" if online else "OFFLINE",
        "host": f"{host}:{port}"
    }
def get_node_info():
    try:
        config = load_infrastructure_config()
        node_url = f"http://{config['node_host']}:{int(config['node_port'])}/json_rpc"

        response = requests.post(
            node_url,
            json={
                "jsonrpc": "2.0",
                "id": "0",
                "method": "get_info"
            },
            timeout=3
        )

        response.raise_for_status()

        return response.json().get(
            "result",
            {}
        )

    except Exception as e:
        print("Node error:", e)
        return {}


def check_node():
    data = get_node_info()

    if not data:
        return {
            "status": "OFFLINE",
            "height": 0,
            "target": 0
        }

    height = data.get(
        "height",
        0
    )

    target_height = data.get(
        "target_height",
        height
    )

    synchronized = (
        data.get(
            "synchronized",
            False
        )
        or (
            target_height > 0
            and height >= target_height
        )
    )

    if synchronized:
        return {
            "status": "SYNCED",
            "height": height,
            "target": target_height
        }

    return {
        "status": "SYNCING",
        "height": height,
        "target": target_height
    }


# ============================================================
# STATUS EVENTS
# ============================================================

def get_status_events(service):
    cutoff = (
        datetime.now()
        - timedelta(seconds=STATUS_WINDOW)
    ).isoformat()

    conn = sqlite3.connect(DB)

    rows = conn.execute("""
        SELECT timestamp, status
        FROM status_history
        WHERE service = ?
        AND timestamp >= ?
        ORDER BY timestamp ASC
    """, (
        service,
        cutoff
    )).fetchall()

    conn.close()

    return rows


def calculate_status(service):
    now = datetime.now()
    cutoff = now - timedelta(
        seconds=STATUS_WINDOW
    )

    events = get_status_events(service)

    if not events:
        return {
            "status": "UNKNOWN",
            "uptime": 0,
            "downtime": 0,
            "uptime_percent": 0,
            "interruptions": 0
        }

    current_status = events[0][1]
    current_time = cutoff

    uptime = 0
    downtime = 0
    interruptions = 0

    for timestamp, status in events:
        event_time = datetime.fromisoformat(
            timestamp
        )

        if event_time < cutoff:
            continue

        duration = (
            event_time - current_time
        ).total_seconds()

        if current_status == "ONLINE":
            uptime += max(
                0,
                duration
            )
        else:
            downtime += max(
                0,
                duration
            )

        if (
            current_status == "ONLINE"
            and status == "OFFLINE"
        ):
            interruptions += 1

        current_status = status
        current_time = event_time

    duration = (
        now - current_time
    ).total_seconds()

    if current_status == "ONLINE":
        uptime += max(
            0,
            duration
        )
    else:
        downtime += max(
            0,
            duration
        )

    total = uptime + downtime

    uptime_percent = (
        uptime / total * 100
        if total > 0
        else 0
    )

    return {
        "status": current_status,
        "uptime": int(uptime),
        "downtime": int(downtime),
        "uptime_percent": round(
            uptime_percent,
            2
        ),
        "interruptions": interruptions
    }


# ============================================================
# MONITORING WORKER
# ============================================================

def monitoring_worker():
    while True:

        try:
            miners = collect_miners()

            for miner in miners:
                record_status(
                    miner["name"],
                    "ONLINE"
                    if miner["online"]
                    else "OFFLINE"
                )

            online_count = sum(
                1
                for miner in miners
                if miner["online"]
            )

            if online_count == len(miners):
                telemetry_status = "ACTIVE"

            elif online_count > 0:
                telemetry_status = "DEGRADED"

            else:
                telemetry_status = "OFFLINE"

            record_status(
                "TELEMETRY",
                telemetry_status
            )

            pool = check_pool(miners)
            record_status(
                "POOL",
                pool["status"]
            )

            proxy = check_proxy()
            record_status(
                "PROXY",
                proxy["status"]
            )

            node = check_node()
            record_status(
                "NODE",
                node["status"]
            )

            purge_status_history()

        except Exception as e:
            print(
                "Monitoring error:",
                e
            )

        time.sleep(10)


# ============================================================
# HASHRATE HISTORY
# ============================================================

def history_worker():
    last_cleanup = 0

    while True:
        conn = None

        try:
            miners = collect_miners()
            now = time.time()

            # GPU history uses MoneroOcean worker hashrates
            try:
                gpu_hashrate = get_moneroocean_gpu_hashrate()
            except Exception as e:
                print("MoneroOcean GPU history error:", e)
                gpu_hashrate = 0.0

            conn = sqlite3.connect(DB)
            timestamp = datetime.now().isoformat()

            for miner in miners:
                if miner["online"]:
                    conn.execute("""
                        INSERT INTO hashrate_history
                        (timestamp, miner, hashrate)
                        VALUES (?, ?, ?)
                    """, (
                        timestamp,
                        miner["name"],
                        miner["hashrate"]
                    ))

            # Une seule valeur agrégée pour tous les GPU
            conn.execute("""
                INSERT INTO gpu_hashrate_history
                (timestamp, hashrate)
                VALUES (?, ?)
            """, (timestamp, gpu_hashrate))

            # Nettoyage régulier des données de plus de 24 heures
            if now - last_cleanup >= 3600:
                cutoff = datetime.fromtimestamp(
                    now - 86400
                ).isoformat()

                conn.execute(
                    "DELETE FROM hashrate_history WHERE timestamp < ?",
                    (cutoff,)
                )
                conn.execute(
                    "DELETE FROM gpu_hashrate_history WHERE timestamp < ?",
                    (cutoff,)
                )
                last_cleanup = now

            conn.commit()

        except Exception as e:
            print("History error:", e)

        finally:
            if conn:
                conn.close()

        time.sleep(10)


# ============================================================
# MAIN PAGE
# ============================================================

@app.route("/")
def index():

    miners = collect_miners()

    total_hashrate = sum(
        miner["hashrate"]
        for miner in miners
        if miner["online"]
    )

    online = sum(
        1
        for miner in miners
        if miner["online"]
    )

    total_accepted = sum(
        miner["accepted"]
        for miner in miners
    )

    total_rejected = sum(
        miner["rejected"]
        for miner in miners
    )

    return render_template(
        "index.html",
        miners=miners,
        total_hashrate=total_hashrate,
        online=online,
        total_miners=len(miners),
        total_accepted=total_accepted,
        total_rejected=total_rejected
    )


# ============================================================
# MINERS API
# ============================================================

@app.route("/api/miners")
def api_miners():

    miners = collect_miners()

    result = []

    for miner in miners:

        status = calculate_status(
            miner["name"]
        )

        miner["downtime"] = status[
            "downtime"
        ]

        miner["uptime"] = status[
            "uptime"
        ]

        miner["uptime_percent"] = status[
            "uptime_percent"
        ]

        miner["interruptions"] = status[
            "interruptions"
        ]

        result.append(miner)

    return jsonify(result)


# ============================================================
# REBOOT API
# ============================================================

@app.route(
    "/api/miners/<miner_name>/reboot",
    methods=["POST"]
)
def api_reboot(miner_name):

    miner = next(
        (
            m
            for m in load_cpu_miners()
            if m["name"] == miner_name
        ),
        None
    )

    if miner is None:



        return jsonify({
            "success": False,
            "error": "Unknown miner"
        }), 404

    success, message = reboot_miner(
        miner
    )

    if success:
        return jsonify({
            "success": True,
            "message": message,
            "miner": miner_name
        })

    return jsonify({
        "success": False,
        "message": message,
        "miner": miner_name
    }), 500


# ============================================================
# HASHRATE HISTORY API
# ============================================================

@app.route("/api/history")
def api_history():

    conn = sqlite3.connect(DB)

    cursor = conn.execute("""
        SELECT
            cpu.timestamp,
            cpu.hashrate,
            gpu.hashrate
        FROM (
            SELECT timestamp, SUM(hashrate) AS hashrate
            FROM hashrate_history
            GROUP BY timestamp
        ) AS cpu
        LEFT JOIN gpu_hashrate_history AS gpu
            ON gpu.timestamp = cpu.timestamp
        ORDER BY cpu.timestamp ASC
    """)

    history = [
        {
            "timestamp": row[0],
            "hashrate": row[1],
            "gpu_hashrate": row[2]
        }
        for row in cursor.fetchall()
    ]

    conn.close()

    return jsonify(history)


# ============================================================
# SYSTEM STATUS API
# ============================================================

@app.route("/api/status")
def api_status():

    miners = collect_miners()

    pool = check_pool(miners)
    proxy = check_proxy()
    node = check_node()

    telemetry_online = sum(
        1
        for miner in miners
        if miner["online"]
    )

    telemetry_total = len(miners)

    if telemetry_online == telemetry_total:
        telemetry_status = "ACTIVE"

    elif telemetry_online > 0:
        telemetry_status = "DEGRADED"

    else:
        telemetry_status = "OFFLINE"

    return jsonify({
        "miners": {
            "online": telemetry_online,
            "total": telemetry_total
        },

        "telemetry": {
            "status": telemetry_status
        },

        "pool": pool,
        "proxy": proxy,
        "node": node,

        "downtime": {
            "pool": calculate_status("POOL"),
            "proxy": calculate_status("PROXY"),
            "node": calculate_status("NODE"),
            "telemetry": calculate_status("TELEMETRY")
        }
    })


# ============================================================
# PROFIT API
# ============================================================

@app.route("/api/currency")
def api_currency():
    return jsonify({
        "supported": ["CAD", "USD", "EUR", "GBP", "BTC", "XMR"],
        **get_currency_data()
    })


@app.route("/api/profit")
def api_profit():

    currency = request.args.get("currency", "CAD").upper()

    if currency not in ("CAD", "USD", "EUR", "GBP", "BTC", "XMR"):
        return jsonify({"error": "Unsupported currency"}), 400

    try:
        # EXCHANGE RATES
        currency_data = get_currency_data()
        rates = currency_data["rates"]
        metadata = currency_data["metadata"]

        xmr_rate = rates.get("XMR")
        target_rate = rates.get(currency)

        xmr_price = None
        if xmr_rate and target_rate:
            xmr_price = target_rate / xmr_rate

        # FARM
        miners = collect_miners()

        farm_hashrate = sum(
            m["hashrate"]
            for m in miners
            if m["online"]
        )

        # MONEROOCEAN GLOBAL POOL HASHRATE
        r = requests.get(
            "https://api.moneroocean.stream/pool/stats",
            timeout=8
        )
        r.raise_for_status()
        mo = r.json()

        pool_hashrate = float(
            mo.get("pool_statistics", {}).get("hashRate", 0)
        )

        # GLOBAL MONERO NETWORK HASHRATE
        network_hashrate = 0

        public_nodes = [
            "https://xmr-node.cakewallet.com:18081/json_rpc",
            "https://node.xmr.to:18081/json_rpc"
        ]

        for rpc in public_nodes:
            try:
                r = requests.post(
                    rpc,
                    json={
                        "jsonrpc": "2.0",
                        "id": "0",
                        "method": "get_info"
                    },
                    timeout=6
                )
                r.raise_for_status()

                info = r.json().get("result", {})
                difficulty = float(info.get("difficulty", 0))
                target = float(info.get("target", 120))

                if difficulty > 0 and target > 0:
                    network_hashrate = difficulty / target
                    break

            except Exception as e:
                print("Public node error:", e)

        # MONERO TAIL EMISSION
        block_reward = 0.6

        # CPU MINING REWARD (XMR/DAY)
        daily_reward = 0

        if farm_hashrate > 0 and network_hashrate > 0:
            daily_reward = (
                farm_hashrate
                / network_hashrate
                * block_reward
                * 720
            )

        daily_profit = (
            daily_reward * xmr_price
            if xmr_price is not None else None
        )

        # GPU HASHRATES FROM MINER MANAGEMENT
        gpu_hashrate = 0.0

        try:
            for miner in load_gpu_miners():
                gpu_data = get_gpu_data(miner)
                gpu_hashrate += float(
                    gpu_data.get("hashrate_1m", 0) or 0
                )
        except Exception as e:
            print("GPU hashrate error:", e)

      # MONEROOCEAN PEARLHASH PROFIT FACTOR
        pearlhash_profit = float(
            mo.get("pool_statistics", {})
              .get("coins", {})
              .get("44109", {})
              .get("profit", 0)
        )


        gpu_daily_reward = gpu_hashrate * pearlhash_profit
        total_daily_reward = daily_reward + gpu_daily_reward

        total_daily_profit = (
            total_daily_reward * xmr_price
            if xmr_price is not None else None
        )

        return jsonify({
            "farm_hashrate": farm_hashrate,
            "pool_hashrate": pool_hashrate,
            "network_hashrate": network_hashrate,
            "currency": currency,
            "xmr_price": xmr_price,
            "xmr_price_cad": (
                1 / xmr_rate if xmr_rate else None
            ),
            "currency_metadata": metadata.get(currency),
            "xmr_metadata": metadata.get("XMR"),
            "daily_reward": daily_reward,
            "daily_profit": daily_profit,
            "gpu_daily_reward": gpu_daily_reward,
            "total_daily_reward": total_daily_reward,
            "total_daily_profit": total_daily_profit
        })

    except Exception as e:
        print("Profit API error:", e)

        return jsonify({
            "farm_hashrate": 0,
            "pool_hashrate": 0,
            "network_hashrate": 0,
            "currency": currency,
            "xmr_price": None,
            "xmr_price_cad": None,
            "currency_metadata": None,
            "xmr_metadata": None,
            "daily_reward": 0,
            "daily_profit": None,
            "gpu_daily_reward": 0,
            "total_daily_reward": 0,
            "total_daily_profit": None
        })


# ============================================================
# GPU MINERS
# ============================================================

def load_gpu_miners():
    with open(POWER_CONFIG_PATH) as f:
        cfg = json.load(f)

    return [
        {
            "name": miner["name"],
            "host": miner["host"],
            "telemetry": miner["telemetry"],
            "type": miner.get("type", "srbminer")
        }
        for miner in cfg.get("gpus", [])
    ]


def init_gpu_db():
    conn = sqlite3.connect(DB)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS gpu_incidents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            miner TEXT NOT NULL,
            event TEXT NOT NULL,
            details TEXT
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_gpu_incidents_time
        ON gpu_incidents(timestamp)
    """)
    conn.commit()
    conn.close()


def get_gpu_data(miner):
    result = {
        "name": miner["name"],
        "host": miner["host"],
        "online": False,
        "status": "OFFLINE",
        "watchdog": "NOT STARTED"
    }

    try:
        is_bzminer = miner.get("type") == "bzminer"

        endpoint = (
            miner["telemetry"] + "/status"
            if is_bzminer
            else miner["telemetry"] + "/api/status"
        )

        response = requests.get(endpoint, timeout=4)
        response.raise_for_status()
        data = response.json()

        if is_bzminer:
            devices = data.get("devices", [])
            pools = data.get("pools", [])
            device = devices[0] if devices else {}

            hashrate = sum(
                float(rate or 0)
                for gpu in devices
                for rate in gpu.get("hashrate", [])
            )

            running = any(
                int(pool.get("status", 0) or 0) == 1
                for pool in pools
            )

            power_reading = float(device.get("power") or 0)

            result.update({
                "online": True,
                "gpu_available": bool(devices),
                "gpu_name": device.get("name", "Unknown"),
                "temperature": device.get("core_temp"),
                "usage": None,
                "power": power_reading if power_reading > 0 else None,
                "memory_used": (
                    float(device.get("total_memory", 0))
                    - float(device.get("free_memory", 0))
                ),
                "memory_total": device.get("total_memory"),
                "miner_running": running,
                "stats_available": bool(devices),
                "hashrate_1m": hashrate,
                "hashrate_15m": 0,
                "hashrate_1h": 0,
                "accepted": sum(
                    int(pool.get("valid_solutions", 0) or 0)
                    for pool in pools
                ),
                "rejected": sum(
                    int(pool.get("invalid_solutions", 0) or 0)
                    for pool in pools
                ),
                "algorithm": pools[0].get("algorithm", "--") if pools else "--",
                "pool": pools[0].get("current_url", "--") if pools else "--",
                "pool_uptime": 0,
                "last_job_received": None,
                "latency": pools[0].get("average_latency") if pools else None,
                "fan": device.get("fan"),
                "core_clock": device.get("clock_rate"),
                "memory_clock": device.get("memory_rate"),
                "compute_errors": 0
            })

        else:
            gpu = data.get("gpu", {})
            stats = data.get("srbminer_stats", {})
            srbminer = data.get("srbminer", {})

            result.update({
                "online": True,
                "gpu_available": gpu.get("available", False),
                "gpu_name": gpu.get("name", "Unknown"),
                "temperature": gpu.get("temperature"),
                "usage": gpu.get("usage"),
                "power": gpu.get("power"),
                "memory_used": gpu.get("memory_used"),
                "memory_total": gpu.get("memory_total"),
                "miner_running": srbminer.get("running", False),
                "stats_available": stats.get("available", False),
                "hashrate_1m": stats.get("hashrate_1m", 0),
                "hashrate_15m": stats.get("hashrate_15m", 0),
                "hashrate_1h": stats.get("hashrate_1h", 0),
                "accepted": stats.get("accepted", 0),
                "rejected": stats.get("rejected", 0),
                "algorithm": stats.get("algorithm", "--"),
                "pool": stats.get("pool", "--"),
                "pool_uptime": stats.get("pool_uptime", 0),
                "last_job_received": stats.get("last_job_received"),
                "latency": stats.get("latency"),
                "fan": stats.get("fan"),
                "core_clock": stats.get("core_clock"),
                "memory_clock": stats.get("memory_clock"),
                "compute_errors": stats.get("compute_errors", 0)
            })

        if (
            not result["gpu_available"]
            or not result["miner_running"]
            or not result["stats_available"]
            or float(result["hashrate_1m"] or 0) <= 0
        ):
            result["status"] = "DEGRADED"
        else:
            result["status"] = "ACTIVE"

    except Exception as e:
        result["error"] = str(e)

    return result



def record_gpu_state(miner):
    conn = sqlite3.connect(DB)
    service = "GPU:" + miner["name"]

    cursor = conn.execute("""
        SELECT status FROM status_history
        WHERE service = ?
        ORDER BY id DESC LIMIT 1
    """, (service,))
    previous = cursor.fetchone()
    old_status = previous[0] if previous else None
    new_status = miner["status"]

    if old_status != new_status:
        now = datetime.now().isoformat()
        conn.execute("""
            INSERT INTO status_history(timestamp, service, status)
            VALUES (?, ?, ?)
        """, (now, service, new_status))

        if new_status in ("DEGRADED", "OFFLINE"):
            details = miner.get("error") or (
                "GPU miner or telemetry unavailable"
                if new_status == "OFFLINE"
                else "GPU miner degraded or hashrate unavailable"
            )
            conn.execute("""
                INSERT INTO gpu_incidents(timestamp, miner, event, details)
                VALUES (?, ?, ?, ?)
            """, (now, miner["name"], new_status, details))

    cutoff = (
        datetime.now() - timedelta(seconds=STATUS_WINDOW)
    ).isoformat()

    conn.execute(
        "DELETE FROM gpu_incidents WHERE timestamp < ?",
        (cutoff,)
    )
    conn.commit()
    conn.close()


@app.route("/api/gpu-miners")
def api_gpu_miners():
    result = []

    for config in load_gpu_miners():
        miner = get_gpu_data(config)
        record_gpu_state(miner)

        conn = sqlite3.connect(DB)
        cutoff = (
            datetime.now() - timedelta(seconds=STATUS_WINDOW)
        ).isoformat()

        incidents = conn.execute("""
            SELECT COUNT(*) FROM gpu_incidents
            WHERE miner = ? AND timestamp >= ?
        """, (miner["name"], cutoff)).fetchone()[0]

        events = conn.execute("""
            SELECT timestamp, event, details
            FROM gpu_incidents
            WHERE miner = ? AND timestamp >= ?
            ORDER BY id DESC LIMIT 10
        """, (miner["name"], cutoff)).fetchall()
        conn.close()

        miner["incidents_24h"] = incidents
        miner["events"] = [
            {"timestamp": row[0], "event": row[1], "details": row[2]}
            for row in events
        ]
        result.append(miner)

    return jsonify({
        "miners": result,
        "total": len(result),
        "online": sum(1 for m in result if m["status"] == "ACTIVE"),
        "warning": sum(1 for m in result if m["status"] == "DEGRADED"),
        "offline": sum(1 for m in result if m["status"] == "OFFLINE"),
        "hashrate": sum(
            float(m.get("hashrate_1m") or 0)
            for m in result
            if m.get("status") == "ACTIVE"
        ),
        "power": sum(float(m.get("power") or 0) for m in result),
        "incidents_24h": sum(m["incidents_24h"] for m in result)
    })



# ============================================================
# STARTUP
# ============================================================





@app.route("/api/miner-management", methods=["GET", "POST"])
def api_miner_management():
    config_path = POWER_CONFIG_PATH

    def valid_url(value):
        try:
            parsed = urlsplit(value)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                return False

            # Accessing .port raises ValueError for out-of-range ports.
            parsed.port
            return True
        except (TypeError, ValueError):
            return False

    def save_config(cfg):
        backup_path = config_path + ".bak"
        if not os.path.exists(backup_path):
            shutil.copy2(config_path, backup_path)

        fd, temp_path = tempfile.mkstemp(
            prefix="power_config_",
            suffix=".tmp",
            dir=os.path.dirname(config_path)
        )

        try:
            with os.fdopen(fd, "w") as f:
                json.dump(cfg, f, indent=2)
                f.write("\n")

            os.chmod(temp_path, os.stat(config_path).st_mode)
            os.replace(temp_path, config_path)
        except Exception:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
            raise

    try:
        with open(config_path, "r") as f:
            cfg = json.load(f)

        if request.method == "GET":
            return jsonify({
                "cpus": cfg.get("cpus", []),
                "gpus": cfg.get("gpus", [])
            })

        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid JSON payload"}), 400

        action = data.get("action")
        category = data.get("category")

        if action not in ("add", "update", "delete"):
            return jsonify({"error": "Invalid action"}), 400

        if category not in ("cpus", "gpus"):
            return jsonify({"error": "Invalid miner category"}), 400

        entries = cfg.setdefault(category, [])
        old_name = str(data.get("old_name", "")).strip()

        if action in ("update", "delete"):
            existing = next(
                (item for item in entries if item.get("name") == old_name),
                None
            )
            if existing is None:
                return jsonify({"error": "Miner not found"}), 404

        if action == "delete":
            entries.remove(existing)
            save_config(cfg)
            return jsonify({"success": True, "cpus": cfg["cpus"], "gpus": cfg["gpus"]})

        name = str(data.get("name", "")).strip()

        if not name or len(name) > 40 or not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            return jsonify({"error": "Name must use letters, numbers, dots, underscores or hyphens"}), 400

        if name.upper() in RESERVED_SERVICE_NAMES:
            return jsonify({"error": "This miner name is reserved for a system service"}), 400

        all_names = [
            item.get("name", "").casefold()
            for group in ("cpus", "gpus")
            for item in cfg.get(group, [])
            if not (
                action == "update"
                and group == category
                and item.get("name") == old_name
            )
        ]

        if name.casefold() in all_names:
            return jsonify({"error": "A miner with this name already exists"}), 400

        watts = data.get("watts")
        if isinstance(watts, bool):
            return jsonify({"error": "Invalid watts value"}), 400

        try:
            watts = float(watts)
            if not math.isfinite(watts) or watts < 0:
                raise ValueError()
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid watts value"}), 400

        if category == "cpus":
            url = str(data.get("url", "")).strip()
            telemetry = str(data.get("telemetry", "")).strip()

            if not valid_url(url) or not valid_url(telemetry):
                return jsonify({"error": "CPU URLs must be valid HTTP or HTTPS URLs"}), 400

            miner = {
                "name": name,
                "watts": watts,
                "url": url,
                "telemetry": telemetry.rstrip("/")
            }

        else:
            host = str(data.get("host", "")).strip()
            telemetry = str(data.get("telemetry", "")).strip()
            miner_type = data.get("type", "srbminer")

            if not host or any(c in host for c in "/:@ "):
                return jsonify({"error": "Invalid GPU host"}), 400

            if not valid_url(telemetry):
                return jsonify({"error": "GPU telemetry must be a valid HTTP or HTTPS URL"}), 400

            try:
                telemetry_host = urlsplit(telemetry).hostname
            except ValueError:
                telemetry_host = None

            if telemetry_host != host:
                return jsonify({"error": "GPU host must match the telemetry URL host"}), 400

            if miner_type not in ("srbminer", "bzminer"):
                return jsonify({"error": "GPU type must be srbminer or bzminer"}), 400

            endpoint = "/status" if miner_type == "bzminer" else "/api/status"

            miner = {
                "name": name,
                "watts": watts,
                "type": miner_type,
                "host": host,
                "telemetry": telemetry.rstrip("/"),
                "url": telemetry.rstrip("/") + endpoint
            }

        if action == "add":
            entries.append(miner)
        else:
            index = entries.index(existing)
            entries[index] = miner

        save_config(cfg)

        return jsonify({
            "success": True,
            "cpus": cfg["cpus"],
            "gpus": cfg["gpus"]
        })

    except Exception as error:
        return jsonify({"error": str(error)}), 500


@app.route("/api/pool/config", methods=["GET", "POST"])
def api_pool_config():
    config_path = POOL_CONFIG_PATH

    try:
        if request.method == "GET":
            return jsonify(load_pool_config())

        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid JSON payload"}), 400

        wallet = str(data.get("wallet", "")).strip()
        workers = data.get("gpu_workers", [])

        if not wallet or len(wallet) > 200:
            return jsonify({"error": "A valid MoneroOcean wallet is required"}), 400

        if not isinstance(workers, list):
            return jsonify({"error": "GPU workers must be a list"}), 400

        clean_workers = []
        seen = set()

        for worker in workers:
            if not isinstance(worker, str):
                return jsonify({"error": "Invalid GPU worker name"}), 400

            worker = worker.strip()
            if not worker:
                continue

            if len(worker) > 64:
                return jsonify({"error": "GPU worker names must be 64 characters or fewer"}), 400

            if worker.casefold() not in seen:
                clean_workers.append(worker)
                seen.add(worker.casefold())

        config = {"wallet": wallet, "gpu_workers": clean_workers}

        if os.path.exists(config_path):
            shutil.copy2(config_path, config_path + ".bak")

        fd, temp_path = tempfile.mkstemp(
            prefix="pool_config_",
            suffix=".tmp",
            dir=os.path.dirname(config_path)
        )

        try:
            with os.fdopen(fd, "w") as f:
                json.dump(config, f, indent=2)
                f.write("\n")

            os.chmod(temp_path, 0o600)
            os.replace(temp_path, config_path)

        except Exception:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
            raise

        return jsonify({"success": True, **config})

    except Exception as error:
        return jsonify({"error": str(error)}), 500




@app.route("/api/infrastructure/config", methods=["GET", "POST"])
def api_infrastructure_config():
    if request.method == "GET":
        return jsonify(load_infrastructure_config())

    data = request.get_json(silent=True) or {}

    config = {
        "proxy_host": str(data.get("proxy_host", "")).strip(),
        "proxy_port": data.get("proxy_port"),
        "node_host": str(data.get("node_host", "")).strip(),
        "node_port": data.get("node_port")
    }

    for key in ("proxy_host", "node_host"):
        if not re.fullmatch(r"[A-Za-z0-9.-]+", config[key]):
            return jsonify({"error": "Invalid host or IP address."}), 400

    for key in ("proxy_port", "node_port"):
        try:
            config[key] = int(config[key])
        except (TypeError, ValueError):
            return jsonify({"error": "Ports must be numbers."}), 400

        if not 1 <= config[key] <= 65535:
            return jsonify({"error": "Ports must be between 1 and 65535."}), 400

    temp_path = INFRA_CONFIG_PATH + ".tmp"

    try:
        with open(temp_path, "w") as f:
            json.dump(config, f, indent=4)

        os.chmod(temp_path, 0o600)
        os.replace(temp_path, INFRA_CONFIG_PATH)

    except Exception as e:
        print("Infrastructure save error:", e)
        return jsonify({"error": "Could not save configuration."}), 500

    return jsonify({
        "success": True,
        "config": config
    })

@app.route("/api/power/config", methods=["GET", "POST"])
def api_power_config():
    config_path = POWER_CONFIG_PATH

    try:
        with open(config_path, "r") as f:
            cfg = json.load(f)

        if request.method == "GET":
            return jsonify({
                "electricity_rate": cfg.get(
                    "rate_cad_kwh",
                    cfg.get("electricity_rate", 0.09)
                ),
                "cpus": [
                    {"name": item["name"], "watts": item.get("watts", 0)}
                    for item in cfg.get("cpus", [])
                ],
                "gpus": [
                    {"name": item["name"], "watts": item.get("watts", 0)}
                    for item in cfg.get("gpus", [])
                ]
            })

        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Invalid JSON payload"}), 400

        def valid_number(value):
            if isinstance(value, bool):
                return False
            try:
                number = float(value)
                return math.isfinite(number) and number >= 0
            except (TypeError, ValueError):
                return False

        rate = data.get("electricity_rate")
        if not valid_number(rate):
            return jsonify({"error": "Invalid electricity rate"}), 400

        for category in ("cpus", "gpus"):
            submitted = data.get(category)
            existing = cfg.get(category, [])

            if not isinstance(submitted, list):
                return jsonify({"error": f"Invalid {category} list"}), 400

            submitted_names = [
                item.get("name") for item in submitted
                if isinstance(item, dict)
            ]
            existing_names = [item["name"] for item in existing]

            if (
                len(submitted_names) != len(submitted)
                or len(set(submitted_names)) != len(submitted_names)
                or set(submitted_names) != set(existing_names)
            ):
                return jsonify({
                    "error": f"{category.upper()} entries cannot be added or removed"
                }), 400

            watts_by_name = {}
            for item in submitted:
                if not valid_number(item.get("watts")):
                    return jsonify({
                        "error": f"Invalid watts value for {item.get('name')}"
                    }), 400
                watts_by_name[item["name"]] = float(item["watts"])

            # Change watts only; preserve all existing names, URLs and types.
            for item in existing:
                item["watts"] = watts_by_name[item["name"]]

        cfg["rate_cad_kwh"] = float(rate)
        cfg.pop("electricity_rate", None)
        cfg.pop("electricity_currency", None)

        backup_path = config_path + ".bak"
        if not os.path.exists(backup_path):
            shutil.copy2(config_path, backup_path)

        fd, temp_path = tempfile.mkstemp(
            prefix="power_config_",
            suffix=".tmp",
            dir=os.path.dirname(config_path)
        )

        try:
            with os.fdopen(fd, "w") as f:
                json.dump(cfg, f, indent=2)
                f.write("\n")

            os.chmod(temp_path, os.stat(config_path).st_mode)
            os.replace(temp_path, config_path)
        except Exception:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
            raise

        return jsonify({"success": True})

    except Exception as error:
        return jsonify({"error": str(error)}), 500


@app.route("/api/power")
def api_power():
    currency = request.args.get("currency", "CAD").upper()

    if currency not in ("CAD", "USD", "EUR", "GBP", "BTC", "XMR"):
        return jsonify({"error": "Unsupported currency"}), 400

    with open(POWER_CONFIG_PATH) as f:
        cfg = json.load(f)

    total_watts = 0
    details = []

    for miner in cfg["cpus"]:
        active = False
        try:
            r = requests.get(miner["url"], timeout=2)
            r.raise_for_status()
            r.json()
            active = True
        except Exception:
            pass

        watts = float(miner["watts"]) if active else 0
        total_watts += watts
        details.append({
            "name": miner["name"],
            "type": "CPU",
            "active": active,
            "watts": watts
        })

    for gpu in cfg["gpus"]:
        active = False
        try:
            r = requests.get(gpu["url"], timeout=3)
            r.raise_for_status()
            data = r.json()

            if gpu["type"] == "srbminer":
                stats = data.get("srbminer_stats", {})
                active = (
                    data.get("gpu", {}).get("available", False)
                    and data.get("srbminer", {}).get("running", False)
                    and stats.get("available", False)
                    and float(stats.get("hashrate_1m") or 0) > 0
                )
            elif gpu["type"] == "bzminer":
                devices = data.get("devices", [])
                pools = data.get("pools", [])

                hashrate = sum(
                    float(rate or 0)
                    for device in devices
                    for rate in device.get("hashrate", [])
                )

                mining = any(
                    int(pool.get("status", 0) or 0) == 1
                    for pool in pools
                )

                active = bool(devices) and mining and hashrate > 0
        except Exception:
            pass

        watts = float(gpu["watts"]) if active else 0
        total_watts += watts
        details.append({
            "name": gpu["name"],
            "type": "GPU",
            "active": active,
            "watts": watts
        })

    rate = float(cfg.get("rate_cad_kwh", cfg.get("electricity_rate", 0.09)))
    rate_currency = "CAD"

    currency_data = get_currency_data()
    rates = currency_data["rates"]

    source_rate = rates.get(rate_currency)
    target_rate = rates.get(currency)

    daily_cost = None
    if source_rate and target_rate:
        daily_cost = round(
            total_watts / 1000 * 24 * rate * target_rate / source_rate,
            10
        )

    return jsonify({
        "power_watts": round(total_watts, 1),
        "daily_cost": daily_cost,
        "currency": currency,
        "electricity_rate": rate,
        "currency_metadata": currency_data["metadata"].get(currency),
        "details": details
    })




init_db()
init_gpu_db()

threading.Thread(
    target=history_worker,
    daemon=True
).start()

threading.Thread(
    target=monitoring_worker,
    daemon=True
).start()


if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=8080,
        debug=False
    )
