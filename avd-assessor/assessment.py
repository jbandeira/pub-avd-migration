"""AVD discovery and per-VM migration assessment (read-only)."""
import re
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from azure_client import AzureError, AzureRest

API_SUB = "2022-12-01"
API_AVD = "2024-04-03"
API_VM = "2024-07-01"
API_DISK = "2024-03-02"
API_NET = "2024-05-01"
API_SKU = "2021-07-01"
API_USAGE = "2024-07-01"
API_SCHED = "2018-09-15"
API_ROLE = "2022-04-01"
API_DCR = "2022-06-01"
API_MAINT = "2023-04-01"
API_GRAPH_ARG = "2022-10-01"

# Extensions the runbooks install themselves (or that cannot be copied) - never re-applied blindly.
RUNBOOK_EXTENSIONS = {"aadloginforwindows", "dsc", "jsonaddomainextension", "azurediskencryption", "mde.windows"}

WORKERS = 8

STRATEGY_REREGISTER = "reregister"
STRATEGY_REBUILD = "rebuild"
STRATEGY_MOVE = "move"
STRATEGY_ASR = "asr"
STRATEGY_MOVER = "resourcemover"
STRATEGIES = {
    STRATEGY_REREGISTER: "Re-register in place (VM unchanged, agent points to the target host pool)",
    STRATEGY_REBUILD: "Rebuild (deploy a new session host in the target, then decommission the old VM)",
    STRATEGY_MOVE: "Move (copy the disks to the target region/subscription and recreate the VM)",
    STRATEGY_ASR: "Azure Site Recovery (replicate the VM to the target region, fail over, then re-register)",
    STRATEGY_MOVER: "Azure Resource Mover (region move in the same subscription, ASR-based, then re-register)",
}
SERVICE_STRATEGIES = (STRATEGY_ASR, STRATEGY_MOVER)
SERVICE_LABEL = {STRATEGY_ASR: "Azure Site Recovery", STRATEGY_MOVER: "Azure Resource Mover"}


# ---------------------------------------------------------------------------- helpers

def parse_id(resource_id):
    """Return subscription, resource group and name of an ARM resource ID."""
    parts = (resource_id or "").strip("/").split("/")
    lower = [p.lower() for p in parts]
    out = {"subscriptionId": None, "resourceGroup": None, "name": parts[-1] if parts and parts[-1] else None}
    if "subscriptions" in lower:
        out["subscriptionId"] = parts[lower.index("subscriptions") + 1]
    if "resourcegroups" in lower:
        out["resourceGroup"] = parts[lower.index("resourcegroups") + 1]
    return out


def norm_location(location):
    return (location or "").replace(" ", "").lower()


def join_type_from_rdp(custom_rdp_property):
    return "Entra ID" if "targetisaadjoined:i:1" in (custom_rdp_property or "").lower() else "AD DS / hybrid"


def join_type_from_extensions(extensions):
    types = {(e.get("type") or "").lower() for e in extensions}
    if "aadloginforwindows" in types:
        return "Entra ID"
    if "jsonaddomainextension" in types:
        return "AD DS / hybrid"
    return None


def _pmap(fn, items):
    items = list(items)
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=min(WORKERS, len(items))) as pool:
        return list(pool.map(fn, items))


def _safe(fn, *args, default=None):
    try:
        return fn(*args)
    except AzureError as exc:
        return default if default is not None else {"error": exc.message, "status": exc.status}


# ---------------------------------------------------------------------------- caches

class Cache:
    """Thread-safe memoisation for per-(subscription, region) lookups shared across VM assessments."""

    def __init__(self):
        self._lock = threading.Lock()
        self._data = {}
        self._locks = {}

    def get(self, key, loader):
        with self._lock:
            if key in self._data:
                return self._data[key]
            key_lock = self._locks.setdefault(key, threading.Lock())
        with key_lock:
            with self._lock:
                if key in self._data:
                    return self._data[key]
            value = loader()
            with self._lock:
                self._data[key] = value
            return value


def parse_skus(raw_skus, location):
    """Index Microsoft.Compute/skus entries for virtual machines by size name."""
    location = norm_location(location)
    skus = {}
    for s in raw_skus:
        if s.get("resourceType") != "virtualMachines":
            continue
        caps = {c["name"]: c["value"] for c in s.get("capabilities", [])}
        location_restricted, zone_restricted, reasons = False, [], []
        for r in s.get("restrictions", []):
            if location not in [norm_location(v) for v in r.get("values", [])]:
                continue
            reasons.append(r.get("reasonCode"))
            if r.get("type") == "Location":
                location_restricted = True
            elif r.get("type") == "Zone":
                zone_restricted.extend(r.get("restrictionInfo", {}).get("zones", []))

        def num(name):
            try:
                return float(caps.get(name, 0))
            except ValueError:
                return 0.0

        skus[s["name"].lower()] = {
            "name": s["name"],
            "family": s.get("family"),
            "vcpus": int(num("vCPUs")),
            "memoryGb": num("MemoryGB"),
            "premiumIo": caps.get("PremiumIO") == "True",
            "trustedLaunchDisabled": caps.get("TrustedLaunchDisabled") == "True",
            "hyperVGenerations": caps.get("HyperVGenerations", ""),
            "architecture": caps.get("CpuArchitectureType", "x64"),
            "confidential": caps.get("ConfidentialComputingType", ""),
            "maxNics": int(num("MaxNetworkInterfaces")),
            "maxDataDisks": int(num("MaxDataDiskCount")),
            "tempDiskMb": int(num("MaxResourceVolumeMB")),
            "acceleratedNetworking": caps.get("AcceleratedNetworkingEnabled") == "True",
            "encryptionAtHost": caps.get("EncryptionAtHostSupported") == "True",
            # Absent = SCSI only (all sizes before the NVMe-only generations)
            "diskControllers": [x.strip() for x in (caps.get("DiskControllerTypes") or "SCSI").split(",") if x.strip()],
            "zones": sorted(z for li in s.get("locationInfo", []) for z in li.get("zones", [])),
            "locationRestricted": location_restricted,
            "zoneRestricted": sorted(set(zone_restricted)),
            "restrictionReasons": sorted({r for r in reasons if r}),
        }
    return skus


def sku_availability(skus, size, needs_trusted_launch, needs_gen2):
    """Status of `size` in a region: available | restricted | not-offered | incompatible."""
    sku = skus.get((size or "").lower())
    if not sku:
        return {"status": "not-offered", "detail": f"{size} is not offered in this region for the subscription"}
    if sku["locationRestricted"]:
        return {"status": "restricted", "detail": f"Restricted: {', '.join(sku['restrictionReasons']) or 'location'}", "sku": sku}
    if needs_trusted_launch and sku["trustedLaunchDisabled"]:
        return {"status": "incompatible", "detail": "Size does not support Trusted Launch", "sku": sku}
    if needs_gen2 and "V2" not in sku["hyperVGenerations"]:
        return {"status": "incompatible", "detail": "Size does not support Hyper-V Gen2", "sku": sku}
    detail = "Available"
    if sku["zoneRestricted"]:
        detail += f" (restricted in zones {', '.join(sku['zoneRestricted'])})"
    return {"status": "available", "detail": detail, "sku": sku}


def alternative_sizes(skus, source, needs_trusted_launch, needs_gen2, limit=5):
    """Available sizes with the same vCPU count and similar memory as `source` (a parsed SKU)."""
    if not source:
        return []
    series = re.sub(r"^Standard_([A-Za-z]+).*$", r"\1", source["name"])[:1].upper()

    def stem(name):
        return re.sub(r"_v\d+$", "", name.lower())

    out = []
    for sku in skus.values():
        if sku["name"].lower() == source["name"].lower():
            continue
        if sku["vcpus"] != source["vcpus"] or sku["architecture"] != source["architecture"]:
            continue
        if not (source["memoryGb"] <= sku["memoryGb"] <= source["memoryGb"] * 2):
            continue
        if source["premiumIo"] and not sku["premiumIo"]:
            continue
        if sku_availability(skus, sku["name"], needs_trusted_launch, needs_gen2)["status"] != "available":
            continue
        same_series = re.sub(r"^Standard_([A-Za-z]+).*$", r"\1", sku["name"])[:1].upper() == series
        same_stem = stem(sku["name"]) == stem(source["name"])  # e.g. D4s_v5 -> D4s_v6
        out.append((not same_stem, not same_series, sku["memoryGb"], sku["name"], sku))
    return [x[4] for x in sorted(out, key=lambda x: x[:4])[:limit]]


