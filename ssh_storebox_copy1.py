#!/usr/bin/env python3
"""
ssh_storebox_copy.py - on every ECS machine (over SSH), connect to Singapore
Storebox and robocopy the build for that machine's language, all in parallel.

Per machine it runs, on the VM itself:
    net use \\\\sin-storebox.autodesk.com\\localize /user:USER PASSWORD
    robocopy <source> <destination> /E /MT:8 /J /R:2 /W:2

Setup
  pip install paramiko

.env (same folder as this script)
  SSH_USER=username@autodesk.com          # login to the ECS VMs
  SSH_PASSWORD=your_password
  STOREBOX_USER=username@autodesk.com     # optional, defaults to SSH_USER
  STOREBOX_PASSWORD=your_password         # optional, defaults to SSH_PASSWORD

hosts.txt  (LABEL,IP per line)
  CSY,10.1.2.11
  DEU,10.1.2.12

builds.txt (LABEL,SOURCE[,DEST] per line; label matches hosts.txt, any case)
  CSY,\\\\sin-storebox.autodesk.com\\localize\\PSEB\\dm\\r2028\\csy\\px64\\33.0.5.0_csy_03\\VP_Server,C:\\Builds\\VP_CSY
  DEU,\\\\sin-storebox.autodesk.com\\localize\\PSEB\\dm\\r2028\\deu\\px64\\33.0.5.0_deu_03\\VP_Server
  (DEST is optional; without it, --dest is used. {lang}/{LANG} work in --dest)

Usage
  python ssh_storebox_copy.py hosts.txt builds.txt --dest "C:\\Builds\\{LANG}" --dry-run
  python ssh_storebox_copy.py hosts.txt builds.txt --dest "C:\\Builds\\{LANG}"

  --dry-run: robocopy only LISTS what it would copy (/L); nothing is written.

Robocopy exit codes: 0-7 = success, 8+ = failure.
"""
import argparse
import getpass
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import paramiko

MARKER = "__STOREBOX_CONNECTED__"

# net use messages are localized per VM, but the system error NUMBER is universal
NETUSE_HINTS = {
    5: "Access denied - Storebox/SMB rejected the login in this SSH session",
    53: "Network path not found - server name/DNS/network unreachable from this VM",
    67: "Network name not found - share name wrong",
    86: "Wrong password",
    1219: "Conflicting existing connection to this server (different credentials)",
    1311: "No logon server available",
    1326: "Bad username or password",
    1331: "Account disabled",
    1385: "Logon type not granted for this account",
    1396: "Target account name incorrect (try DOMAIN\\user instead of user@domain)",
}


def explain_netuse_error(err):
    m = re.search(r"\b(\d{1,5})\b", err or "")
    if not m:
        return "Storebox login failed (see log)"
    n = int(m.group(1))
    return f"net use error {n}: " + NETUSE_HINTS.get(n, "see log")


def load_env(path):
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


def load_builds(path):
    """builds.txt lines:  LABEL,SOURCE_UNC_PATH[,DEST_PATH]   -> {LABEL_UPPER: (src, dest|None)}"""
    builds = {}
    with open(path, encoding="utf-8-sig") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip().strip('"') for p in line.split(",", 2)]
            if len(parts) < 2 or not parts[1]:
                sys.exit(f"{path} line {n}: expected LABEL,SOURCE[,DEST]")
            builds[parts[0].upper()] = (parts[1], parts[2] if len(parts) > 2 and parts[2] else None)
    return builds


def build_command(source, dest, sb_user, sb_pass, dry_run, threads):
    """One cmd.exe command line, run on the VM. net use and robocopy must be in
    the SAME command so they share the same logon session."""
    m = re.match(r"^(\\\\[^\\]+\\[^\\]+)", source)
    if not m:
        raise ValueError(f"Source is not a UNC path (\\\\server\\share\\...): {source}")
    share = m.group(1)
    source = source.rstrip("\\")
    dest = dest.rstrip("\\")

    flags = f"/E /MT:{threads} /J /R:2 /W:2 /NFL /NDL /NP"
    if dry_run:
        flags += " /L"

    return (
        f'(net use "{share}" /delete /y >nul 2>&1) & '
        f'net use "{share}" /user:{sb_user} "{sb_pass}" >nul && '
        f'(echo {MARKER} & robocopy "{source}" "{dest}" {flags})'
    )


