# Physical PCIe Gen2 x16 on P104-100 via controlled Link Disable / Detect

**Status:** experimentally verified on real hardware (2026-12-17)
**Target:** NVIDIA P104-100 (`10DE:1B87`, GP104)
**Scope:** volatile PCI config / BAR0 MMIO writes only — no VBIOS or fuse writes

> **Author of this write-up and the companion scripts:** OpenCode AI agent
> (DeepSeek V4.1 Flash), prepared during a hardware debugging session on
> 2026-12-17. Hardware validation was performed on the owner's P104-100
> system. The register sequence follows the public P10xGen2 V3.19 EFI
> behaviour documented in `WLE-SAP/p104-100-linux-x16`; the PnP-safe runtime
> implementation, multi-card handling and verification were developed in this
> session.

---

## 1. Result

Physical link training to **Gen2 x16** was achieved on a P104-100 attached to
an Intel `8086:1901` root port. This is a real link-width retrain, not only the
`LNKCAP` max-width declaration used by v1.3.

### Single card (`01:00.0` on root port `00:01.0`)

| Register / source | Before | After |
|---|---|---|
| `EP LNKSTA` (PCIe cap `0x78` + `0x12`) | `0x1041` = Gen1 x4 | **`0x1102` = Gen2 x16** |
| `RP LNKSTA` (`00:01.0`, cap `0xA0` + `0x12`) | `0x5041` = Gen1 x4 | **`0xD102` = Gen2 x16** |
| `BAR0 0x8C040` | `0x20585800` | `0x80545800` |
| `BAR0 0x8C080` (GPU link width) | `0x00000404` = x4 | **`0x00001010` = x16** |
| `BAR0 0x8841C` | `0xC0B40500` | `0xC0B40D00` (bit11 set) |
| `nvidia-smi` | `1, 4` | **`2, 16`** |
| PnP status | `OK` | `OK` (`CM_PROB_NONE`) |

### Two identical cards on the same machine

Both cards were processed independently through their own root ports:

| Card | Root port | Root port max width | Result |
|---|---|---|---|
| `01:00.0` | `00:01.0` (`8086:1901`, CPU PEG) | x16 | **Gen2 x16** (`LNKSTA=0x1102`, `0x8C080=0x1010`, `nvidia-smi: 2,16`) |
| `04:00.0` | `00:1C.4` (`8086:A114`, PCH) | **x4** | **Gen2 x4** (`LNKSTA=0x1042`, `0x8C080=0x0404`, `nvidia-smi: 2,4`) |

The second slot is physically limited by its PCH root port
(`LNKCAP = 0x05724043`, max width bits `[9:4] = 4`). Link Disable cannot train
more lanes than the root port advertises, so x16 is impossible on that slot;
Gen2 was still raised successfully on it. A board with two CPU-attached x16
ports (or x16/x16 bifurcation) is required for two x16 cards.

---

## 2. Why v1.3 reached only Gen2 x4

The v1.3 live path writes the register group and changes `LNKCAP` maximum
width to x16, then uses `LNKCTL.bit5` (Retrain Link). Retrain Link only moves
LTSSM to **Recovery**: the link renegotiates speed but does not rescan all
physical lanes, so the trained width stays x4.

To renegotiate width, the link must go through **Detect**. On a root port this
requires asserting **`LNKCTL.bit4` (Link Disable)** and releasing it.

The earlier attempt that simply wrote `LNKCTL.bit4` dropped the card from the
bus. It failed for three reasons that the complete sequence addresses:

1. GPU registers were not prepared/armed before the link drop.
2. The NVIDIA driver saw the link disappear and marked the GPU as
   `GPU is lost`, after which BAR0 returned `0xFFFFFFFF` and the card could
   not be recovered without a full AC power cycle.
3. The sequence did not re-enable the PCI device after the retrain.

---

## 3. Prerequisites and environment

Tested environment:

- Windows 10.0.19045 x64, Python 3.12.10
- NVIDIA P104-100 (`10DE:1B87`), BAR0 at `0xDE000000` (card 0) and
  `0xDD000000` (card 1) in one run
- Root ports: Intel `8086:1901` (`00:01.0`, PCIe cap `0xA0`, `<conf>` at
  `0x504 = 0x00030000`) and PCH `8086:A114` (`00:1C.4`, PCIe cap `0x40`)
