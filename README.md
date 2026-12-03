# VPS-Quantitative-research

Autonomous 24/7 & Scheduled (`12:00 PM – 9:00 PM BDT`) **MetaTrader 5 Personal VPS** backend for Windows 10/11, powered by a **4-file Modular Python MVC** architecture (`FastAPI` + `SQLite WAL`), **native MetaTrader5 SDK**, **hardware S3 RTC auto-wake Sentinel**, and live sync to `https://trade.ponnostack.shop`.

> **Visual Guide:** Open `index.html` directly in any browser for an interactive, Light-Mode step-by-step migration checklist with 1-click copy buttons.

---

## Modular 4-File MVC Architecture

Adding any future API feature requires ONLY 4 files (`model`, `service`, `controller`, `route`) — you **never** edit `main.py` or `core/`:

```text
C:\mt5-vps\
├── core\
│   ├── config.py            # Loads .env (VPS_SYNC_URL, API_BASE_URL, VPS_API_KEY, MT5_TERMINAL_PATH, WIFI_SSID)
│   ├── database.py          # SQLite WAL (data/vps.db) + auto-pruning
│   ├── router_registry.py   # Zero-Touch Auto-Router: auto-discovers & mounts every routes/*_route.py
│   └── logger.py            # RotatingFileHandler (1 MB x 3 backups)
├── models\                  # Pydantic schemas & SQLite helpers
├── services\                # Native MT5 SDK (dynamic Exness m/c resolver), Power/Telemetry, Sync Loop
├── controllers\             # Standard { success, data, message } handlers
├── routes\                  # *_route.py modules (auto-mounted by core/router_registry.py)
├── sentinel.py              # Autonomous Windows Task Scheduler supervisor (S3 RTC wake + power-cut loop + lid listener)
├── main.py                  # Thin FastAPI bootstrap (127.0.0.1:5000)
├── index.html               # Self-contained visual New PC Setup & Migration Guide
├── .env.example             # Safe placeholder env template (ZERO real secrets)
└── requirements.txt
```

---

## New PC Setup & Migration Guide

### Prerequisites
- Windows 10 or Windows 11 (64-bit) with Administrator access
- **Python 3.11 (64-bit)** installed with `PATH` enabled
- **Git** for Windows
- **MetaTrader 5** installed (`C:\Program Files\MetaTrader 5\terminal64.exe`) and logged into Exness (Standard USD `m` or Standard Cent USC `c` auto-detected)

### Step 1 — Clone & Create Virtual Environment
```powershell
git clone https://github.com/ShakhawatHossainShopon/VPS-Quantitative-research.git C:\mt5-vps
cd C:\mt5-vps
python -m venv venv
.\venv\Scripts\python.exe -m pip install --upgrade pip
.\venv\Scripts\pip.exe install -r requirements.txt
```

### Step 2 — Configure `.env` (Never Commit Secrets!)
```powershell
Copy-Item C:\mt5-vps\.env.example C:\mt5-vps\.env
notepad C:\mt5-vps\.env
```
Fill in your real values inside `C:\mt5-vps\.env`:
```env
VPS_SYNC_URL=https://trade.ponnostack.shop/api/vps/sync
API_BASE_URL=https://trade.ponnostack.shop/api
VPS_API_KEY=CHANGE_ME_YOUR_64_HEX_VPS_API_KEY
MT5_TERMINAL_PATH=C:\Program Files\MetaTrader 5\terminal64.exe
WIFI_SSID=YOUR_WIFI_NETWORK_NAME
SYNC_INTERVAL=3
VPS_MODE=SCHEDULED_12_21
HOST=127.0.0.1
PORT=5000
```

