# Running the THP/Hermit experiments on CloudLab

Two bare-metal nodes joined by a 100 Gb RDMA link:

| Node | IP on the RDMA link | Role | Why this hardware |
| --- | --- | --- | --- |
| `host` | 192.168.100.4 | Hermit kernel, rswap-client, benchmarks | Intel Ice Lake (exp2 uses Ice Lake page-walk events, same family as rs3labsrv4), 2 sockets so CPUs 0-7 / node 0 are free for benchmarks |
| `memory` | 192.168.100.5 | `rswap-server`, lends 48 GB (max 128) of RAM as the swap pool | Lots of RAM, few cores needed; stock Ubuntu kernel is fine |

Default type for both is `r650` (Clemson: 2x Xeon Platinum 8360Y, 256 GB, ConnectX-6 100 Gb).
The IPs match the defaults in `hermit/remoteswap/client/script.sh`, so no script edits are needed.

## How CloudLab works (the parts that matter here)

- A **profile** (`profile.py`) describes the machines you want: hardware type, disk image, links,
  disks, a startup command. You instantiate it to get an **experiment**: real machines, yours alone,
  with **root** (passwordless `sudo`).
- Experiments **expire** (default ~16 h, extend from the experiment page, up to days with a reason).
  When one ends, the machines are wiped. Anything you want to keep must be copied off, pushed to git,
  or saved as a **disk image** (below).
- You can install your own kernel exactly as on rs3labsrv4 (`make install`, GRUB, reboot): the node
  boots from its local disk. If a kernel does not boot, the experiment page has **Console** (serial
  console in the browser) and **Power cycle**. `setup-host.sh` arms the Hermit kernel for **one** boot
  only, so a power cycle always brings back the working stock kernel.
- **Disk image / snapshot**: on the experiment page, node `host` → *Create Disk Image*. It saves the
  root disk (kernel included, `/mydata` not). Paste the image URN into the profile's
  *Compute node image override* parameter and later experiments boot straight into Hermit.
- `/mydata` is a separate big local disk (the root disk is only ~16 GB). Kernel tree, build,
  graphs and results go there. It is **not** in snapshots.

## One-time: create the profile

1. Push this repo (with `profile.py` at its root) to GitHub; the repo is public.
2. cloudlab.us → *Experiments* → *Create Experiment Profile* → *Git Repo* →
   `https://github.com/AgeX21/THP-project`. CloudLab reads `profile.py` from the default branch;
   after pushing a change, click *Update* on the profile page to pull it.
3. *Instantiate*, pick the Clemson cluster if asked, wait until both nodes are "ready" and the
   startup is done (`tail /local/startup.log` ends with `STARTUP_DONE`).

The startup clones the repo to `/mydata/THP-project` on both nodes (over https, owned by you).
CloudLab also puts a copy at `/local/repository`; don't build there, it is on the small root disk.

## Per experiment

### 1. Bring the kernel tree from rs3labsrv4

The **kernel tree is not in git**, and rs3labsrv4's `hermit/` has all patches applied. Tar the
whole `hermit/` folder and unpack it over the clone, on the host only (the memory node only needs
`hermit/remoteswap/server`, which the clone already has). Use tar, not zip: zip drops permissions
and symlinks. The excludes drop leftover build objects; `hermit-build/` sits next to `hermit/`, so it
is not included.

```bash
# on rs3labsrv4
cd ~/THP-project
tar --exclude='*.o' --exclude='*.ko' --exclude='.*.cmd' -czpf /tmp/hermit.tar.gz hermit
ls -lh /tmp/hermit.tar.gz
# from your laptop (or directly, if rs3labsrv4 can reach CloudLab)
scp rs3labsrv4:/tmp/hermit.tar.gz .
scp hermit.tar.gz <you>@<host-node>:/mydata/
# on the CloudLab host
cd /mydata/THP-project
tar -xzpf /mydata/hermit.tar.gz     # overwrites hermit/ with the server's copy
git status --short hermit | head    # what the server has that GitHub doesn't
```

Then in step 2 run `cloudlab/setup-host.sh kernel` with no argument.

### 2. Host: build and install the kernel (~20-30 min)

```bash
cd /mydata/THP-project
cloudlab/setup-host.sh layout                                 # check the CPU/NUMA warnings first
cloudlab/setup-host.sh kernel /mydata/hermit-kernel.tar.gz
sudo reboot
```

What `kernel` does, and why:
- puts the tree at `hermit/linux-5.14-rc5` (the bench scripts expect it there) and runs
  `hermit/patches/apply-patches.sh` (skips patches already applied);