- BYOVD drivers (`WinRing0x64.sys`, `ThrottleStop.sys`) from the v1.3 package;
  `tools/lib_p104.py` provides PCI config and BAR0 access

The script checks that a root port is present before doing any writes and
stops/disables the v1.3 holder (`P104Gen2x4.exe`, tasks named
`P104 PCIe Gen2x4 Bring-up*`) so it cannot race with the experiment.

---

## 4. Exact working sequence

### 4.1 Register preparation (GPU active, BAR0 accessible)

For the target card:

| Operation | Purpose |
|---|---|
| `0x8841C |= 0x800` (bit11) | write-enable / strap override; readback `0xC0B40D00` |
| `0x8872C = 6` | LTSSM/fuse override normalisation |
| `0x88150 |= 0x180` | gasket/aux bits |
| `0x8B980 = 0x0200A043` | auxiliary value from the known-good P10xGen2 sequence |
| `0x8C040 = 0x80545800` | `bit31` = width arm, `SPEED[19:18] = 1` = Gen2 |

Safety rule for `0x8C040`: bits 31 and 29 must not both be 0 or both be 1
(empirically such values drop the card). `0x80545800` is verified legal.

Each write is read back after ~20 ms and the sequence aborts on mismatch.

### 4.2 Disable only the target GPU through PnP

Use the PnP instance matching the target PCI bus
(`DEVPKEY_Device_BusNumber`) and call `Disable-PnpDevice`. This unloads the
NVIDIA driver for that card only, so it does not observe the link drop and
does not put the GPU into `GPU is lost`. The PCI config space remains
accessible for the next step.

### 4.3 Link Disable pulse on the card's own root port

Using the root port's PCIe capability offset:

```
LNKCTL = rp_cfg[(root_cap + 0x10)] & 0xFFFF
write LNKCTL | 0x0010       # bit4 = Link Disable
sleep ~30 ms
write (readback LNKCTL) & ~0x0010
sleep ~30 ms
```

The endpoint briefly disappears while bit4 is held, then returns. After
releasing bit4, LTSSM performs Detect and retrains:

```
EP LNKSTA = 0x1102  (Gen2 x16)
RP LNKSTA = 0xD102  (Gen2 x16)
```

The implementation always releases bit4 in a `finally` block and verifies the
readback.

### 4.4 Re-enable the GPU and verify

Call `Enable-PnpDevice` for the same instance, wait ~4 s, then use a fresh
read-only session (old BAR mappings are stale after retrain) to verify:

- `LNKSTA` on EP and root port: speed 2 (5.0 GT/s), width `target`;
- BAR0 `0x8C080` width field matches (`0x1010` for x16, `0x0404` for x4);
- `nvidia-smi --query-gpu=name,pci.bus_id,pcie.link.gen.current,pcie.link.width.current`
  reports `2, 16` (or `2, 4` on a x4-limited slot) for the matching
  `pci.bus_id`.

Expected nvidia-smi rows from the two-card test:

```
0, NVIDIA P104-100, 00000000:01:00.0, 2, 16, 16
1, NVIDIA P104-100, 00000000:04:00.0, 2, 4, 16
```

(The last `16` is the GPU's declared max width after arming; current width is
reported by the `pcie.link.width.current` column.)

---

## 5. Soft retrain path when width is already x16

Creating a CUDA context can make the NVIDIA driver return `0x8C040.SPEED` to
Gen1 while the width remains x16 (same effect as documented in the v1.3
source). To avoid another Link Disable in this case, both scripts first check
whether the trained width already equals the target width but speed is not
Gen2; if so, they set `LNKCTL2.TLS = 2` on both ends, assert `LNKCTL.bit5`
(Retrain) on both ends, and wait up to 3 s for Gen2. Only if that fails do
they run the full PnP + Link Disable sequence.

---

## 6. Companion scripts

