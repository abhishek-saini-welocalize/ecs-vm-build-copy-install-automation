#!/usr/bin/env python3
"""
ssh_silent_install.py - run a silent installation on every ECS machine over SSH,
all in parallel. The build must already be on the VMs (e.g. copied with
ssh_storebox_copy.py). This script does NOT copy anything.

Setup
  pip install paramiko

.env (same folder as this script; same file as the copy script uses)
  SSH_USER=username@autodesk.com
  SSH_PASSWORD=your_ssh_password

hosts.txt  (LABEL,IP per line)
  JPN,10.49.82.105
  DEU,10.49.84.96

Usage
  # 1) Check only: confirms each VM is reachable and Setup.exe exists in the
  #    build folder, prints the command, installs NOTHING.
  python ssh_silent_install.py hosts.txt --dir "C:\\Builds\\{LANG}" --check ^
    --install-cmd "Setup.exe -i install -q --offline_mode -l {locale}"

  # 2) Real install
  python ssh_silent_install.py hosts.txt --dir "C:\\Builds\\{LANG}" ^
    --install-cmd "Setup.exe -i install -q --offline_mode -l {locale}"

Placeholders in --dir and --install-cmd
  {lang}=csy  {LANG}=CSY  {dir}=the build folder  {locale}=installer language code
  Built-in locales: ENU CSY DEU ESP FRA HUN ITA JPN KOR PLK PTG RUS CHS CHT
  Add/override:  --locale PTB=pt-BR --locale JPN=ja-JP

Verify that the product really got installed (an installer can return 0 and still
install nothing, so use at least one of these):
  --verify-name "Inventor"                      name in Programs and Features
  --verify-path "C:\\Program Files\\Autodesk\\...\\app.exe"
  --verify-only   run just the checks, no install
Each log also gets the tail of the newest ODIS log (%LOCALAPPDATA%\\Autodesk\\ODIS).

Installer that never exits (product installs, window/process stays open):
  add --wait-for-product (+ --verify-name/--verify-path). The installer is started
  detached; the script polls every --poll s and finishes --settle s after the product
  appears. --kill-installer also closes a lingering Setup.exe.

Exit codes 0, 3010, 1641 count as success (3010/1641 = reboot required).
Logs: install_logs/<label>_<ip>.log
"""
import argparse
import getpass
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import paramiko

LOCALES = {
    "ENU": "en-US", "CSY": "cs-CZ", "DEU": "de-DE", "ESP": "es-ES", "FRA": "fr-FR",
    "HUN": "hu-HU", "ITA": "it-IT", "JPN": "ja-JP", "KOR": "ko-KR", "PLK": "pl-PL",
    "PTG": "pt-PT", "RUS": "ru-RU", "CHS": "zh-CN", "CHT": "zh-TW",
}
FOUND = "__SETUP_FOUND__"
VERIFY_OK = "__VERIFY_OK__"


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
    with open(path, encoding="utf-8-sig") as f:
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


def detect_codepage(client):
    """VM console code page (936 Chinese, 932 Japanese, 1252 German...) for decoding output."""
    try:
        _, so, _ = client.exec_command("chcp", timeout=15)
        m = re.search(rb"(\d{3,5})", so.read())
        if m:
            name = "cp" + m.group(1).decode()
            "".encode(name)
            return name
    except Exception:  # noqa: BLE001
        pass
    return "utf-8"


def run_remote(client, cmd, timeout, enc):
    _, so, se = client.exec_command(cmd, timeout=timeout)
    so.channel.settimeout(timeout)
    out = so.read().decode(enc, errors="replace")
    err = se.read().decode(enc, errors="replace")
    return so.channel.recv_exit_status(), out, err


def fill(text, label, folder, locale):
    return (text.replace("{dir}", folder or "").replace("{lang}", label.lower())
            .replace("{LANG}", label.upper()).replace("{locale}", locale or ""))


def odis_tail_cmd(lines):
    """Newest ODIS log of the SSH user (where Autodesk's installer writes its log) - last N lines."""
    ps = ("$d = Join-Path $env:LOCALAPPDATA 'Autodesk\\ODIS'; "
          "$f = Get-ChildItem $d -Recurse -File -Filter *.log -ErrorAction SilentlyContinue "
          "| Sort-Object LastWriteTime -Descending | Select-Object -First 1; "
          f"if ($f) {{ $f.FullName; Get-Content $f.FullName -Tail {int(lines)} }} "
          "else { 'no ODIS log found' }")
    return f'powershell -NoProfile -Command "{ps}"'