def detect_codepage(client):
    """Ask the VM which console code page it uses (e.g. 936 for Chinese, 932 for
    Japanese, 1252 for German) so its localized output can be decoded properly."""
    try:
        _, so, _ = client.exec_command("chcp", timeout=15)
        raw = so.read()
        m = re.search(rb"(\d{3,5})", raw)
        if m:
            name = "cp" + m.group(1).decode()
            "".encode(name)  # raises LookupError if Python has no such codec
            return name
    except Exception:  # noqa: BLE001
        pass
    return "utf-8"


def summarize_robocopy(text, dry_run):
    """Pull Dirs/Files counts from the robocopy summary. Labels are localized
    but the numbers are not: Dirs row then Files row each end in 6 integers
    (Total Copied Skipped Mismatch Failed Extras)."""
    rows = []
    for line in text.splitlines():
        m = re.search(r"(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s*$", line)
        if m:
            rows.append([int(x) for x in m.groups()])
    if len(rows) < 2:
        return "dry run (nothing copied)" if dry_run else "copied"
    total, copied, skipped, _mismatch, failed, _extras = rows[1]  # 2nd row = Files
    verb = "would copy" if dry_run else "copied"
    return f"{verb} {copied}/{total} files, {skipped} skipped, {failed} failed"


def worker(label, ip, password, args, sb_user, sb_pass, log_dir, builds):
    res = {"label": label, "ip": ip, "status": "FAIL", "rc": "-",
           "elapsed": "-", "detail": ""}
    entry = builds.get(label.upper())
    if not entry:
        res["status"] = "SKIP"
        res["detail"] = "no entry for this label in builds file"
        return res
    source, dest = entry
    dest = dest or args.dest
    if not dest:
        res["detail"] = "no destination (add 3rd column in builds file or use --dest)"
        return res
    dest = dest.replace("{lang}", label.lower()).replace("{LANG}", label.upper())

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    t0 = time.time()
    try:
        client.connect(ip, port=args.port, username=args.user, password=password,
                       timeout=args.timeout, banner_timeout=args.timeout,
                       auth_timeout=args.timeout, look_for_keys=False, allow_agent=False)
        client.get_transport().set_keepalive(30)  # long copies: keep session alive

        cmd = build_command(source, dest, sb_user, sb_pass, args.dry_run, args.threads)
        _, stdout, stderr = client.exec_command(cmd, timeout=args.copy_timeout)
        stdout.channel.settimeout(args.copy_timeout)
        enc = detect_codepage(client)
        out = stdout.read().decode(enc, errors="replace")
        err = stderr.read().decode(enc, errors="replace")
        rc = stdout.channel.recv_exit_status()

        res["rc"] = rc
        res["elapsed"] = str(round(time.time() - t0, 1)) + "s"

        with open(os.path.join(log_dir, f"{label}_{ip}.log"), "w", encoding="utf-8") as f:
            f.write(f"SOURCE: {source}\nDEST:   {dest}\nEXIT:   {rc}\n\n--- STDOUT ---\n{out}\n--- STDERR ---\n{err}\n")

        if MARKER not in out:
            res["detail"] = explain_netuse_error(err)
        elif rc >= 8:
            res["detail"] = "Robocopy failed (exit >= 8), see log"
        else:
            res["status"] = "OK"
            res["detail"] = summarize_robocopy(out, args.dry_run)
    except paramiko.AuthenticationException:
        res["detail"] = "SSH authentication failed"
    except Exception as e:  # noqa: BLE001
        res["detail"] = f"{type(e).__name__}: {e}"
    finally:
        client.close()
    return res