def quota_check(usages, family, needed_vcpus):
    """Compare family and regional vCPU usage against the limits."""
    def entry(name):
        u = usages.get((name or "").lower())
        if not u:
            return None
        free = u["limit"] - u["current"]
        return {**u, "free": free, "ok": free >= needed_vcpus}

    fam, total = entry(family), entry("cores")
    ok = all(e["ok"] for e in (fam, total) if e) and fam is not None
    return {"neededVcpus": needed_vcpus, "family": fam, "regional": total, "ok": ok if needed_vcpus else True}


CAPACITY_STRATEGIES = (STRATEGY_REBUILD, STRATEGY_MOVE, STRATEGY_ASR, STRATEGY_MOVER)
SPECIAL_DISK_SKUS = ("UltraSSD_LRS", "PremiumV2_LRS")


def move_constraints(vm, disks, nics, sku, same_region):
    """What the move strategy must handle for this VM and target size.
    Returns {"blocks": [...], "warns": [...], "infos": [...]} - blocks make the move incompatible."""
    blocks, warns, infos = [], [], []
    managed = [d for d in disks if d.get("id")]
    data = [d for d in managed if d["role"] != "OS disk"]
    if vm.get("securityType") == "ConfidentialVM":
        blocks.append("Confidential VM: its disks cannot be copied with a snapshot - rebuild instead")
    if vm.get("ade") or any(d.get("ade") for d in managed):
        blocks.append("Azure Disk Encryption is enabled: decrypt the disks first (keys stay in the source Key Vault) or rebuild")
    special = sorted({d["sku"] for d in managed if d.get("sku") in SPECIAL_DISK_SKUS})
    if special and not same_region:
        blocks.append(f"{', '.join(special)} disks cannot be copied across regions with incremental snapshots - convert them to Premium SSD first")
    if any((d.get("maxShares") or 1) > 1 for d in managed):
        blocks.append("Shared disks (maxShares > 1) cannot be moved with snapshots")
    if sku:
        if sku.get("maxDataDisks") and len(data) > sku["maxDataDisks"]:
            blocks.append(f"{sku['name']} allows {sku['maxDataDisks']} data disks, the VM has {len(data)}")
        if any((d.get("sku") or "").startswith("Premium") for d in managed) and not sku.get("premiumIo", True):
            blocks.append(f"{sku['name']} does not support Premium storage")
        if "SCSI" not in sku.get("diskControllers", ["SCSI"]) and vm.get("diskControllerType", "SCSI") != "NVMe":
            blocks.append(f"{sku['name']} is NVMe-only and the VM boots from SCSI: pick a SCSI size or convert the VM to NVMe first")
        if vm.get("encryptionAtHost") and not sku.get("encryptionAtHost", True):
            blocks.append(f"{sku['name']} does not support encryption at host")
        if sku.get("maxNics") and len(nics) > sku["maxNics"]:
            blocks.append(f"{sku['name']} allows {sku['maxNics']} NICs, the VM has {len(nics)}")
        if any(n.get("acceleratedNetworking") for n in nics) and not sku.get("acceleratedNetworking", True):
            warns.append(f"{sku['name']} does not support accelerated networking: the new NICs are created without it")
        if sku.get("confidential"):
            infos.append(f"{sku['name']} is a confidential-computing ({sku['confidential']}) size, typically priced higher: "
                         "override NEW_VM_SIZE if another SCSI size gets capacity in the target region")
        if (vm.get("tempDiskMb") or 0) > 0 and sku.get("tempDiskMb", 1) == 0:
            warns.append(f"{sku['name']} has no temporary disk: the runbook moves the page file to C: before the copy")
    if vm.get("plan"):
        infos.append(f"Marketplace plan {vm['plan'].get('publisher')}/{vm['plan'].get('product')}/{vm['plan'].get('name')}: terms are accepted in the target subscription and the plan is passed to the new VM")
    if any(d.get("diskEncryptionSetId") for d in managed):
        warns.append("Customer-managed keys: " + ("the same disk encryption set is reused" if same_region
                                                   else "set TGT_DES_ID to a disk encryption set in the target region"))
    if vm.get("zones"):
        infos.append(f"Zonal VM (zone {', '.join(vm['zones'])}): TGT_ZONE defaults to the same zone if the size is offered there")
    for key, label in (("availabilitySet", "availability set"), ("proximityPlacementGroup", "proximity placement group"),
                       ("hostGroup", "dedicated host group"), ("capacityReservationGroup", "capacity reservation group")):
        if vm.get(key):
            infos.append(f"Source uses a {label}: " + ("reused" if same_region else "set the matching TGT_ variable to one in the target region (optional)"))
    ip_configs = [c for n in nics for c in n.get("ipConfigurations", [])]
    if any(c.get("allocation") == "Static" for c in ip_configs) and not same_region:
        warns.append("Static private IP: the new NIC gets an address of the target subnet (update DNS/firewall rules that use the old one)")
    if any(c.get("publicIp") for c in ip_configs):
        warns.append("Public IP: a new Standard public IP is created - its address differs from the source")
    if any(c.get("lbPools") for c in ip_configs) and not same_region:
        warns.append("Load balancer backend pools are regional: add the new NIC to a load balancer of the target region manually")
    if len(nics) > 1:
        infos.append(f"{len(nics)} NICs: all are re-created in the target subnet (primary first)")
    return {"blocks": blocks, "warns": warns, "infos": infos}


def _sku_blocks(vm, disks, nics, sku):
    """Size limits any re-created/failed-over VM must respect."""
    blocks = []
    data = [d for d in disks if d.get("id") and d["role"] != "OS disk"]
    if sku:
        if sku.get("maxDataDisks") and len(data) > sku["maxDataDisks"]:
            blocks.append(f"{sku['name']} allows {sku['maxDataDisks']} data disks, the VM has {len(data)}")
        if sku.get("maxNics") and len(nics) > sku["maxNics"]:
            blocks.append(f"{sku['name']} allows {sku['maxNics']} NICs, the VM has {len(nics)}")
        if any((d.get("sku") or "").startswith("Premium") for d in disks if d.get("id")) and not sku.get("premiumIo", True):
            blocks.append(f"{sku['name']} does not support Premium storage")
    return blocks