def verify_name_cmd(name):
    """Look for an installed program whose display name contains NAME (uninstall registry keys)."""
    name = name.replace("'", "''")
    ps = ("$k = 'HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\*',"
          "'HKLM:\\Software\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\*'; "
          "$n = Get-ItemProperty $k -ErrorAction SilentlyContinue "
          f"| Where-Object {{ $_.DisplayName -like '*{name}*' }} "
          "| Select-Object -ExpandProperty DisplayName; "
          "if ($n) { 'FOUND:' + ($n -join '; ') } else { 'NOTFOUND' }")
    return f'powershell -NoProfile -Command "{ps}"'


def check_product(client, args, verify_path, enc):
    """-> (verified: True/False/None if no --verify-* given, [notes])"""
    verified, notes = None, []
    if verify_path:
        _, v, _ = run_remote(
            client, f'if exist "{verify_path}" (echo {VERIFY_OK}) else (echo MISSING)',
            args.timeout, enc)
        ok = VERIFY_OK in v
        verified = ok
        notes.append("path found" if ok else f"PATH MISSING: {verify_path}")
    if args.verify_name:
        _, v, _ = run_remote(client, verify_name_cmd(args.verify_name), 90, enc)
        ok = "FOUND:" in v
        verified = ok if verified is None else (verified and ok)
        line = next((l for l in v.splitlines() if "FOUND:" in l), "")
        notes.append(line.strip()[:60] if ok else f"NOT INSTALLED: no program matching '{args.verify_name}'")
    return verified, notes


def process_running(client, proc, enc):
    _, out, _ = run_remote(client, f'tasklist /FI "IMAGENAME eq {proc}" /FO CSV /NH', 30, enc)
    return proc.lower() in out.lower()


def launch_cmd(install_cmd, folder):
    """Start the installer fully detached (returns immediately, no inherited SSH handles)."""
    parts = install_cmd.strip().split(None, 1)
    exe, rest = parts[0], (parts[1] if len(parts) > 1 else "")
    path = exe if any(c in exe for c in "\\/:") else folder + "\\" + exe
    q = lambda t: t.replace("'", "''")  # noqa: E731
    ps = f"Start-Process -FilePath '{q(path)}' "
    if rest:
        ps += f"-ArgumentList '{q(rest)}' "
    ps += f"-WorkingDirectory '{q(folder)}'"
    return f'powershell -NoProfile -Command "{ps}"'


def odis_text(client, args, enc):
    if args.odis_tail <= 0:
        return ""
    try:
        return run_remote(client, odis_tail_cmd(args.odis_tail), 60, enc)[1]
    except Exception as e:  # noqa: BLE001
        return f"(could not read ODIS log: {e})"


