"""THP + Hermit far-memory swap: one compute node and one memory node joined by a 100 Gb RDMA link.

Instructions:
After the experiment is ready, follow cloudlab/README.md in the THP-project repository.
The repo is cloned to /mydata/THP-project on both nodes (startup log: /local/startup.log).
Host: unpack the hermit/ tarball from rs3labsrv4 there, run cloudlab/setup-host.sh kernel, reboot,
then cloudlab/setup-host.sh after-boot. Memory node: cloudlab/setup-memory.sh <host CPUs>.
"""

import geni.portal as portal
import geni.rspec.pg as pg

UBUNTU22 = "urn:publicid:IDN+utah.cloudlab.us+image+thp-swap-project-PG0:hermit-rdma.host"

pc = portal.Context()

pc.defineParameter(
    "hostType", "Compute node hardware type",
    portal.ParameterType.NODETYPE, "r650",
    longDescription="Runs the Hermit kernel and the benchmarks. Keep it Intel Ice Lake: exp2 uses raw "
                    "Ice Lake page-walk events. r650 = 2x Xeon Platinum 8360Y, 256 GB, ConnectX-6 100 Gb (Clemson).")
pc.defineParameter(
    "memType", "Memory node hardware type",
    portal.ParameterType.NODETYPE, "r650",
    longDescription="Runs rswap-server and lends its RAM as the swap pool (up to 128 GB). "
                    "Must be in the same cluster as the compute node so the RDMA link is local.")
pc.defineParameter(
    "osImage", "Disk image for both nodes",
    portal.ParameterType.IMAGE, UBUNTU22)
pc.defineParameter(
    "hostImage", "Compute node image override",
    portal.ParameterType.IMAGE, "",
    longDescription="Leave empty the first time. After the Hermit kernel works, snapshot the compute node "
                    "(Create Disk Image) and paste the image URN here so later experiments boot straight into it.",
    advanced=True)
pc.defineParameter(
    "dataGB", "Scratch disk size per node (GB), mounted at /mydata",
    portal.ParameterType.INTEGER, 200,
    longDescription="Kernel tree + out-of-tree build + GAPBS graphs + results. The root disk is only ~16 GB.")
pc.defineParameter(
    "linkKbps", "RDMA link bandwidth in Kbps (0 = any)",
    portal.ParameterType.INTEGER, 100000000,
    longDescription="100000000 = 100 Gb/s. Set 25000000 for 25 Gb node types, or 0 to accept any.",
    advanced=True)

params = pc.bindParameters()

if params.dataGB < 64:
    pc.reportError(portal.ParameterError("Need at least 64 GB at /mydata for the kernel build.", ["dataGB"]))
pc.verifyParameters()

request = pc.makeRequestRSpec()

# Packages each node needs. Installed once at first boot; log in /local/startup.log.
COMMON_PKGS = "build-essential tmux numactl rsync rdma-core ibverbs-utils perftest libibverbs-dev librdmacm-dev infiniband-diags"
HOST_PKGS = (COMMON_PKGS + " flex bison bc libelf-dev libssl-dev dwarves zstd cpio kmod"
             " bpftrace msr-tools cgroup-tools python3-pip python3-pandas python3-numpy"
             " python3-matplotlib python3-seaborn python3-scipy"
             " libdw-dev libunwind-dev libslang2-dev libperl-dev python3-dev systemtap-sdt-dev libcap-dev libnuma-dev libzstd-dev")


REPO_URL = "https://github.com/AgeX21/THP-project.git"


def startup(pkgs):
    # sudo is passwordless on CloudLab. The clone is made as the experiment owner (from geni-get),
    # so the files are not root-owned whichever user this runs as.
    return ("sudo bash -c '"
            "exec >>/local/startup.log 2>&1; set -x; "
            "export DEBIAN_FRONTEND=noninteractive; "
            "apt-get update && apt-get install -y git " + pkgs + "; "
            "chmod 1777 /mydata; "
            "OWNER=$(geni-get user_urn | awk -F+ \"{print \\$NF}\"); "
            "[ -d /mydata/THP-project ] || sudo -u \"${OWNER:-root}\" git clone " + REPO_URL + " /mydata/THP-project; "
            "echo STARTUP_DONE'")


def add_node(name, hw, image, ip, pkgs):
    node = request.RawPC(name)
    node.hardware_type = hw
    node.disk_image = image
    bs = node.Blockstore(name + "-data", "/mydata")
    bs.size = str(params.dataGB) + "GB"
    iface = node.addInterface("rdma0")
    iface.addAddress(pg.IPv4Address(ip, "255.255.255.0"))
    node.addService(pg.Execute(shell="bash", command=startup(pkgs)))
    return node, iface


# IPs match the defaults in hermit/remoteswap/client/script.sh (MEM_SERVER_IP=192.168.100.5).
host, host_if = add_node("host", params.hostType, params.hostImage or params.osImage, "192.168.100.4", HOST_PKGS)
mem, mem_if = add_node("memory", params.memType, params.osImage, "192.168.100.5", COMMON_PKGS)

link = request.Link("rdma")
link.addInterface(host_if)
link.addInterface(mem_if)
if params.linkKbps > 0:
    link.bandwidth = params.linkKbps
# No delay node is inserted: we set no latency/loss, and the bandwidth equals the NIC speed.
# Keep both nodes on one switch if this geni-lib version supports asking for it.
if hasattr(link, "setNoInterSwitchLinks"):
    link.setNoInterSwitchLinks()

pc.printRequestRSpec(request)