def service_constraints(vm, disks, nics, sku, same_region, same_sub):
    """Feasibility of Azure Site Recovery (A2A) and Azure Resource Mover for this VM -> target, as automated by the runbooks.
    Returns {"asr": {blocks, warns, infos}, "resourcemover": {...}} following the published support matrices."""
    managed = [d for d in disks if d.get("id")]
    data = [d for d in managed if d["role"] != "OS disk"]
    os_disk = next((d for d in managed if d["role"] == "OS disk"), {})
    ip_configs = [c for n in nics for c in n.get("ipConfigurations", [])]
    common = []
    if vm.get("securityType") == "ConfidentialVM":
        common.append("Confidential VMs are not supported")
    if any(d.get("unmanaged") for d in disks if d["role"] != "OS disk"):
        common.append("unmanaged (VHD) data disks are not supported by the runbook: convert them to managed disks first")
    if vm.get("ephemeralOsDisk"):
        common.append("ephemeral OS disks are not supported")
    if any((d.get("maxShares") or 1) > 1 for d in managed):
        common.append("shared disks (maxShares > 1) are not supported")
    common += _sku_blocks(vm, disks, nics, sku)
    asr_protected = vm.get("siteRecovery")
    asr = {"blocks": list(common), "warns": [], "infos": []}
    mover = {"blocks": list(common), "warns": [], "infos": []}
    if asr_protected:
        msg = (f"the VM is already replicated by Site Recovery (vault {asr_protected.get('vault')}, {asr_protected.get('state')}): "
               "disable that replication first")
        asr["blocks"].append(msg)
        mover["blocks"].append(msg)

    # --- Azure Site Recovery (A2A)
    if os_disk.get("sizeGb") and os_disk["sizeGb"] > 4095:
        asr["blocks"].append(f"OS disk of {os_disk['sizeGb']} GiB (Site Recovery supports up to 4 TiB)")
    if vm.get("ade") or any(d.get("ade") for d in managed):
        asr["blocks"].append("Azure Disk Encryption: supported by Site Recovery but the Key Vault replication is not automated - enable replication in the portal")
    if any(d.get("diskEncryptionSetId") for d in managed):
        asr["warns"].append("Customer-managed keys: set TGT_DES_ID to a disk encryption set in the target region")
    if any(d.get("sku") in SPECIAL_DISK_SKUS for d in managed):
        asr["warns"].append("Ultra / Premium SSD v2 disks: check the Site Recovery support matrix (region and replica disk type)")
    if vm.get("securityType") == "TrustedLaunch":
        asr["infos"].append("Trusted Launch: supported (the subscription can protect up to 1,200 disks of Trusted Launch VMs)")
    if "running" not in (vm.get("powerState") or "").lower():
        asr["infos"].append(f"The VM power state is '{(vm.get('powerState') or '').replace('VM ', '')}': it must run during the initial replication (the runbook starts it)")
    if vm.get("encryptionAtHost"):
        asr["warns"].append("Encryption at host is not enabled on the failover VM: the runbook re-enables it after the failover")
    if not same_sub:
        asr["infos"].append("Cross-subscription replication: both subscriptions must be in the same Microsoft Entra tenant")
    for key, label in (("availabilitySet", "availability set"), ("proximityPlacementGroup", "proximity placement group"),
                       ("hostGroup", "dedicated host"), ("capacityReservationGroup", "capacity reservation group")):
        if vm.get(key):
            asr["infos"].append(f"Source uses a {label}: the failover VM is created without it")
    asr["infos"].append("Extensions are not replicated: the runbook re-applies them after the failover")
    asr["infos"].append("Outbound access from the VM to the AzureSiteRecovery, Storage and AzureActiveDirectory service tags (or the ASR URLs) is required")
    asr["infos"].append("A cache storage account in the source region is created: the storage public-access policy may require a private endpoint")

    # --- Azure Resource Mover
    if os_disk.get("sizeGb") and os_disk["sizeGb"] > 2048:
        mover["blocks"].append(f"OS disk of {os_disk['sizeGb']} GiB (Resource Mover supports up to 2 TiB)")
    if any((d.get("sizeGb") or 0) > 8192 or 0 < (d.get("sizeGb") or 2) < 2 for d in data):
        mover["blocks"].append("a data disk is outside the supported 2 GiB - 8 TiB range")
    if vm.get("securityType") == "TrustedLaunch" and (vm.get("osType") or "").lower() == "linux":
        mover["blocks"].append("Linux Trusted Launch VMs are not supported")
    if any(d.get("sku") in SPECIAL_DISK_SKUS for d in managed):
        mover["blocks"].append("Ultra / Premium SSD v2 disks are not supported")
    if vm.get("ade") or any(d.get("ade") for d in managed) or any(d.get("diskEncryptionSetId") for d in managed):
        mover["blocks"].append("encrypted disks (ADE / customer-managed keys) need the Key Vault / disk encryption set moved too - not automated, use the portal")
    for key, label in (("availabilitySet", "availability set"), ("proximityPlacementGroup", "proximity placement group"),
                       ("hostGroup", "dedicated host"), ("capacityReservationGroup", "capacity reservation group")):
        if vm.get(key):
            mover["blocks"].append(f"the VM uses a {label}, which must be moved with it - not automated, use the portal")
    if any(c.get("lbPools") for c in ip_configs):
        mover["blocks"].append("the NIC is in a load balancer backend pool - not automated, use the portal")
    if any(c.get("publicIp") for c in ip_configs):
        mover["warns"].append("Public IP: a Standard public IP is created in the target (new address); Basic SKU public IPs are not supported")
    if any(n.get("nsgId") for n in nics):
        mover["infos"].append("The NSG of the NIC is copied to the target resource group")
    if vm.get("encryptionAtHost"):
        mover["warns"].append("Encryption at host: re-enabled by the runbook after the move")
    mover["infos"].append("Extensions, RBAC assignments and boot diagnostics are not moved: the runbook re-applies them")
    mover["infos"].append("The first move between this source/target region pair needs Owner on the subscription (the move collection identity gets Contributor + User Access Administrator)")
    mover["infos"].append("Resource Mover runs the move itself as the collection's managed identity (cannot run as a user): use the move strategy to run every action as the signed-in user")
    mover["infos"].append("Same outbound requirements as Site Recovery (used behind the scenes); the target VNet is reused, not copied")
    return {STRATEGY_ASR: asr, STRATEGY_MOVER: mover}


def strategy_compatibility(same_region, same_subscription, same_join_type, size_available, managed_os_disk, image_known,
                           unmanaged_data_disks=0, move_blockers=(), service_blockers=None):
    """Which strategies can work for a VM -> target pool pair, with the reason when they cannot."""
    def result(problems):
        return {"compatible": not problems, "reason": "; ".join(problems)}

    rereg, move, rebuild = [], [], []
    if not same_join_type:
        rereg.append("the VM identity (join type) differs from the target pool")
        move.append("the moved disks keep the source identity (join type differs)")
    if not same_region:
        rereg.append("the VM would stay in its region, away from the target pool's session hosts")
    if same_region and same_subscription:
        move.append("same region and subscription: nothing to move, re-register instead")
    if not managed_os_disk:
        move.append("the OS disk is not a managed disk")
    if not size_available:
        move.append("no compatible VM size available in the target region")
        rebuild.append("no compatible VM size available in the target region")
    if not image_known:
        rebuild.append("the source image is unknown (VM created from a disk): capture an image first")
    if unmanaged_data_disks:
        problem = f"{unmanaged_data_disks} data disk(s) are unmanaged VHDs: convert them to managed disks first (az vm convert)"
        move.append(problem)
        rebuild.append(problem)
    move.extend(move_blockers)
    out = {STRATEGY_REREGISTER: result(rereg), STRATEGY_MOVE: result(move), STRATEGY_REBUILD: result(rebuild)}
    for st in SERVICE_STRATEGIES:
        problems = []
        if same_region:
            problems.append("source and target are in the same region (region-to-region moves only)")
        if st == STRATEGY_MOVER and not same_subscription:
            problems.append("the target is in another subscription (Resource Mover moves within a subscription only)")
        if not managed_os_disk:
            problems.append("the OS disk is not a managed disk")
        if not same_join_type:
            problems.append("the replicated disks keep the source identity (join type differs)")
        if not size_available:
            problems.append("no compatible VM size available in the target region")
        problems += [p for p in (service_blockers or {}).get(st, []) if p not in problems]
        out[st] = result(problems)
    return out


def choose_strategy(compatibility, source_pool_type):
    """Preferred compatible strategy: re-register, then move for personal desktops (keeps user state), else rebuild."""
    order = [STRATEGY_REREGISTER] + ([STRATEGY_MOVE, STRATEGY_REBUILD] if source_pool_type == "Personal" else [STRATEGY_REBUILD, STRATEGY_MOVE])
    order += list(SERVICE_STRATEGIES)
    return next((st for st in order if st in compatibility and compatibility[st]["compatible"]), None)


def pool_subnets(pools):
    """Subnets used by the session hosts of the discovered pools: the allowed target subnets."""
    out = {}
    for p in pools:
        for h in p.get("sessionHosts") or []:
            sid = h.get("subnetId")
            if not sid or not h.get("vm"):
                continue
            ids = parse_id(sid)
            s = out.setdefault(sid.lower(), {
                "id": sid, "name": sid.rsplit("/", 1)[-1], "vnet": sid.split("/virtualNetworks/")[-1].split("/")[0],
                "subscriptionId": ids["subscriptionId"], "resourceGroup": ids["resourceGroup"],
                "location": norm_location(h["vm"]["location"]), "hostPools": [], "hosts": 0})
            s["hosts"] += 1
            if p["name"] not in s["hostPools"]:
                s["hostPools"].append(p["name"])
    return sorted(out.values(), key=lambda s: (s["location"], s["vnet"].lower(), s["name"].lower()))


# ---------------------------------------------------------------------------- Azure lookups