def worker(label, ip, password, args, locales, log_dir):
    res = {"label": label, "ip": ip, "status": "FAIL", "rc": "-", "elapsed": "-", "detail": ""}
    locale = locales.get(label.upper(), "")
    if not args.verify_only and "{locale}" in args.install_cmd and not locale:
        res["detail"] = "no installer locale for this label (use --locale LABEL=code)"
        return res
    folder = fill(args.dir, label, None, locale).rstrip("\\")
    install_cmd = fill(args.install_cmd or "", label, folder, locale)
    verify_path = fill(args.verify_path, label, folder, locale) if args.verify_path else None
    ok_codes = {int(c) for c in args.ok_codes.split(",") if c.strip()}
    first = (install_cmd.split(None, 1) or [""])[0]
    proc = os.path.basename(first.replace("\\", "/"))

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    t0 = time.time()
    try:
        client.connect(ip, port=args.port, username=args.user, password=password,
                       timeout=args.timeout, banner_timeout=args.timeout,
                       auth_timeout=args.timeout, look_for_keys=False, allow_agent=False)
        client.get_transport().set_keepalive(30)
        enc = detect_codepage(client)
        parts = []
        log_path = os.path.join(log_dir, f"{label}_{ip}.log")

        def write_log(header, out="", err="", odis=""):
            with open(log_path, "w", encoding="utf-8") as f:
                f.write(f"DIR:     {folder}\nCOMMAND: {install_cmd}\n{header}\n\n"
                        f"--- STDOUT ---\n{out}\n--- STDERR ---\n{err}\n\n"
                        f"--- NEWEST ODIS LOG (tail, SSH user's %LOCALAPPDATA%\\Autodesk\\ODIS) ---\n{odis}\n")

        if not args.verify_only:
            # make sure the build is really there before installing
            probe = f'if exist "{folder}\\{args.exe}" (echo {FOUND}) else (echo MISSING)'
            _, pout, _ = run_remote(client, probe, args.timeout, enc)
            if FOUND not in pout:
                res["detail"] = f"{args.exe} not found in {folder}"
                return res
            if args.check:
                res["status"] = "OK"
                res["detail"] = f"check only: {args.exe} found, would run: {install_cmd}"
                return res

            if args.wait_for_product:
                # ---- start installer detached, then poll until the product shows up ----
                existing, _ = check_product(client, args, verify_path, enc)
                if existing and not args.allow_existing:
                    res["detail"] = ("product already present BEFORE install, so a check can't prove this "
                                     "install: uninstall first, use a build-specific --verify-path, "
                                     "or add --allow-existing")
                    return res
                t1 = time.time()
                lrc, lout, lerr = run_remote(client, launch_cmd(install_cmd, folder), 60, enc)
                if lrc != 0:
                    write_log(f"EXIT:    launch failed rc {lrc}", lout, lerr)
                    res["detail"] = f"could not start installer (rc {lrc}): {lerr.strip()[:60]}"
                    return res
                verified, notes, exited, polls = None, [], False, 0
                while time.time() - t1 < args.install_timeout:
                    time.sleep(args.poll)
                    polls += 1
                    running = process_running(client, proc, enc)
                    verified, notes = check_product(client, args, verify_path, enc)
                    if verified and not existing:
                        break                      # product appeared
                    if not running:
                        exited = True              # installer closed on its own
                        break
                took = f"{round(time.time() - t1)}s"
                closed = ""
                if verified and not exited:
                    time.sleep(args.settle)        # let the installer finish its last steps
                    if process_running(client, proc, enc):
                        if args.kill_installer:
                            run_remote(client, f'taskkill /IM "{proc}" /F /T', 30, enc)
                            closed = "; installer still open, closed by script"
                        else:
                            closed = "; installer still open (left running)"
                    else:
                        closed = "; installer closed"
                write_log(f"EXIT:    wait-for-product, {polls} polls", "", "",
                          odis_text(client, args, enc))
                if verified:
                    res["status"] = "OK"
                    res["detail"] = f"product found after {took}; " + "; ".join(notes) + closed
                elif exited:
                    res["detail"] = f"installer exited after {took} but product NOT found; " + "; ".join(notes)
                else:
                    res["detail"] = (f"timed out after {took}: product not found, installer still running; "
                                     + "; ".join(notes))
                return res

            # ---- classic mode: wait for the installer process to exit ------------------
            # 'start /wait': cmd waits for GUI-subsystem installers and returns their exit code
            full = f'cd /d "{folder}" && start "" /wait {install_cmd}'
            t1 = time.time()
            rc, out, err = run_remote(client, full, args.install_timeout, enc)
            res["rc"] = str(rc)
            took = f"{round(time.time() - t1)}s"
            write_log(f"EXIT:    {rc}", out, err, odis_text(client, args, enc))
            if rc not in ok_codes:
                res["detail"] = f"INSTALL FAILED rc {rc} after {took} (see log)"
                return res
            note = " - reboot required" if rc in (1641, 3010) else ""
            parts.append(f"installer rc {rc} in {took}{note}")

        # ---- verification: did the product actually land on the VM? --------------
        verified, notes = check_product(client, args, verify_path, enc)
        parts.extend(notes)
        if verified is False:
            if not args.verify_only:
                parts.insert(0, "installer returned OK but product NOT found")
            res["detail"] = "; ".join(parts)
            return res
        if verified is None:
            if args.verify_only:
                res["detail"] = "nothing to verify: use --verify-path / --verify-name"
                return res
            parts.append("exit code only - NOT verified (use --verify-path/--verify-name)")
        res["status"] = "OK"
        res["detail"] = "; ".join(parts)
    except paramiko.AuthenticationException:
        res["detail"] = "SSH authentication failed"
    except Exception as e:  # noqa: BLE001
        res["detail"] = f"{type(e).__name__}: {e}"
    finally:
        client.close()
        res["elapsed"] = f"{round(time.time() - t0, 1)}s"
    return res


