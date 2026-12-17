# -*- coding: utf-8 -*-
"""
P104-100 Gen2 x16 unlock for multiple cards (one root port per card).

For every NVIDIA P104-100 (10DE:1B87) found on the PCI bus:
  1. Prepare volatile GPU registers via its BAR0.
  2. If width is already at the root-port maximum but only speed is Gen1,
     try a soft retrain first (TLS=2 + LNKCTL.bit5).
  3. Otherwise disable that GPU through PnP, pulse Link Disable (LNKCTL.bit4)
     on its own root port, re-enable the GPU and verify the result.

Physical width is limited by the root port: the script targets
min(16, root_port_max_width). A root port with max width x4 cannot train x16.

Usage:
  python p104_x16_multi.py            # unlock all P104-100 cards
  python p104_x16_multi.py --status   # read-only state of all P104 cards
  python p104_x16_multi.py --dry-run  # show plan, no writes
"""
import os
import re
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
LOG_FILE = os.path.join(LOG_DIR, "gen2x16_multi.log")
DEV_PATTERN = r"PCI\VEN_10DE&DEV_1B87*"
TARGET_REG_LINKCFG0 = 0x80545800  # Gen2 + width-arm (known-good profile)
NV_VID_DID = 0x1B8710DE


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
    try:
        p = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-Command", "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + cmd],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60)
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except Exception as e:
        return 1, "", str(e)


# ---------------------------------------------------------------- PnP helpers --
def get_pnp_map():
    """Return {bus_number: {'id': InstanceId, 'status': 'OK', 'problem': ...}}."""
    cmd = (
        "$ids = Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like '" +
        DEV_PATTERN + "' } | Select-Object -ExpandProperty InstanceId; "
        "foreach ($id in $ids) { "
        "  $d = Get-PnpDevice -InstanceId $id -ErrorAction SilentlyContinue; "
        "  $b = (Get-PnpDeviceProperty -InstanceId $id -KeyName 'DEVPKEY_Device_BusNumber' -ErrorAction SilentlyContinue).Data; "
        "  $a = (Get-PnpDeviceProperty -InstanceId $id -KeyName 'DEVPKEY_Device_Address' -ErrorAction SilentlyContinue).Data; "
        "  \"$b|$a|$($d.Status)|$($d.Problem)|$id\" "
        "}")
    rc, out, err = ps(cmd)
    res = {}
    if rc != 0:
        log("Не удалось перечислить PnP-устройства P104: %s %s" % (out, err))
        return res
    for line in out.splitlines():
        parts = line.split("|", 4)
        if len(parts) < 5:
            continue
        try:
            bus = int(parts[0].strip())
        except Exception:
            continue
        res[bus] = {
            "addr": parts[1].strip(),
            "status": parts[2].strip(),
            "problem": parts[3].strip(),
            "id": parts[4].strip(),
        }
    return res


def pnp_status(instance_id):
    rc, out, err = ps(
        "$d = Get-PnpDevice -InstanceId '%s' -ErrorAction Stop; "
        "if ($d.Status -eq 'OK' -and $d.Problem -eq 'CM_PROB_NONE') { 'OK' } "
        "elseif ($d.Problem -eq 'CM_PROB_DISABLED') { 'DISABLED' } "
        "else { \"$($d.Status)|$($d.Problem)\" }" % instance_id.replace("'", "''"))
    if rc != 0:
        return "ERROR: " + (err or out)
    return out.strip()


def pnp_enable(instance_id, why=""):
    if why:
        log("PnP: включаю NVIDIA-устройство (%s)…" % why)
    iid = instance_id.replace("'", "''")
    rc, out, err = ps(
        "Enable-PnpDevice -InstanceId '%s' -Confirm:$false -ErrorAction Stop" % iid)
    if rc != 0:
        time.sleep(1.5)
        rc, out, err = ps(
            "Enable-PnpDevice -InstanceId '%s' -Confirm:$false -ErrorAction Stop" % iid)
    if rc != 0:
        log("PnP enable FAILED: %s %s" % (out, err))
        return False
    return True


def pnp_disable(instance_id):
    log("PnP: отключаю NVIDIA-устройство на время Link Disable…")
    iid = instance_id.replace("'", "''")
    rc, out, err = ps(
        "Disable-PnpDevice -InstanceId '%s' -Confirm:$false -ErrorAction Stop" % iid)
    if rc != 0:
        log("PnP disable FAILED: %s %s" % (out, err))
        return False
    return True


