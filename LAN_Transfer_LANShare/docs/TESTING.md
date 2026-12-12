# Testing & Verification — LANShare

The standalone **LANShare** suite (`LAN_Transfer_LANShare/tests/`) contains **6 automated pytest tests** covering protocol transfers, multi-device parallel delivery, `FT_CHAT` messaging, progress synchronization, dual LAN/Wi-Fi adapter modes, cache-busting headers, browser UI validation, built-in network setup, and offline asset constraints.

```powershell
cd LAN_Transfer_LANShare
python -B -m pytest tests -v -p no:cacheprovider
```

| File | Tests | What It Verifies |
|---|---|---|
| `tests/test_lanshare.py` | 4 | Loopback UDP discovery (`discover_peers`), raw nested folder & `.zip` folder transfer with SHA-256 verification, parallel multi-device `send_path_multi` delivery, `FT_CHAT` `/local/lanshare/chat/send` + `clear` + validation, bidirectional `FT_PROGRESS` sync (`percent == 100.0`, `synced == True`), clean 0-byte & `FT_PING` `/local/lanshare/test-peer` handling, virtual/pseudo-adapter filtering, offline asset check (`http://`/`https://`/`cdn` absent), `Cache-Control: no-store` + versioned CSS URL, Light/Dark theme markers, `/favicon.ico`, `/local/lanshare/open-save`, `/local/lanshare/mode`, `/local/lanshare/role`, and `/local/lanshare/send` IP validation |
| `tests/test_netsetup.py` | 2 | Wired Ethernet static IP & LANShare firewall dry-run (`9443`, `37021`, `icmpv4:8,any`, `192.168.50.0/24,LocalSubnet`), plus Ethernet-first priority & Wi-Fi fallback routing |

---

## Standalone Executable Verification

Build `LAN_Transfer_LANShare/dist/LANShare/LANShare.exe` with:
```powershell
cd LAN_Transfer_LANShare
python -B tools/build_exe.py
```

Copy `LANShare.exe` alone into an empty temporary directory, run `--no-browser --ui-port <port>`, and verify `/`, `/static/lanshare.css`, `/favicon.ico`, `/local/lanshare/status` (steady Wi-Fi without false LAN), `/local/lanshare/mode`, `/local/lanshare/role`, `/local/lanshare/test-peer`, and `/local/lanshare/netsetup` dry-run actions all respond cleanly with zero external files or `.bat` launchers.
