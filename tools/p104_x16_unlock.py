# -*- coding: utf-8 -*-
"""
P104-100 Gen2 x16 unlock via controlled Link Disable / retrain.

A standalone alternative to the v1.3 holder path:
  1. Stop the old P104Gen2x4 holder (task/process) so it cannot interfere.
  2. Prepare volatile GPU registers via BAR0 (only while the GPU is active).
  3. Disable the NVIDIA PCI device through PnP so the driver does not react
     to the link drop with "GPU is lost".
  4. Pulse Link Disable (LNKCTL bit4) on root port 00:01.0.
  5. Re-enable the PCI device and verify Gen2 x16 (config space + nvidia-smi).

All writes are volatile PCI config / BAR0 MMIO writes.
No VBIOS/fuse writes. In case the link does not recover: full AC power-off >=30s.

Usage:
  python p104_x16_unlock.py            # unlock (interactive launcher pauses)
  python p104_x16_unlock.py --status   # read-only state check
  python p104_x16_unlock.py --dry-run  # show plan, no writes
"""
import os
import sys
import time
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
DRV_LOCAL = os.path.join(HERE, "drivers")

if os.path.isdir(DRV_LOCAL):
    os.environ["P104_BYOVD_DIR"] = DRV_LOCAL

sys.path.insert(0, HERE)
import lib_p104 as L  # noqa: E402

LOG_DIR = r"C:\ProgramData\P104Gen2x4"
LOG_FILE = os.path.join(LOG_DIR, "gen2x16_unlock.log")
DEV_PATTERN = r"PCI\VEN_10DE&DEV_1B87*"
EXPECTED_ROOT_ID = 0x19018086   # Intel 00:01.0 of this machine
TARGET_REG_LINKCFG0 = 0x80545800  # Gen2 + width-arm, known-good P10xGen2 profile


def _setup_console():
    for st in (sys.stdout, sys.stderr):
        try:
            if st is not None and hasattr(st, "reconfigure"):
                st.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def log(msg=""):
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def ps(cmd):
    """Run a PowerShell command; return (rc, stdout, stderr)."""
    try:
        p = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-Command", "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + cmd],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60)
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except Exception as e:
        return 1, "", str(e)


def find_device_id():
    rc, out, err = ps(
        "(Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like '%s' } "
        "| Select-Object -First 1 -ExpandProperty InstanceId)" % DEV_PATTERN)
    if rc != 0:
        log("Не удалось получить InstanceId устройства: %s %s" % (out, err))
        return None
    val = out.strip().splitlines()[0].strip() if out.strip() else ""
    return val or None


def pnp_status(instance_id):
    """Returns 'OK', 'DISABLED', or other status text."""
    rc, out, err = ps(
        "$d = Get-PnpDevice -InstanceId '%s' -ErrorAction Stop; "
        "if ($d.Status -eq 'OK' -and $d.Problem -eq 'CM_PROB_NONE') { 'OK' } "
        "elseif ($d.Problem -eq 'CM_PROB_DISABLED') { 'DISABLED' } "
        "else { \"$($d.Status)|$($d.Problem)\" }" % instance_id)
    if rc != 0:
        return "ERROR: " + (err or out)
    return out.strip()


def pnp_enable(instance_id, why=""):
    if why:
        log("PnP: включаю NVIDIA-устройство (%s)…" % why)
    rc, out, err = ps(
        "Enable-PnpDevice -InstanceId '%s' -Confirm:$false -ErrorAction Stop" % instance_id)
    if rc != 0:
        # disabling may take a moment to settle; one retry
        time.sleep(1.5)
        rc, out, err = ps(
            "Enable-PnpDevice -InstanceId '%s' -Confirm:$false -ErrorAction Stop" % instance_id)
    if rc != 0:
        log("PnP enable FAILED: %s %s" % (out, err))
        return False
    return True


def pnp_disable(instance_id):
    log("PnP: отключаю NVIDIA-устройство на время Link Disable…")
    rc, out, err = ps(
        "Disable-PnpDevice -InstanceId '%s' -Confirm:$false -ErrorAction Stop" % instance_id)
    if rc != 0:
        log("PnP disable FAILED: %s %s" % (out, err))
        return False
    return True


