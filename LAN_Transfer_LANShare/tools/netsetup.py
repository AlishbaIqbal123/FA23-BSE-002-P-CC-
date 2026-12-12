#!/usr/bin/env python
"""LANShare network setup: analyse, edit and test the direct-cable / Wi-Fi IP link.

Run the SAME script on both machines (or use the built-in Network & LAN Setup
tab inside the LANShare browser UI):

    python tools/netsetup.py analyze                    # show adapters + verdict
    python tools/netsetup.py set --role server          # 192.168.50.1/24
    python tools/netsetup.py set --role client          # 192.168.50.2/24
    python tools/netsetup.py set --adapter "Ethernet" --ip 10.9.0.5 --prefix 24
    python tools/netsetup.py revert --adapter "Ethernet"  # back to previous / DHCP
    python tools/netsetup.py firewall --role server     # open TCP 9443 + UDP 37021 + ICMP
    python tools/netsetup.py test --peer 192.168.50.1   # ping + port + discovery
    python tools/netsetup.py wizard --role client       # analyse -> set -> test

`set`, `revert` and `firewall` change Windows settings and need an elevated
(Administrator) prompt. Use --dry-run to print the commands without running them.
Previous settings are saved to .netsetup_backup.json so `revert` can undo.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import io
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from shared import constants as C  # noqa: E402
from shared.netinfo import (  # noqa: E402
    Adapter, active_link_summary, candidate_cable_adapters, list_adapters, same_subnet, valid_ipv4,
)

_BASE = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
BACKUP = _BASE / ".netsetup_backup.json"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0


# ----------------------------------------------------------------- helpers
def is_admin() -> bool:
    if os.name != "nt":
        return os.geteuid() == 0
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


def run(cmd: list[str], dry: bool = False, check: bool = False) -> tuple[int, str]:
    print("  $ " + " ".join(f'"{c}"' if " " in c else c for c in cmd))
    if dry:
        return 0, ""
    proc = subprocess.run(cmd, capture_output=True, text=True, creationflags=NO_WINDOW)
    out = (proc.stdout + proc.stderr).strip()
    if out:
        print("    " + out.replace("\n", "\n    "))
    if check and proc.returncode != 0:
        raise SystemExit(f"command failed ({proc.returncode})")
    return proc.returncode, out


def require_admin(dry: bool) -> None:
    if not dry and not is_admin():
        raise SystemExit("This action needs an elevated prompt. Re-run as Administrator "
                         "(or add --dry-run to preview).")


def role_defaults(role: str) -> tuple[str, int]:
    return (C.CABLE_SERVER_IP if role == "server" else C.CABLE_CLIENT_IP), C.CABLE_PREFIX


def peer_default(role: str) -> str:
    return C.CABLE_CLIENT_IP if role == "server" else C.CABLE_SERVER_IP


def pick_adapter(name: str | None) -> Adapter:
    adapters = list_adapters()
    if name:
        for a in adapters:
            if a.name.lower() == name.lower():
                return a
        raise SystemExit(f"adapter '{name}' not found. Run `analyze` to see names.")
    cands = candidate_cable_adapters(adapters)
    if not cands:
        raise SystemExit("No physical wired adapter with link-up found. Plug the cable in, "
                         "or pass --adapter explicitly.")
    # Prefer one with no routable IP yet (link-local / none), then ethernet kind.
    cands.sort(key=lambda a: (not a.link_local_only and bool(a.ipv4), a.kind != "ethernet"))
    if len(cands) > 1:
        print(f"  multiple candidates, choosing '{cands[0].name}' "
              f"(others: {', '.join(c.name for c in cands[1:])}); use --adapter to override")
    return cands[0]


# ---------------------------------------------------------------- analyze
def verdict(a: Adapter) -> str:
    if a.virtual:
        return "virtual - ignore"
    if a.kind == "wifi":
        return "wifi - not the cable"
    if a.status.lower() != "up":
        return f"link {a.status} - cable unplugged / peer off"
    if not a.ipv4:
        return "no IPv4 - needs an address"
    if a.link_local_only:
        return "link-local 169.254.x - needs static IP for reliability"
    return "OK candidate"


def cmd_analyze(args) -> int:
    adapters = list_adapters()
    print(f"\nHost: {socket.gethostname()}   admin: {is_admin()}\n")
    for a in adapters:
        print(f"* {a.name}  [{a.kind}]  {a.status}  {a.speed}")
        print(f"    desc   : {a.description}")
        print(f"    mac    : {a.mac}")
        ips = ", ".join(f"{i}/{p}" for i, p in zip(a.ipv4, a.prefix)) or "-"
        print(f"    ipv4   : {ips}   dhcp={a.dhcp}")
        print(f"    verdict: {verdict(a)}")
    cands = candidate_cable_adapters(adapters)
    print("\nLikely direct-cable adapter(s): " + (", ".join(c.name for c in cands) or "NONE"))
    if args.json:
        print(json.dumps([a.to_dict() for a in adapters], indent=2))
    return 0


# -------------------------------------------------------------------- set
def save_backup(a: Adapter) -> None:
    data = json.loads(BACKUP.read_text()) if BACKUP.exists() else {}
    if a.name not in data:  # keep the ORIGINAL config, never overwrite with ours
        data[a.name] = {"dhcp": a.dhcp, "ipv4": a.ipv4, "prefix": a.prefix}
        BACKUP.write_text(json.dumps(data, indent=2))
        print(f"  saved previous settings of '{a.name}' -> {BACKUP.name}")


def cmd_set(args) -> int:
    ip, prefix = (args.ip, args.prefix) if args.ip else role_defaults(args.role)
    if not valid_ipv4(ip):
        raise SystemExit(f"invalid IPv4: {ip}")
    if not 8 <= prefix <= 30:
        raise SystemExit("prefix must be between 8 and 30")
    require_admin(args.dry_run)
    a = pick_adapter(args.adapter)
    if a.virtual or a.kind == "wifi":
        if not args.force:
            raise SystemExit(f"'{a.name}' looks {a.kind if a.kind=='wifi' else 'virtual'}; use --force to override")
    print(f"\nSetting '{a.name}' -> {ip}/{prefix} (no gateway: direct cable)")
    if not args.dry_run:
        save_backup(a)
    mask = socket.inet_ntoa((0xFFFFFFFF << (32 - prefix) & 0xFFFFFFFF).to_bytes(4, "big"))
    run(["netsh", "interface", "ipv4", "set", "address", f"name={a.name}",
         "source=static", f"address={ip}", f"mask={mask}", "gateway=none"], args.dry_run, check=True)
    # A direct cable must not steal the default route / DNS from Wi-Fi.
    run(["netsh", "interface", "ipv4", "set", "interface", a.name, "metric=500"], args.dry_run)
    if os.name == "nt":
        # Direct cable with no gateway defaults to Public profile; try promoting to Private (best-effort).
        run(["powershell", "-NoProfile", "-Command",
             f"Set-NetConnectionProfile -InterfaceAlias '{a.name}' -NetworkCategory Private -ErrorAction SilentlyContinue"],
            args.dry_run)
    if not args.dry_run:
        time.sleep(2)
        updated = [ad for ad in list_adapters(use_cache=False) if ad.name == a.name]
        if updated and ip in updated[0].ipv4:
            print(f"[ok]   verified '{a.name}' now has IP {ip}/{prefix}")
        else:
            print(f"[WARN] '{a.name}' did not report {ip} yet (Windows may still be applying it)")
    return 0


def cmd_revert(args) -> int:
    require_admin(args.dry_run)
    a = pick_adapter(args.adapter)
    prev = json.loads(BACKUP.read_text()).get(a.name) if BACKUP.exists() else None
    print(f"\nReverting '{a.name}'")
    if prev and prev.get("dhcp") is False and prev.get("ipv4"):
        ip, pfx = prev["ipv4"][0], prev["prefix"][0]
        mask = socket.inet_ntoa((0xFFFFFFFF << (32 - pfx) & 0xFFFFFFFF).to_bytes(4, "big"))
        run(["netsh", "interface", "ipv4", "set", "address", f"name={a.name}",
             "source=static", f"address={ip}", f"mask={mask}"], args.dry_run)
    else:
        run(["netsh", "interface", "ipv4", "set", "address", f"name={a.name}", "source=dhcp"], args.dry_run)
    run(["netsh", "interface", "ipv4", "set", "interface", a.name, "metric=automatic"], args.dry_run)
    return 0


# --------------------------------------------------------------- firewall
def firewall_rules_present() -> bool:
    """Return True if LANShare inbound TCP and UDP firewall rules already exist."""
    if os.name != "nt":
        return True
    kw: dict = {"capture_output": True, "text": True}
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        kw["creationflags"] = subprocess.CREATE_NO_WINDOW
    for rule_name in ("LANShare TCP", "LANShare Discovery"):
        try:
            res = subprocess.run(
                ["netsh", "advfirewall", "firewall", "show", "rule", f"name={rule_name}"],
                timeout=3,
                **kw,
            )
            if res.returncode != 0:
                return False
        except Exception:  # noqa: BLE001
            return False
    return True


def cmd_firewall(args) -> int:
    require_admin(args.dry_run)
    remote_scope = f"{C.CABLE_SUBNET},LocalSubnet"
    rules = [
        ("LANShare TCP", "TCP", str(C.LANSHARE_TCP_PORT)),
        ("LANShare Discovery", "UDP", str(C.LANSHARE_UDP_PORT)),
        ("LANShare Ping", "icmpv4:8,any", ""),
    ]
    for name, proto, port in rules:
        run(["netsh", "advfirewall", "firewall", "delete", "rule", f"name={name}"], args.dry_run)
        cmd = [
            "netsh", "advfirewall", "firewall", "add", "rule", f"name={name}", "dir=in",
            "action=allow", f"protocol={proto}", "profile=any", f"remoteip={remote_scope}",
        ]
        if port:
            cmd.append(f"localport={port}")
        run(cmd, args.dry_run, check=True)
    if getattr(sys, "frozen", False):
        run(["netsh", "advfirewall", "firewall", "delete", "rule", "name=LANShare App"], args.dry_run)
        run([
            "netsh", "advfirewall", "firewall", "add", "rule", "name=LANShare App",
            "dir=in", "action=allow", f"program={sys.executable}", "profile=any",
        ], args.dry_run, check=False)
    print(f"Firewall rules active for {args.role} ({remote_scope}, profile=any).")
    return 0


# ------------------------------------------------------------------- test
def tcp_ok(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        from lanshare.protocol import FT_PING, send_frame
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            try:
                send_frame(sock, FT_PING, b"")
                sock.recv(64)
            except OSError:
                pass
            return True
    except OSError:
        return False


def cmd_test(args) -> int:
    peer = args.peer or peer_default(args.role)
    print(f"\nTesting link to {peer}")
    ok = True

    local = [(a, ip, p) for a in candidate_cable_adapters() for ip, p in zip(a.ipv4, a.prefix)]
    for a, ip, p in local:
        if valid_ipv4(peer) and same_subnet(ip, peer, p):
            print(f"[ok]   local {ip}/{p} on '{a.name}' shares a subnet with {peer}")
            break
    else:
        print(f"[FAIL] no local wired address shares a subnet with {peer} -> run `set` on this machine")
        ok = False

    rc, _ = run(["ping", "-n", "3", "-w", "1000", peer] if os.name == "nt"
                else ["ping", "-c", "3", "-W", "1", peer])
    print("[ok]   ping reachable" if rc == 0 else
          "[FAIL] ping failed (cable, wrong IP, or peer firewall blocks ICMP)")
    ok &= rc == 0

    if args.role == "client" or args.check_port:
        up = tcp_ok(peer, C.LANSHARE_TCP_PORT)
        print(f"[{'ok' if up else 'WARN'}]   tcp/{C.LANSHARE_TCP_PORT} " +
              ("open (receiver running)" if up else "closed - start Receiver Mode / run `firewall --role server` there"))

    if args.role == "client":
        from lanshare.protocol import discover_peers
        found = discover_peers(timeout=2.5, targets=[peer])
        print(f"[{'ok' if found else 'WARN'}]   UDP discovery: " +
              (", ".join(f"{f['hostname']}@{f['ip']}" for f in found) if found else "no reply (receiver not running?)"))
    return 0 if ok else 1


def cmd_wizard(args) -> int:
    print("== Step 1: analyse ==")
    cmd_analyze(argparse.Namespace(json=False))
    cands = candidate_cable_adapters()
    if cands:
        print("\n== Step 2: set static IP on Ethernet cable (Wi-Fi internet stays active) ==")
        cmd_set(args)
    else:
        link = active_link_summary()
        print(f"\n== Step 2: no Ethernet cable detected — using {link['mode'].upper()} fallback ({link['ip']}) ==")
        print("  Keeping existing DHCP/Wi-Fi settings so internet continues working.")
    print("\n== Step 3: firewall (opens LANShare for Ethernet & Wi-Fi LocalSubnet) ==")
    cmd_firewall(args)
    print("\n== Step 4: test ==")
    if args.dry_run:
        print("  [dry-run] skipping live ping / discovery test.")
        return 0
    if not cands and not args.peer:
        from lanshare.protocol import discover_peers
        print("\nTesting Wi-Fi LAN discovery...")
        peers = discover_peers(timeout=2.0)
        print("  LANShare peers  :", ", ".join(f"{x['hostname']}@{x['ip']}" for x in peers) or "none yet")
        return 0
    return cmd_test(args)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp, role=True):
        if role:
            sp.add_argument("--role", choices=["server", "client"], default="client")
        sp.add_argument("--adapter", help="adapter name (default: auto-pick wired physical)")
        sp.add_argument("--dry-run", action="store_true")

    a = sub.add_parser("analyze"); a.add_argument("--json", action="store_true"); a.set_defaults(fn=cmd_analyze)
    s = sub.add_parser("set"); common(s)
    s.add_argument("--ip"); s.add_argument("--prefix", type=int, default=C.CABLE_PREFIX)
    s.add_argument("--force", action="store_true"); s.set_defaults(fn=cmd_set)
    r = sub.add_parser("revert"); common(r, role=False); r.set_defaults(fn=cmd_revert)
    f = sub.add_parser("firewall"); common(f); f.set_defaults(fn=cmd_firewall)
    t = sub.add_parser("test"); common(t); t.add_argument("--peer"); t.add_argument("--check-port", action="store_true")
    t.set_defaults(fn=cmd_test)
    w = sub.add_parser("wizard"); common(w); w.add_argument("--ip"); w.add_argument("--prefix", type=int, default=C.CABLE_PREFIX)
    w.add_argument("--force", action="store_true"); w.add_argument("--peer"); w.add_argument("--check-port", action="store_true")
    w.set_defaults(fn=cmd_wizard)
    return p


def run_netsetup_action(
    action: str,
    role: str = "client",
    adapter: str | None = None,
    ip: str | None = None,
    prefix: int = C.CABLE_PREFIX,
    peer: str | None = None,
    dry_run: bool = False,
    force: bool = False,
) -> dict:
    """Execute a netsetup subcommand in-process and capture its text log."""
    role = role if role in ("server", "client") else "client"
    adapter = adapter or None
    ip = ip or None
    peer = peer or None
    buf = io.StringIO()
    exit_code = 0
    ok = True

    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        try:
            if action == "analyze":
                exit_code = cmd_analyze(argparse.Namespace(json=False))
            elif action == "set":
                exit_code = cmd_set(argparse.Namespace(
                    role=role, adapter=adapter, ip=ip, prefix=int(prefix),
                    dry_run=dry_run, force=force,
                ))
            elif action == "revert":
                exit_code = cmd_revert(argparse.Namespace(adapter=adapter, dry_run=dry_run))
            elif action == "firewall":
                exit_code = cmd_firewall(argparse.Namespace(role=role, dry_run=dry_run))
            elif action == "test":
                exit_code = cmd_test(argparse.Namespace(role=role, peer=peer, check_port=True))
            elif action == "wizard":
                exit_code = cmd_wizard(argparse.Namespace(
                    role=role, adapter=adapter, ip=ip, prefix=int(prefix),
                    dry_run=dry_run, force=force, peer=peer, check_port=True,
                ))
            else:
                raise SystemExit(f"Unknown netsetup action: {action!r}")
            ok = exit_code == 0
        except SystemExit as exc:
            ok = exc.code in (0, None)
            exit_code = 0 if ok else (exc.code if isinstance(exc.code, int) else 1)
            if isinstance(exc.code, str) and exc.code:
                print(exc.code)
        except Exception as exc:  # noqa: BLE001
            ok = False
            exit_code = 1
            print(f"ERROR: {exc}")

    return {
        "ok": ok,
        "exit_code": exit_code,
        "log": buf.getvalue().strip(),
        "is_admin": is_admin(),
    }


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
