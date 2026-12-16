import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import readme_gen  # noqa: E402
from assessment import (STRATEGY_ASR, STRATEGY_MOVE, STRATEGY_MOVER, STRATEGY_REBUILD, STRATEGY_REREGISTER,  # noqa: E402
                        alternative_sizes, choose_strategy, move_constraints, parse_skus, quota_check, service_constraints,
                        sku_availability, strategy_compatibility)


def sku(name, family, vcpus, mem, restrictions=None, tl_disabled=False, gens="V1,V2"):
    caps = [{"name": "vCPUs", "value": str(vcpus)}, {"name": "MemoryGB", "value": str(mem)}, {"name": "PremiumIO", "value": "True"},
            {"name": "HyperVGenerations", "value": gens}, {"name": "TrustedLaunchDisabled", "value": str(tl_disabled)}]
    return {"resourceType": "virtualMachines", "name": name, "family": family, "capabilities": caps,
            "restrictions": restrictions or [], "locationInfo": [{"zones": ["1", "2", "3"]}]}


RAW = [
    sku("Standard_D4s_v5", "standardDSv5Family", 4, 16,
        restrictions=[{"type": "Location", "values": ["westeurope"], "reasonCode": "NotAvailableForSubscription"}]),
    sku("Standard_D4s_v6", "standardDSv6Family", 4, 16),
    sku("Standard_D4as_v5", "standardDASv5Family", 4, 16),
    sku("Standard_E4s_v5", "standardESv5Family", 4, 32),
    sku("Standard_D8s_v5", "standardDSv5Family", 8, 32),
    sku("Standard_DC4s_v2", "standardDCSv2Family", 4, 16, tl_disabled=True),
    {"resourceType": "disks", "name": "Premium_LRS"},
]


def test_sku_availability_statuses():
    skus = parse_skus(RAW, "West Europe")
    assert sku_availability(skus, "Standard_D4s_v5", True, True)["status"] == "restricted"
    assert sku_availability(skus, "Standard_D4s_v6", True, True)["status"] == "available"
    assert sku_availability(skus, "Standard_D2s_v3", False, False)["status"] == "not-offered"
    assert sku_availability(skus, "Standard_DC4s_v2", True, True)["status"] == "incompatible"
    # A restriction for another region must be ignored.
    assert sku_availability(parse_skus(RAW, "swedencentral"), "Standard_D4s_v5", True, True)["status"] == "available"


def test_alternatives_prefer_same_series_and_skip_unusable():
    skus = parse_skus(RAW, "westeurope")
    names = [s["name"] for s in alternative_sizes(skus, skus["standard_d4s_v5"], True, True)]
    assert names[:2] == ["Standard_D4s_v6", "Standard_D4as_v5"]
    assert "Standard_D8s_v5" not in names and "Standard_DC4s_v2" not in names


def test_quota_check():
    usages = {"standarddsv6family": {"name": "standardDSv6Family", "current": 10, "limit": 12},
              "cores": {"name": "cores", "current": 10, "limit": 100}}
    assert quota_check(usages, "standardDSv6Family", 2)["ok"]
    assert not quota_check(usages, "standardDSv6Family", 4)["ok"]
    assert not quota_check(usages, "unknownFamily", 4)["ok"]
    assert quota_check(usages, "unknownFamily", 0)["ok"]


def compatible(**kw):
    args = dict(same_region=True, same_subscription=True, same_join_type=True, size_available=True, managed_os_disk=True, image_known=True)
    args.update(kw)
    return {k for k, v in strategy_compatibility(**args).items() if v["compatible"]}


def test_strategy_compatibility():
    assert compatible() == {STRATEGY_REREGISTER, STRATEGY_REBUILD}
    assert compatible(same_region=False) == {STRATEGY_REBUILD, STRATEGY_MOVE, STRATEGY_ASR, STRATEGY_MOVER}
    assert compatible(same_subscription=False) == {STRATEGY_REREGISTER, STRATEGY_REBUILD, STRATEGY_MOVE}
    assert compatible(same_region=False, same_subscription=False) == {STRATEGY_REBUILD, STRATEGY_MOVE, STRATEGY_ASR}
    assert compatible(same_region=False, same_join_type=False) == {STRATEGY_REBUILD}
    assert compatible(same_region=False, size_available=False) == set()
    assert compatible(same_region=False, image_known=False, managed_os_disk=False) == set()
    assert compatible(same_region=False, image_known=False) == {STRATEGY_MOVE, STRATEGY_ASR, STRATEGY_MOVER}
    blockers = {STRATEGY_MOVER: ["the VM uses an availability set"]}
    assert compatible(same_region=False, service_blockers=blockers) == {STRATEGY_REBUILD, STRATEGY_MOVE, STRATEGY_ASR}


