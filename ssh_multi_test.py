#!/usr/bin/env python3
"""
ssh_multi_test.py - check that many VMs are reachable over SSH *at the same time*.

How it works
  1. Every VM gets its own thread; a barrier releases them all together so the
     connections really start at the same moment.
  2. All sessions stay OPEN simultaneously for --hold seconds.
  3. While still open, a command is run on every VM to prove the session is alive.
  4. A summary table is printed, then everything is closed.

Setup
  pip install paramiko

hosts.txt format (one per line, '#' = comment):
  ENU,10.1.2.11
  DEU,10.1.2.12
  JPN,10.1.2.13
  (a line with just an IP also works)

Credentials (.env file next to this script)
  SSH_USER=username@autodesk.com
  SSH_PASSWORD=yourpassword

Usage
  python ssh_multi_test.py hosts.txt
  python ssh_multi_test.py hosts.txt --hold 30 --command "hostname"
  python ssh_multi_test.py hosts.txt -u other@autodesk.com   (overrides SSH_USER)

Password order: per-line password in hosts file > SSH_PASSWORD (.env or real
environment variable) > hidden prompt.
Use --password-file if each VM has a different password: lines of  LABEL,IP,PASSWORD
"""
import argparse
import getpass
import os
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import paramiko


def load_env(path):
    """Minimal .env reader (KEY=VALUE per line, '#' comments, optional quotes).
    Real environment variables already set are NOT overwritten."""
    if not os.path.isfile(path):
        return False
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            os.environ.setdefault(key, value)
    return True


def load_hosts(path):
    """Return list of (label, ip, password_or_None)."""
    hosts = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split(",")]
            if len(parts) == 1:
                hosts.append((parts[0], parts[0], None))
            elif len(parts) == 2:
                hosts.append((parts[0], parts[1], None))
            else:
                hosts.append((parts[0], parts[1], parts[2]))
    return hosts


def worker(label, ip, password, args, barrier, results, clients):
    res = {"label": label, "ip": ip, "connect": "FAIL", "connect_s": None,
           "command": "-", "output": "", "error": ""}
    results[label + "|" + ip] = res
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    try:
        barrier.wait()  # all threads start together
    except threading.BrokenBarrierError:
        pass

    t0 = time.time()
    try:
        client.connect(
            ip, port=args.port, username=args.user, password=password,
            timeout=args.timeout, banner_timeout=args.timeout,
            auth_timeout=args.timeout, look_for_keys=False, allow_agent=False,
        )
        res["connect"] = "OK"
        res["connect_s"] = round(time.time() - t0, 2)
        clients[(label, ip)] = client
    except paramiko.AuthenticationException:
        res["error"] = "Authentication failed"
    except (socket.timeout, TimeoutError):
        res["error"] = "Timed out"
    except Exception as e:  # noqa: BLE001
        res["error"] = f"{type(e).__name__}: {e}"


def run_command(key, client, command, timeout):
    try:
        _, stdout, stderr = client.exec_command(command, timeout=timeout)
        out = stdout.read().decode(errors="replace").strip()
        err = stderr.read().decode(errors="replace").strip()
        code = stdout.channel.recv_exit_status()
        return key, ("OK" if code == 0 else f"EXIT {code}"), out or err
    except Exception as e:  # noqa: BLE001
        return key, "FAIL", f"{type(e).__name__}: {e}"


def main():
    ap = argparse.ArgumentParser(description="Concurrent SSH reachability test")
    ap.add_argument("hosts_file")
    ap.add_argument("-u", "--user", help="overrides SSH_USER from .env")
    ap.add_argument("--env-file", default=None,
                    help="path to .env (default: .env next to the script, then current dir)")
    ap.add_argument("-p", "--port", type=int, default=22)
    ap.add_argument("--timeout", type=int, default=15, help="connect timeout (s)")
    ap.add_argument("--hold", type=int, default=10,
                    help="seconds to keep all sessions open together")
    ap.add_argument("--command", default="hostname",
                    help="command run on each VM after the hold period")
    args = ap.parse_args()

    # Load credentials from .env
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [args.env_file] if args.env_file else [
        os.path.join(script_dir, ".env"), os.path.join(os.getcwd(), ".env")]
    loaded = next((p for p in candidates if p and load_env(p)), None)
    if loaded:
        print(f"Loaded credentials from {loaded}")

    args.user = args.user or os.environ.get("SSH_USER")
    if not args.user:
        sys.exit("No username: set SSH_USER in .env or pass -u")

    hosts = load_hosts(args.hosts_file)
    if not hosts:
        sys.exit("No hosts found.")

    shared_pw = os.environ.get("SSH_PASSWORD")
    if shared_pw is None and any(h[2] is None for h in hosts):
        shared_pw = getpass.getpass("SSH password (used for all VMs): ")

    print(f"Connecting to {len(hosts)} VMs simultaneously...\n")
    barrier = threading.Barrier(len(hosts))
    results, clients = {}, {}

    with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
        futs = [
            pool.submit(worker, label, ip, pw or shared_pw, args, barrier, results, clients)
            for label, ip, pw in hosts
        ]
        for f in futs:
            f.result()

    ok = len(clients)
    print(f"Connected: {ok}/{len(hosts)}. Holding all sessions open for {args.hold}s...")
    time.sleep(args.hold if ok else 0)

    # Prove sessions are still alive, again in parallel
    if clients:
        with ThreadPoolExecutor(max_workers=len(clients)) as pool:
            futs = [pool.submit(run_command, k, c, args.command, args.timeout)
                    for k, c in clients.items()]
            for f in futs:
                (label, ip), status, out = f.result()
                r = results[label + "|" + ip]
                r["command"], r["output"] = status, out

    for c in clients.values():
        c.close()

    # Summary
    print()
    print(f"{'LABEL':<8}{'IP':<18}{'CONNECT':<9}{'TIME(s)':<9}{'CMD':<8}OUTPUT / ERROR")
    print("-" * 80)
    for r in results.values():
        detail = r["output"] or r["error"]
        print(f"{r['label']:<8}{r['ip']:<18}{r['connect']:<9}"
              f"{str(r['connect_s'] or '-'):<9}{r['command']:<8}{detail[:40]}")
    passed = sum(1 for r in results.values() if r["connect"] == "OK" and r["command"] == "OK")
    print("-" * 80)
    print(f"Result: {passed}/{len(hosts)} VMs fully reachable concurrently")
    sys.exit(0 if passed == len(hosts) else 1)


if __name__ == "__main__":
    main()