def stop_old_holder():
    """Stop/disable the v1.3 scheduled task and any running holder process."""
    rc, out, err = ps(
        "Get-ScheduledTask | Where-Object { $_.TaskName -like 'P104 PCIe Gen2x4 Bring-up*' } "
        "| ForEach-Object { $_.TaskName + '|' + $_.State }")
    if rc == 0 and out:
        for line in out.splitlines():
            if "|" not in line:
                continue
            name, state = line.split("|", 1)
            name, state = name.strip(), state.strip()
            if state.lower() != "disabled":
                log("Останавливаю/отключаю задачу v1.3: %s (%s)" % (name, state))
                ps(
                    "Stop-ScheduledTask -TaskName '%s' -ErrorAction SilentlyContinue; "
                    "Disable-ScheduledTask -TaskName '%s' -ErrorAction SilentlyContinue"
                    % (name.replace("'", "''"), name.replace("'", "''")))
    # Kill any running holder instance
    r = subprocess.run(["taskkill", "/F", "/IM", "P104Gen2x4.exe"],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    alive = ps("(Get-Process -Name P104Gen2x4 -ErrorAction SilentlyContinue | Measure-Object).Count")
    if alive[0] == 0 and alive[1].strip() not in ("", "0"):
        log("Останавливаю процесс удержания P104Gen2x4 (PID count=%s)" % alive[1].strip())
    else:
        log("Процесс удержания P104Gen2x4 не запущен.")


def get_link(s, bus, dev, fun, cap):
    ls = s.prd(bus, dev, fun, cap + 0x12)
    lc = s.prd(bus, dev, fun, cap + 0x10)
    lcap = s.prd(bus, dev, fun, cap + 0x0C)
    if ls is None or lc is None:
        return None
    return {
        "lnksta": ls & 0xFFFF,
        "speed": ls & 0xF,
        "width": (ls >> 4) & 0x3F,
        "lnkctl": lc & 0xFFFF,
        "lnkcap": (lcap or 0) & 0xFFFFFFFF,
    }


def ep_alive(s):
    try:
        return s.prd(1, 0, 0, 0x00) == 0x1B8710DE
    except Exception:
        return False


def describe(lk):
    if lk is None:
        return "n/a"
    sp = {1: "Gen1(2.5GT/s)", 2: "Gen2(5.0GT/s)", 3: "Gen3(8.0GT/s)"}.get(lk["speed"], str(lk["speed"]))
    return "%s x%d (LNKSTA=0x%04X LNKCTL=0x%04X)" % (sp, lk["width"], lk["lnksta"], lk["lnkctl"])


def nvidia_link():
    try:
        p = subprocess.run(
            ["nvidia-smi",
             "--query-gpu=name,pcie.link.gen.current,pcie.link.width.current",
             "--format=csv,noheader"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15)
        if p.returncode != 0:
            return None
        return (p.stdout or "").strip().splitlines()[0].strip()
    except Exception:
        return None


def open_session(detect_write=False):
    s = L.Session()
    ok = s.open(detect_write=detect_write)
    if not ok:
        return None
    if not s.find():
        s.close()
        return None
    s.bar = (s.prd(1, 0, 0, 0x10) or 0) & 0xFFFFFFF0
    return s


def do_status():
    log("=== P104-100: проверка состояния (только чтение) ===")
    s = open_session(detect_write=False)
    if s is None:
        log("P104-100 (10DE:1B87) не найдена или нет доступа к BYOVD.")
        return 1
    try:
        ep = get_link(s, 1, 0, 0, s.cap)
        rp = get_link(s, *s.root, s.root_cap) if s.root and s.root_cap else None
        log("EP 01:00.0: %s" % describe(ep))
        log("RP %02X:%02X.%X: %s" % (s.root[0], s.root[1], s.root[2], describe(rp)))
        if s.bar:
            v40 = s.rd(0x8C040)
            v80 = s.rd(0x8C080)
            v1c = s.rd(0x8841C)
            if v40 is not None:
                log("BAR0: 0x8C040=0x%08X  0x8C080=0x%08X  0x8841C=0x%08X" % (v40, v80 or 0, v1c or 0))
            else:
                log("BAR0 недоступен (устройство, вероятно, отключено через PnP).")
        smi = nvidia_link()
        log("nvidia-smi: %s" % (smi or "недоступен / GPU не готов"))
        ok = bool(ep and rp and ep["speed"] == 2 and ep["width"] == 16
                  and rp["width"] == 16 and smi and ", 2, 16" in smi)
        log("ИТОГ: %s" % ("Gen2 x16 активен" if ok else "Gen2 x16 не активен"))
        return 0 if ok else 3
    finally:
        s.close()


def do_unlock():
    log("=" * 68)
    log("P104-100: переобучение линии до Gen2 x16 (Link Disable / Detect)")
    log("=" * 68)

    dev_id = find_device_id()
    if not dev_id:
        log("ОШИБКА: PCI-устройство 10DE:1B87 не найдено.")
        return 1
    log("PnP InstanceId: %s" % dev_id)

    # Recover from a previous interrupted run where the device was left disabled.
    st = pnp_status(dev_id)
    if st == "DISABLED":
        log("Устройство было отключено (предыдущий запуск?) — включаю.")
        if not pnp_enable(dev_id, "восстановление"):
            return 1
        time.sleep(4)

    stop_old_holder()

    s = open_session(detect_write=True)
    if s is None:
        log("ОШИБКА: не удалось открыть канал записи BYOVD или найти P104.")
        return 1
    if not ep_alive(s):
        log("ОШИБКА: карта не отвечает на шине перед началом.")
        s.close()
        return 1

    device_disabled = False
    try:
        ep = get_link(s, 1, 0, 0, s.cap)
        rp = get_link(s, *s.root, s.root_cap) if s.root and s.root_cap else None
        log("До начала: EP %s | RP %s" % (describe(ep), describe(rp)))
        log("nvidia-smi: %s" % (nvidia_link() or "недоступен"))

        # Already x16? Do not disturb a working x16 link.
        smi = nvidia_link()
        if (ep and rp and ep["speed"] == 2 and ep["width"] == 16
                and rp["width"] == 16 and smi and ", 2, 16" in smi):
            log("Линия уже Gen2 x16, ничего не меняю.")
            return 0

        # Safety: this procedure targets the known Intel 1901 root port.
        root_id = s.prd(s.root[0], s.root[1], s.root[2], 0x00) if s.root else None
        log("Root port ID: 0x%08X (ожидается 0x%08X)" % (root_id or 0, EXPECTED_ROOT_ID))
        if root_id != EXPECTED_ROOT_ID:
            log("ОШИБКА: неожиданный корневой порт, прерываю без записей.")
            return 1

        if not s.write_ioctl:
            log("ОШИБКА: канал записи BYOVD не прошёл самопроверку.")
            return 1

        # ---------- Stage 1: prepare volatile registers (GPU active, BAR0 works) ----------
        log("--- Этап 1/4: подготовка регистров GPU ---")
        changes = [
            ("0x8841C |= bit11", 0x8841C, "or", 0x800),
            ("0x8872C = 6",       0x8872C, "set", 6),
            ("0x88150 |= 0x180",  0x88150, "or", 0x180),
            ("0x8B980 = 0x0200A043", 0x8B980, "set", 0x0200A043),
            ("0x8C040 = 0x80545800", 0x8C040, "set", TARGET_REG_LINKCFG0),
        ]
        for name, off, mode, val in changes:
            cur = s.rd(off)
            if cur is None or cur == 0xFFFFFFFF:
                log("ОШИБКА: не читается %s (0x%X)." % (name, off))
                return 2
            target = (cur | val) if mode == "or" else val
            if cur == target:
                log("  %s: уже 0x%08X" % (name, cur))
                continue
            s.wr(off, target, name)
            time.sleep(0.02)
            rb = s.rd(off)
            log("  %s: 0x%08X -> 0x%08X, обратное чтение 0x%08X %s" % (
                name, cur, target, rb if rb is not None else 0,
                "OK" if rb == target else "MISMATCH"))
            if rb != target:
                log("ОШИБКА: запись не применилась (%s)." % name)
                return 2
        ep = get_link(s, 1, 0, 0, s.cap)
        rp = get_link(s, *s.root, s.root_cap)
        log("После подготовки: EP %s | RP %s" % (describe(ep), describe(rp)))

        # Soft path: width is already x16, but speed fell back to Gen1
        # (this happens when an application creates a CUDA context).
        # Try TLS=Gen2 + Retrain on both ends first; no Link Disable needed.
        if ep and rp and ep["width"] == 16 and rp["width"] == 16 and ep["speed"] != 2:
            log("Ширина уже x16, но скорость не Gen2 — пробую мягкий retrain без Link Disable…")
            for bus, dev, fun, cap in (
                    (s.root[0], s.root[1], s.root[2], s.root_cap),
                    (1, 0, 0, s.cap)):
                cur2 = s.prd(bus, dev, fun, cap + 0x30)
                if cur2 is not None and (cur2 & 0xF) != 2:
                    s.pwr(bus, dev, fun, cap + 0x30, (cur2 & ~0xF) | 2)
                    log("  LNKCTL2 %02X:%02X.%X: TLS=2" % (bus, dev, fun))
                lc = s.prd(bus, dev, fun, cap + 0x10)
                if lc is not None:
                    low = (lc & 0xFFFF) & ~0x10
                    s.pwr(bus, dev, fun, cap + 0x10, low | 0x20)
                    log("  LNKCTL %02X:%02X.%X: retrain (0x%04X)" % (bus, dev, fun, low | 0x20))
            t0 = time.time()
            soft_ok = False
            while time.time() - t0 < 3.0:
                e2 = get_link(s, 1, 0, 0, s.cap)
                r2 = get_link(s, *s.root, s.root_cap)
                if (e2 and r2 and e2["speed"] == 2 and e2["width"] == 16
                        and r2["width"] == 16):
                    soft_ok = True
                    break
                time.sleep(0.1)
            if soft_ok:
                log("Мягкий retrain дал Gen2 x16, Link Disable не требуется.")
                smi = None
                t0 = time.time()
                while time.time() - t0 < 10.0:
                    smi = nvidia_link()
                    if smi and ", 2, 16" in smi:
                        break
                    time.sleep(0.5)
                log("nvidia-smi: %s" % (smi or "недоступен / GPU не готов"))
                if smi and ", 2, 16" in smi:
                    log("RESULT: SUCCESS — линия Gen2 x16 (мягкий retrain).")
                    return 0
            else:
                log("Мягкий retrain не дал Gen2 x16 — перехожу к полной схеме с Link Disable.")

        # ---------- Stage 2: PnP disable NVIDIA device ----------
        log("--- Этап 2/4: отключение NVIDIA-устройства через PnP ---")
        if not pnp_disable(dev_id):
            return 2
        device_disabled = True
        time.sleep(2.0)
        st = pnp_status(dev_id)
        log("PnP status после отключения: %s" % st)
        if not st.startswith("DISABLED") and st != "Error":
            # Status "Error" with Problem CM_PROB_DISABLED is normal; accept it.
            log("ПРЕДУПРЕЖДЕНИЕ: статус PnP неожиданный: %s" % st)
        if not ep_alive(s):
            log("ОШИБКА: карта пропала с шины после отключения PnP — включаю обратно.")
            pnp_enable(dev_id, "аварийно")
            return 2

        # ---------- Stage 3: Link Disable pulse on root port ----------
        log("--- Этап 3/4: импульс Link Disable на root port 00:01.0 ---")
        ld_ok = False
        try:
            rp_before = s.prd(s.root[0], s.root[1], s.root[2], s.root_cap + 0x10)
            low_before = rp_before & 0xFFFF
            log("  RP LNKCTL до импульса: 0x%04X" % low_before)
            set_val = low_before | 0x0010
            ok_w = s.pwr(s.root[0], s.root[1], s.root[2], s.root_cap + 0x10, set_val)
            time.sleep(0.03)
            held_dw = s.prd(s.root[0], s.root[1], s.root[2], s.root_cap + 0x10)
            held = (held_dw & 0xFFFF) if held_dw is not None else set_val
            log("  set bit4: write_ok=%s, readback=0x%04X, EP alive=%s" % (
                ok_w, held, ep_alive(s)))

            clr = held & ~0x0010
            ok_c = s.pwr(s.root[0], s.root[1], s.root[2], s.root_cap + 0x10, clr)
            time.sleep(0.03)
            after_dw = s.prd(s.root[0], s.root[1], s.root[2], s.root_cap + 0x10)
            after = (after_dw & 0xFFFF) if after_dw is not None else clr
            log("  clear bit4: write_ok=%s, readback=0x%04X, EP alive=%s" % (
                ok_c, after, ep_alive(s)))

            if (after & 0x0010) != 0:
                # Never leave Link Disable asserted.
                log("  ПОВТОРНО снимаю bit4…")
                s.pwr(s.root[0], s.root[1], s.root[2], s.root_cap + 0x10, after & ~0x0010)

            # Wait for the retrained link
            t0 = time.time()
            last_ep = None
            while time.time() - t0 < 6.0:
                if ep_alive(s):
                    last_ep = get_link(s, 1, 0, 0, s.cap)
                    if (last_ep and last_ep["speed"] == 2 and last_ep["width"] == 16):
                        ld_ok = True
                        break
                time.sleep(0.05)
            ep_now = get_link(s, 1, 0, 0, s.cap)
            rp_now = get_link(s, *s.root, s.root_cap)
            log("  после импульса: EP %s | RP %s" % (describe(ep_now), describe(rp_now)))
        finally:
            # ---------- Stage 4: always re-enable the GPU ----------
            log("--- Этап 4/4: включение NVIDIA-устройства обратно ---")
            if pnp_enable(dev_id, "штатно"):
                device_disabled = False
            time.sleep(4.0)
            st2 = pnp_status(dev_id)
            log("PnP status после включения: %s" % st2)

        # Short stabilization pause
        time.sleep(2.0)

        # Fresh read-only session (BAR mappings from before retrain are stale).
        s.close()
        s = open_session(detect_write=False)
        if s is None:
            log("ОШИБКА: после переобучения не удалось открыть сессию чтения.")
            return 4
        ep_fin = get_link(s, 1, 0, 0, s.cap)
        rp_fin = get_link(s, *s.root, s.root_cap) if s.root and s.root_cap else None
        log("ФИНАЛ: EP %s | RP %s" % (describe(ep_fin), describe(rp_fin)))
        if s.bar:
            v40 = s.rd(0x8C040)
            v80 = s.rd(0x8C080)
            v1c = s.rd(0x8841C)
            if v40 is not None and v40 != 0xFFFFFFFF:
                log("BAR0: 0x8C040=0x%08X 0x8C080=0x%08X 0x8841C=0x%08X" % (v40, v80 or 0, v1c or 0))
            else:
                log("BAR0 недоступен после включения устройства (0x%08X)." % (v40 if v40 is not None else 0xFFFFFFFF))

        # Poll nvidia-smi for up to 15 s
        smi = None
        t0 = time.time()
        while time.time() - t0 < 15.0:
            smi = nvidia_link()
            if smi and ", 2, 16" in smi:
                break
            time.sleep(1.0)
        log("nvidia-smi: %s" % (smi or "недоступен / GPU не готов"))

        ok = bool(ep_fin and rp_fin and ep_fin["speed"] == 2 and ep_fin["width"] == 16
                  and rp_fin["width"] == 16 and smi and ", 2, 16" in smi)
        if ok:
            log("RESULT: SUCCESS — линия Gen2 x16, GPU и драйвер работают.")
            return 0
        log("RESULT: FAIL — линия не подтвердила Gen2 x16. "
            "Если GPU пропал: полное обесточивание ПК на 30 секунд.")
        return 4
    finally:
        if device_disabled:
            log("Аварийное включение NVIDIA-устройства (осталось отключённым)…")
            pnp_enable(dev_id, "аварийно")
        try:
            s.close()
        except Exception:
            pass


def main():
    _setup_console()
    args = [a.lower() for a in sys.argv[1:]]
    if "--help" in args or "-h" in args:
        print(__doc__)
        return 0
    if "--status" in args:
        return do_status()
    if "--dry-run" in args:
        log("=== ПЛАН (dry-run, без записей) ===")
        log("1. Остановить фоновый держатель P104Gen2x4 и отключить его задачу.")
        log("2. Подготовить регистры GPU: 0x8841C|=bit11, 0x8872C=6, "
            "0x88150|=0x180, 0x8B980=0x0200A043, 0x8C040=0x80545800.")
        log("3. Отключить NVIDIA-устройство через PnP (CM_PROB_DISABLED).")
        log("4. Импульс LNKCTL.bit4 (Link Disable) на 00:01.0, затем снять.")
        log("5. Включить NVIDIA-устройство обратно, проверить Gen2 x16.")
        return 0
    return do_unlock()


if __name__ == "__main__":
    try:
        rc = main()
    except KeyboardInterrupt:
        log("Прервано пользователем (Ctrl+C).")
        rc = 130
    except Exception as e:
        import traceback
        log("ИСКЛЮЧЕНИЕ: %r" % (e,))
        log(traceback.format_exc())
        rc = 9
    sys.exit(rc)