def test_service_constraints():
    os_disk = {"role": "OS disk", "id": "d0", "sku": "Premium_LRS", "sizeGb": 128}
    vm = {"securityType": "TrustedLaunch", "osType": "Windows", "powerState": "VM running"}
    svc = service_constraints(vm, [os_disk], [], None, False, True)
    assert not svc[STRATEGY_ASR]["blocks"] and not svc[STRATEGY_MOVER]["blocks"]
    # Already replicated by Site Recovery: both services need the replication disabled first
    svc = service_constraints({**vm, "siteRecovery": {"vault": "rsv", "state": "Protected"}}, [os_disk], [], None, False, True)
    assert svc[STRATEGY_ASR]["blocks"] and svc[STRATEGY_MOVER]["blocks"]
    # Large OS disk / Linux Trusted Launch / encryption: only Resource Mover is blocked
    big = {**os_disk, "sizeGb": 3000}
    assert not service_constraints(vm, [big], [], None, False, True)[STRATEGY_ASR]["blocks"]
    assert service_constraints(vm, [big], [], None, False, True)[STRATEGY_MOVER]["blocks"]
    assert service_constraints({**vm, "osType": "Linux"}, [os_disk], [], None, False, True)[STRATEGY_MOVER]["blocks"]
    cmk = {**os_disk, "diskEncryptionSetId": "des"}
    svc = service_constraints(vm, [cmk], [], None, False, True)
    assert not svc[STRATEGY_ASR]["blocks"] and svc[STRATEGY_MOVER]["blocks"]
    # Confidential VM: neither
    svc = service_constraints({**vm, "securityType": "ConfidentialVM"}, [os_disk], [], None, False, True)
    assert svc[STRATEGY_ASR]["blocks"] and svc[STRATEGY_MOVER]["blocks"]


def test_choose_strategy_prefers_compatible():
    both = strategy_compatibility(False, True, True, True, True, True)
    assert choose_strategy(both, "Pooled") == STRATEGY_REBUILD
    assert choose_strategy(both, "Personal") == STRATEGY_MOVE
    assert choose_strategy(strategy_compatibility(True, True, True, True, True, True), "Personal") == STRATEGY_REREGISTER
    assert choose_strategy(strategy_compatibility(False, True, True, False, True, True), "Pooled") is None


def _assessment():
    sub = "00000000-0000-0000-0000-000000000001"
    vm_id = f"/subscriptions/{sub}/resourceGroups/rg-src/providers/Microsoft.Compute/virtualMachines/vm1"
    disk_id = f"/subscriptions/{sub}/resourceGroups/rg-src/providers/Microsoft.Compute/disks/vm1-os"
    nic_id = f"/subscriptions/{sub}/resourceGroups/rg-src/providers/Microsoft.Network/networkInterfaces/vm1-nic"
    pool = lambda name, rg: {"id": f"/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.DesktopVirtualization/hostPools/{name}",
                             "name": name, "subscriptionId": sub, "resourceGroup": rg, "hostPoolType": "Pooled", "joinType": "Entra ID",
                             "startVMOnConnect": True, "metadataLocation": "swedencentral"}
    target = {**pool("hp-we", "rg-we"), "sessionHostLocation": "westeurope", "locationSource": "session hosts"}
    return {
        "vm": {"id": vm_id, "name": "vm1", "subscriptionId": sub, "resourceGroup": "rg-src", "location": "swedencentral",
               "size": "Standard_D4s_v5", "vcpus": 4, "memoryGb": 16, "powerState": "VM running", "computerName": "avd0",
               "image": {"publisher": "MicrosoftWindowsDesktop", "offer": "office-365", "sku": "win11-24h2-avd-m365"},
               "securityType": "TrustedLaunch", "hyperVGeneration": "V2", "zones": [], "licenseType": "Windows_Client",
               "identity": "SystemAssigned", "joinType": "Entra ID"},
        "sourceHostPool": pool("hp-swc", "rg-swc"),
        "sessionHost": {"name": "avd0", "status": "Available", "sessions": 0, "allowNewSession": True},
        "disks": [{"role": "OS disk", "id": disk_id, "name": "vm1-os", "sku": "Premium_LRS"}],
        "nics": [{"id": nic_id, "name": "vm1-nic", "ipConfigurations": [{"publicIp": None}]}],
        "extensions": [], "autoShutdown": {"id": vm_id + "-sched", "time": "1900", "timeZone": "UTC"},
        "roleAssignments": [{"principalId": "p1", "principalType": "User", "role": "Virtual Machine User Login"}],
        "entraDevice": {"lookup": "ok", "devices": []},
        "resources": [{"type": "Managed disk - OS disk", "name": "vm1-os", "id": disk_id, "details": "Premium_LRS 128 GiB"}],
        "candidates": [{
            "hostPool": target, "targetLocation": "westeurope", "targetSubnetId": "/subscriptions/x/subnets/snet", "sameRegion": False,
            "strategy": STRATEGY_REBUILD,
            "strategies": {k: {"compatible": True, "reason": "", "blocking": False} for k in (STRATEGY_REBUILD, STRATEGY_MOVE, STRATEGY_REREGISTER)},
            "sku": {"status": "restricted", "detail": "Restricted", "size": "Standard_D4s_v5"},
            "suggestedSize": "Standard_D4s_v6", "alternatives": [{"size": "Standard_D4s_v6", "family": {"name": "f", "free": 8}, "ok": True}],
            "quota": {"neededVcpus": 4, "family": {"name": "standardDSv6Family", "label": "DSv6", "current": 4, "limit": 12, "free": 8}},
            "checks": [{"level": "warn", "message": "Size restricted"}], "blocking": False,
        }],
    }