Both scripts are standalone Python 3 tools using the repository's
`tools/lib_p104.py` and BYOVD drivers. They stop the v1.3 holder before any
writes and log to `C:\ProgramData\P104Gen2x4\`.

### `tools/p104_x16_unlock.py` — single card

```
python tools/p104_x16_unlock.py            # unlock
python tools/p104_x16_unlock.py --status   # read-only state
python tools/p104_x16_unlock.py --dry-run  # plan only
```

- Stops/disables `P104Gen2x4` holders.
- Prepares registers, disables the NVIDIA device via PnP, pulses Link Disable
  on the root port, re-enables the device, verifies config + nvidia-smi.
- Refuses unexpected root ports (`EXPECTED_ROOT_ID = 0x19018086`) by default.
- If the line is already Gen2 x16, it exits without writes.
- Emergency `finally` re-enables the GPU if anything throws while it is
  disabled.

### `tools/p104_x16_multi.py` — multiple cards

```
python tools/p104_x16_multi.py --status
python tools/p104_x16_multi.py --dry-run
python tools/p104_x16_multi.py
```

- Enumerates all `10DE:1B87` cards and finds each card's own root port and
  its maximum width.
- Targets `min(16, root_port_max_width)` per card.
- Maps each card to its PnP `InstanceId` using
  `DEVPKEY_Device_BusNumber` (important for multi-card systems; selecting
  `list[0]` is not sufficient).
- Processes cards sequentially and reports per-card success, including a
  clear note when a slot's root port caps the width below x16.

Both scripts require the BYOVD drivers. Set `P104_BYOVD_DIR` if the drivers
are not in the default locations searched by `lib_p104.py`.

---

## 7. Raw evidence excerpt (single-card run)

```
ORIG regs = {"0x8841c": "0xC0B40500", "0x8872c": "0x00000006", ...}
ORIG 0x8C040 = 0x80545800 (in this run from a prior v1.3 session)
[before] EP LNKSTA=0x1042 speed=2 width=4 | RP LNKSTA=0x5042 speed=2 width=4
0x8841C|bit11: 0xC0B40500 -> 0xC0B40D00, rb=0xC0B40D00 OK
LD set bit4: readback=0x0050, EP alive=False, RP LNKSTA=0x5042 width=4
LD clear bit4: readback=0x0040, EP alive=True, EP LNKSTA=0x1102 width=16
after LD: got16=True, EP=Gen2 x16, RP=Gen2 x16
```

On the first attempt *without* PnP disable, the same Link Disable pulse
produced Gen2 x16 on the wire but `nvidia-smi` reported `GPU is lost` and
BAR0 returned `0xFFFFFFFF`. After a full AC power-off, repeating the sequence
with `Disable-PnpDevice` before the pulse and `Enable-PnpDevice` after it
left both cards `OK` with `CM_PROB_NONE`.

---

## 8. Risks and recovery

- All writes are volatile. Reboot/AC power-off returns the cards to stock
  Gen1 x4.
- Link Disable can still drop a card in edge cases. Recovery: shut down,
  remove AC power for **at least 30 seconds**, then boot. A normal reboot may
  not be sufficient.
- Do not run while CUDA/GPU applications are active. Close GPU-Z, Afterburner
  and similar polling tools.
- Do not run two holders (v1.3 C# and Python scripts) simultaneously.
- The scripts include a `finally` guard to clear Link Disable and re-enable
  the PnP device, but they cannot guarantee recovery from a hardware-level
  link failure.

---

## 9. Integration notes for the C# tool

The current upstream C# v1.3 does not implement the Link Disable path. To
integrate this into the main app later:

1. Add a Link Disable / Detect mode with explicit confirmation and a
   single-shot timeout (no automatic retry loops).
2. Disable the PnP device before asserting `LNKCTL.bit4` and re-enable it
   after releasing bit4.
3. Select the PnP instance by PCI bus/address rather than `list[0]`
   (this also addresses GitHub issue #3 for multiple P104 cards).
4. Keep a fresh re-enumeration of BAR0 after retraining; cached MMIO
   mappings from before the retrain may return `0xFFFFFFFF`.
5. Preserve the existing v1.3 Gen2 holder as the fallback for systems where
   physical x16 is impossible (for example, a PCH x4 slot).

---

## 10. References

- `WLE-SAP/p104-100-linux-x16` — `examples/P10xGen2-last.log` and
  `efi/P10xGen2-V3.19.efi` (Intel `8086:1901` gated-board sequence)
- `kagenouReal/P2UNLOCK` issue #3 — community report of x16 after hardware
  mods; useful background on strap/AC-coupling differences
- This repository: `tools/lib_p104.py`, `docs/07-破解方法论与AI-Agent指南.md`,
  `docs/09-物理层实测记录-2026-10-31.md`