def stop_old_holder():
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
                nm = name.replace("'", "''")
                ps("Stop-ScheduledTask -TaskName '%s' -ErrorAction SilentlyContinue; "
                   "Disable-ScheduledTask -TaskName '%s' -ErrorAction SilentlyContinue"
                   % (nm, nm))
    subprocess.run(["taskkill", "/F", "/IM", "P104Gen2x4.exe"],
                   capture_output=True, text=True, encoding="utf-8",
                   errors="replace")
    rc2, out2, _ = ps(
        "(Get-Process -Name P104Gen2x4 -ErrorAction SilentlyContinue | Measure-Object).Count")
    if rc2 == 0 and out2.strip() not in ("", "0"):
        log("Процесс удержания P104Gen2x4 не запущен (после остановки).")
    else:
        log("Процесс удержания P104Gen2x4 не запущен.")


# ---------------------------------------------------------------- PCI helpers --
def get_link(s, bus, dev, fun, cap):
    ls = s.prd(bus, dev, fun, cap + 0x12)
    lc = s.prd(bus, dev, fun, cap + 0x10)
    lcap = s.prd(bus, dev, fun, cap + 0x0C)
    if ls is None or lc is None or lcap is None:
        return None
    return {
        "lnksta": ls & 0xFFFF,
        "speed": ls & 0xF,
        "width": (ls >> 4) & 0x3F,
        "lnkctl": lc & 0xFFFF,
        "lnkcap": lcap & 0xFFFFFFFF,
        "maxw": (lcap >> 4) & 0x3F,
    }


def describe(lk):
    if lk is None:
        return "n/a"
    sp = {1: "Gen1(2.5GT/s)", 2: "Gen2(5.0GT/s)", 3: "Gen3(8.0GT/s)"}.get(lk["speed"], str(lk["speed"]))
    return "%s x%d (LNKSTA=0x%04X LNKCTL=0x%04X)" % (
        sp, lk["width"], lk["lnksta"], lk["lnkctl"])


def ep_alive(s, bus, dev, fun):
    try:
        return s.prd(bus, dev, fun, 0x00) == NV_VID_DID
    except Exception:
        return False


def scan_topology():
    s = L.Session()
    if not s.open(detect_write=False):
        log("ОШИБКА: не удалось открыть read-only канал BYOVD.")
        return []
    cards = []
    bridges = []
    try:
        for b in range(64):
            for d in range(32):
                for f in range(8):
                    v = s.prd(b, d, f, 0x00)
                    if v is None or v in (0xFFFFFFFF, 0x00000000, 0x0000FFFF):
                        continue
                    if (v & 0xFFFF) == 0xFFFF:
                        continue
                    cls = (s.prd(b, d, f, 0x08) or 0) >> 8
                    if v == NV_VID_DID:
                        cards.append((b, d, f))
                    if ((cls >> 16) & 0xFF) == 0x06 and ((cls >> 8) & 0xFF) == 0x04:
                        sec = (s.prd(b, d, f, 0x19) or 0) & 0xFF
                        sub = (s.prd(b, d, f, 0x1A) or 0) & 0xFF
                        bridges.append(((b, d, f), v, sec, sub))
        cards.sort()
        result = []
        for (b, d, f) in cards:
            cap = s.pcie_cap(b, d, f)
            bar = (s.prd(b, d, f, 0x10) or 0) & 0xFFFFFFF0
            ep = get_link(s, b, d, f, cap) if cap else None
            cands = [x for x in bridges if x[2] <= b <= x[3]]
            cands.sort(key=lambda x: x[2], reverse=True)
            rp = cands[0][0] if cands else None
            rv = cands[0][1] if cands else None
            rcap = s.pcie_cap(*rp) if rp else None
            rlink = get_link(s, rp[0], rp[1], rp[2], rcap) if rp and rcap else None
            root_maxw = rlink["maxw"] if rlink else 0
            target_w = min(16, root_maxw) if root_maxw > 0 else 16
            result.append({
                "bus": b, "dev": d, "fun": f,
                "cap": cap, "bar": bar, "ep": ep,
                "root": rp, "root_cap": rcap, "root_id": rv,
                "root_maxw": root_maxw, "target_w": target_w,
            })
        return result
    finally:
        s.close()