def test_readme_contains_strategy_commands():
    a = _assessment()
    for strategy, expected in ((STRATEGY_REBUILD, "az vm create"), (STRATEGY_MOVE, "--copy-start true"), (STRATEGY_REREGISTER, "RDAgentBootLoader")):
        md = readme_gen.generate([{"assessment": a, "candidate": a["candidates"][0], "strategy": strategy}], {"upn": "me@contoso.com"})
        assert expected in md
        assert 'TGT_HP_NAME="hp-we"' in md and "me@contoso.com" in md
        assert md.count("```") % 2 == 0


def test_data_disks_are_carried_over():
    a = _assessment()
    data_id = a["disks"][0]["id"].replace("vm1-os", "vm1-data")
    a["disks"].append({"role": "Data disk (LUN 2)", "id": data_id, "name": "vm1-data", "sku": "StandardSSD_LRS", "caching": "ReadOnly"})
    item = lambda st: [{"assessment": a, "candidate": a["candidates"][0], "strategy": st}]
    rebuild = readme_gen.generate(item(STRATEGY_REBUILD), {})
    attach = '--name "vm1-data-$NEW_VM_NAME" --lun 2 --caching ReadOnly'
    assert attach in rebuild and "--copy-start true" in rebuild
    assert rebuild.index(attach) < rebuild.index("Decommission")
    assert '"allowNewSession":false' in rebuild.split("Step 5")[0]
    assert "--lun 2 --caching ReadOnly" in readme_gen.generate(item(STRATEGY_MOVE), {})

    compat = strategy_compatibility(False, True, True, True, True, True, unmanaged_data_disks=1)
    assert not compat[STRATEGY_REBUILD]["compatible"] and not compat[STRATEGY_MOVE]["compatible"]
    assert compat[STRATEGY_REREGISTER]["reason"] == "the VM would stay in its region, away from the target pool's session hosts"


