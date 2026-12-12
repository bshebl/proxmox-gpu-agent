# proxmox-gpu-agent

A declarative GPU assignment agent for Proxmox VE — tag a VM, and it boots with a free GPU from the pool. Every time.

---

## What it does

On a Proxmox host with several GPUs passed through to VMs, keeping `hostpci` assignments correct by hand is tedious: VMs power on and off, GPUs get reassigned, and old assignments collide (`PCI device already in use by VMID …`).

**proxmox-gpu-agent** removes the problem instead of managing it:

1. The GPUs identified by `pci_ids` (e.g. `10de:1287`) form a **pool**, published as a PVE [PCI resource mapping](https://pve.proxmox.com/wiki/pci-passthrough) — one `map` entry per GPU per node.
2. VMs that need a GPU are **tagged** `gpu` (one GPU), `gpu2` (two), `gpu3` … The agent keeps their `hostpciN: mapping=gpu-pool` hardware entries current while they are stopped; when the tag is removed they are deleted again (next stop for running VMs).
3. At start, Proxmox itself picks **the first unit it can atomically reserve** — so two VMs can never claim the same GPU, and a VM always boots with a free one.
4. A pre-start hook (auto-installed) makes the guarantee airtight: a start fired faster than assignment can happen **fails loudly with a clear message** instead of booting a GPU-less VM; the retry boots with the GPU. The hook is part of the declaration, too: it is injected into the VM config while the tag is present and **removed automatically when the tag is gone** (your own hookscript is never touched).

No start interception, no scraping, no monkey-patching — it is built entirely on native Proxmox 9 machinery (resource mappings + PCI reservations).

## Requirements

- Proxmox VE 9.0+ on the host
- Python 3.11+ (present on every PVE host) — no third-party packages
- GPUs whose functions are bound to `vfio-pci` (standard passthrough setup)
- root access

## Install

Copy the single file to each node and run the installer:

```sh
scp proxmox-gpu-agent root@pve-node:/tmp/
ssh root@pve-node "chmod +x /tmp/proxmox-gpu-agent && /tmp/proxmox-gpu-agent install"
```

Keep the `chmod`: clients without a POSIX exec bit (Windows scp, some SFTP tools) deliver the copy as non-executable, so it fails with `Permission denied` if you invoke it directly.

`install` creates `/etc/proxmox-gpu-agent/proxmox-gpu-agent.conf` (pre-filled with the vfio-bound VGA IDs found on the node), installs the binary to `/usr/local/sbin/proxmox-gpu-agent`, writes and enables the `proxmox-gpu-agent.service` systemd unit, and runs the first sync.

Review the config, restart the service, then assign:

```sh
systemctl restart proxmox-gpu-agent
proxmox-gpu-agent status
qm set <vmid> --tags gpu       # one GPU; gpu2 = two, gpu3 = three …
```

That's it — the next (and every) start of that VM boots with a free GPU.

## Commands

| Command | Purpose |
|---|---|
| `proxmox-gpu-agent install` | install binary, systemd unit, config; enable and start the service |
| `proxmox-gpu-agent daemon` | run the keepalive daemon (what systemd runs) |
| `proxmox-gpu-agent sync` | one manual resync of the pool mapping + tagged VM configs |
| `proxmox-gpu-agent status` | show the pool, who holds which GPU, tagged VMs, strays |
| `proxmox-gpu-agent setup-vfio [--write]` | generate a modprobe config binding the pool GPUs to `vfio-pci` at boot |
| `proxmox-gpu-agent uninstall` | remove service, binary, injected hook entries and the hook snippet (keeps config + mapping) |
| `proxmox-gpu-agent version` | print version |

## Configuration — `/etc/proxmox-gpu-agent/proxmox-gpu-agent.conf`

```ini
pci_ids = 10de:2d04,10de:1287   # vendor:device IDs of the GPUs to pool (VGA function ids)
tag = gpu                       # marker tag; gpuN (digit suffix) = N GPUs
mapping_id = gpu-pool           # name of the PCI resource mapping maintained
sync_interval = 30              # fallback resync period in seconds
description_marker =            # optional: substring in VM description also enables GPU
hookscript_storage = local      # storage holding the enforcement snippet; 'none' disables it
```

Notes:

- `pci_ids` is **per host** (an RTX 5060 Ti host uses `10de:2d04`, a GT 730 host uses `10de:1287`). The agent itself is identical everywhere.
- An optional `description_marker` substring (set in the config) lets you mark VMs through their notes instead of tags.
- A custom path works: `proxmox-gpu-agent install --config /path/to/conf`, and the unit + hook follow it.

## How it works

The agent is a small reconciler with an admission-control hook, riding on native PVE machinery:

```
                 tag: gpu                      gpu-pool mapping
VM config   ─────────────────▶  agent  ──────────────────────▶  /etc/pve/mapping/pci.cfg
(declared)                        sync                          (pool = alternatives)

                       start  ──▶  PVE reservations  ──▶  first FREE unit wins
                                    (atomic, PID-linked, stale-proof)
                       pre-start hook ──▶ fails the start if the tag outruns
                                          assignment (retry boots with GPU)
```

- **Pool scan** — walks `/sys`, matches `vendor:device` IDs, groups each device's functions (VGA + HDMI/DP audio, USB-C controller) into one unit, and captures `id` / `iommugroup` / `subsystem-id` for PVE's mapping validation.
- **Mapping sync** — publishes the pool via `pvesh` (locked, digest-verified, cluster-safe; entries of other nodes in the shared mapping are preserved byte-exactly).
- **VM sync** — while a VM is **stopped**, adds missing `mapping=` entries and converts old static `host=0000:xx:00` entries that point into the pool; every edit runs under PVE's own config lock; running VMs are converted on their next stop. Untagging deletes the agent's `mapping=` entries again (immediately on stopped VMs, at the next stop on running ones) — the GPU releases without manual cleanup.
- **Reaction speed** — content-hash polling detects tag/config/runtime changes within ~2 seconds; a 30 s fallback resync catches GPU hot-plug.
- **Start enforcement** — PVE cannot re-read the config mid-start, so the hook (`check-start`) is the enforcement point: untagged, properly assigned, `[PENDING]`, locked and foreign-mapping VMs pass; a tagged VM with fewer pool-bound entries than its tag requests is rejected until the retry succeeds. The hook entry itself is lifecycle-managed: injected when the tag appears, removed again when the VM is untagged.

## Observability

```sh
journalctl -u proxmox-gpu-agent -f     # every sync and every change
proxmox-gpu-agent status               # pool, per-GPU holder, reservations, tagged VMs
```

## FAQ / good to know

- **Can two VMs steal each other's GPU?** No — assignment is done by PVE's own PCI reservations at start time; conflicting starts serialize automatically.
- **What if all GPUs are taken?** The start fails with `could not find a free device for 'hostpci0'` — loud, and no VM boots with someone else's GPU.
- **What if the pool is empty or `pci_ids` is wrong?** Tagged VMs fail with `PCI device mapping not found for 'gpu-pool'` — a missing GPU never silently boots a GPU-less VM.
- **Untagging a VM** — the enforcement hookscript is removed immediately, and the agent's `mapping=gpu-pool` hostpci entries are deleted, too: right away on stopped VMs, at the next stop on running ones. Manual entries (static `host=` addresses, foreign mappings, user hookscripts) are not touched; `proxmox-gpu-agent status` lists any VM still holding pool references.
- **Hardware moved/re-seated?** The next start says "hardware probably changed"; the next sync fixes the mapping.
- **Custom `qm set` edits & hookscripts** — manual entries pointing outside the pool are never touched; a VM's own hookscript wins over ours (and ours is removed again as soon as the VM is untagged).
- **Rebooting the host** — `proxmox-gpu-agent.service` runs before PVE's guest autostart unit, so pooled VMs are assigned correctly on the very first boot.
- **Clusters** — each node's agent maintains only its own node's entries in the shared mapping; the same mapping id is safe cluster-wide.

## Tests

The core logic (config parsing, tag semantics, hostpci classification, mapping synching, start gating) is covered by a dependency-free suite that runs without a Proxmox host:

```sh
python3 -m unittest test_proxmox_gpu_agent -v
```

## Trademark notice

Not affiliated with or endorsed by Proxmox Server Solutions GmbH.
Proxmox and Proxmox VE are trademarks of Proxmox Server Solutions GmbH.

## License

[MIT](LICENSE) — © bshebl