class Assessor:
    def __init__(self, rest: AzureRest):
        self.rest = rest
        self.skus = Cache()
        self.usages = Cache()
        self.roles = Cache()
        self.subnets = Cache()

    # -- subscriptions & discovery ------------------------------------------------
    def list_subscriptions(self):
        subs = self.rest.list("/subscriptions", API_SUB)
        return sorted(
            (
                {"id": s["subscriptionId"], "name": s.get("displayName"), "state": s.get("state"), "tenantId": s.get("tenantId")}
                for s in subs
            ),
            key=lambda s: (s["name"] or "").lower(),
        )

    def discover(self, subscription_ids):
        errors = []
        self.subnets = Cache()  # pick up network changes (new VNets/subnets) on every discovery

        def pools_in(sub):
            try:
                return self.rest.list(f"/subscriptions/{sub}/providers/Microsoft.DesktopVirtualization/hostPools", API_AVD)
            except AzureError as exc:
                errors.append({"subscriptionId": sub, "error": exc.message})
                return []

        raw_pools = [p for pools in _pmap(pools_in, subscription_ids) for p in pools]

        def describe_pool(hp):
            props = hp.get("properties", {})
            ids = parse_id(hp["id"])
            try:
                session_hosts = self.rest.list(f"{hp['id']}/sessionHosts", API_AVD)
            except AzureError as exc:
                errors.append({"hostPool": hp["name"], "error": exc.message})
                session_hosts = []
            hosts = []
            for sh in session_hosts:
                p = sh.get("properties", {})
                hosts.append({
                    "name": sh["name"].split("/")[-1],
                    "vmId": p.get("resourceId"),
                    "status": p.get("status"),
                    "sessions": p.get("sessions", 0),
                    "allowNewSession": p.get("allowNewSession"),
                    "assignedUser": p.get("assignedUser"),
                    "agentVersion": p.get("agentVersion"),
                    "lastHeartBeat": p.get("lastHeartBeat"),
                    "healthFailures": [
                        h.get("healthCheckName") for h in p.get("sessionHostHealthCheckResults", [])
                        if h.get("healthCheckResult") not in (None, "HealthCheckSucceeded")
                    ],
                })
            return {
                "id": hp["id"],
                "name": hp["name"],
                "subscriptionId": ids["subscriptionId"],
                "resourceGroup": ids["resourceGroup"],
                "metadataLocation": hp.get("location"),
                "hostPoolType": props.get("hostPoolType"),
                "loadBalancerType": props.get("loadBalancerType"),
                "personalDesktopAssignmentType": props.get("personalDesktopAssignmentType"),
                "maxSessionLimit": props.get("maxSessionLimit"),
                "startVMOnConnect": props.get("startVMOnConnect"),
                "validationEnvironment": props.get("validationEnvironment"),
                "preferredAppGroupType": props.get("preferredAppGroupType"),
                "joinType": join_type_from_rdp(props.get("customRdpProperty")),
                "sessionHosts": hosts,
            }

        pools = _pmap(describe_pool, raw_pools)

        # Light VM lookup so each pool knows where its session hosts actually run.
        all_hosts = [h for p in pools for h in p["sessionHosts"] if h["vmId"]]

        def vm_basics(host):
            vm = _safe(self.rest.get_or_none, host["vmId"], API_VM, default={})
            if not vm or "error" in vm:
                host["vm"] = None
                return
            host["vm"] = {
                "name": vm["name"],
                "location": vm.get("location"),
                "size": vm.get("properties", {}).get("hardwareProfile", {}).get("vmSize"),
                "nicIds": [n["id"] for n in vm.get("properties", {}).get("networkProfile", {}).get("networkInterfaces", [])],
            }

        _pmap(vm_basics, all_hosts)

        def host_subnet(host):
            host["subnetId"] = None
            for nic_id in (host.get("vm") or {}).get("nicIds", []):
                nic = _safe(self.rest.get_or_none, nic_id, API_NET, default={}) or {}
                for ipc in nic.get("properties", {}).get("ipConfigurations", []) if "error" not in nic else []:
                    if ipc.get("properties", {}).get("subnet", {}).get("id"):
                        host["subnetId"] = ipc["properties"]["subnet"]["id"]
                        return

        _pmap(host_subnet, [h for h in all_hosts if h.get("vm")])
        for p in pools:
            locations = Counter(norm_location(h["vm"]["location"]) for h in p["sessionHosts"] if h.get("vm"))
            if locations:
                p["sessionHostLocation"], p["locationSource"] = locations.most_common(1)[0][0], "session hosts"
            else:
                p["sessionHostLocation"], p["locationSource"] = norm_location(p["metadataLocation"]), "host pool metadata (no session hosts)"
        pools.sort(key=lambda p: (p["subscriptionId"], p["name"].lower()))
        return {"hostPools": pools, "subnets": pool_subnets(pools), "errors": errors}

    # -- per region lookups ----------------------------------------------------
    def region_skus(self, sub, location):
        def load():
            raw = self.rest.list(
                f"/subscriptions/{sub}/providers/Microsoft.Compute/skus", API_SKU,
                params={"$filter": f"location eq '{norm_location(location)}'"},
            )
            return parse_skus(raw, location)
        return self.skus.get(("skus", sub, norm_location(location)), load)

    def region_usages(self, sub, location):
        def load():
            raw = self.rest.list(f"/subscriptions/{sub}/providers/Microsoft.Compute/locations/{norm_location(location)}/usages", API_USAGE)
            return {
                u["name"]["value"].lower(): {
                    "name": u["name"]["value"], "label": u["name"].get("localizedValue"),
                    "current": u.get("currentValue", 0), "limit": u.get("limit", 0),
                }
                for u in raw
            }
        return self.usages.get(("usages", sub, norm_location(location)), load)

    def role_name(self, role_definition_id):
        def load():
            rd = _safe(self.rest.get, role_definition_id, API_ROLE, default={})
            return rd.get("properties", {}).get("roleName") or role_definition_id.split("/")[-1]
        return self.roles.get(("role", role_definition_id.split("/")[-1]), load)

    def pool_subnet(self, pool):
        """Subnet used by the first reachable session host of a pool (suggested target subnet)."""
        def load():
            known = next((h["subnetId"] for h in pool["sessionHosts"] if h.get("subnetId")), None)
            if known:
                return known
            for h in pool["sessionHosts"]:
                for nic_id in (h.get("vm") or {}).get("nicIds", []):
                    nic = _safe(self.rest.get_or_none, nic_id, API_NET, default={})
                    for ipc in (nic or {}).get("properties", {}).get("ipConfigurations", []):
                        subnet = ipc.get("properties", {}).get("subnet", {}).get("id")
                        if subnet:
                            return subnet
            return None
        return self.subnets.get(("subnet", pool["id"]), load)

    # -- VM assessment ---------------------------------------------------------
    def list_locations(self, sub):
        """Physical Azure regions of a subscription: [{name, displayName, geography}]."""
        def load():
            locs = self.rest.list(f"/subscriptions/{sub}/locations", API_SUB)
            return sorted(({"name": l["name"], "displayName": l.get("displayName") or l["name"],
                            "geography": (l.get("metadata") or {}).get("geographyGroup") or ""}
                           for l in locs if (l.get("metadata") or {}).get("regionType", "Physical") == "Physical"),
                          key=lambda l: (l["geography"], l["displayName"]))
        return self.subnets.get(("locations", sub), load)

    def vnet_subnets(self, sub):
        """Subnets of the subscription's VNets that can host session hosts (no gateway/bastion/firewall/route server or delegated subnet)."""
        special = ("gatewaysubnet", "azurebastionsubnet", "azurefirewallsubnet", "azurefirewallmanagementsubnet", "routeserversubnet")

        def load():
            vnets = _safe(self.rest.list, f"/subscriptions/{sub}/providers/Microsoft.Network/virtualNetworks", API_NET, default=[])
            out = []
            for v in vnets if isinstance(vnets, list) else []:
                for sn in v.get("properties", {}).get("subnets", []):
                    props = sn.get("properties") or {}
                    if sn["name"].lower() in special or props.get("delegations"):
                        continue
                    out.append({"id": sn["id"], "name": sn["name"], "vnet": v["name"], "subscriptionId": sub,
                                "resourceGroup": parse_id(v["id"])["resourceGroup"], "location": norm_location(v.get("location")),
                                "prefix": props.get("addressPrefix") or (props.get("addressPrefixes") or [""])[0], "hostPools": [], "hosts": 0})
            return sorted(out, key=lambda s: (s["location"], s["vnet"].lower(), s["name"].lower()))
        return self.subnets.get(("vnetsubnets", sub), load)

    def region_subnets(self, sub, location):
        """Session-host capable subnets of the subscription's VNets in a region."""
        location = norm_location(location)
        return sorted((s for s in self.vnet_subnets(sub) if s["location"] == location),
                      key=lambda s: ("avd" not in (s["vnet"] + "/" + s["name"]).lower(), s["vnet"].lower(), s["name"].lower()))

    def region_subnet(self, sub, location, preferred_rg=None):
        """A subnet for session hosts in a region (used when the target region differs from the pool's session hosts)."""
        def score(s):
            name = (s["vnet"] + "/" + s["name"]).lower()
            return (s["resourceGroup"].lower() != (preferred_rg or "").lower(), "avd" not in name, name)
        options = sorted(self.region_subnets(sub, location), key=score)
        return options[0]["id"] if options else None

    def find_subnet(self, subnet_id, discovery):
        """An allowed target subnet: one used by the session hosts of a discovered pool or, in a region where no pool
        has session hosts, any session-host capable subnet of that region's VNets."""
        known = discovery.get("subnets") or pool_subnets(discovery["hostPools"])
        s = next((x for x in known if x["id"].lower() == subnet_id.lower()), None)
        if s:
            return s
        sub = parse_id(subnet_id).get("subscriptionId") or ""
        s = next((x for x in self.vnet_subnets(sub) if x["id"].lower() == subnet_id.lower()), None) if sub else None
        if not s:
            raise ValueError("The target subnet must be a subnet used by the discovered host pools, or a subnet of a VNet in a region without host pool subnets")
        if any(x["location"] == s["location"] for x in known):
            raise ValueError(f"{s['location']} already has subnets used by host pools: select one of them")
        return s

    def assess(self, vm_id, source_pool_id, discovery, user_principal_id=None, target_pool_ids=None, target_location=None, target_subnet_id=None):
        pools = {p["id"].lower(): p for p in discovery["hostPools"]}
        source = pools.get(source_pool_id.lower())
        if not source:
            raise ValueError("Source host pool not found in the last discovery")
        session_host = next((h for h in source["sessionHosts"] if (h["vmId"] or "").lower() == vm_id.lower()), None)

        vm = self.rest.get(vm_id, API_VM)
        props = vm.get("properties", {})
        ids = parse_id(vm_id)
        sub, location = ids["subscriptionId"], norm_location(vm["location"])
        instance = _safe(self.rest.get, f"{vm_id}/instanceView", API_VM, default={})
        power = next((s.get("displayStatus") for s in instance.get("statuses", []) if s.get("code", "").startswith("PowerState/")), "Unknown")
        security = props.get("securityProfile", {}) or {}
        trusted_launch = security.get("securityType") == "TrustedLaunch"
        hyperv_gen = instance.get("hyperVGeneration") or ("V2" if trusted_launch else "V1")
        needs_gen2 = hyperv_gen == "V2"
        size = props.get("hardwareProfile", {}).get("vmSize")
        source_sku = self.region_skus(sub, location).get((size or "").lower())

        resources = []
        disks = self._disks(props, resources)
        nics, vnet_ids = self._network(props, resources)
        extensions = [
            {"name": e["name"], "publisher": e.get("properties", {}).get("publisher"), "type": e.get("properties", {}).get("type"),
             "version": e.get("properties", {}).get("typeHandlerVersion"), "state": e.get("properties", {}).get("provisioningState")}
            for e in _safe(self.rest.list, f"{vm_id}/extensions", API_VM, default=[])
        ]
        for e in extensions:
            resources.append({"type": "VM extension", "name": e["name"], "id": f"{vm_id}/extensions/{e['name']}", "details": f"{e['publisher']}/{e['type']} {e['version']} ({e['state']})"})

        schedule_id = f"/subscriptions/{sub}/resourceGroups/{ids['resourceGroup']}/providers/Microsoft.DevTestLab/schedules/shutdown-computevm-{vm['name']}"
        schedule = _safe(self.rest.get_or_none, schedule_id, API_SCHED, default={}) or None
        if schedule and "error" not in schedule:
            sp = schedule.get("properties", {})
            ns = sp.get("notificationSettings") or {}
            schedule = {"id": schedule_id, "time": sp.get("dailyRecurrence", {}).get("time"), "timeZone": sp.get("timeZoneId"), "status": sp.get("status"),
                        "notification": {"status": ns.get("status") or "Disabled", "timeInMinutes": ns.get("timeInMinutes") or 30,
                                         "emailRecipient": ns.get("emailRecipient"), "notificationLocale": ns.get("notificationLocale") or "en",
                                         "hasWebhook": bool(ns.get("webhookUrl"))}}
            resources.append({"type": "Auto-shutdown schedule", "name": f"shutdown-computevm-{vm['name']}", "id": schedule_id, "details": f"{schedule['time']} {schedule['timeZone']} ({schedule['status']})"})
        else:
            schedule = None

        role_assignments = []
        for ra in _safe(self.rest.list, f"{vm_id}/providers/Microsoft.Authorization/roleAssignments", API_ROLE, default=[]):
            rp = ra.get("properties", {})
            if (rp.get("scope") or "").lower() != vm_id.lower():
                continue
            role_assignments.append({"principalId": rp.get("principalId"), "principalType": rp.get("principalType"), "role": self.role_name(rp.get("roleDefinitionId", ""))})

        computer_name = props.get("osProfile", {}).get("computerName") or instance.get("computerName") or (session_host or {}).get("name", "").split(".")[0]
        join_type = join_type_from_extensions(extensions) or source["joinType"]
        entra_device = self._entra_device(computer_name)

        identity = vm.get("identity") or {}
        storage = props.get("storageProfile", {})
        boot = (props.get("diagnosticsProfile") or {}).get("bootDiagnostics") or {}
        extras = self._vm_extras(vm_id, sub, identity.get("principalId"), resources)
        image = storage.get("imageReference", {}) or {}
        vm_info = {
            "id": vm_id, "name": vm["name"], "subscriptionId": sub, "resourceGroup": ids["resourceGroup"], "location": location,
            "size": size, "vcpus": (source_sku or {}).get("vcpus"), "memoryGb": (source_sku or {}).get("memoryGb"),
            "family": (source_sku or {}).get("family"), "powerState": power, "computerName": computer_name,
            "osType": storage.get("osDisk", {}).get("osType"),
            "image": {k: image.get(k) for k in ("publisher", "offer", "sku", "version", "id", "exactVersion") if image.get(k)},
            "plan": vm.get("plan") and {k: vm["plan"].get(k) for k in ("name", "publisher", "product")},
            "securityType": security.get("securityType") or "Standard", "hyperVGeneration": hyperv_gen,
            "encryptionAtHost": bool(security.get("encryptionAtHost")),
            "diskControllerType": storage.get("diskControllerType") or "SCSI",
            "tempDiskMb": (source_sku or {}).get("tempDiskMb", 0),
            "zones": vm.get("zones", []), "licenseType": props.get("licenseType"),
            "identity": identity.get("type"), "principalId": identity.get("principalId"),
            "userAssignedIdentities": sorted((identity.get("userAssignedIdentities") or {}).keys()),
            "joinType": join_type, "tags": vm.get("tags") or {},
            "availabilitySet": (props.get("availabilitySet") or {}).get("id"),
            "proximityPlacementGroup": (props.get("proximityPlacementGroup") or {}).get("id"),
            "hostGroup": (props.get("hostGroup") or {}).get("id") or ((props.get("host") or {}).get("id") or "").split("/hosts/")[0] or None,
            "capacityReservationGroup": ((props.get("capacityReservation") or {}).get("capacityReservationGroup") or {}).get("id"),
            "bootDiagnostics": {"enabled": bool(boot.get("enabled")), "storageUri": boot.get("storageUri")},
            "adminUsername": (props.get("osProfile") or {}).get("adminUsername"),
            "patchMode": ((props.get("osProfile") or {}).get("windowsConfiguration") or {}).get("patchSettings", {}).get("patchMode"),
            "ade": any((e.get("type") or "").lower() == "azurediskencryption" for e in extensions),
            "managedOsDisk": any(d["role"] == "OS disk" and d.get("id") for d in disks),
            "dataDisks": [d for d in disks if d["role"] != "OS disk"],
            "ephemeralOsDisk": bool(storage.get("osDisk", {}).get("diffDiskSettings")),
            "siteRecovery": extras.pop("siteRecovery", None),
        }
        for uami in vm_info["userAssignedIdentities"]:
            resources.append({"type": "User-assigned identity", "name": parse_id(uami)["name"], "id": uami, "details": "Re-attached by the move runbook"})

        result = {
            "vm": vm_info,
            "sourceHostPool": {k: source[k] for k in ("id", "name", "subscriptionId", "resourceGroup", "hostPoolType", "joinType", "startVMOnConnect", "metadataLocation")},
            "sessionHost": session_host and {k: v for k, v in session_host.items() if k != "vm"},
            "disks": disks, "nics": nics, "extensions": extensions, "autoShutdown": schedule,
            "roleAssignments": role_assignments, "entraDevice": entra_device, "resources": resources,
            **extras,
        }
        result["candidates"] = self.candidates(result, discovery, target_pool_ids, target_location, target_subnet_id)
        return result

    def candidates(self, a, discovery, target_pool_ids=None, target_location=None, target_subnet_id=None):
        """Candidate targets of an assessed VM: every other pool (or the selected ones), in the pool's region or in target_location.
        Records the selection in the assessment so that the UI and the runbooks can show it."""
        vm, disks, nics = a["vm"], a["disks"], a["nics"]
        source = a["sourceHostPool"]
        wanted = {p.lower() for p in target_pool_ids or []}
        subnets = {s["id"].lower(): s for s in discovery.get("subnets") or pool_subnets(discovery["hostPools"])}
        subnet = None
        if target_subnet_id:
            subnet = self.find_subnet(target_subnet_id, discovery)
            if target_location and norm_location(target_location) != subnet["location"]:
                raise ValueError(f"Subnet {subnet['vnet']}/{subnet['name']} is in {subnet['location']}, not in {target_location}")
            target_location = subnet["location"]
        location = norm_location(target_location) if target_location else None
        vnet_ids = {c["subnetId"].lower().split("/subnets/")[0] for n in nics for c in n["ipConfigurations"] if c.get("subnetId")}
        trusted_launch = vm["securityType"] == "TrustedLaunch"
        skus = _safe(self.region_skus, vm["subscriptionId"], vm["location"], default={})
        source_sku = None if "error" in skus else skus.get((vm["size"] or "").lower())
        # The current pool is a target only with another region: AVD allows a pool's session hosts in any region (keep the pool, move the VM)
        keep_pool = bool(location) and location != vm["location"]
        pools = [p for p in discovery["hostPools"] if (keep_pool or p["id"].lower() != source["id"].lower()) and (not wanted or p["id"].lower() in wanted)]
        out = _pmap(lambda pool: self._candidate(vm, source, pool, vnet_ids, trusted_launch, vm["hyperVGeneration"] == "V2", source_sku,
                                                 disks, nics, location, subnet, list(subnets.values())), pools)
        order = {STRATEGY_REREGISTER: 0, STRATEGY_REBUILD: 1, STRATEGY_MOVE: 2, STRATEGY_ASR: 3, STRATEGY_MOVER: 4, None: 5}
        out.sort(key=lambda c: (c["strategy"] is None, c["blocking"], order[c["strategy"]], not c["sku"]["status"] == "available", c["hostPool"]["name"]))
        a["targetSelection"] = {"hostPoolIds": sorted(wanted), "location": location, "subnetId": subnet and subnet["id"]}
        return out

    def _vm_extras(self, vm_id, sub, principal_id, resources):
        """Configuration attached to the VM by other resource providers (lost if the VM is recreated). Best effort."""
        dcrs = [{"name": r["name"], "ruleId": r.get("properties", {}).get("dataCollectionRuleId"),
                 "endpointId": r.get("properties", {}).get("dataCollectionEndpointId")}
                for r in _safe(self.rest.list, f"{vm_id}/providers/Microsoft.Insights/dataCollectionRuleAssociations", API_DCR, default=[])]
        for d in dcrs:
            resources.append({"type": "Data collection rule association", "name": d["name"], "id": d["ruleId"] or d["endpointId"] or "", "details": "Azure Monitor"})
        maint = [{"name": m["name"], "configId": m.get("properties", {}).get("maintenanceConfigurationId")}
                 for m in _safe(self.rest.list, f"{vm_id}/providers/Microsoft.Maintenance/configurationAssignments", API_MAINT, default=[])]
        for m in maint:
            resources.append({"type": "Maintenance configuration", "name": m["name"], "id": m["configId"] or "", "details": "Update Manager schedule"})
        backup = None
        query = ("RecoveryServicesResources | where type =~ 'microsoft.recoveryservices/vaults/backupfabrics/protectioncontainers/protecteditems' "
                 f"| where tolower(tostring(properties.sourceResourceId)) == '{vm_id.lower()}' "
                 "| project id, location, policyName=tostring(properties.policyName), state=tostring(properties.protectionState)")
        res = _safe(self.rest.arm, "POST", "/providers/Microsoft.ResourceGraph/resources", API_GRAPH_ARG, None,
                    {"subscriptions": [sub], "query": query}, default={})
        item = next((r for r in (res.get("data") or []) if r.get("state") not in ("ProtectionStopped",)), None) if isinstance(res, dict) else None
        if item:
            parts = item["id"].split("/")
            low = [p.lower() for p in parts]
            backup = {"itemId": item["id"], "vaultId": "/".join(parts[: low.index("vaults") + 2]), "location": item.get("location"),
                      "policyName": item.get("policyName"), "state": item.get("state"),
                      "container": parts[low.index("protectioncontainers") + 1], "item": parts[low.index("protecteditems") + 1]}
            resources.append({"type": "Azure Backup", "name": parse_id(backup["vaultId"])["name"], "id": backup["vaultId"],
                              "details": f"policy {backup['policyName']} ({backup['state']})"})
        grants = []
        if principal_id:
            for ra in _safe(self.rest.list, f"/subscriptions/{sub}/providers/Microsoft.Authorization/roleAssignments", API_ROLE,
                            {"$filter": f"principalId eq '{principal_id}'"}, default=[]):
                rp = ra.get("properties", {})
                grants.append({"scope": rp.get("scope"), "roleDefinitionId": rp.get("roleDefinitionId"), "role": self.role_name(rp.get("roleDefinitionId", ""))})
            for g in grants:
                resources.append({"type": "Role granted to the VM identity", "name": g["role"], "id": g["scope"], "details": "System-assigned identity"})
        return {"dataCollectionRules": dcrs, "maintenanceConfigurations": maint, "backup": backup, "identityGrants": grants,
                "siteRecovery": self._site_recovery(vm_id, sub, resources)}

    def _site_recovery(self, vm_id, sub, resources):
        """Existing Azure Site Recovery replication of the VM (Resource Mover uses ASR too). Best effort."""
        query = ("RecoveryServicesResources | where type =~ 'microsoft.recoveryservices/vaults/replicationfabrics/replicationprotectioncontainers/replicationprotecteditems' "
                 f"| where tolower(tostring(properties.providerSpecificDetails.fabricObjectId)) == '{vm_id.lower()}' "
                 "| project id, state=tostring(properties.protectionStateDescription), health=tostring(properties.replicationHealth)")
        res = _safe(self.rest.arm, "POST", "/providers/Microsoft.ResourceGraph/resources", API_GRAPH_ARG, None,
                    {"subscriptions": [sub], "query": query}, default={})
        item = next(iter(res.get("data") or []), None) if isinstance(res, dict) else None
        if not item:
            return None
        parts = item["id"].split("/")
        vault_id = "/".join(parts[: [p.lower() for p in parts].index("vaults") + 2])
        resources.append({"type": "Site Recovery replication", "name": parse_id(vault_id)["name"], "id": item["id"],
                          "details": f"{item.get('state')} ({item.get('health')})"})
        return {"itemId": item["id"], "vaultId": vault_id, "vault": parse_id(vault_id)["name"], "state": item.get("state"), "health": item.get("health")}

    def _disks(self, props, resources):
        storage = props.get("storageProfile", {})
        refs = [("OS disk", storage.get("osDisk", {}))] + [(f"Data disk (LUN {d.get('lun')})", d) for d in storage.get("dataDisks", [])]
        disks = []
        for role, ref in refs:
            disk_id = (ref.get("managedDisk") or {}).get("id")
            if not disk_id:
                disks.append({"role": role, "name": ref.get("name"), "unmanaged": True})
                continue
            d = _safe(self.rest.get_or_none, disk_id, API_DISK, default={}) or {}
            dp = d.get("properties", {})
            info = {
                "role": role, "id": disk_id, "name": parse_id(disk_id)["name"], "sku": (d.get("sku") or {}).get("name"),
                "sizeGb": dp.get("diskSizeGB"), "location": d.get("location"), "zones": d.get("zones", []),
                "encryption": (dp.get("encryption") or {}).get("type"), "securityType": (dp.get("securityProfile") or {}).get("securityType"),
                "hyperVGeneration": dp.get("hyperVGeneration"), "caching": ref.get("caching"), "deleteOption": ref.get("deleteOption"),
                "diskEncryptionSetId": (dp.get("encryption") or {}).get("diskEncryptionSetId"),
                "ade": bool((dp.get("encryptionSettingsCollection") or {}).get("enabled")),
                "maxShares": dp.get("maxShares") or 1, "tags": d.get("tags") or {},
            }
            disks.append(info)
            resources.append({"type": f"Managed disk - {role}", "name": info["name"], "id": disk_id,
                              "details": f"{info['sku']} {info['sizeGb']} GiB, {info['encryption']}"})
        return disks

    def _network(self, props, resources):
        nics, vnet_ids = [], set()
        for ref in props.get("networkProfile", {}).get("networkInterfaces", []):
            nic = _safe(self.rest.get_or_none, ref["id"], API_NET, default={}) or {}
            np = nic.get("properties", {})
            ip_configs = []
            for ipc in np.get("ipConfigurations", []):
                ip = ipc.get("properties", {})
                subnet_id = (ip.get("subnet") or {}).get("id")
                subnet = self._subnet(subnet_id) if subnet_id else {}
                if subnet_id:
                    vnet_ids.add(subnet_id.lower().split("/subnets/")[0])
                pip = None
                pip_id = (ip.get("publicIPAddress") or {}).get("id")
                if pip_id:
                    p = _safe(self.rest.get_or_none, pip_id, API_NET, default={}) or {}
                    pip = {"id": pip_id, "name": parse_id(pip_id)["name"], "address": p.get("properties", {}).get("ipAddress"),
                           "sku": (p.get("sku") or {}).get("name"), "allocation": p.get("properties", {}).get("publicIPAllocationMethod")}
                    resources.append({"type": "Public IP address", "name": pip["name"], "id": pip_id, "details": f"{pip['address']} ({pip['sku']}, {pip['allocation']})"})
                ip_configs.append({
                    "name": ipc.get("name"), "privateIp": ip.get("privateIPAddress"), "allocation": ip.get("privateIPAllocationMethod"),
                    "primary": ip.get("primary"), "subnetId": subnet_id, "subnet": subnet, "publicIp": pip,
                    "asgIds": [g["id"] for g in ip.get("applicationSecurityGroups") or []],
                    "lbPools": [b["id"] for b in ip.get("loadBalancerBackendAddressPools") or []],
                })
            nsg_id = (np.get("networkSecurityGroup") or {}).get("id")
            info = {
                "id": ref["id"], "name": parse_id(ref["id"])["name"], "location": nic.get("location"),
                "acceleratedNetworking": np.get("enableAcceleratedNetworking"), "nsgId": nsg_id,
                "deleteOption": (ref.get("properties") or {}).get("deleteOption"), "ipConfigurations": ip_configs,
                "primary": (ref.get("properties") or {}).get("primary", True), "ipForwarding": bool(np.get("enableIPForwarding")),
                "dnsServers": (np.get("dnsSettings") or {}).get("dnsServers") or [], "tags": nic.get("tags") or {},
            }
            nics.append(info)
            private_ips = ", ".join(c["privateIp"] or "?" for c in ip_configs)
            subnets = ", ".join(f"{c['subnet'].get('vnet')}/{c['subnet'].get('name')}" for c in ip_configs if c["subnet"])
            resources.append({"type": "Network interface", "name": info["name"], "id": ref["id"], "details": f"{private_ips} in {subnets}"})
            for c in ip_configs:
                resources.append({"type": "Private IP address", "name": c["privateIp"], "id": c["subnetId"], "details": f"{c['allocation']} on {info['name']}/{c['name']}"})
            if nsg_id:
                resources.append({"type": "NSG (NIC)", "name": parse_id(nsg_id)["name"], "id": nsg_id, "details": "Attached to the NIC"})
        seen = set()
        for nic in nics:
            for c in nic["ipConfigurations"]:
                s = c["subnet"]
                if not s or s["id"].lower() in seen:
                    continue
                seen.add(s["id"].lower())
                resources.append({"type": "Subnet", "name": f"{s['vnet']}/{s['name']}", "id": s["id"], "details": s.get("prefix") or ""})
                for kind, key in (("NSG (subnet)", "nsgId"), ("NAT gateway", "natGatewayId"), ("Route table", "routeTableId")):
                    if s.get(key):
                        resources.append({"type": kind, "name": parse_id(s[key])["name"], "id": s[key], "details": f"On subnet {s['name']} (shared)"})
        return nics, vnet_ids

    def _subnet(self, subnet_id):
        def load():
            s = _safe(self.rest.get_or_none, subnet_id, API_NET, default={}) or {}
            sp = s.get("properties", {})
            return {
                "id": subnet_id, "name": parse_id(subnet_id)["name"], "vnet": subnet_id.split("/virtualNetworks/")[-1].split("/")[0],
                "prefix": sp.get("addressPrefix") or ", ".join(sp.get("addressPrefixes", [])),
                "nsgId": (sp.get("networkSecurityGroup") or {}).get("id"), "natGatewayId": (sp.get("natGateway") or {}).get("id"),
                "routeTableId": (sp.get("routeTable") or {}).get("id"),
            }
        return self.subnets.get(("subnetinfo", subnet_id.lower()), load)

    def _entra_device(self, computer_name):
        if not computer_name:
            return None
        try:
            res = self.rest.graph_get("/v1.0/devices", params={"$filter": f"displayName eq '{computer_name}'", "$select": "id,deviceId,displayName,trustType,isManaged,createdDateTime,approximateLastSignInDateTime"})
            return {"lookup": "ok", "devices": res.get("value", [])}
        except Exception as exc:  # Graph consent/permissions are optional
            return {"lookup": "unavailable", "error": str(exc)[:200], "devices": []}

    def _candidate(self, vm, source, pool, vnet_ids, trusted_launch, needs_gen2, source_sku, disks=(), nics=(), location=None,
                   subnet=None, known_subnets=()):
        pool_location = pool["sessionHostLocation"]
        target_location = location or pool_location
        region_override = target_location != pool_location
        target_sub = pool["subscriptionId"]
        same_region = target_location == vm["location"]
        same_sub = target_sub == vm["subscriptionId"]
        same_join = pool["joinType"] == vm["joinType"]
        same_pool = pool["id"].lower() == (source.get("id") or "").lower()
        checks = []

        def check(level, message, scope=None):
            # scope: strategies the check applies to (None = all)
            checks.append({"level": level, "message": message, "strategies": list(scope) if scope else None})

        skus = _safe(self.region_skus, target_sub, target_location)
        sku_error = "error" in skus
        if sku_error:
            skus = {}
        availability = sku_availability(skus, vm["size"], trusted_launch, needs_gen2)
        alternatives = []
        if availability["status"] == "available":
            chosen = availability["sku"]
        else:
            # Prefer an alternative the move can use as is (disk controller, data disk count, ...), even if it ranks lower
            ranked = alternative_sizes(skus, source_sku, trusted_launch, needs_gen2, limit=None)
            usable = next((x for x in ranked if not move_constraints(vm, disks, nics, x, same_region)["blocks"]), None)
            alternatives = ranked[:5] + ([usable] if usable and usable not in ranked[:5] else [])
            chosen = usable or (ranked[0] if ranked else None)
        constraints = move_constraints(vm, disks, nics, chosen, same_region)
        services = service_constraints(vm, disks, nics, chosen, same_region, same_sub)
        zone = ""
        if vm.get("zones") and chosen:
            usable = [z for z in chosen["zones"] if z not in chosen["zoneRestricted"]]
            zone = vm["zones"][0] if vm["zones"][0] in usable else (usable[0] if usable else "")

        image = vm.get("image") or {}
        data_disks = vm.get("dataDisks") or []
        compatibility = strategy_compatibility(
            same_region, same_sub, same_join, size_available=bool(chosen) or sku_error,
            managed_os_disk=vm.get("managedOsDisk", True), image_known=bool(image.get("id") or image.get("publisher")),
            unmanaged_data_disks=sum(1 for d in data_disks if not d.get("id")),
            move_blockers=constraints["blocks"] if not (same_region and same_sub) else (),
            service_blockers={st: v["blocks"] for st, v in services.items()},
        )
        strategy = choose_strategy(compatibility, source["hostPoolType"])
        capacity_relevant = any(compatibility[st]["compatible"] for st in CAPACITY_STRATEGIES)
        needs_capacity = strategy in CAPACITY_STRATEGIES

        check("ok" if same_region else "info", f"Region: {vm['location']} -> {target_location}"
              + (" (selected region)" if region_override else "" if pool["locationSource"] == "session hosts" else f" (from {pool['locationSource']})"))
        if region_override:
            check("warn", f"The selected region {target_location} differs from the region of the pool's session hosts ({pool_location}): "
                          "users of the pool may connect to hosts in two regions (latency, FSLogix storage)")
        if same_pool:
            check("info", "Keeps the current host pool: the VM moves to the selected region and is re-registered to the same pool "
                          "(new registration token; user assignment exported and re-applied)")
        check("ok" if same_join else "warn", f"Identity: VM is {vm['joinType']}, target pool expects {pool['joinType']}" + ("" if same_join else " - rejoin required, VM must be rebuilt"))
        if pool["hostPoolType"] != source["hostPoolType"]:
            check("warn", f"Host pool type changes: {source['hostPoolType']} -> {pool['hostPoolType']} (user assignment / profile model differs)")
        else:
            check("ok", f"Host pool type: {pool['hostPoolType']}")
        if not same_sub:
            check("info", "Target host pool is in another subscription")
        if pool["validationEnvironment"]:
            check("info", "Target is a validation host pool")
        if not pool["sessionHosts"]:
            check("info", "Target host pool has no session hosts yet: region and subnet are estimates")
        if data_disks:
            total = sum(d.get("sizeGb") or 0 for d in data_disks)
            check("info", f"Data disks: {len(data_disks)} ({total} GiB) - stay attached when re-registering; "
                          "snapshotted, copied and re-attached (same LUN/caching) by the move and rebuild runbooks")

        if subnet:
            target_subnet = subnet["id"]
        elif region_override:
            # Prefer a subnet already used by session hosts of a pool in that region (same subscription), then any VNet of the region
            used = sorted((s for s in known_subnets if s["location"] == target_location and s["subscriptionId"] == target_sub),
                          key=lambda s: (s["resourceGroup"].lower() != pool["resourceGroup"].lower(), -s["hosts"]))
            target_subnet = used[0]["id"] if used else self.region_subnet(target_sub, target_location, pool["resourceGroup"])
        else:
            target_subnet = self.pool_subnet(pool)
        if subnet and subnet["subscriptionId"] != target_sub:
            check("warn", f"Selected subnet {subnet['vnet']}/{subnet['name']} is in another subscription than the target pool: "
                          "the NIC must be in the subnet's subscription")
        elif subnet:
            check("ok", f"Target subnet (selected): {subnet['vnet']}/{subnet['name']} - used by {', '.join(subnet['hostPools'])}" if subnet["hostPools"]
                  else f"Target subnet (selected): {subnet['vnet']}/{subnet['name']} - no host pool uses it yet: validate DNS, domain/Entra "
                       "connectivity, outbound access and NSG rules")
        if region_override and not subnet:
            check("ok" if target_subnet else "warn", f"Target subnet in {target_location}: "
                  + (target_subnet.split("/virtualNetworks/")[-1] if target_subnet else "no VNet found - set TGT_SUBNET_ID"))
        if target_subnet and strategy == STRATEGY_REREGISTER:
            target_vnet = target_subnet.lower().split("/subnets/")[0]
            if target_vnet not in vnet_ids:
                check("warn", f"VM stays in its VNet; target session hosts use {target_subnet.split('/virtualNetworks/')[-1]}. Check DNS/peering/routing (or rebuild).",
                      [STRATEGY_REREGISTER])

        if sku_error:
            check("warn", "Could not read VM sizes for the target region", CAPACITY_STRATEGIES)
        elif capacity_relevant or not chosen:
            level = "ok" if availability["status"] == "available" else ("warn" if alternatives else ("block" if not strategy else "info"))
            check(level, f"Size {vm['size']} in {target_location}: {availability['detail']}"
                  + (f"; alternatives: {', '.join(a['name'] for a in alternatives)}" if alternatives else ""), CAPACITY_STRATEGIES)

        usages = _safe(self.region_usages, target_sub, target_location)
        if "error" in usages:
            usages = {}
            check("warn", "Could not read compute quota for the target region", CAPACITY_STRATEGIES)
        family = (chosen or source_sku or {}).get("family")
        quota = quota_check(usages, family, (vm["vcpus"] or 0) if capacity_relevant else 0)
        alt_quota = [{"size": a["name"], "family": a["family"], **quota_check(usages, a["family"], a["vcpus"])} for a in alternatives]
        if capacity_relevant:
            fam = quota.get("family")
            if fam:
                level = "ok" if quota["ok"] else ("block" if needs_capacity else "warn")
                check(level, f"Quota {fam['label'] or fam['name']}: {fam['current']}/{fam['limit']} used, {fam['free']} free, {quota['neededVcpus']} needed (rebuild/move)", CAPACITY_STRATEGIES)
            elif usages:
                check("warn", f"No quota information for family {family}", CAPACITY_STRATEGIES)

        if strategy == STRATEGY_MOVE or compatibility[STRATEGY_MOVE]["compatible"] or constraints["blocks"] and not (same_region and same_sub):
            for level, key in (("warn", "blocks"), ("warn", "warns"), ("info", "infos")):
                for message in constraints[key]:
                    check(level, f"Move: {message}", [STRATEGY_MOVE])
        for st in SERVICE_STRATEGIES:
            label = SERVICE_LABEL[st]
            if compatibility[st]["compatible"]:
                check("ok", f"{label}: migration possible", [st])
                for level, key in (("warn", "warns"), ("info", "infos")):
                    for message in services[st][key]:
                        check(level, f"{label}: {message}", [st])
            else:
                check("info", f"{label}: not possible - {compatibility[st]['reason']}", [st])
        if compatibility[STRATEGY_REBUILD]["compatible"] and vm.get("joinType") == "Entra ID":
            check("info", "Rebuild: use a new computer name - Entra join fails (0x801c0083) if a device with the same name exists", [STRATEGY_REBUILD])
        if not strategy:
            check("block", "No compatible migration strategy for this target")

        strategies = {
            st: {**c, "blocking": c["compatible"] and st in CAPACITY_STRATEGIES and not quota["ok"]}
            for st, c in compatibility.items()
        }
        blocking = strategy is None or any(c["level"] == "block" for c in checks)
        return {
            "hostPool": {k: pool[k] for k in ("id", "name", "subscriptionId", "resourceGroup", "hostPoolType", "joinType",
                                              "startVMOnConnect", "metadataLocation", "sessionHostLocation", "locationSource",
                                              "personalDesktopAssignmentType", "validationEnvironment")},
            "targetLocation": target_location, "poolLocation": pool_location, "regionOverride": region_override,
            "targetSubnetId": target_subnet, "sameRegion": same_region, "samePool": same_pool,
            "services": {st: {"possible": compatibility[st]["compatible"], "reason": compatibility[st]["reason"], **services[st]}
                         for st in SERVICE_STRATEGIES},
            "strategy": strategy, "strategies": strategies,
            "sku": {k: v for k, v in availability.items() if k != "sku"} | {"size": vm["size"]},
            "suggestedSize": (chosen or {}).get("name"), "suggestedZone": zone, "alternatives": alt_quota, "quota": quota,
            "targetSku": chosen and {k: chosen[k] for k in ("name", "tempDiskMb", "acceleratedNetworking", "diskControllers", "maxDataDisks")},
            "checks": checks, "blocking": blocking,
        }