def _full_move_assessment():
    """A VM using every feature the move has to carry over."""
    a = _assessment()
    vm = a["vm"]
    sub = vm["subscriptionId"]
    rg = f"/subscriptions/{sub}/resourceGroups/rg-src/providers"
    vm.update({"zones": ["2"], "plan": {"name": "p", "publisher": "pub", "product": "prod"}, "encryptionAtHost": True,
               "diskControllerType": "SCSI", "tempDiskMb": 153600, "tags": {"env": "prod", "owner": "it ops"}, "adminUsername": "avdadmin",
               "userAssignedIdentities": [f"{rg}/Microsoft.ManagedIdentity/userAssignedIdentities/uami1"],
               "proximityPlacementGroup": f"{rg}/Microsoft.Compute/proximityPlacementGroups/ppg1",
               "bootDiagnostics": {"enabled": True}, "patchMode": "AutomaticByPlatform"})
    a["disks"][0]["diskEncryptionSetId"] = f"{rg}/Microsoft.Compute/diskEncryptionSets/des1"
    a["disks"].append({"role": "Data disk (LUN 2)", "id": a["disks"][0]["id"].replace("vm1-os", "vm1-data"), "name": "vm1-data",
                       "sku": "StandardSSD_ZRS", "caching": "ReadOnly"})
    nsg = f"{rg}/Microsoft.Network/networkSecurityGroups/nsg1"
    a["nics"] = [
        {"id": "n2", "name": "vm1-nic2", "primary": False, "ipConfigurations": [{"publicIp": None}]},
        {"id": "n1", "name": "vm1-nic", "primary": True, "nsgId": nsg, "acceleratedNetworking": True, "ipForwarding": True,
         "dnsServers": ["10.0.0.4"], "tags": {"a": "b"},
         "ipConfigurations": [{"publicIp": {"id": f"{rg}/Microsoft.Network/publicIPAddresses/pip1", "address": "1.2.3.4"},
                               "asgIds": [f"{rg}/Microsoft.Network/applicationSecurityGroups/asg1"]}, {"name": "ipconfig2", "publicIp": None}]},
    ]
    a["extensions"] = [{"name": "AADLoginForWindows", "type": "AADLoginForWindows"}, {"name": "AzureMonitorWindowsAgent", "type": "AzureMonitorWindowsAgent"},
                       {"name": "MDE.Windows", "type": "MDE.Windows"}]
    a["dataCollectionRules"] = [{"name": "dcra1", "ruleId": f"{rg}/Microsoft.Insights/dataCollectionRules/dcr1", "endpointId": None}]
    a["maintenanceConfigurations"] = [{"name": "mc1", "configId": f"{rg}/Microsoft.Maintenance/maintenanceConfigurations/patch"}]
    a["backup"] = {"vaultId": f"{rg}/Microsoft.RecoveryServices/vaults/rsv1", "location": "swedencentral", "policyName": "DefaultPolicy",
                   "container": "iaasvmcontainerv2;rg-src;vm1", "item": "vm;iaasvmcontainerv2;rg-src;vm1"}
    a["identityGrants"] = [{"scope": f"/subscriptions/{sub}", "roleDefinitionId": "/x/roleDefinitions/acdd72a7", "role": "Reader"}]
    a["entraDevice"] = {"lookup": "ok", "devices": [{"displayName": "avd0", "trustType": "AzureAd", "isManaged": True}]}
    a["candidates"][0].update({"suggestedZone": "2", "targetSku": {"name": "Standard_D4s_v6", "tempDiskMb": 0, "acceleratedNetworking": True}})
    return a


def _bash_s(script):
    import executor
    # through stdin: Windows command-line quoting would mangle the quotes and backslashes of a -c argument
    return subprocess.run([executor.bash_path(), "-s"], input=script, capture_output=True, text=True, encoding="utf-8")