def main():
    ap = argparse.ArgumentParser(description="Copy Storebox builds on many ECS VMs via SSH")
    ap.add_argument("hosts_file")
    ap.add_argument("builds_file", help="LABEL,SOURCE_UNC_PATH[,DEST_PATH] per line")
    ap.add_argument("--dest", default=None,
                    help=r"default destination on the VM when the builds file has none; {lang}/{LANG} = label")
    ap.add_argument("-u", "--user", help="SSH user (overrides SSH_USER)")
    ap.add_argument("-p", "--port", type=int, default=22)
    ap.add_argument("--env-file", default=None)
    ap.add_argument("--timeout", type=int, default=15, help="SSH connect timeout (s)")
    ap.add_argument("--copy-timeout", type=int, default=7200, help="max seconds per copy")
    ap.add_argument("--threads", type=int, default=8, help="robocopy /MT value")
    ap.add_argument("--dry-run", action="store_true", help="robocopy /L: list only")
    ap.add_argument("--log-dir", default="storebox_logs")
    args = ap.parse_args()

    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [args.env_file] if args.env_file else [
        os.path.join(script_dir, ".env"), os.path.join(os.getcwd(), ".env")]
    loaded = next((p for p in candidates if p and load_env(p)), None)
    if loaded:
        print(f"Loaded credentials from {loaded}")

    args.user = args.user or os.environ.get("SSH_USER")
    if not args.user:
        sys.exit("No SSH user: set SSH_USER in .env or pass -u")
    shared_pw = os.environ.get("SSH_PASSWORD")
    hosts = load_hosts(args.hosts_file)
    if not hosts:
        sys.exit("No hosts found.")
    builds = load_builds(args.builds_file)
    missing = [h[0] for h in hosts if h[0].upper() not in builds]
    if missing:
        print(f"NOTE: no build path for: {', '.join(missing)} (these will be skipped)")
    if shared_pw is None and any(h[2] is None for h in hosts):
        shared_pw = getpass.getpass("SSH password: ")

    sb_user = os.environ.get("STOREBOX_USER")
    sb_pass = os.environ.get("STOREBOX_PASSWORD")
    if not sb_user or not sb_pass:
        print("WARNING: STOREBOX_USER / STOREBOX_PASSWORD not both set in .env - "
              "falling back to the SSH credentials for Storebox.")
    sb_user = sb_user or args.user
    sb_pass = sb_pass or shared_pw
    print(f"Storebox login user: {sb_user}")
    if not sb_pass:
        sb_pass = getpass.getpass("Storebox password: ")
    if any(c in sb_pass for c in '"%'):
        print("WARNING: password contains \" or % which cmd.exe may mangle; "
              "Storebox login could fail.")

    os.makedirs(args.log_dir, exist_ok=True)
    mode = "DRY RUN" if args.dry_run else "COPY"
    print(f"[{mode}] {len(hosts)} VMs in parallel. Logs: {args.log_dir}/\n")

    with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
        futs = [pool.submit(worker, label, ip, pw or shared_pw, args,
                            sb_user, sb_pass, args.log_dir, builds)
                for label, ip, pw in hosts]
        results = [f.result() for f in futs]

    print(f"{'LABEL':<8}{'IP':<18}{'STATUS':<8}{'RC':<5}{'TIME':<10}DETAIL")
    print("-" * 115)
    for r in results:
        print(f"{r['label']:<8}{r['ip']:<18}{r['status']:<8}{str(r['rc']):<5}"
              f"{r['elapsed']:<10}{r['detail'][:75]}")
    ok = sum(1 for r in results if r["status"] == "OK")
    print("-" * 115)
    skipped = sum(1 for r in results if r["status"] == "SKIP")
    print(f"Result: {ok}/{len(results)} succeeded" + (f", {skipped} skipped" if skipped else ""))
    sys.exit(0 if ok + skipped == len(results) and ok > 0 else 1)


if __name__ == "__main__":
    main()
