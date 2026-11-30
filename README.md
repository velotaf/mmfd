# MMFD - Monero Mining Farm Dashboard

A self-hosted dashboard to monitor and manage a Monero mining farm, including CPU and GPU miners.

<img width="1097" height="932" alt="image" src="https://github.com/user-attachments/assets/3c1d4b69-5740-4802-abe9-ff1f1bb37db9" />

## Features

- Monitor CPU and GPU miners.
- View individual and combined hashrates.
- Track estimated daily Monero rewards and profit.
- View MoneroOcean GPU worker statistics.
- Monitor miner online/offline status.
- Add, edit, and remove miners.
- Track power consumption and electricity costs.
- Display values in CAD, USD, EUR, GBP, BTC, and XMR.
- Configure Monero proxy and local node connections.
- Privacy mode to hide IP addresses in the dashboard.

## Requirements

- Linux (Debian or Ubuntu recommended).
- Python 3.10 or newer (required by the pinned `requests` version).
- Python virtual environment support.
- Network access to your miners and Monero services.

## Installation

Clone the repository:

```bash
git clone https://github.com/velotaf/mmfd.git
cd mmfd
```

Create and activate a Python virtual environment:

```bash
python3 -m venv venv
source venv/bin/activate
```

Install dependencies:

```bash
pip install --upgrade pip
pip install -r requirements.txt
```

Create your local configuration files:

```bash
cp power_config.example.json power_config.json
cp pool_config.example.json pool_config.json
chmod 600 pool_config.json
```

The dashboard loads Chart.js from a CDN for the hashrate chart, so that page
needs internet access (or a locally served copy of Chart.js).

Start the dashboard:

```bash
python app.py
```

Open your browser at:

http://localhost:8080

## Configuration

### CPU and GPU Miners

Use the **Miner Management** section in the dashboard to add and configure your miners.

CPU miners require:
- Miner name.
- Power consumption in watts.
- Miner API URL.
- Telemetry URL.

GPU miners require:
- Miner name.
- Power consumption in watts.
- Miner type (SRBMiner or BzMiner).
- Host address.
- Telemetry URL.

### MoneroOcean

Configure your Monero wallet address and GPU worker names in the **Pool Setup** section.

GPU worker statistics require a valid wallet address and matching worker names.

### Infrastructure

The default infrastructure settings are:

- Monero proxy: `127.0.0.1:3333`
- Monero node: `127.0.0.1:18081`

Adjust these values to match your network.

### Power Consumption

Configure your electricity rate in CAD per kWh and the power consumption of your miners.

The default example rate is `0.09 CAD/kWh`.

## Runtime Files

The following files are created or used locally and should not be committed:

| File | Purpose |
|---|---|
| `mining.db` | Mining history database |
| `power_config.json` | Personal power configuration |
| `pool_config.json` | Wallet and pool worker configuration |
| `infrastructure_config.json` | Local proxy and node settings |
| `*.bak`, `*.tmp` | Config backups and atomic-write temporary files |

Example configuration files are provided in the repository.

## Dependencies

- Flask
- Requests

See `requirements.txt` for exact versions.

## Security

The dashboard does not include built-in authentication, and all endpoints —
including the ones that change config or reboot miners — are unauthenticated.
By default `app.py` binds to `0.0.0.0`, so the dashboard is reachable from
every interface on the host.

**Do not expose it directly to the public internet.**

Use a trusted private network, VPN, firewall, or authenticated reverse proxy to restrict access.

## Running tests

The regression tests use only the Python standard library:

```bash
python -m unittest discover -s tests -v
```

## License

This project is licensed under the MIT License. See the `LICENSE` file for details.