def _bash_n(script):
    import executor
    r = subprocess.run([executor.bash_path(), "-n"], input=script, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr + script


def test_move_runbook_carries_the_vm_configuration_and_is_valid_bash():
    a = _full_move_assessment()
    item = {"assessment": a, "candidate": a["candidates"][0], "strategy": STRATEGY_MOVE}
    md = readme_gen.generate([item], {})
    for expected in ('TGT_ZONE="2"', 'TGT_DES_ID="<disk-encryption-set-id-in-target-region>"', 'TGT_PPG_ID=""', 'TGT_BACKUP_VAULT_ID=""',
                     "az vm image terms accept", "az deployment group validate", "--copy-start true",
                     '--disk-encryption-set "$TGT_DES_ID"', "networkSecurityGroups/nsg1-$TGT_LOCATION", '--public-ip-address "pip-$NEW_VM_NAME"',
                     '--nics "nic-$NEW_VM_NAME" "nic-$NEW_VM_NAME-1"', "ip-config create", "--plan-name \"p\"".replace("\\", ""),
                     "--encryption-at-host true", "'[system]'", "uami1", "'owner=it ops'", "localAdminUsername=avdadmin", "MovePagefile=true",
                     "AzureMonitorWindowsAgent", "dataCollectionRuleAssociations/dcra1", "configurationAssignments/mc1",
                     "az backup protection enable-for-vm", "az backup protection disable", "--assignee-object-id \"$NEW_PRINCIPAL\"".replace("\\", ""),
                     "0000000a-0000-0000-c000-000000000000", "Clean up the migration snapshots"):
        assert expected in md, expected
    assert "MDE.Windows --" not in md and "'AADLoginForWindows'" not in md.split("Re-apply the VM configuration")[1].split("###")[0]
    zrs = next(line for line in md.splitlines() if "az disk create" in line and "vm1-data" in line)
    assert "--zone" not in zrs

    p = readme_gen.plan(item)
    assert readme_gen.WARNING in md
    last = p["steps"][-1]
    assert (last["title"], last["kind"], last["script"]) == (readme_gen.REMOVAL_TITLE, "manual", "")
    assert not any(s["title"].startswith(("Decommission", "Clean up")) for s in p["steps"])
    for sub in ("#### A. Decommission the source VM", "#### B. Clean up the migration snapshots", 'az vm delete --ids "$VM_ID" --yes', "Stop backup"):
        assert sub in last["description"], sub
    assert "az vm start" in p["rollbackScript"] and "```" not in p["rollback"]
    for st in p["steps"]:
        _bash_n(st["script"])
    _bash_n(p["rollbackScript"])
    assert {"TGT_ZONE", "TGT_DES_ID", "TGT_BACKUP_VAULT_ID"} <= {v["name"] for v in p["variables"] if v["editable"]}


def test_move_in_the_same_region_uses_the_source_snapshots_and_resources():
    a = _full_move_assessment()
    c = a["candidates"][0]
    c["targetLocation"] = "swedencentral"
    md = readme_gen.generate([{"assessment": a, "candidate": c, "strategy": STRATEGY_MOVE}], {})
    assert "--copy-start" not in md and "Copy the snapshots" not in md
    assert '--source "/subscriptions/$SRC_SUB/resourceGroups/$VM_RG/providers/Microsoft.Compute/snapshots/snap-$VM_NAME-os"' in md
    assert "diskEncryptionSets/des1\"" in md.replace('des1"', 'des1\"') and "proximityPlacementGroups/ppg1" in md
    assert "rsv1" in md.split("TGT_BACKUP_POLICY")[0]
    p = readme_gen.plan({"assessment": a, "candidate": c, "strategy": STRATEGY_MOVE})
    for st in p["steps"]:
        _bash_n(st["script"])


def test_move_constraints():
    vm = {"securityType": "TrustedLaunch", "tempDiskMb": 100, "encryptionAtHost": True}
    disks = [{"role": "OS disk", "id": "d", "sku": "PremiumV2_LRS"}, {"role": "Data disk (LUN 0)", "id": "e", "sku": "Premium_LRS", "maxShares": 2}, {"role": "Data disk (LUN 1)", "id": "f"}]
    nics = [{"acceleratedNetworking": True, "ipConfigurations": [{"publicIp": {"id": "p"}, "allocation": "Static"}]}]
    sku_ = {"name": "S", "maxDataDisks": 1, "premiumIo": False, "diskControllers": ["NVMe"], "encryptionAtHost": False,
            "acceleratedNetworking": False, "tempDiskMb": 0}
    r = move_constraints(vm, disks, nics, sku_, same_region=False)
    assert len(r["blocks"]) == 6 and len(r["warns"]) == 4
    assert len(move_constraints(vm, disks, nics, sku_, same_region=True)["blocks"]) == 5
    assert move_constraints({**vm, "securityType": "ConfidentialVM"}, [], [], None, True)["blocks"]
    compat = strategy_compatibility(False, False, True, True, True, True, move_blockers=["Shared disks"])
    assert not compat[STRATEGY_MOVE]["compatible"] and "Shared disks" in compat[STRATEGY_MOVE]["reason"]


def test_service_runbooks_are_valid_bash():
    a = _full_move_assessment()
    a["nics"][1]["ipConfigurations"][0].update(name="ipconfig1", primary=True, subnetId="/subscriptions/s/resourceGroups/rg-src/providers/Microsoft.Network/virtualNetworks/vnet-swc/subnets/snet")
    c = a["candidates"][0]
    for strategy, expected in ((STRATEGY_ASR, ("replicationProtectedItems/$VM_NAME", "/unplannedFailover", "/failoverCommit", "recoveryAzureVMName",
                                               "az vm identity assign", "securityProfile.encryptionAtHost=true", 'VAULT_NAME="rsv-avd-migration-westeurope"')),
                               (STRATEGY_MOVER, ("Microsoft.Migrate/moveCollections/$MC_NAME", "drive CommitPending", "resolveDependencies",
                                                 "vnet-swc", 'MC_LOCATION="swedencentral"', "act discard"))):
        item = {"assessment": a, "candidate": c, "strategy": strategy}
        md = readme_gen.generate([item], {})
        for e in expected:
            assert e in md, (strategy, e)
        p = readme_gen.plan(item)
        titles = [s["title"] for s in p["steps"]]
        assert titles.index("Drain the session host and sign users out") < next(i for i, t in enumerate(titles) if t.startswith(("Fail over", "Initiate")))
        assert [s["kind"] for s in p["steps"] if s["title"].startswith("Commit")] == ["confirm"]
        assert {"TGT_SUBNET_ID", "TGT_SIZE", "NEW_VM_NAME"} <= {v["name"] for v in p["variables"] if v["editable"]}
        for st in p["steps"]:
            _bash_n(st["script"])
        _bash_n(p["rollbackScript"])


def test_mover_drive_reopens_cache_and_retries_failed_prepare(tmp_path):
    state = tmp_path / "state"
    state.write_text("PrepareFailed")
    stubs = f"""
arm() {{ case "$1 $2" in
  "GET "*moveResources/vm*) echo "{{\\"properties\\":{{\\"moveStatus\\":{{\\"moveState\\":\\"$(cat {state.as_posix()})\\"}}}}}}";;
  "POST "*/prepare*) echo MovePending > {state.as_posix()};;
esac; }}
mover_caches() {{ echo reopened >> {tmp_path.as_posix()}/calls; }}
sleep() {{ :; }}
"""
    script = "\n".join(["set -eo pipefail", "MOVER_API=x"] + readme_gen._mover_lines()) + stubs + "drive MovePending vm\n"
    r = _bash_s(script)
    assert r.returncode == 0, r.stderr
    assert "Retrying the failed action (1/2)" in r.stdout
    assert (tmp_path / "calls").read_text() == "reopened\n"
    assert state.read_text().strip() == "MovePending"


def test_mover_drive_commits_mapped_vnet_before_initiate_move(tmp_path):
    (tmp_path / "vnet").write_text("CommitPending")
    (tmp_path / "nic").write_text("MovePending")
    stubs = f"""
d={tmp_path.as_posix()}
arm() {{ case "$1 $2" in
  "GET "*moveResources\\?*) echo "{{\\"value\\":[{{\\"name\\":\\"vnet\\",\\"properties\\":{{\\"existingTargetId\\":\\"/t\\",\\"moveStatus\\":{{\\"moveState\\":\\"$(cat $d/vnet)\\"}}}}}},{{\\"name\\":\\"nic\\",\\"properties\\":{{\\"existingTargetId\\":null,\\"moveStatus\\":{{\\"moveState\\":\\"$(cat $d/nic)\\"}}}}}}]}}";;
  "GET "*moveResources/*) r=${{2##*/moveResources/}}; r=${{r%%\\?*}}; echo "{{\\"properties\\":{{\\"moveStatus\\":{{\\"moveState\\":\\"$(cat $d/$r)\\"}}}}}}";;
  "POST "*/commit*) echo commit >> $d/calls; echo Committed > $d/vnet;;
  "POST "*/initiateMove*) grep -q Committed $d/vnet || return 1; echo initiateMove >> $d/calls; echo CommitPending > $d/nic;;
esac; }}
sleep() {{ :; }}
"""
    script = "\n".join(["set -eo pipefail", "MOVER_API=x"] + readme_gen._mover_lines()) + stubs + "drive CommitPending vnet nic\n"
    r = _bash_s(script)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (tmp_path / "calls").read_text().split() == ["commit", "initiateMove"]


def test_candidate_checks_are_scoped_to_their_strategy():
    import assessment
    ax = assessment.Assessor.__new__(assessment.Assessor)
    ax.region_skus = ax.region_usages = lambda sub, loc: {"error": "denied"}
    ax.pool_subnet = lambda pool: "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Network/virtualNetworks/vnet-tgt/subnets/snet"
    vm = {"location": "swedencentral", "subscriptionId": "s", "joinType": "Entra ID", "size": "Standard_D4s_v5", "vcpus": 4,
          "image": {"publisher": "p"}, "dataDisks": [], "managedOsDisk": True, "zones": []}
    pool = {"id": "/hp", "name": "hp", "subscriptionId": "s", "resourceGroup": "rg", "hostPoolType": "Pooled", "joinType": "Entra ID",
            "startVMOnConnect": False, "metadataLocation": "swedencentral", "sessionHostLocation": "swedencentral", "locationSource": "session hosts",
            "personalDesktopAssignmentType": None, "validationEnvironment": False, "sessionHosts": ["h"]}
    c = ax._candidate(vm, {"hostPoolType": "Pooled"}, pool, {"/vnet-src"}, False, False, None)
    scopes = {k["message"].split(" ")[0]: k["strategies"] for k in c["checks"] if k["level"] == "warn"}
    assert c["strategy"] == STRATEGY_REREGISTER
    assert scopes["VM"] == [STRATEGY_REREGISTER]
    assert STRATEGY_REREGISTER not in scopes["Could"] and STRATEGY_REBUILD in scopes["Could"]
    assert all(k["strategies"] is None for k in c["checks"] if k["message"].startswith(("Region", "Identity", "Host pool type")))


def test_current_pool_is_a_target_only_in_another_region():
    import assessment
    ax = assessment.Assessor.__new__(assessment.Assessor)
    ax.region_skus = lambda sub, loc: {}
    ax._candidate = lambda vm, source, pool, *args: {"strategy": None, "blocking": False, "sku": {"status": "x"}, "hostPool": pool}
    a = _assessment()
    a["nics"][0]["ipConfigurations"][0]["subnetId"] = "/subscriptions/s/virtualNetworks/v/subnets/s"
    other = a["candidates"][0]["hostPool"]
    discovery = {"hostPools": [a["sourceHostPool"], other]}
    names = lambda loc: [c["hostPool"]["name"] for c in ax.candidates(a, discovery, target_location=loc)]
    assert names(None) == ["hp-we"]
    assert names("swedencentral") == ["hp-we"]
    assert sorted(names("westeurope")) == ["hp-swc", "hp-we"]


def test_identity_is_kept_and_assignment_exported_when_the_disks_move():
    a = _assessment()
    a["candidates"][0]["hostPool"].update(hostPoolType="Personal")
    a["sessionHost"]["assignedUser"] = "old@contoso.com"
    graph_delete = 'az rest --method delete --url "https://graph.microsoft.com/v1.0/devices/$DEV"; fi'
    for strategy in (STRATEGY_MOVE, STRATEGY_REBUILD):
        item = {"assessment": a, "candidate": {**a["candidates"][0], "strategy": strategy}, "strategy": strategy}
        p = readme_gen.plan(item)
        script = lambda prefix: next(s["script"] for s in p["steps"] if s["title"].startswith(prefix))
        assert 'assigned-user-${SESSION_HOST##*/}.txt' in script("Drain")
        assert 'ASSIGNED_USER="${ASSIGNED_USER:-old@contoso.com}"' in script("Access")
        md = readme_gen.generate([item], {})
        assert (graph_delete in md) == (strategy == STRATEGY_REBUILD), strategy
        for st in p["steps"]:
            _bash_n(st["script"])
    assert 'az vm restart --ids "$NEW_VM_ID"' in readme_gen.generate([{"assessment": a, "candidate": a["candidates"][0], "strategy": STRATEGY_MOVE}], {})


def test_target_subnet_is_a_pool_subnet_or_a_vnet_subnet_of_a_region_without_pools():
    import assessment
    import pytest
    ax = assessment.Assessor.__new__(assessment.Assessor)
    ax.region_skus = lambda sub, loc: {}
    seen = []
    ax._candidate = lambda vm, source, pool, *args: seen.append(args[-3:-1]) or {"strategy": None, "blocking": False, "sku": {"status": "x"}, "hostPool": pool}
    a = _assessment()
    a["nics"][0]["ipConfigurations"][0]["subnetId"] = "/subscriptions/s/virtualNetworks/v/subnets/s"
    other = {**a["candidates"][0]["hostPool"], "sessionHosts": [{"vm": {"location": "westeurope"}, "subnetId": "/subscriptions/s/resourceGroups/rg-we/providers/Microsoft.Network/virtualNetworks/vnet-avd-we/subnets/snet"}]}
    discovery = {"hostPools": [{**a["sourceHostPool"], "sessionHosts": []}, other]}
    discovery["subnets"] = assessment.pool_subnets(discovery["hostPools"])
    sid = discovery["subnets"][0]["id"]
    ax.candidates(a, discovery, target_subnet_id=sid)
    assert seen[-1][0] == "westeurope" and seen[-1][1]["vnet"] == "vnet-avd-we"
    assert a["targetSelection"]["subnetId"] == sid and len(seen) == 2  # region differs: the current pool is a candidate too
    with pytest.raises(ValueError):
        ax.candidates(a, discovery, target_location="swedencentral", target_subnet_id=sid)
    # VNet subnets are allowed only in a region where no pool uses a subnet
    fr = "/subscriptions/s/resourceGroups/rg-fr/providers/Microsoft.Network/virtualNetworks/vnet-fr/subnets/snet-hosts"
    we_unused = sid.replace("snet", "other")
    ax.vnet_subnets = lambda sub: [{"id": fr, "name": "snet-hosts", "vnet": "vnet-fr", "subscriptionId": "s", "resourceGroup": "rg-fr",
                                    "location": "francecentral", "prefix": "10.9.0.0/24", "hostPools": [], "hosts": 0},
                                   {"id": we_unused, "name": "other", "vnet": "vnet-avd-we", "subscriptionId": "s", "resourceGroup": "rg-we",
                                    "location": "westeurope", "prefix": "10.3.9.0/24", "hostPools": [], "hosts": 0}]
    ax.candidates(a, discovery, target_subnet_id=fr)
    assert seen[-1][0] == "francecentral" and seen[-1][1]["vnet"] == "vnet-fr" and a["targetSelection"]["subnetId"] == fr
    with pytest.raises(ValueError, match="already has subnets used by host pools"):
        ax.candidates(a, discovery, target_subnet_id=we_unused)
    with pytest.raises(ValueError):
        ax.candidates(a, discovery, target_subnet_id=fr.replace("snet-hosts", "unknown"))


def _group_app(monkeypatch):
    import executor
    load = executor.Executor._load
    executor.Executor._load = lambda self: None  # do not pick up the jobs of the real app
    try:
        import app
    finally:
        executor.Executor._load = load
    vms = {}
    for name in ("vm1", "vm2"):
        a = _assessment()
        a["vm"] = {**a["vm"], "name": name, "id": a["vm"]["id"].replace("/vm1", f"/{name}")}
        vms[a["vm"]["id"].lower()] = a
    monkeypatch.setitem(app.state, "assessments", vms)
    monkeypatch.setitem(app.state, "discovery", {"subnets": []})
    monkeypatch.setattr(app, "preflight", lambda user, subs: [])
    monkeypatch.setattr(app.session, "status", lambda: {"user": {"upn": "u@x"}})
    return app, [a["vm"]["id"] for a in vms.values()]


def test_group_migration_shares_one_set_of_parameters(monkeypatch, tmp_path):
    app, ids = _group_app(monkeypatch)
    data, plans, shared = app._group({"vmIds": ids, "strategy": STRATEGY_MOVE,
                                      "variables": {"TGT_RG": "rg-shared", "NEW_VM_NAME": "same-for-all"}})
    assert data["strategy"] == STRATEGY_MOVE and data["targetHostPool"] == "hp-we" and len(plans) == 2
    assert shared == {"TGT_RG": "rg-shared"}  # the names of the new VMs stay per VM
    assert "NEW_VM_NAME" not in {p["name"] for p in data["parameters"]}
    assert next(p for p in data["parameters"] if p["name"] == "TGT_RG")["value"] == "rg-shared"
    ex = app.Executor(tmp_path / "jobs")
    jobs = [ex.prepare(p, shared, {}, "auto", None) for p, _ in plans]
    assert [j.variables["TGT_RG"] for j in jobs] == ["rg-shared", "rg-shared"]
    assert jobs[0].variables["NEW_VM_NAME"] != jobs[1].variables["NEW_VM_NAME"]


def test_group_migration_takes_one_source_and_one_target_pool(monkeypatch):
    app, ids = _group_app(monkeypatch)
    other = app.state["assessments"][ids[1].lower()]
    other["sourceHostPool"] = {**other["sourceHostPool"], "id": other["sourceHostPool"]["id"] + "-2", "name": "hp-other"}
    with pytest.raises(ValueError, match="same source host pool"):
        app._group({"vmIds": ids})
    sels = [{"vmId": i, "targetHostPoolId": app.state["assessments"][i.lower()]["candidates"][0]["hostPool"]["id"]} for i in ids]
    with pytest.raises(ValueError, match="same source host pool"):
        app._batch_plans(sels)