### Step 3 — Apply Windows Power Policies (Administrator PowerShell)
```powershell
powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
powercfg /setdcvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
powercfg /setacvalueindex SCHEME_CURRENT SUB_SLEEP UNATTENDSLEEP 0
powercfg /setdcvalueindex SCHEME_CURRENT SUB_SLEEP UNATTENDSLEEP 0
powercfg /change standby-timeout-ac 0
powercfg /change standby-timeout-dc 0
powercfg /setacvalueindex SCHEME_CURRENT SUB_SLEEP RTCWAKE 1
powercfg /setdcvalueindex SCHEME_CURRENT SUB_SLEEP RTCWAKE 1
powercfg /setactive SCHEME_CURRENT
```
*(Optional: On Lenovo laptops with `ACPIVPC` / `\\.\EnergyDrv`, `sentinel.py` automatically enables hardware Battery Conservation Mode on startup; on other brands it skips safely.)*

### Step 4 — Register Windows Task Scheduler (`MT5_Personal_VPS_Sentinel`)
```powershell
$action = New-ScheduledTaskAction -Execute "C:\mt5-vps\venv\Scripts\pythonw.exe" -Argument '"C:\mt5-vps\sentinel.py"' -WorkingDirectory "C:\mt5-vps"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:COMPUTERNAME\$env:USERNAME"
$principal = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\$env:USERNAME" -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -WakeToRun -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "MT5_Personal_VPS_Sentinel" -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force
Start-ScheduledTask -TaskName "MT5_Personal_VPS_Sentinel"
```

### Step 5 — Verify Live Sync
Wait ~12 seconds, then confirm live status and MT5 balance:
```powershell
Get-ScheduledTask -TaskName "MT5_Personal_VPS_Sentinel" | Select-Object TaskName, State
Invoke-RestMethod "http://127.0.0.1:5000/api/vps/health"
(Invoke-RestMethod "https://trade.ponnostack.shop/api/vps/status").data | Select-Object computed_state, vps_mode, lid_state, mt5_connection
```

---

## AI Auto-Setup Prompt (Antigravity / GPT)

Copy and paste the prompt below into **Antigravity**, **ChatGPT**, or any coding agent on a new Windows 10/11 PC to automate the entire setup:

```text
You are setting up my MT5 Personal VPS (VPS-Quantitative-research) on this Windows 10/11 64-bit PC. Execute step-by-step and verify each step live:

1. Check prerequisites:
   - Verify Python 3.11 (64-bit), Git, and MetaTrader 5 (`C:\Program Files\MetaTrader 5\terminal64.exe`) are installed. If Python 3.11 (64-bit) is missing, install it silently with PATH enabled.
2. Clone & install backend:
   - Clone `https://github.com/ShakhawatHossainShopon/VPS-Quantitative-research.git` into `C:\mt5-vps`.
   - Create `C:\mt5-vps\venv` using Python 3.11 (64-bit) and run `pip install -r requirements.txt`.
3. Configure `.env` securely:
   - Copy `.env.example` to `.env` (keep `.env` strictly gitignored — NEVER commit secrets).
   - Pause and ask me ONLY for my `VPS_API_KEY` and `WIFI_SSID` (and confirm `MT5_TERMINAL_PATH` if non-default).
4. Apply Windows 24/7 Power Policies (Admin):
   - Set AC & DC `LIDACTION=0`, AC & DC `UNATTENDSLEEP=0`, AC & DC `standby-timeout=0`, and AC & DC `RTCWAKE=1` on `SCHEME_CURRENT`, then run `powercfg /setactive SCHEME_CURRENT`.
5. Register autonomous Task Scheduler job:
   - Register `MT5_Personal_VPS_Sentinel` to run `C:\mt5-vps\venv\Scripts\pythonw.exe "C:\mt5-vps\sentinel.py"` AtLogOn with Highest Privileges, `AllowStartIfOnBatteries=True`, `DontStopIfGoingOnBatteries=True`, `WakeToRun=True`, Unlimited execution time, and Restart on failure.
6. Start & Verify live:
   - Start `MT5_Personal_VPS_Sentinel`, wait ~12 seconds, and verify `GET https://trade.ponnostack.shop/api/vps/status` returns `ONLINE`, `mt5_connection.connected=true`, and live MT5 `balance`.
```