def open_session_for(card, detect_write):
    s = L.Session()
    if not s.open(detect_write=detect_write):
        return None
    b, d, f = card["bus"], card["dev"], card["fun"]
    bar = (s.prd(b, d, f, 0x10) or 0) & 0xFFFFFFF0
    s.loc = (b, d, f)
    s.bar = bar
    s.cap = card["cap"]
    s.root = card["root"]
    s.root_cap = card["root_cap"]
    return s


# ------------------------------------------------------------ nvidia-smi ------
def nvidia_rows():
    try:
        p = subprocess.run(
            ["nvidia-smi",
             "--query-gpu=name,pci.bus_id,pcie.link.gen.current,pcie.link.width.current",
             "--format=csv,noheader"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15)
        if p.returncode != 0:
            return []
        rows = []
        for line in (p.stdout or "").strip().splitlines():
            parts = [x.strip() for x in line.split(",")]
            if len(parts) < 4:
                continue
            m = re.match(r"^[0-9A-Fa-f]+:([0-9A-Fa-f]{2}):([0-9A-Fa-f]{2})\.([0-7])$",
                         parts[1])
            if not m:
                continue
            rows.append({
                "name": parts[0],
                "bus": int(m.group(1), 16),
                "dev": int(m.group(2), 16),
                "fun": int(m.group(3), 16),
                "gen": parts[2],
                "width": parts[3],
                "raw": line.strip(),
            })
        return rows
    except Exception:
        return []


def nvidia_for(card):
    for r in nvidia_rows():
        if (r["bus"], r["dev"], r["fun"]) == (card["bus"], card["dev"], card["fun"]):
            return r
    return None


def poll_nvidia(card, want_gen, want_width, timeout=15.0):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        r = nvidia_for(card)
        if r is not None:
            last = r
            try:
                if int(r["gen"]) == want_gen and int(r["width"]) == want_width:
                    return r
            except Exception:
                pass
        time.sleep(0.5)
    return last


def card_tag(card):
    return "%02X:%02X.%X" % (card["bus"], card["dev"], card["fun"])


def root_tag(card):
    if not card["root"]:
        return "n/a"
    return "%02X:%02X.%X" % card["root"]


def show_status():
    log("=== P104-100 MULTI: проверка состояния (только чтение) ===")
    cards = scan_topology()
    if not cards:
        log("Карты 10DE:1B87 не найдены.")
        return 1
    smi = { (r["bus"], r["dev"], r["fun"]): r for r in nvidia_rows() }
    all_ok = True
    for c in cards:
        tag = card_tag(c)
        ep = c["ep"]
        rp = get_link_from_saved = None
        log("Карта %s | BAR0=0x%08X | root %s ID=%s maxw=x%d | цель=x%d" % (
            tag, c["bar"], root_tag(c),
            ("%04X:%04X" % (c["root_id"] & 0xFFFF, (c["root_id"] >> 16) & 0xFFFF))
            if c["root_id"] else "n/a",
            c["root_maxw"], c["target_w"]))
        log("  EP: %s" % describe(ep))
        r = smi.get((c["bus"], c["dev"], c["fun"]))
        log("  nvidia-smi: %s" % (r["raw"] if r else "нет строки"))
        if not (ep and ep["speed"] == 2 and ep["width"] == c["target_w"]
                and r and int(r["gen"]) == 2 and int(r["width"]) == c["target_w"]):
            all_ok = False
    if len(cards) and all_ok:
        log("ИТОГ: все карты работают на Gen2 в пределах max ширины своих root port.")
        return 0
    log("ИТОГ: не все карты на Gen2/целевой ширине.")
    return 3


# ---------------------------------------------------------------- per card ----
def prep_registers(s, card):
    changes = [
        ("0x8841C |= bit11", 0x8841C, "or", 0x800),
        ("0x8872C = 6", 0x8872C, "set", 6),
        ("0x88150 |= 0x180", 0x88150, "or", 0x180),
        ("0x8B980 = 0x0200A043", 0x8B980, "set", 0x0200A043),
        ("0x8C040 = 0x80545800", 0x8C040, "set", TARGET_REG_LINKCFG0),
    ]
    for name, off, mode, val in changes:
        cur = s.rd(off)
        if cur is None or cur == 0xFFFFFFFF:
            log("  ОШИБКА: не читается %s (0x%X)." % (name, off))
            return False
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
            log("  ОШИБКА: запись не применилась (%s)." % name)
            return False
    return True


def soft_retrain(s, card):
    b, d, f, cap = card["bus"], card["dev"], card["fun"], card["cap"]
    rp = card["root"]
    rcap = card["root_cap"]
    for bus, dev, fun, c in ((rp[0], rp[1], rp[2], rcap), (b, d, f, cap)):
        cur2 = s.prd(bus, dev, fun, c + 0x30)
        if cur2 is not None and (cur2 & 0xF) != 2:
            s.pwr(bus, dev, fun, c + 0x30, (cur2 & ~0xF) | 2)
            log("  LNKCTL2 %02X:%02X.%X: TLS=2" % (bus, dev, fun))
        lc = s.prd(bus, dev, fun, c + 0x10)
        if lc is not None:
            low = (lc & 0xFFFF) & ~0x10
            s.pwr(bus, dev, fun, c + 0x10, low | 0x20)
            log("  LNKCTL %02X:%02X.%X: retrain (0x%04X)" % (bus, dev, fun, low | 0x20))
    t0 = time.time()
    while time.time() - t0 < 3.0:
        ep = get_link(s, b, d, f, cap)
        rpl = get_link(s, rp[0], rp[1], rp[2], rcap)
        if (ep and rpl and ep["speed"] == 2 and ep["width"] == card["target_w"]
                and rpl["width"] == card["target_w"]):
            return True
        time.sleep(0.1)
    return False


def unlock_card(card, pnp_info):
    tag = card_tag(card)
    target_w = card["target_w"]
    log("")
    log("=" * 68)
    log("КАРТА %s | root %s (%s) | root maxw=x%d | цель=Gen2 x%d" % (
        tag, root_tag(card),
        ("%04X:%04X" % (card["root_id"] & 0xFFFF, (card["root_id"] >> 16) & 0xFFFF))
        if card["root_id"] else "n/a",
        card["root_maxw"], target_w))
    log("=" * 68)

    if not pnp_info or not pnp_info.get("id"):
        log("ОШИБКА: не найден PnP InstanceId для шины %d." % card["bus"])
        return False
    dev_id = pnp_info["id"]
    log("PnP: %s" % dev_id)

    st = pnp_status(dev_id)
    if st == "DISABLED":
        log("Устройство было отключено — включаю перед началом.")
        if not pnp_enable(dev_id, "восстановление"):
            return False
        time.sleep(4)

    if not card["root"] or not card["root_cap"]:
        log("ОШИБКА: не найден root port для карты %s." % tag)
        return False

    s = open_session_for(card, detect_write=True)
    if s is None:
        log("ОШИБКА: не удалось открыть канал записи BYOVD для %s." % tag)
        return False
    if not ep_alive(s, card["bus"], card["dev"], card["fun"]):
        log("ОШИБКА: карта %s не отвечает на шине перед началом." % tag)
        s.close()
        return False

    device_disabled = False
    try:
        b, d, f = card["bus"], card["dev"], card["fun"]
        ep = get_link(s, b, d, f, card["cap"])
        rp = get_link(s, card["root"][0], card["root"][1], card["root"][2], card["root_cap"])
        log("До начала: EP %s | RP %s" % (describe(ep), describe(rp)))
        nr = nvidia_for(card)
        log("nvidia-smi: %s" % (nr["raw"] if nr else "нет строки"))

        if (ep and rp and ep["speed"] == 2 and ep["width"] == target_w
                and rp["width"] == target_w and nr
                and int(nr["gen"]) == 2 and int(nr["width"]) == target_w):
            log("Карта уже на Gen2 x%d, ничего не меняю." % target_w)
            return True

        if not s.write_ioctl:
            log("ОШИБКА: канал записи BYOVD не прошёл самопроверку.")
            return False

        log("--- Подготовка регистров GPU ---")
        if not prep_registers(s, card):
            return False
        ep = get_link(s, b, d, f, card["cap"])
        rp = get_link(s, card["root"][0], card["root"][1], card["root"][2], card["root_cap"])
        log("После подготовки: EP %s | RP %s" % (describe(ep), describe(rp)))

        # Soft path: already at target width, only speed is Gen1.
        if ep and rp and ep["width"] == target_w and rp["width"] == target_w and ep["speed"] != 2:
            log("Ширина уже x%d, но скорость не Gen2 — пробую мягкий retrain без Link Disable…" % target_w)
            if soft_retrain(s, card):
                log("Мягкий retrain дал Gen2 x%d." % target_w)
                nr = poll_nvidia(card, 2, target_w, timeout=10.0)
                log("nvidia-smi: %s" % (nr["raw"] if nr else "нет строки"))
                if nr and int(nr["gen"]) == 2 and int(nr["width"]) == target_w:
                    log("РЕЗУЛЬТАТ карты %s: SUCCESS (мягкий retrain)." % tag)
                    return True
            else:
                log("Мягкий retrain не дал Gen2 x%d — перехожу к Link Disable." % target_w)

        log("--- Отключение карты %s через PnP ---" % tag)
        if not pnp_disable(dev_id):
            return False
        device_disabled = True
        time.sleep(2.0)
        st = pnp_status(dev_id)
        log("PnP status после отключения: %s" % st)
        if not ep_alive(s, b, d, f):
            log("ОШИБКА: карта %s пропала с шины после отключения PnP — включаю обратно." % tag)
            return False

        log("--- Импульс Link Disable на root port %s ---" % root_tag(card))
        try:
            rb, rd, rf = card["root"]
            rcap = card["root_cap"]
            rp_before = s.prd(rb, rd, rf, rcap + 0x10)
            low_before = rp_before & 0xFFFF
            log("  RP LNKCTL до импульса: 0x%04X" % low_before)
            set_val = low_before | 0x0010
            ok_w = s.pwr(rb, rd, rf, rcap + 0x10, set_val)
            time.sleep(0.03)
            held_dw = s.prd(rb, rd, rf, rcap + 0x10)
            held = (held_dw & 0xFFFF) if held_dw is not None else set_val
            log("  set bit4: write_ok=%s, readback=0x%04X, EP alive=%s" % (
                ok_w, held, ep_alive(s, b, d, f)))

            clr = held & ~0x0010
            ok_c = s.pwr(rb, rd, rf, rcap + 0x10, clr)
            time.sleep(0.03)
            after_dw = s.prd(rb, rd, rf, rcap + 0x10)
            after = (after_dw & 0xFFFF) if after_dw is not None else clr
            log("  clear bit4: write_ok=%s, readback=0x%04X, EP alive=%s" % (
                ok_c, after, ep_alive(s, b, d, f)))

            if (after & 0x0010) != 0:
                log("  ПОВТОРНО снимаю bit4…")
                s.pwr(rb, rd, rf, rcap + 0x10, after & ~0x0010)

            t0 = time.time()
            while time.time() - t0 < 6.0:
                if ep_alive(s, b, d, f):
                    e2 = get_link(s, b, d, f, card["cap"])
                    r2 = get_link(s, rb, rd, rf, rcap)
                    if (e2 and r2 and e2["speed"] == 2 and e2["width"] == target_w
                            and r2["width"] == target_w):
                        break
                time.sleep(0.05)
            e2 = get_link(s, b, d, f, card["cap"])
            r2 = get_link(s, rb, rd, rf, rcap)
            log("  после импульса: EP %s | RP %s" % (describe(e2), describe(r2)))
        finally:
            log("--- Включение карты %s обратно ---" % tag)
            if pnp_enable(dev_id, "штатно"):
                device_disabled = False
            time.sleep(4.0)
            log("PnP status после включения: %s" % pnp_status(dev_id))

        time.sleep(2.0)
        s.close()
        s = open_session_for(card, detect_write=False)
        if s is None:
            log("ОШИБКА: не удалось открыть сессию чтения после переобучения.")
            return False
        b, d, f = card["bus"], card["dev"], card["fun"]
        ep_fin = get_link(s, b, d, f, card["cap"])
        rp_fin = get_link(s, card["root"][0], card["root"][1], card["root"][2], card["root_cap"])
        log("ФИНАЛ карты %s: EP %s | RP %s" % (tag, describe(ep_fin), describe(rp_fin)))
        if s.bar:
            v40 = s.rd(0x8C040)
            v80 = s.rd(0x8C080)
            if v40 is not None and v40 != 0xFFFFFFFF:
                log("BAR0 карты %s: 0x8C040=0x%08X 0x8C080=0x%08X" % (tag, v40, v80 or 0))

        nr = poll_nvidia(card, 2, target_w, timeout=15.0)
        log("nvidia-smi: %s" % (nr["raw"] if nr else "нет строки"))
        ok = bool(ep_fin and rp_fin and ep_fin["speed"] == 2
                  and ep_fin["width"] == target_w and rp_fin["width"] == target_w
                  and nr and int(nr["gen"]) == 2 and int(nr["width"]) == target_w)
        log("РЕЗУЛЬТАТ карты %s: %s (Gen2 x%d ожидалось, root max x%d)" % (
            tag, "SUCCESS" if ok else "FAIL", target_w, card["root_maxw"]))
        return ok
    finally:
        if device_disabled:
            log("Аварийное включение карты %s (осталось отключённой)…" % tag)
            pnp_enable(dev_id, "аварийно")
        try:
            s.close()
        except Exception:
            pass


def do_run():
    log("=" * 68)
    log("P104-100 MULTI: Gen2 x16 / max-width unlock")
    log("=" * 68)
    stop_old_holder()

    # Recover any card left disabled by an earlier interrupted run.
    pmap = get_pnp_map()
    for bus, info in pmap.items():
        if info["problem"] == "CM_PROB_DISABLED":
            log("Шина %d: устройство было отключено — включаю перед началом." % bus)
            if pnp_enable(info["id"], "восстановление"):
                time.sleep(4)

    cards = scan_topology()
    if not cards:
        log("ОШИБКА: карты 10DE:1B87 не найдены.")
        return 1
    log("Найдено карт P104-100: %d" % len(cards))
    for c in cards:
        log("  %s | root %s (%s) maxw=x%d | BAR0=0x%08X | старт: %s" % (
            card_tag(c), root_tag(c),
            ("%04X:%04X" % (c["root_id"] & 0xFFFF, (c["root_id"] >> 16) & 0xFFFF))
            if c["root_id"] else "n/a",
            c["root_maxw"], c["bar"], describe(c["ep"])))

    pmap = get_pnp_map()
    results = []
    for c in cards:
        info = pmap.get(c["bus"])
        try:
            ok = unlock_card(c, info)
        except Exception as e:
            import traceback
            log("ИСКЛЮЧЕНИЕ на карте %s: %r" % (card_tag(c), e))
            log(traceback.format_exc())
            ok = False
        results.append((c, ok))

    log("")
    log("=" * 68)
    log("ИТОГОВАЯ СВОДКА")
    for c, ok in results:
        note = ""
        if c["root_maxw"] and c["root_maxw"] < 16:
            note = " — root port %s поддерживает максимум x%d, x16 на этом слоте невозможен" % (
                root_tag(c), c["root_maxw"])
        log("  %s: %s (цель Gen2 x%d)%s" % (
            card_tag(c), "SUCCESS" if ok else "FAIL", c["target_w"], note))
    if results and all(ok for _, ok in results):
        log("RESULT: SUCCESS — все карты на Gen2 в пределах аппаратной ширины своих root port.")
        return 0
    log("RESULT: FAIL — не все карты поднялись. При отвале GPU: обесточить ПК на 30 с.")
    return 4


def main():
    _setup_console()
    args = [a.lower() for a in sys.argv[1:]]
    if "--help" in args or "-h" in args:
        print(__doc__)
        return 0
    if "--status" in args:
        return show_status()
    if "--dry-run" in args:
        log("=== ПЛАН MULTI (dry-run, без записей) ===")
        log("1. Остановить фоновый держатель P104Gen2x4 и отключить его задачи.")
        log("2. Найти все карты 10DE:1B87 и их root ports.")
        log("3. Для каждой карты по очереди: подготовить регистры, при необходимости")
        log("   мягкий retrain, иначе PnP disable -> Link Disable на её root port -> PnP enable.")
        log("4. Проверить Gen2 и ширину (не выше max ширины root port).")
        return 0
    return do_run()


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