def main():
    ap = argparse.ArgumentParser(description="Silent install on many ECS VMs via SSH")
    ap.add_argument("hosts_file")
    ap.add_argument("--dir", required=True,
                    help=r'build folder on the VM, e.g. "C:\Builds\{LANG}"')
    ap.add_argument("--install-cmd", default=None,
                    help=r'e.g. "Setup.exe -i install -q --offline_mode -l {locale}"')
    ap.add_argument("--verify-path", default=None,
                    help=r'after install, this file/folder must exist, e.g. "C:\Program Files\Autodesk\Product\Bin\app.exe"')
    ap.add_argument("--verify-name", default=None, metavar="TEXT",
                    help="after install, a program whose name contains TEXT must be in the "
                         "uninstall registry (Programs and Features)")
    ap.add_argument("--wait-for-product", action="store_true",
                    help="for installers that never exit: start Setup detached, poll until the "
                         "--verify-* check passes, then finish (needs --verify-name/--verify-path)")
    ap.add_argument("--poll", type=int, default=20, help="seconds between checks (wait-for-product)")
    ap.add_argument("--settle", type=int, default=30,
                    help="extra seconds to let the installer finish after the product appears")
    ap.add_argument("--kill-installer", action="store_true",
                    help="after the settle time, close the installer if it is still open")
    ap.add_argument("--allow-existing", action="store_true",
                    help="wait-for-product: proceed even if the product is already installed "
                         "(then waits for the installer to exit instead)")
    ap.add_argument("--verify-only", action="store_true",
                    help="skip install; only run the --verify-* checks on each VM")
    ap.add_argument("--odis-tail", type=int, default=40,
                    help="lines of the newest ODIS installer log to save into each log (0=off)")
    ap.add_argument("--exe", default="Setup.exe", help="file that must exist in the build folder")
    ap.add_argument("--locale", action="append", default=[], metavar="LABEL=CODE",
                    help="add/override installer locale, repeatable (e.g. PTB=pt-BR)")
    ap.add_argument("--check", action="store_true",
                    help="verify reachability + build folder, print the command, do not install")
    ap.add_argument("-u", "--user", help="SSH user (overrides SSH_USER)")
    ap.add_argument("-p", "--port", type=int, default=22)
    ap.add_argument("--env-file", default=None)
    ap.add_argument("--timeout", type=int, default=15, help="SSH connect timeout (s)")
    ap.add_argument("--install-timeout", type=int, default=7200, help="max seconds per install")
    ap.add_argument("--ok-codes", default="0,3010,1641", help="exit codes treated as success")
    ap.add_argument("--log-dir", default="install_logs")
    args = ap.parse_args()
    if not args.verify_only and not args.install_cmd:
        sys.exit("--install-cmd is required (unless --verify-only)")
    if args.wait_for_product and not (args.verify_name or args.verify_path):
        sys.exit("--wait-for-product needs --verify-name or --verify-path (it watches for the product)")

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
    if shared_pw is None and any(h[2] is None for h in hosts):
        shared_pw = getpass.getpass("SSH password: ")

    locales = dict(LOCALES)
    for item in args.locale:
        if "=" not in item:
            sys.exit(f"--locale expects LABEL=CODE, got: {item}")
        k, v = item.split("=", 1)
        locales[k.strip().upper()] = v.strip()

    os.makedirs(args.log_dir, exist_ok=True)
    mode = "VERIFY" if args.verify_only else ("CHECK" if args.check else "INSTALL")
    print(f"[{mode}] {len(hosts)} VMs in parallel. Logs: {args.log_dir}/\n")

    with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
        futs = [pool.submit(worker, label, ip, pw or shared_pw, args, locales, args.log_dir)
                for label, ip, pw in hosts]
        results = [f.result() for f in futs]

    print(f"{'LABEL':<8}{'IP':<18}{'STATUS':<8}{'RC':<7}{'TIME':<10}DETAIL")
    print("-" * 140)
    for r in results:
        print(f"{r['label']:<8}{r['ip']:<18}{r['status']:<8}{r['rc']:<7}"
              f"{r['elapsed']:<10}{r['detail'][:120]}")
    ok = sum(1 for r in results if r["status"] == "OK")
    print("-" * 140)
    print(f"Result: {ok}/{len(results)} succeeded")
    sys.exit(0 if ok == len(results) else 1)


if __name__ == "__main__":
    main()