- sets `RMGRID_CPU_FREQ` to this CPU's base MHz (Hermit's cycle→time conversion);
- fixes the config for CloudLab: the rs3labsrv4 config has **`CONFIG_MLX5_CORE_EN` off** because
  rs3labsrv4 uses Mellanox's DKMS drivers. Here we use the in-tree drivers, so it is turned on, plus
  the driver of every NIC/disk the node uses. Without this the node boots with no network.
  BTF and debug info are off (faster build, smaller `/boot`);
- builds out of tree in `/mydata/hermit-build`, installs, adds boot params
  `transparent_hugepage=madvise nosmt nohz_full=<node-0 CPUs> irqaffinity=<other CPUs> mitigations=off`, and arms
  the Hermit kernel for the next boot only.

### 3. Host: after the reboot

```bash
cloudlab/setup-host.sh after-boot
```

Checks `uname -r` = `5.14.0-rc5-hermit`, makes it the default kernel, loads `mlx5_ib`/`rdma_cm`,
builds `rswap-client.ko` with `BACKEND=RDMA_BLK` against the in-tree RDMA stack (no MLNX_OFED needed),
GAPBS, the exp benchmarks and `perf` for this kernel. It prints the host CPU count for step 4.

### 4. Memory node

```bash
cd /mydata/THP-project
cloudlab/setup-memory.sh <host CPU count from step 3>     # e.g. 72
```

Builds and starts `rswap-server 192.168.100.5 9400 48 <cpus>` in tmux session `rswap`.

### 5. Host: swap on, verify, run

```bash
ib_write_lat 192.168.100.5          # optional: run `ib_write_lat` on the memory node first; expect a few µs
sudo bash/setup-all.sh               # change its last line to DISK_NAME=hermitrdma first
sudo hermit/remoteswap/client/thp_swap_test -m 64 -r 3   # expect thp_swpout≈32, thp_swpin≈32, 0 fallbacks
```

Then the usual benchmarks (`benchmark/gapbs/harness/run-gapbs.sh`, `benchmark/exp*/harness/…`). Copy `results/` off
before the experiment expires.

## Saving the setup as a disk image

An image keeps the **root disk only**: Hermit kernel, GRUB default, packages, `perf`. It does **not**
keep `/mydata` (repo, kernel source, build dir) or your home directory. Without the build dir the swap
module cannot be rebuilt, so park compressed copies on the root disk first.

1. On the host, with everything working:
   ```bash
   cd /mydata/THP-project && cloudlab/setup-host.sh snapshot-prep
   ```
   It saves `/opt/hermit-saved/{hermit-build,linux-5.14-rc5}.tar.gz` (about a few GB: it refuses if under
   6 GB are free) and prints the GRUB default, which must be the `5.14.0-rc5-hermit` entry.
2. CloudLab experiment page → node `host` → menu → *Create Disk Image*. Name it, and pick the
   whole-disk option if offered (the kernel and GRUB changed). The node reboots while it is saved, and
   it can take 10-30 min. Wait for the email / "image ready" status.
3. Next time, instantiate with the profile parameter *Compute node image override* set to the image URN
   (CloudLab → *Manage Images*). Keep the **same hardware type**: the kernel only has the drivers of
   this node's NIC and disks.
4. On the new host, after the startup clones the repo:
   ```bash
   cd /mydata/THP-project && cloudlab/setup-host.sh restore && cloudlab/setup-host.sh after-boot
   ```
   `restore` unpacks the saved source and build dir (timestamps are kept, so nothing is rebuilt);
   `after-boot` rebuilds only the swap module, GAPBS and the benchmarks (a few minutes; `perf` is skipped).
5. Memory node: no image needed. `cloudlab/setup-memory.sh <cpus>` builds the server in seconds.
6. After a kernel or module change, run `snapshot-prep` again and make a new image.

## Known differences from rs3labsrv4

- CPU layout: the hermit cgroup and `nohz_full` get every CPU of NUMA node 0 (0-47 on rs3labsrv10);
  IRQs and helper tools go to the other CPUs. The harnesses pin N threads to CPUs 0..N-1, so up to
  the node-0 size. `setup-host.sh layout` prints both lists and warns if node 0 is not a 0-N range.
- In-tree mlx5/RDMA drivers instead of MLNX_OFED 5.4 DKMS.
- `RMGRID_CPU_FREQ` differs (base clock of the CPU).
- Results are not directly comparable with `results-so-far` numbers; rerun the baselines here.
