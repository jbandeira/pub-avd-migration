"""Generates the step-by-step migration runbook (README.md) from completed assessments."""
import json
import re
import shlex
from datetime import datetime, timezone

from assessment import (RUNBOOK_EXTENSIONS, SERVICE_STRATEGIES, STRATEGIES, STRATEGY_ASR, STRATEGY_MOVE, STRATEGY_MOVER,
                        STRATEGY_REBUILD, STRATEGY_REREGISTER, parse_id)

AVD_API = "2024-04-03"
ASR_API = "2024-10-01"
MOVER_API = "2023-08-01"
# Regions where a Resource Mover move collection (metadata) can be created
MOVER_METADATA_REGIONS = ("eastus2", "northeurope", "uksouth", "southeastasia", "australiaeast", "japaneast", "brazilsouth", "norwayeast",
                          "switzerlandnorth", "francecentral", "centralindia", "koreacentral", "uaenorth", "germanywestcentral",
                          "canadacentral", "qatarcentral", "swedencentral", "polandcentral")
AVD_APP_ID = "9cdead84-a844-4324-93f2-b2e6bb768d07"
DSC_URL = ("https://raw.githubusercontent.com/Azure/RDS-Templates/0a31fd6d9972b80114783689492d68455bfb08b7/"
           "ARM-wvd-templates/DSC/Configuration.zip")
ICON = {"ok": "✅", "info": "ℹ️", "warn": "⚠️", "block": "⛔"}


def _md(value):
    return str(value if value not in (None, "") else "-").replace("|", "\\|").replace("\n", " ")


def _table(headers, rows):
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(_md(c) for c in row) + " |" for row in rows]
    return "\n".join(out)


def _code(lines):
    return "```bash\n" + "\n".join(lines).strip("\n") + "\n```"


def _shutdown_script(s):
    """Re-create the source DevTestLab schedule verbatim (time zone, status, notifications).
    `az vm auto-shutdown --time` would interpret the time as UTC and drop the time zone."""
    n = s.get("notification") or {}
    notif = {"status": n.get("status") or "Disabled", "timeInMinutes": n.get("timeInMinutes") or 30,
             "notificationLocale": n.get("notificationLocale") or "en"}
    if n.get("emailRecipient"):
        notif["emailRecipient"] = n["emailRecipient"]
    body = {"location": "__LOC__", "properties": {
        "status": s.get("status") or "Enabled", "taskType": "ComputeVmShutdownTask",
        "dailyRecurrence": {"time": s.get("time")}, "timeZoneId": s.get("timeZone") or "UTC",
        "targetResourceId": "__VMID__", "notificationSettings": notif}}
    body_json = json.dumps(body, indent=2).replace('"__LOC__"', '"$TGT_LOCATION"').replace('"__VMID__"', '"$NEW_VM_ID"')
    lines = [
        f'# Source: {s.get("time")} "{s.get("timeZone")}" ({s.get("status")}), notifications {notif["status"]}',
        'SCHEDULE_ID="/subscriptions/$TGT_SUB/resourceGroups/$TGT_RG/providers/Microsoft.DevTestLab/schedules/shutdown-computevm-$NEW_VM_NAME"',
        'cat > shutdown-schedule.json <<EOF', body_json, 'EOF',
        'az rest --method put --url "https://management.azure.com$SCHEDULE_ID?api-version=2018-09-15" --body @shutdown-schedule.json -o none',
        'az rest --method get --url "https://management.azure.com$SCHEDULE_ID?api-version=2018-09-15" --query "properties.{time:dailyRecurrence.time, tz:timeZoneId, status:status}" -o table',
    ]
    if n.get("hasWebhook"):
        lines.append("# The source schedule also had a notification webhook (not copied, it may contain a secret) - re-add it in the portal if needed")
    return lines


def _shutdown_lines(s):
    return [_code(_shutdown_script(s))]


def _image_ref(image):
    if image.get("id"):
        return image["id"]
    if image.get("publisher"):
        return f"{image['publisher']}:{image['offer']}:{image['sku']}:latest"
    return "<image-urn-or-gallery-image-id>"


def _new_names(vm, target):
    suffix = target["hostPool"]["name"].split("-")[-1][:4]
    computer = (vm["computerName"] or vm["name"])[:11]
    return f"{vm['name']}-{suffix}"[:64], f"{computer}m{suffix}"[:15].rstrip("-")


def _variables(a, c):
    vm, src, sh = a["vm"], a["sourceHostPool"], a["sessionHost"] or {}
    tgt = c["hostPool"]
    lines = [
        "# --- Source ---",
        f'SRC_SUB="{vm["subscriptionId"]}"',
        f'VM_ID="{vm["id"]}"',
        f'VM_RG="{vm["resourceGroup"]}"',
        f'VM_NAME="{vm["name"]}"',
        f'COMPUTER_NAME="{vm["computerName"]}"',
        f'SRC_HP_ID="{src["id"]}"',
        f'SESSION_HOST="{sh.get("name", "<session-host-name>")}"',
        f'OS_DISK_ID="{next((d.get("id") for d in a["disks"] if d["role"] == "OS disk"), "")}"',
        "# --- Target ---",
        f'TGT_SUB="{tgt["subscriptionId"]}"',
        f'TGT_HP_ID="{tgt["id"]}"',
        f'TGT_HP_NAME="{tgt["name"]}"',
        f'TGT_RG="{tgt["resourceGroup"]}"',
        f'TGT_LOCATION="{c["targetLocation"]}"',
    ]
    if c["strategy"] != STRATEGY_REREGISTER:
        new_vm, new_cn = _new_names(vm, c)
        lines += [
            f'TGT_SUBNET_ID="{c["targetSubnetId"] or "<target-subnet-resource-id>"}"',
            f'TGT_SIZE="{c.get("suggestedSize") or vm["size"]}"',
            f'NEW_VM_NAME="{new_vm}"',
        ]
        if c["strategy"] == STRATEGY_REBUILD:
            lines += [
                f'NEW_COMPUTER_NAME="{new_cn}"   # <= 15 chars, must not exist in Entra ID / AD',
                f'IMAGE="{_image_ref(vm["image"])}"',
                'ADMIN_USER="avdadmin"',
                '[ -n "${ADMIN_PASSWORD:-}" ] || { read -rsp "Local admin password: " ADMIN_PASSWORD; echo; }',
            ]
            if tgt["joinType"] != "Entra ID":
                lines += [
                    'DOMAIN_FQDN="<domain.fqdn>"',
                    'DOMAIN_OU=""   # optional, e.g. OU=AVD,DC=contoso,DC=com',
                    'DOMAIN_JOIN_USER="<domain\\\\joinaccount>"',
                ]
        if c["strategy"] == STRATEGY_MOVE:
            lines += _move_variables(a, c)
        if c["strategy"] in SERVICE_STRATEGIES:
            lines += _service_variables(a, c)
    lines += ['GRACE_SECONDS="900"   # time given to users to sign out before forced log off',
              f'API="{AVD_API}"', 'ARM="https://management.azure.com"']
    return lines


def _move_variables(a, c):
    vm = a["vm"]
    same_region = c["targetLocation"] == vm["location"]
    lines = [f'TGT_ZONE="{c.get("suggestedZone") or ""}"   # availability zone of the new VM and its zonal disks ("" = no zone)']
    des = next((d["diskEncryptionSetId"] for d in a["disks"] if d.get("diskEncryptionSetId")), None)
    if des:
        lines.append(f'TGT_DES_ID="{des if same_region else "<disk-encryption-set-id-in-target-region>"}"   # customer-managed keys')
    for key, var in (("availabilitySet", "TGT_AVSET_ID"), ("proximityPlacementGroup", "TGT_PPG_ID"),
                     ("hostGroup", "TGT_HOST_GROUP_ID"), ("capacityReservationGroup", "TGT_CRG_ID")):
        if vm.get(key):
            lines.append(f'{var}="{vm[key] if same_region else ""}"   # source: {parse_id(vm[key])["name"]} ("" = none)')
    backup = a.get("backup")
    if backup:
        vault = backup["vaultId"] if (backup.get("location") or "").lower() == c["targetLocation"].lower() else ""
        lines += [f'TGT_BACKUP_VAULT_ID="{vault}"   # Recovery Services vault in the target region ("" = enable backup later)',
                  f'TGT_BACKUP_POLICY="{backup.get("policyName") or "DefaultPolicy"}"']
    return lines


def _service_variables(a, c):
    vm, tgt = a["vm"], c["hostPool"]
    placement = ("TGT_AVSET_ID", "TGT_PPG_ID", "TGT_HOST_GROUP_ID", "TGT_CRG_ID")
    lines = [f'SRC_LOCATION="{vm["location"]}"'] + [x for x in _move_variables(a, c) if not x.startswith(placement)]
    if c["strategy"] == STRATEGY_ASR:
        lines += [
            f'VAULT_RG="{tgt["resourceGroup"]}"   # resource group of the Recovery Services vault (target region)',
            f'VAULT_NAME="rsv-avd-migration-{c["targetLocation"]}"   # created if missing, reused otherwise',
            f'ASR_POLICY="avd-migration-24h"   # replication policy (24 h of recovery points, created if missing)',
            'CACHE_SA_ID=""   # cache storage account in the source region ("" = created in the VM resource group)',
            f'ASR_API="{ASR_API}"',
        ]
    else:
        loc = next((x for x in (vm["location"], c["targetLocation"]) if x in MOVER_METADATA_REGIONS), "northeurope")
        lines += [
            f'MC_RG="{vm["resourceGroup"]}"   # resource group of the move collection',
            f'MC_NAME="mc-avd-{vm["location"]}-{c["targetLocation"]}"   # move collection (created if missing, reused otherwise)',
            f'MC_LOCATION="{loc}"   # metadata region of the move collection',
            f'MOVER_API="{MOVER_API}"',
        ]
    return lines


def _drain_steps(n):
    return [
        f"### Step {n} - Drain the session host and sign users out",
        "Stop new connections, warn connected users, then log off the remaining sessions.",
        _code([
            'az account set --subscription "$SRC_SUB"',
            "# Export the user assignment of the session host before it leaves the pool (re-applied by the 'Access' step)",
            'az rest --method get --url "$ARM$SRC_HP_ID/sessionHosts/$SESSION_HOST?api-version=$API" --query "properties.assignedUser" -o tsv 2>/dev/null \\',
            '  | grep -v "^None$" > "assigned-user-${SESSION_HOST##*/}.txt" || true',
            'echo "Assigned user: $(cat "assigned-user-${SESSION_HOST##*/}.txt" 2>/dev/null)"',
            "",
            'az rest --method patch --url "$ARM$SRC_HP_ID/sessionHosts/$SESSION_HOST?api-version=$API" \\',
            '  --body \'{"properties":{"allowNewSession":false}}\'',
            "",
            "# Current sessions",
            'az rest --method get --url "$ARM$SRC_HP_ID/sessionHosts/$SESSION_HOST/userSessions?api-version=$API" \\',
            '  --query "value[].{id:name, user:properties.userPrincipalName, state:properties.sessionState}" -o table',
            "",
            "# Warn users, wait for the grace period, then force log off",
            'SESSIONS=$(az rest --method get --url "$ARM$SRC_HP_ID/sessionHosts/$SESSION_HOST/userSessions?api-version=$API" --query "value[].name" -o tsv)',
            'for s in $SESSIONS; do',
            '  az rest --method post --url "$ARM$SRC_HP_ID/sessionHosts/$SESSION_HOST/userSessions/${s##*/}/sendMessage?api-version=$API" \\',
            '    --body "{\\"messageTitle\\":\\"Maintenance\\",\\"messageBody\\":\\"This desktop is being migrated. Please save your work and sign out within $((GRACE_SECONDS / 60)) minutes.\\"}"',
            "done",
            'if [ -n "$SESSIONS" ]; then echo "Waiting ${GRACE_SECONDS}s for users to sign out..."; sleep "$GRACE_SECONDS"; fi',
            'for s in $(az rest --method get --url "$ARM$SRC_HP_ID/sessionHosts/$SESSION_HOST/userSessions?api-version=$API" --query "value[].name" -o tsv); do',
            '  az rest --method delete --url "$ARM$SRC_HP_ID/sessionHosts/$SESSION_HOST/userSessions/${s##*/}?api-version=$API&force=true"',
            "done",
        ]),
    ]


def _backup_step(n, a):
    lines = ['az account set --subscription "$SRC_SUB"']
    for d in a["disks"]:
        if d.get("id"):
            lines.append(f'az snapshot create -g "$VM_RG" -n "snap-{d["name"]}-premig-$(date +%Y%m%d)" --source "{d["id"]}" --incremental true -o none')
    return [f"### Step {n} - Back up the disks", "Incremental snapshots allow a rollback whatever the outcome.", _code(lines)]


def _token_lines():
    return [
        "# Registration token of the target host pool (created for 4 hours if none is valid)",
        'az account set --subscription "$TGT_SUB"',
        'TOKEN=$(az rest --method post --url "$ARM$TGT_HP_ID/retrieveRegistrationToken?api-version=$API" --query token -o tsv)',
        'if [ -z "$TOKEN" ]; then',
        '  EXP=$(date -u -d "+4 hours" +%Y-%m-%dT%H:%M:%SZ)',
        '  az rest --method patch --url "$ARM$TGT_HP_ID?api-version=$API" \\',
        '    --body "{\\"properties\\":{\\"registrationInfo\\":{\\"expirationTime\\":\\"$EXP\\",\\"registrationTokenOperation\\":\\"Update\\"}}}" -o none',
        '  TOKEN=$(az rest --method post --url "$ARM$TGT_HP_ID/retrieveRegistrationToken?api-version=$API" --query token -o tsv)',
        "fi",
        'test -n "$TOKEN" && echo "Token OK"',
    ]


def _reregister_script_lines(vm_id_var="$VM_ID"):
    return [
        "# Point the AVD agent to the target host pool (documented RDInfraAgent re-registration)",
        "cat > reregister.ps1 <<'PS1'",
        "param([string]$Token)",
        "$key = 'HKLM:\\SOFTWARE\\Microsoft\\RDInfraAgent'",
        "Set-ItemProperty -Path $key -Name RegistrationToken -Value $Token",
        "Set-ItemProperty -Path $key -Name IsRegistered -Value 0 -Type DWord",
        "Restart-Service RDAgentBootLoader -Force",
        "Start-Sleep -Seconds 90",
        "Get-ItemProperty -Path $key | Select-Object IsRegistered",
        "PS1",
        "# The token is normally set by the previous step; fetch it again when this step is re-run on its own",
        'if [ -z "$TOKEN" ]; then TOKEN=$(az rest --method post --url "$ARM$TGT_HP_ID/retrieveRegistrationToken?api-version=$API" --query token -o tsv); fi',
        f'az vm run-command invoke --ids "{vm_id_var}" --command-id RunPowerShellScript \\',
        '  --scripts @reregister.ps1 --parameters "Token=$TOKEN" --query "value[0].message" -o tsv',
        "rm -f reregister.ps1",
        "# Reboot so that the agent, the stack and the identity start cleanly against the new host pool",
        f'az vm restart --ids "{vm_id_var}"',
    ]


def _remove_source_lines():
    return [
        'az account set --subscription "$SRC_SUB"',
        'az rest --method delete --url "$ARM$SRC_HP_ID/sessionHosts/$SESSION_HOST?api-version=$API&force=true"',
    ]


def _verify_lines(host_var):
    return [
        'az account set --subscription "$TGT_SUB"',
        *_target_host_lines(host_var),
        f"# Wait (up to 20 min) for {host_var} to report 'Available'",
        'for i in $(seq 1 40); do',
        '  STATUS=$(az rest --method get --url "$ARM$TGT_HP_ID/sessionHosts/$NEW_SH?api-version=$API" --query properties.status -o tsv)',
        '  echo "Session host $NEW_SH: $STATUS"; [ "$STATUS" = "Available" ] && break; sleep 30',
        'done',
        'az rest --method get --url "$ARM$TGT_HP_ID/sessionHosts?api-version=$API" \\',
        '  --query "value[].{name:name, status:properties.status, allowNewSession:properties.allowNewSession, heartbeat:properties.lastHeartBeat}" -o table',
        '[ "$STATUS" = "Available" ]',
    ]


def _access_steps(n, a, c, vm_id_expr, host_var):
    tgt = c["hostPool"]
    lines = [
        "# Users of the target desktop/RemoteApp application groups",
        'az rest --method get --url "$ARM/subscriptions/$TGT_SUB/providers/Microsoft.DesktopVirtualization/applicationGroups?api-version=$API" -o json \\',
        '  | jq -r --arg hp "${TGT_HP_ID,,}" \'.value[] | select((.properties.hostPoolArmPath | ascii_downcase) == $hp) | .id\'',
        "# Make sure the users/groups assigned to the source application group are also assigned there (Desktop Virtualization User).",
    ]
    if tgt["joinType"] == "Entra ID":
        users = [r for r in a["roleAssignments"] if r["role"] in ("Virtual Machine User Login", "Virtual Machine Administrator Login")]
        lines += ["", "# Entra-joined hosts: users need 'Virtual Machine User Login' on the VM (or its resource group)"]
        if users:
            for r in users:
                lines.append(f'az role assignment create --assignee-object-id "{r["principalId"]}" --assignee-principal-type {r["principalType"]} --role "{r["role"]}" --scope "{vm_id_expr}"')
        else:
            lines.append(f'# az role assignment create --assignee-object-id "<user-or-group-object-id>" --role "Virtual Machine User Login" --scope "{vm_id_expr}"')
    if tgt["startVMOnConnect"]:
        lines += [
            "",
            "# Start VM on Connect: the AVD service principal must be able to start the VM",
            f'AVD_SP=$(az ad sp show --id {AVD_APP_ID} --query id -o tsv)',
            f'az role assignment create --assignee-object-id "$AVD_SP" --assignee-principal-type ServicePrincipal \\',
            f'  --role "Desktop Virtualization Power On Contributor" --scope "${{{vm_id_expr[1:]}%%/providers/*}}"',
        ]
    if tgt["hostPoolType"] == "Personal":
        assigned = (a["sessionHost"] or {}).get("assignedUser") or ""
        lines += [
            "",
            "# Personal host pool: re-create the user assignment exported by the drain step (fallback: value seen at assessment time)",
            f'ASSIGNED_USER=$(cat "assigned-user-${{SESSION_HOST##*/}}.txt" 2>/dev/null); ASSIGNED_USER="${{ASSIGNED_USER:-{assigned}}}"',
            'if [ -n "$ASSIGNED_USER" ]; then',
            *["  " + x for x in _target_host_lines(host_var)],
            '  az rest --method patch --url "$ARM$TGT_HP_ID/sessionHosts/$NEW_SH?api-version=$API" \\',
            '    --body "{\\"properties\\":{\\"assignedUser\\":\\"$ASSIGNED_USER\\"}}" -o none',
            '  echo "Assigned $NEW_SH to $ASSIGNED_USER"',
            "else",
            '  echo "No user was assigned to the source desktop: assign one later in the portal if needed"',
            "fi",
        ]
    return [f"### Step {n} - Access, Start VM on Connect and assignments", _code(lines)]


def _reregister(a, c):
    steps = []
    steps += _backup_step(1, a)
    steps += _drain_steps(2)
    steps += [
        "### Step 3 - Make sure the VM is running and get a target registration token",
        _code(['az account set --subscription "$SRC_SUB"', 'az vm start --ids "$VM_ID"', ""] + _token_lines()),
        "### Step 4 - Remove the session host from the source host pool",
        _code(_remove_source_lines()),
        "### Step 5 - Re-register the agent with the target host pool",
        _code(['az account set --subscription "$SRC_SUB"'] + _reregister_script_lines()),
        "### Step 6 - Verify",
        _code(_verify_lines("$COMPUTER_NAME")),
    ]
    steps += _access_steps(7, a, c, "$VM_ID", "$COMPUTER_NAME")
    if c["hostPool"]["subscriptionId"] == a["vm"]["subscriptionId"] and c["hostPool"]["resourceGroup"].lower() != a["vm"]["resourceGroup"].lower():
        ids = [d["id"] for d in a["disks"] if d.get("id")] + [n["id"] for n in a["nics"]]
        ids += [cfg["publicIp"]["id"] for n in a["nics"] for cfg in n["ipConfigurations"] if cfg["publicIp"]]
        steps += [
            "### Step 8 (optional) - Move the VM resources next to the target host pool",
            "Not required for AVD. The VM, its disks, NICs and public IPs must move together; the VNet/NSG stay where they are.",
            _code(['az resource move --destination-group "$TGT_RG" --ids \\'] + [f'  "{i}" \\' for i in ["$VM_ID"] + ids[:-1]] + [f'  "{ids[-1]}"' if ids else '']),
        ]
    steps += [
        "### Rollback",
        "Re-run step 3 to get a token for the **source** host pool (`TGT_HP_ID=$SRC_HP_ID`), remove the host from the target pool, then re-run step 5.",
    ]
    return steps


def _lun(disk):
    return disk["role"].split("LUN ")[-1].rstrip(")")


def _target_host_lines(host_var="$NEW_COMPUTER_NAME"):
    """Session host name of a computer in the target pool (AD hosts are registered by FQDN); waits for the agent to register."""
    return [
        'for i in $(seq 1 20); do',
        '  NEW_SH=$(az rest --method get --url "$ARM$TGT_HP_ID/sessionHosts?api-version=$API" -o json \\',
        f'    | jq -r --arg n "${{{host_var[1:]},,}}" \'.value[].name | split("/")[1] | ascii_downcase as $h | select($h == $n or ($h | startswith($n + ".")))\' | head -1)',
        '  [ -n "$NEW_SH" ] && break; echo "Waiting for the host to register in $TGT_HP_NAME..."; sleep 30',
        'done',
        'test -n "$NEW_SH"',
    ]


def _rebuild_data_disk_steps(n, a, c):
    """Final copy of the data disks once the source is drained: deallocate, snapshot, copy, attach to the new host."""
    disks = [d for d in a["disks"] if d.get("id") and d["role"] != "OS disk"]
    cross_region = c["targetLocation"] != a["vm"]["location"]
    snap = ['az account set --subscription "$SRC_SUB"', 'az vm deallocate --ids "$VM_ID"']
    copy = ['az account set --subscription "$TGT_SUB"']
    attach = []
    for d in disks:
        lun, name = _lun(d), f"snap-$VM_NAME-lun{_lun(d)}-final"
        snap.append(f'az snapshot create -g "$VM_RG" -n "{name}" --source "{d["id"]}" --incremental true -o none')
        copy.append(f'SRC_SNAP=$(az snapshot show --subscription "$SRC_SUB" -g "$VM_RG" -n "{name}" --query id -o tsv)')
        if cross_region:
            copy += [
                f'az snapshot create -g "$TGT_RG" -n "{name}-$TGT_LOCATION" -l "$TGT_LOCATION" --source "$SRC_SNAP" --incremental true --copy-start true -o none',
                f'while PCT=$(az snapshot show -g "$TGT_RG" -n "{name}-$TGT_LOCATION" --query "completionPercent" -o tsv | cut -d. -f1); [ "$PCT" != "100" ]; do echo "$(date +%H:%M:%S) copy of {name}-$TGT_LOCATION: ${{PCT:-0}}%"; sleep 60; done',
            ]
            source = f'"{name}-$TGT_LOCATION"'
        else:
            source = '"$SRC_SNAP"'
        copy.append(f'az disk create -g "$TGT_RG" -n "{d["name"]}-$NEW_VM_NAME" -l "$TGT_LOCATION" --sku {d.get("sku") or "Premium_LRS"} --source {source} -o none')
        attach.append(f'az vm disk attach -g "$TGT_RG" --vm-name "$NEW_VM_NAME" --name "{d["name"]}-$NEW_VM_NAME" --lun {lun} --caching {d.get("caching") or "None"} -o none')
    attach += [
        "",
        "# Bring the disks online and check the drive letters match the source",
        'az vm run-command invoke --ids "$NEW_VM_ID" --command-id RunPowerShellScript --scripts \\',
        '  "Get-Disk | Where-Object IsOffline | Set-Disk -IsOffline \\$false; Get-Volume | Where-Object DriveLetter | Format-Table DriveLetter,FileSystemLabel,Size -AutoSize | Out-String" \\',
        '  --query "value[0].message" -o tsv',
        "",
        "# Open the new host to users",
        'az account set --subscription "$TGT_SUB"',
        *_target_host_lines(),
        'az rest --method patch --url "$ARM$TGT_HP_ID/sessionHosts/$NEW_SH?api-version=$API" --body \'{"properties":{"allowNewSession":true}}\'',
    ]
    letters = "Drive letters are stored in the source OS, not on the disk: reassign them in Disk Management if they differ."
    return [
        f"### Step {n} - Copy the data disks to the new host",
        f"The source VM has {len(disks)} data disk(s). They are copied **after** the drain so the copy holds the latest data "
        "(the step 1 snapshots are only a rollback point).",
        _code(snap + [""] + copy + [""] + attach),
        letters,
    ]


def _guarded_create(lines):
    """Create the target VM only if the name is free; reuse it if a previous attempt of this migration created it."""
    return [
        'if az vm show -g "$TGT_RG" -n "$NEW_VM_NAME" --query id -o none 2>/dev/null; then',
        '  if [ "$(az vm show -g "$TGT_RG" -n "$NEW_VM_NAME" --query \'tags."avd-migrated-from"\' -o tsv)" != "$VM_ID" ]; then',
        '    echo "ERROR: a VM named $NEW_VM_NAME already exists in $TGT_RG - set another NEW_VM_NAME" >&2; exit 1',
        "  fi",
        '  echo "$NEW_VM_NAME was created by a previous attempt of this migration - reusing it"',
        "else",
    ] + [f"  {line}" for line in lines] + ["fi"]


def _rebuild(a, c):
    vm, tgt = a["vm"], c["hostPool"]
    entra = tgt["joinType"] == "Entra ID"
    has_data = any(d.get("id") and d["role"] != "OS disk" for d in a["disks"])
    create = [
        'az vm create -g "$TGT_RG" -n "$NEW_VM_NAME" -l "$TGT_LOCATION" --computer-name "$NEW_COMPUTER_NAME" \\',
        '  --image "$IMAGE" --size "$TGT_SIZE" --subnet "$TGT_SUBNET_ID" --public-ip-address "" --nsg "" \\',
        '  --admin-username "$ADMIN_USER" --admin-password "$ADMIN_PASSWORD" \\',
        f'  --storage-sku {next((d["sku"] for d in a["disks"] if d["role"] == "OS disk" and d.get("sku")), "Premium_LRS")} --os-disk-name "osdisk-$NEW_VM_NAME" \\',
    ]
    if vm["securityType"] == "TrustedLaunch":
        create.append("  --security-type TrustedLaunch --enable-secure-boot true --enable-vtpm true \\")
    if vm.get("licenseType"):
        create.append(f"  --license-type {vm['licenseType']} \\")
    create.append('  --assign-identity --tags avd-migrated-from="$VM_ID" -o table')
    create = ['az account set --subscription "$TGT_SUB"'] + _guarded_create(create)
    create.append('NEW_VM_ID=$(az vm show -g "$TGT_RG" -n "$NEW_VM_NAME" --query id -o tsv)')

    join = []
    if entra:
        join = [
            "# Microsoft Entra join",
            'az vm extension set -g "$TGT_RG" --vm-name "$NEW_VM_NAME" --publisher Microsoft.Azure.ActiveDirectory \\',
            "  --name AADLoginForWindows --version 2.0 -o none",
        ]
    else:
        join = [
            "# Active Directory domain join (DOMAIN_* variables)",
            'jq -n --arg n "$DOMAIN_FQDN" --arg ou "$DOMAIN_OU" --arg u "$DOMAIN_JOIN_USER" \'{Name:$n, OUPath:$ou, User:$u, Restart:"true", Options:"3"}\' > join-settings.json',
            '[ -n "${DJ_PWD:-}" ] || { read -rsp "Domain join password: " DJ_PWD; echo; }',
            '(umask 077; jq -n --arg p "$DJ_PWD" \'{Password:$p}\' > join-protected.json)',
            'az vm extension set -g "$TGT_RG" --vm-name "$NEW_VM_NAME" --publisher Microsoft.Compute --name JsonADDomainExtension \\',
            "  --version 1.3 --settings @join-settings.json --protected-settings @join-protected.json -o none",
            "rm -f join-settings.json join-protected.json",
        ]
    agent = _token_lines() + [
        "",
        "# Install the AVD agent and register with the target host pool",
        f'DSC_URL="{DSC_URL}"',
        f'jq -n --arg url "$DSC_URL" --arg hp "$TGT_HP_NAME" \'{{modulesUrl:$url, configurationFunction:"Configuration.ps1\\\\AddSessionHost", properties:{{hostPoolName:$hp, aadJoin:{str(entra).lower()}, UseAgentDownloadEndpoint:true}}}}\' > dsc-settings.json',
        '(umask 077; jq -n --arg t "$TOKEN" \'{properties:{registrationInfoToken:$t}}\' > dsc-protected.json)',
        'az vm extension set -g "$TGT_RG" --vm-name "$NEW_VM_NAME" --publisher Microsoft.Powershell --name DSC \\',
        '  --extension-instance-name AVDAgentRegistration --version 2.73 --settings @dsc-settings.json --protected-settings @dsc-protected.json -o none',
        "rm -f dsc-settings.json dsc-protected.json",
    ]
    if has_data:
        agent += [
            "",
            "# Keep the new host closed to users until its data disks are attached (step 10)",
            *_target_host_lines(),
            'az rest --method patch --url "$ARM$TGT_HP_ID/sessionHosts/$NEW_SH?api-version=$API" --body \'{"properties":{"allowNewSession":false}}\'',
        ]
    steps = []
    steps += _backup_step(1, a)
    steps += [
        "### Step 2 - Deploy the new session host in the target",
        "Keep the configuration of the source VM (image, size, security type). If you use a custom/golden image, set `IMAGE` to the gallery image version ID.",
        _code(create),
        "### Step 3 - Join the identity provider",
        _code(join),
        "### Step 4 - Register the new host with the target host pool",
        _code(agent),
    ]
    if a["autoShutdown"]:
        steps += ["### Step 5 - Re-create the auto-shutdown schedule", *_shutdown_lines(a["autoShutdown"])]
    steps += ["### Step 6 - Verify the new host", _code(_verify_lines("$NEW_COMPUTER_NAME"))]
    steps += _access_steps(7, a, c, "$NEW_VM_ID", "$NEW_COMPUTER_NAME")
    steps += [
        "### Step 8 - User data and applications",
        "Check FSLogix profile/ODFC containers are reachable from the target region (storage account, private endpoint, DNS) "
        "and that the same applications are installed in the image. Test a real user sign-in before decommissioning.",
    ]
    steps += _drain_steps(9)
    if has_data:
        steps += _rebuild_data_disk_steps(10, a, c)
    last = 11 if has_data else 10
    steps += _decommission(last, a)
    steps += ["### Rollback", f"Until step {last} the source VM is untouched (only deallocated if data disks were copied): "
                              "start it if needed, re-enable new sessions on it and remove the new host."]
    return steps


def _decommission(n, a, identity_kept=False):
    vm = a["vm"]
    ids = [n_["id"] for n_ in a["nics"]] + [d["id"] for d in a["disks"] if d.get("id")]
    ids += [cfg["publicIp"]["id"] for n_ in a["nics"] for cfg in n_["ipConfigurations"] if cfg["publicIp"]]
    if a["autoShutdown"]:
        ids.append(a["autoShutdown"]["id"])
    lines = _remove_source_lines() + [
        "",
        "# Delete the old VM and the resources that belonged only to it",
        'az vm delete --ids "$VM_ID" --yes',
    ] + [f'az resource delete --ids "{i}" -o none' for i in ids]
    b = a.get("backup")
    if b:
        v = parse_id(b["vaultId"])
        lines[lines.index('az vm delete --ids "$VM_ID" --yes'):lines.index('az vm delete --ids "$VM_ID" --yes')] = [
            "# Stop the Azure Backup protection of the old VM (recovery points are retained)",
            f'az backup protection disable --subscription "{v["subscriptionId"]}" -g "{v["resourceGroup"]}" --vault-name "{v["name"]}" '
            f'--container-name "{b["container"]}" --item-name "{b["item"]}" --backup-management-type AzureIaasVM --workload-type VM --yes -o none',
        ]
    if identity_kept:
        lines += ["", "# The migrated VM kept the computer name and the device identity (same OS disk):",
                  "# do NOT delete its Microsoft Entra device or Active Directory computer object."]
    elif vm["joinType"] == "Entra ID":
        lines += [
            "",
            "# Remove the stale Entra device (requires Cloud Device Administrator) - avoids name clashes later",
            'DEV=$(az rest --method get --url "https://graph.microsoft.com/v1.0/devices?\\$filter=displayName eq \'$COMPUTER_NAME\'" --query "value[0].id" -o tsv)',
            'if [ -n "$DEV" ]; then az rest --method delete --url "https://graph.microsoft.com/v1.0/devices/$DEV"; fi',
        ]
    else:
        lines += ["", "# Remove the computer object from Active Directory", "# Remove-ADComputer -Identity $COMPUTER_NAME"]
    return [
        f"### Step {n} - Decommission the source VM",
        "Run only after users have validated the new host. Snapshots from step 1 are kept for rollback - delete them later.",
        _code(lines),
    ]


def _tag_args(tags):
    """--tags argument keeping the source tags and marking the resource as created by this migration."""
    pairs = [shlex.quote(f"{k}={v}") for k, v in (tags or {}).items() if k != "avd-migrated-from"]
    return "--tags " + " ".join(pairs + ['avd-migrated-from="$VM_ID"'])


def _disk_tag(d):
    return "os" if d["role"] == "OS disk" else f"lun{_lun(d)}"


def _move_names(a):
    """Target names of the NICs, public IPs and disks created by the move (NIC order = source order, primary first)."""
    nics = sorted(a["nics"], key=lambda n: not n.get("primary", True))
    out = []
    for i, n in enumerate(nics):
        suffix = "" if i == 0 else f"-{i}"
        out.append({"nic": n, "name": f"nic-$NEW_VM_NAME{suffix}", "pip": f"pip-$NEW_VM_NAME{suffix}"})
    return out


def _move_preflight(a, c, disks):
    vm = a["vm"]
    providers = ["Microsoft.Compute", "Microsoft.Network"]
    if a["autoShutdown"]:
        providers.append("Microsoft.DevTestLab")
    if a.get("dataCollectionRules"):
        providers.append("Microsoft.Insights")
    if a.get("maintenanceConfigurations"):
        providers.append("Microsoft.Maintenance")
    if a.get("backup"):
        providers.append("Microsoft.RecoveryServices")
    names = _move_names(a)
    lines = [
        'az account set --subscription "$TGT_SUB"',
        "FAIL=0",
        'fail() { echo "ERROR: $*" >&2; FAIL=1; }',
        "",
        "# Target resource group and resource providers",
        'az group show -n "$TGT_RG" --query location -o tsv || fail "resource group $TGT_RG not found in $TGT_SUB"',
        f'for NS in {" ".join(providers)}; do',
        '  STATE=$(az provider show -n "$NS" --query registrationState -o tsv)',
        '  echo "Provider $NS: $STATE"; [ "$STATE" = "Registered" ] || fail "register it: az provider register -n $NS"',
        "done",
    ]
    if vm.get("encryptionAtHost"):
        lines += [
            'STATE=$(az feature show --namespace Microsoft.Compute --name EncryptionAtHost --query properties.state -o tsv 2>/dev/null || true)',
            'echo "Feature EncryptionAtHost: $STATE"; [ "$STATE" = "Registered" ] || fail "register the EncryptionAtHost feature in $TGT_SUB"',
        ]
    lines += [
        "",
        "# Names must be free in the target (or left by a previous attempt of this migration)",
        'check_free() {',
        '  local TAG',
        '  TAG=$(az resource show -g "$TGT_RG" --resource-type "$1" -n "$2" --query \'tags."avd-migrated-from"\' -o tsv 2>/dev/null) || return 0',
        '  if [ "$TAG" = "$VM_ID" ]; then echo "$2 exists (previous attempt of this migration) - reused"; else fail "$1 $2 already exists in $TGT_RG"; fi',
        '}',
        'check_free Microsoft.Compute/virtualMachines "$NEW_VM_NAME"',
    ]
    lines += [f'check_free Microsoft.Compute/disks "{d["name"]}-$TGT_LOCATION"' for d in disks]
    for n in names:
        lines.append(f'check_free Microsoft.Network/networkInterfaces "{n["name"]}"')
        if any(cfg.get("publicIp") for cfg in n["nic"]["ipConfigurations"]):
            lines.append(f'check_free Microsoft.Network/publicIPAddresses "{n["pip"]}"')
    ip_count = sum(len(n["ipConfigurations"]) or 1 for n in a["nics"]) or 1
    lines += [
        "",
        "# Free addresses in the target subnet (Azure reserves 5 per subnet)",
        'SUBNET=$(az network vnet subnet show --ids "$TGT_SUBNET_ID" -o json)',
        "PREFIX=$(echo \"$SUBNET\" | jq -r '.addressPrefix // .addressPrefixes[0]')",
        "USED=$(echo \"$SUBNET\" | jq '(.ipConfigurations // []) | length')",
        'FREE=$(( (1 << (32 - ${PREFIX#*/})) - 5 - USED ))',
        f'echo "Subnet $PREFIX: $USED addresses used, $FREE free, {ip_count} needed"',
        f'[ "$FREE" -ge {ip_count} ] || fail "not enough free addresses in $TGT_SUBNET_ID"',
    ]
    if any(d.get("diskEncryptionSetId") for d in disks):
        lines += [
            "",
            "# Customer-managed keys: the disk encryption set must be in the target region",
            'DES_LOC=$(az disk-encryption-set show --ids "$TGT_DES_ID" --query location -o tsv) || fail "TGT_DES_ID not found"',
            '[ "$DES_LOC" = "$TGT_LOCATION" ] || fail "disk encryption set is in $DES_LOC, not $TGT_LOCATION"',
        ]
    for uami in vm.get("userAssignedIdentities") or []:
        lines.append(f'az identity show --ids "{uami}" --query name -o tsv || fail "user-assigned identity {parse_id(uami)["name"]} not readable"')
    if vm.get("plan"):
        p = vm["plan"]
        terms = f'--publisher "{p["publisher"]}" --offer "{p["product"]}" --plan "{p["name"]}"'
        lines += [
            "",
            "# Marketplace plan of the source image: accept its terms in the target subscription",
            f'if [ "$(az vm image terms show {terms} --query accepted -o tsv)" != "true" ]; then',
            f'  az vm image terms accept {terms} -o none || fail "cannot accept the marketplace terms"',
            "fi",
        ]
    lines += [
        "",
        "# Azure Policy and resource checks: validate (nothing is created) a NIC and a disk like the ones the move creates",
        f"jq -n --arg loc \"$TGT_LOCATION\" --arg subnet \"$TGT_SUBNET_ID\" --arg des \"${{TGT_DES_ID:-}}\" --arg zone \"${{TGT_ZONE:-}}\" "
        f"--arg sku {shlex.quote(next((d.get('sku') for d in disks if d['role'] == 'OS disk'), None) or 'Premium_LRS')} "
        f"--argjson tags {shlex.quote(json.dumps({**{k: v for k, v in (vm.get('tags') or {}).items()}, 'avd-migrated-from': vm['id']}))} '",
        '{"$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#", contentVersion: "1.0.0.0", resources: [',
        ' {type: "Microsoft.Network/networkInterfaces", apiVersion: "2024-05-01", name: "avdmig-validate-nic", location: $loc, tags: $tags,',
        '  properties: {ipConfigurations: [{name: "ipconfig1", properties: {subnet: {id: $subnet}}}]}},',
        ' ({type: "Microsoft.Compute/disks", apiVersion: "2024-03-02", name: "avdmig-validate-disk", location: $loc, tags: $tags, sku: {name: $sku},',
        '  properties: {creationData: {createOption: "Empty"}, diskSizeGB: 4}}',
        '  + (if $zone != "" and ($sku | endswith("ZRS") | not) then {zones: [$zone]} else {} end)',
        '  | if $des != "" then .properties.encryption = {type: "EncryptionAtRestWithCustomerKey", diskEncryptionSetId: $des} else . end)]}\' > validate.json',
        'az deployment group validate -g "$TGT_RG" --template-file validate.json --query properties.provisioningState -o tsv || fail "Azure rejected the target resources (policy, quota or parameters) - see above"',
        "rm -f validate.json",
        "",
        '[ "$FAIL" = 0 ] || { echo "Pre-flight failed: fix the errors above, then retry this step" >&2; exit 1; }',
        'echo "Pre-flight OK"',
    ]
    return lines


_PREPARE_PS1 = r"""param([string]$MovePagefile = "false")
$tpm = Get-Tpm
"TPM present=$($tpm.TpmPresent) ready=$($tpm.TpmReady) lockedOut=$($tpm.LockedOut)"
if ($tpm.LockedOut) { "VTPM-LOCKED: Azure refuses to create a VM from a disk whose vTPM is locked out - clear the lockout first" }
foreach ($v in Get-BitLockerVolume) {
  "BitLocker $($v.MountPoint): $($v.VolumeStatus), protection $($v.ProtectionStatus), protectors $(($v.KeyProtector.KeyProtectorType) -join ',')"
  if ($v.ProtectionStatus -ne 'On') { continue }
  $rp = $v.KeyProtector | Where-Object KeyProtectorType -eq 'RecoveryPassword' | Select-Object -First 1
  if (-not $rp) {
    $v = Add-BitLockerKeyProtector -MountPoint $v.MountPoint -RecoveryPasswordProtector -WarningAction SilentlyContinue
    $rp = $v.KeyProtector | Where-Object KeyProtectorType -eq 'RecoveryPassword' | Select-Object -First 1
  }
  try { BackupToAAD-BitLockerKeyProtector -MountPoint $v.MountPoint -KeyProtectorId $rp.KeyProtectorId -ErrorAction Stop | Out-Null; "  recovery password $($rp.KeyProtectorId) escrowed to Entra ID" }
  catch {
    try { Backup-BitLockerKeyProtector -MountPoint $v.MountPoint -KeyProtectorId $rp.KeyProtectorId -ErrorAction Stop | Out-Null; "  recovery password $($rp.KeyProtectorId) escrowed to Active Directory" }
    catch { "  WARNING: recovery password $($rp.KeyProtectorId) could not be escrowed - save it before continuing" }
  }
}
if ($MovePagefile -eq "true") {
  $cs = Get-CimInstance Win32_ComputerSystem
  if ($cs.AutomaticManagedPagefile) { Set-CimInstance -InputObject $cs -Property @{AutomaticManagedPagefile = $false} }
  Get-CimInstance Win32_PageFileSetting | Remove-CimInstance
  New-CimInstance -ClassName Win32_PageFileSetting -Property @{Name = 'C:\pagefile.sys'; InitialSize = 0; MaximumSize = 0} | Out-Null
  "Page file moved to C:\pagefile.sys (system managed) - effective at the next boot"
}
"Volumes (check the same letters on the new VM):"
Get-Volume | Where-Object DriveLetter | Sort-Object DriveLetter | Format-Table DriveLetter, FileSystemLabel, @{n = 'SizeGB'; e = {[math]::Round($_.Size / 1GB)}} -AutoSize | Out-String
dsregcmd /status | Select-String 'AzureAdJoined|DomainJoined|DeviceId|TpmProtected'"""

_VALIDATE_PS1 = r"""$out = @()
$out += (dsregcmd /status | Select-String 'AzureAdJoined|DomainJoined|DeviceId|TpmProtected|DeviceAuthStatus' | ForEach-Object { $_.Line.Trim() })
foreach ($v in Get-BitLockerVolume) {
  $out += "BitLocker $($v.MountPoint): $($v.VolumeStatus), protection $($v.ProtectionStatus)"
  if ($v.VolumeStatus -eq 'FullyEncrypted' -and $v.ProtectionStatus -eq 'Off') { Resume-BitLocker -MountPoint $v.MountPoint | Out-Null; $out += "  protection resumed" }
}
$cs = Get-CimInstance Win32_ComputerSystem
if ($cs.PartOfDomain) {
  $ok = Test-ComputerSecureChannel -ErrorAction SilentlyContinue
  $out += "Domain $($cs.Domain) secure channel: $ok"
  if (-not $ok) { $out += "CHECK-FAILED: domain secure channel broken - check DNS and routing to the domain controllers from the target VNet" }
}
$paths = @()
foreach ($key in 'HKLM:\SOFTWARE\FSLogix\Profiles', 'HKLM:\SOFTWARE\Policies\FSLogix\ODFC') {
  $p = Get-ItemProperty $key -ErrorAction SilentlyContinue
  if ($p) { $paths += @($p.VHDLocations) + @($p.CCDLocations) | Where-Object { $_ } }
}
foreach ($share in ($paths | ForEach-Object { [regex]::Matches($_, '\\\\[^\\;,]+') | ForEach-Object Value } | Select-Object -Unique)) {
  $h = $share.TrimStart('\')
  $t = Test-NetConnection $h -Port 445 -WarningAction SilentlyContinue
  $out += "FSLogix $share -> $($t.RemoteAddress):445 reachable=$($t.TcpTestSucceeded)"
  if (-not $t.TcpTestSucceeded) { $out += "CHECK-FAILED: $share unreachable - check the storage firewall/private endpoint and DNS for the target VNet" }
}
if (-not $paths) { $out += "No FSLogix profile location configured" }
if ($cs.PartOfDomain) {
  try { $dns = Resolve-DnsName "_ldap._tcp.dc._msdcs.$($cs.Domain)" -Type SRV -ErrorAction Stop; $out += "DNS: $(@($dns | Where-Object Type -eq 'SRV').Count) domain controller SRV record(s) for $($cs.Domain)" }
  catch { $out += "CHECK-FAILED: DNS cannot resolve the domain controllers of $($cs.Domain) - set the VNet DNS servers / resolver for the target VNet" }
  $dc = nltest /dsgetdc:$($cs.Domain) 2>&1
  $out += "Domain controller: $((($dc | Select-String 'DC: ') -join '').Trim())"
}
foreach ($h in 'login.microsoftonline.com', 'rdbroker.wvd.microsoft.com') {
  try { Resolve-DnsName $h -ErrorAction Stop | Out-Null; $t = Test-NetConnection $h -Port 443 -WarningAction SilentlyContinue; $ok = $t.TcpTestSucceeded } catch { $ok = $false }
  $out += "$h`:443 reachable=$ok"
  if (-not $ok) { $out += "CHECK-FAILED: $h unreachable - check DNS, the NAT gateway / firewall and the AVD required URLs from the target VNet" }
}
$out += "AVD agent services: " + ((Get-Service RDAgentBootLoader, RDAgent -ErrorAction SilentlyContinue | ForEach-Object { "$($_.Name)=$($_.Status)" }) -join ', ')
$out -join "`n" """


def _move_network(a, c):
    """NSG copies, ASGs, public IPs and NICs in the target (reused when the target is in the same region and subscription)."""
    vm = a["vm"]
    same_place = c["targetLocation"] == vm["location"] and c["hostPool"]["subscriptionId"] == vm["subscriptionId"]
    accel_ok = (c.get("targetSku") or {}).get("acceleratedNetworking", True)
    lines = ['az account set --subscription "$TGT_SUB"']
    nsg_map = {}
    for nsg_id in dict.fromkeys(n["nsgId"] for n in a["nics"] if n.get("nsgId")):
        if same_place:
            nsg_map[nsg_id] = f'"{nsg_id}"'
            continue
        name = f'{parse_id(nsg_id)["name"]}-$TGT_LOCATION'
        nsg_map[nsg_id] = f'"{name}"'
        lines += [
            "",
            f"# Copy of NSG {parse_id(nsg_id)['name']} (NSGs are regional); rules that use application security groups point to copies in $TGT_RG",
            f'SRC_NSG=$(az rest --method get --url "$ARM{nsg_id}?api-version=2024-05-01" -o json)',
            "for ASG in $(echo \"$SRC_NSG\" | jq -r '[.properties.securityRules[].properties | (.sourceApplicationSecurityGroups // []) + (.destinationApplicationSecurityGroups // []) | .[].id | split(\"/\") | last] | unique[]'); do",
            '  az network asg create -g "$TGT_RG" -n "$ASG" -l "$TGT_LOCATION" --tags avd-migrated-from="$VM_ID" -o none',
            "done",
            "echo \"$SRC_NSG\" | jq --arg loc \"$TGT_LOCATION\" --arg vm \"$VM_ID\" --arg rg \"/subscriptions/$TGT_SUB/resourceGroups/$TGT_RG\" '",
            '  {location: $loc, tags: ((.tags // {}) + {"avd-migrated-from": $vm}), properties: {securityRules: [.properties.securityRules[] | {name,',
            '   properties: (.properties | del(.provisioningState) | walk(if type == "object" and has("id") and (.id | test("/applicationSecurityGroups/"; "i"))',
            "     then {id: ($rg + \"/providers/Microsoft.Network/applicationSecurityGroups/\" + (.id | split(\"/\") | last))} else . end))}]}}' > nsg.json",
            f'az rest --method put --url "$ARM/subscriptions/$TGT_SUB/resourceGroups/$TGT_RG/providers/Microsoft.Network/networkSecurityGroups/{name}?api-version=2024-05-01" --body @nsg.json -o none',
            "rm -f nsg.json",
        ]
    for n in _move_names(a):
        nic = n["nic"]
        cfgs = nic["ipConfigurations"] or [{}]
        first = cfgs[0]
        opts = [f'--subnet "$TGT_SUBNET_ID"', f'--accelerated-networking {"true" if nic.get("acceleratedNetworking") and accel_ok else "false"}']
        if nic.get("ipForwarding"):
            opts.append("--ip-forwarding true")
        if nic.get("dnsServers"):
            opts.append("--dns-servers " + " ".join(nic["dnsServers"]))
        if nic.get("nsgId"):
            opts.append(f'--network-security-group {nsg_map[nic["nsgId"]]}')
        if first.get("asgIds"):
            if same_place:
                opts.append("--asgs " + " ".join(f'"{g}"' for g in first["asgIds"]))
            else:
                asgs = [parse_id(g)["name"] for g in first["asgIds"]]
                lines += [f'az network asg create -g "$TGT_RG" -n "{g}" -l "$TGT_LOCATION" --tags avd-migrated-from="$VM_ID" -o none' for g in asgs]
                opts.append("--asgs " + " ".join(f'"{g}"' for g in asgs))
        if first.get("lbPools") and same_place:
            opts.append("--lb-address-pools " + " ".join(f'"{p}"' for p in first["lbPools"]))
        lines.append("")
        if any(cfg.get("publicIp") for cfg in cfgs):
            lines += [f'# Source public IP {first.get("publicIp", {}).get("address") if first.get("publicIp") else ""} - the new one gets another address',
                      f'az network public-ip create -g "$TGT_RG" -n "{n["pip"]}" -l "$TGT_LOCATION" --sku Standard --allocation-method Static '
                      f'--tags avd-migrated-from="$VM_ID" -o none']
            if first.get("publicIp"):
                opts.append(f'--public-ip-address "{n["pip"]}"')
        lines.append(f'az network nic create -g "$TGT_RG" -n "{n["name"]}" -l "$TGT_LOCATION" {" ".join(opts)} \\')
        lines.append(f'  {_tag_args(nic.get("tags"))} -o none')
        for i, cfg in enumerate(cfgs[1:], start=2):
            lines.append(f'az network nic ip-config create -g "$TGT_RG" --nic-name "{n["name"]}" -n "{cfg.get("name") or f"ipconfig{i}"}" --subnet "$TGT_SUBNET_ID" -o none')
    lines += ["", f'az network nic list -g "$TGT_RG" --query "[?tags.\\"avd-migrated-from\\"==\'$VM_ID\'].{{name:name, ip:ipConfigurations[0].privateIPAddress, accel:enableAcceleratedNetworking}}" -o table']
    return lines


def _move_create(a, c, disks, cross_region):
    vm = a["vm"]
    os_disk = next(d for d in disks if d["role"] == "OS disk")
    create = []
    for d in disks:
        tag = _disk_tag(d)
        source = (f'"snap-$VM_NAME-{tag}-$TGT_LOCATION"' if cross_region
                  else f'"/subscriptions/$SRC_SUB/resourceGroups/$VM_RG/providers/Microsoft.Compute/snapshots/snap-$VM_NAME-{tag}"')
        extra = ""
        if d["role"] == "OS disk":
            # No --security-type here: Azure rejects it for CreateOption Copy; the disk inherits it (and the vTPM state) from the snapshot.
            extra = f" --hyper-v-generation {vm['hyperVGeneration']} --os-type Windows"
        zone = "" if (d.get("sku") or "").endswith("ZRS") else ' ${TGT_ZONE:+--zone "$TGT_ZONE"}'
        des = ' ${TGT_DES_ID:+--disk-encryption-set "$TGT_DES_ID" --encryption-type EncryptionAtRestWithCustomerKey}' if d.get("diskEncryptionSetId") else ""
        create.append(f'az disk show -g "$TGT_RG" -n "{d["name"]}-$TGT_LOCATION" -o none 2>/dev/null || \\')
        create.append(f'  az disk create -g "$TGT_RG" -n "{d["name"]}-$TGT_LOCATION" -l "$TGT_LOCATION" --sku {d.get("sku") or "Premium_LRS"} '
                      f'--source {source}{extra}{zone}{des} {_tag_args(d.get("tags"))} -o none')
    identities = " ".join(["'[system]'"] + [f'"{u}"' for u in vm.get("userAssignedIdentities") or []])
    nic_names = " ".join(f'"{n["name"]}"' for n in _move_names(a))
    vm_create = [
        f'az vm create -g "$TGT_RG" -n "$NEW_VM_NAME" -l "$TGT_LOCATION" --size "$TGT_SIZE" --nics {nic_names} \\',
        f'  --attach-os-disk "{os_disk["name"]}-$TGT_LOCATION" --os-type windows --assign-identity {identities} \\',
        '  ${TGT_ZONE:+--zone "$TGT_ZONE"} ${TGT_AVSET_ID:+--availability-set "$TGT_AVSET_ID"} ${TGT_PPG_ID:+--ppg "$TGT_PPG_ID"} \\',
        '  ${TGT_HOST_GROUP_ID:+--host-group "$TGT_HOST_GROUP_ID"} ${TGT_CRG_ID:+--capacity-reservation-group "$TGT_CRG_ID"} \\',
    ]
    if vm["securityType"] == "TrustedLaunch":
        vm_create.append("  --security-type TrustedLaunch --enable-secure-boot true --enable-vtpm true \\")
    if vm.get("licenseType"):
        vm_create.append(f"  --license-type {vm['licenseType']} \\")
    if vm.get("plan"):
        p = vm["plan"]
        vm_create.append(f'  --plan-name "{p["name"]}" --plan-publisher "{p["publisher"]}" --plan-product "{p["product"]}" \\')
    if vm.get("encryptionAtHost"):
        vm_create.append("  --encryption-at-host true \\")
    if vm.get("diskControllerType") == "NVMe":
        vm_create.append("  --disk-controller-type NVMe \\")
    vm_tags = dict(vm.get("tags") or {})
    if vm.get("adminUsername"):
        # A VM created from an attached OS disk has no osProfile, so the portal cannot show the local admin.
        vm_tags["localAdminUsername"] = vm["adminUsername"]
    vm_create.append(f"  {_tag_args(vm_tags)} -o table")
    attach = [f'az vm disk attach -g "$TGT_RG" --vm-name "$NEW_VM_NAME" --name "{d["name"]}-$TGT_LOCATION" --lun {_lun(d)} --caching {d.get("caching") or "None"} -o none'
              for d in disks if d["role"] != "OS disk"]
    return (['az account set --subscription "$TGT_SUB"'] + _guarded_create(create + vm_create + attach)
            + ['NEW_VM_ID=$(az vm show -g "$TGT_RG" -n "$NEW_VM_NAME" --query id -o tsv)', 'az vm get-instance-view --ids "$NEW_VM_ID" --query "instanceView.statuses[].displayStatus" -o tsv'])


def _move_configure(a, c):
    """Everything attached to the source VM resource by other providers, re-applied to the new VM (best effort, warnings only)."""
    vm = a["vm"]
    lines = ['az account set --subscription "$TGT_SUB"', 'NEW_VM_ID=$(az vm show -g "$TGT_RG" -n "$NEW_VM_NAME" --query id -o tsv)', "WARN=0",
             'warn() { echo "WARNING: $*"; WARN=1; }']
    if (vm.get("bootDiagnostics") or {}).get("enabled"):
        lines += ["", "# Boot diagnostics (managed storage)", 'az vm boot-diagnostics enable --ids "$NEW_VM_ID" -o none || warn "boot diagnostics"']
    exts = [e["name"] for e in a["extensions"] if (e.get("type") or "").lower() not in RUNBOOK_EXTENSIONS]
    if exts:
        lines += [
            "",
            "# VM extensions of the source (public settings copied; protected settings cannot be read and must be re-entered)",
            f'for EXT in {" ".join(shlex.quote(x) for x in exts)}; do',
            '  E=$(az vm extension show --subscription "$SRC_SUB" -g "$VM_RG" --vm-name "$VM_NAME" -n "$EXT" -o json) || { warn "extension $EXT not readable"; continue; }',
            "  echo \"$E\" | jq '.settings // {}' > ext-settings.json",
            '  az vm extension set --ids "$NEW_VM_ID" --extension-instance-name "$EXT" --settings @ext-settings.json \\',
            "    --publisher \"$(echo \"$E\" | jq -r .publisher)\" --name \"$(echo \"$E\" | jq -r '.typePropertiesType // .virtualMachineExtensionType')\" \\",
            '    --version "$(echo "$E" | jq -r .typeHandlerVersion)" -o none || warn "extension $EXT (re-add it manually if it needs protected settings)"',
            "done",
            "rm -f ext-settings.json",
        ]
    if any((e.get("type") or "").lower() == "mde.windows" for e in a["extensions"]):
        lines.append("# MDE.Windows is not copied: Defender for Servers onboards the new VM automatically")
    for d in a.get("dataCollectionRules") or []:
        body = {"properties": {"dataCollectionRuleId": d["ruleId"]} if d.get("ruleId") else {"dataCollectionEndpointId": d["endpointId"]}}
        lines += ["", f"# Azure Monitor data collection association {d['name']}",
                  f'az rest --method put --url "$ARM$NEW_VM_ID/providers/Microsoft.Insights/dataCollectionRuleAssociations/{d["name"]}?api-version=2022-06-01" \\',
                  f"  --body {shlex.quote(json.dumps(body))} -o none || warn \"data collection association {d['name']}\""]
    for m in a.get("maintenanceConfigurations") or []:
        body = json.dumps({"location": "__LOC__", "properties": {"maintenanceConfigurationId": m["configId"]}}).replace("__LOC__", "$TGT_LOCATION")
        lines += ["", f"# Update Manager schedule {parse_id(m['configId'])['name']}",
                  f'az rest --method put --url "$ARM$NEW_VM_ID/providers/Microsoft.Maintenance/configurationAssignments/{m["name"]}?api-version=2023-04-01" \\',
                  f'  --body "{json.dumps(body)[1:-1]}" -o none || warn "maintenance configuration {m["name"]}"']
    if vm.get("patchMode") and vm["patchMode"] != "AutomaticByOS":
        lines.append(f"# Source patch mode {vm['patchMode']} cannot be set on a VM attached to an existing OS disk (no OS profile) - Windows Update settings inside the OS are unchanged")
    if a["autoShutdown"]:
        lines += ["", "# Auto-shutdown schedule"] + [f'{x} || warn "auto-shutdown schedule"' if x.startswith("az rest --method put") else x
                                                   for x in _shutdown_script(a["autoShutdown"])]
    if a.get("backup"):
        lines += [
            "",
            f"# Azure Backup (source vault {parse_id(a['backup']['vaultId'])['name']}, policy {a['backup']['policyName']}) - the vault must be in the VM region",
            'if [ -n "$TGT_BACKUP_VAULT_ID" ]; then',
            '  az backup protection enable-for-vm --subscription "$(echo "$TGT_BACKUP_VAULT_ID" | cut -d/ -f3)" --resource-group "$(echo "$TGT_BACKUP_VAULT_ID" | cut -d/ -f5)" \\',
            '    --vault-name "${TGT_BACKUP_VAULT_ID##*/}" --vm "$NEW_VM_ID" --policy-name "$TGT_BACKUP_POLICY" -o none || warn "backup protection"',
            "else",
            '  warn "backup not enabled: set TGT_BACKUP_VAULT_ID to a Recovery Services vault in $TGT_LOCATION"',
            "fi",
        ]
    if a.get("identityGrants"):
        lines += ["", "# Roles granted to the source VM's system-assigned identity, granted to the new identity",
                  'NEW_PRINCIPAL=$(az vm show --ids "$NEW_VM_ID" --query identity.principalId -o tsv)']
        for g in a["identityGrants"]:
            lines.append(f'az role assignment create --assignee-object-id "$NEW_PRINCIPAL" --assignee-principal-type ServicePrincipal '
                         f'--role "{g["roleDefinitionId"].split("/")[-1]}" --scope "{g["scope"]}" -o none || warn "role {g["role"]} on {g["scope"]}"')
        lines.append("# Key Vault access policies (non-RBAC vaults) and grants in other subscriptions are not listed: re-create them for the new identity")
    lines += ["", '[ "$WARN" = 0 ] && echo "Configuration re-applied" || echo "Done with warnings: follow up the WARNING lines manually"']
    return lines


def _move_validate(a):
    vm = a["vm"]
    devices = (a.get("entraDevice") or {}).get("devices") or []
    managed = any(d.get("isManaged") for d in devices)
    lines = [
        'az account set --subscription "$TGT_SUB"',
        'NEW_VM_ID=$(az vm show -g "$TGT_RG" -n "$NEW_VM_NAME" --query id -o tsv)',
        "cat > validate.ps1 <<'PS1'", _VALIDATE_PS1, "PS1",
        'check() { az vm run-command invoke --ids "$NEW_VM_ID" --command-id RunPowerShellScript --scripts @validate.ps1 --query "value[].message" -o tsv; }',
        "OUT=$(check); echo \"$OUT\"",
    ]
    if vm["joinType"] == "Entra ID":
        settings = " --settings '{\"mdmId\":\"0000000a-0000-0000-c000-000000000000\"}'" if managed else ""
        lines += [
            "",
            "# The vTPM state travels with the OS disk, so the Entra join normally survives. If it does not, re-join:",
            'if ! grep -q "AzureAdJoined : YES" <<< "$OUT" || grep -q "DeviceAuthStatus : FAILED" <<< "$OUT"; then',
            '  echo "Entra join is not healthy on the new VM - re-joining"',
            '  az vm run-command invoke --ids "$NEW_VM_ID" --command-id RunPowerShellScript --scripts "dsregcmd /leave" --query "value[0].message" -o tsv',
            "  # The old device object blocks a join with the same name (0x801c0083): delete it (Cloud Device Administrator)",
            '  for DEV in $(az rest --method get --url "https://graph.microsoft.com/v1.0/devices?\\$filter=displayName eq \'$COMPUTER_NAME\'" --query "value[].id" -o tsv); do',
            '    az rest --method delete --url "https://graph.microsoft.com/v1.0/devices/$DEV" || { echo "ERROR: cannot delete Entra device $DEV - ask a Cloud Device Administrator to delete it, then retry this step" >&2; exit 1; }',
            "  done",
            f'  az vm extension set --ids "$NEW_VM_ID" --publisher Microsoft.Azure.ActiveDirectory --name AADLoginForWindows --version 2.0{settings} -o none',
            '  az vm restart --ids "$NEW_VM_ID"',
            "  OUT=$(check); echo \"$OUT\"",
            '  grep -q "AzureAdJoined : YES" <<< "$OUT" || { echo "ERROR: the new VM is still not Entra joined" >&2; exit 1; }',
            "fi",
        ]
    elif any(d.get("trustType") == "ServerAd" for d in devices):
        lines += [
            "",
            "# Hybrid joined: if the Entra registration is lost, trigger the automatic device join",
            'if ! grep -q "AzureAdJoined : YES" <<< "$OUT"; then',
            '  az vm run-command invoke --ids "$NEW_VM_ID" --command-id RunPowerShellScript --scripts "schtasks /run /tn \'\\Microsoft\\Windows\\Workplace Join\\Automatic-Device-Join\'" -o none',
            '  echo "Hybrid join triggered - it completes after the next Entra Connect sync"',
            "fi",
        ]
    lines += [
        "rm -f validate.ps1",
        'if grep -q "CHECK-FAILED" <<< "$OUT"; then echo "ERROR: fix the failed checks before moving the users (the source is still intact)" >&2; exit 1; fi',
    ]
    return lines


def _move_rollback():
    return [
        "# 1. Take the new VM out of service (kept for analysis - delete it later)",
        'az account set --subscription "$TGT_SUB"',
        'NEW_SH=$(az rest --method get --url "$ARM$TGT_HP_ID/sessionHosts?api-version=$API" -o json \\',
        "  | jq -r --arg n \"${COMPUTER_NAME,,}\" '.value[].name | split(\"/\")[1] | ascii_downcase as $h | select($h == $n or ($h | startswith($n + \".\")))' | head -1)",
        'if [ -n "$NEW_SH" ]; then az rest --method delete --url "$ARM$TGT_HP_ID/sessionHosts/$NEW_SH?api-version=$API&force=true"; fi',
        'if az vm show -g "$TGT_RG" -n "$NEW_VM_NAME" --query id -o none 2>/dev/null; then az vm deallocate -g "$TGT_RG" -n "$NEW_VM_NAME"; fi',
        "",
        "# 2. Start the source VM and put it back in the source host pool",
        'az account set --subscription "$SRC_SUB"',
        'az vm start --ids "$VM_ID"',
        'if ! az rest --method get --url "$ARM$SRC_HP_ID/sessionHosts/$SESSION_HOST?api-version=$API" -o none 2>/dev/null; then',
        '  echo "The session host was removed from the source pool - re-registering"',
        '  TGT_SUB="$SRC_SUB"; TGT_HP_ID="$SRC_HP_ID"',
        *_token_lines(), *_reregister_script_lines("$VM_ID"),
        '  az account set --subscription "$SRC_SUB"',
        '  for i in $(seq 1 20); do az rest --method get --url "$ARM$SRC_HP_ID/sessionHosts/$SESSION_HOST?api-version=$API" -o none 2>/dev/null && break; sleep 30; done',
        "fi",
        'az rest --method patch --url "$ARM$SRC_HP_ID/sessionHosts/$SESSION_HOST?api-version=$API" --body \'{"properties":{"allowNewSession":true}}\' -o none',
        'az rest --method get --url "$ARM$SRC_HP_ID/sessionHosts/$SESSION_HOST?api-version=$API" --query "{host:name, status:properties.status, allowNewSession:properties.allowNewSession}" -o table',
        'echo "Rollback done. If step \'Validate\' re-joined Entra ID, the source VM must be re-joined too (its device object was deleted)."',
    ]


def _move(a, c):
    vm = a["vm"]
    disks = [d for d in a["disks"] if d.get("id")]
    if not next((d for d in disks if d["role"] == "OS disk"), None):
        return ["> ⛔ The OS disk is unmanaged: convert it to managed disks first (`az vm convert`), then re-run the assessment."]
    cross_region = c["targetLocation"] != vm["location"]
    move_pagefile = (vm.get("tempDiskMb") or 0) > 0 and (c.get("targetSku") or {}).get("tempDiskMb", 1) == 0

    snap = ['az account set --subscription "$SRC_SUB"', 'az vm deallocate --ids "$VM_ID"', ""]
    copy = ['az account set --subscription "$TGT_SUB"']
    for d in disks:
        tag = _disk_tag(d)
        snap.append(f'az snapshot create -g "$VM_RG" -n "snap-$VM_NAME-{tag}" --source "{d["id"]}" --incremental true -o none')
        des = ' ${TGT_DES_ID:+--disk-encryption-set "$TGT_DES_ID" --encryption-type EncryptionAtRestWithCustomerKey}' if d.get("diskEncryptionSetId") else ""
        copy += [
            f'SRC_SNAP=$(az snapshot show --subscription "$SRC_SUB" -g "$VM_RG" -n "snap-$VM_NAME-{tag}" --query id -o tsv)',
            f'az snapshot create -g "$TGT_RG" -n "snap-$VM_NAME-{tag}-$TGT_LOCATION" -l "$TGT_LOCATION" --source "$SRC_SNAP" --incremental true --copy-start true{des} -o none',
            f'while PCT=$(az snapshot show -g "$TGT_RG" -n "snap-$VM_NAME-{tag}-$TGT_LOCATION" --query "completionPercent" -o tsv | cut -d. -f1); [ "$PCT" != "100" ]; do echo "$(date +%H:%M:%S) copy of snap-$VM_NAME-{tag}-$TGT_LOCATION: ${{PCT:-0}}%"; sleep 60; done',
        ]
    cleanup = ['az account set --subscription "$SRC_SUB"']
    cleanup += [f'az snapshot delete -g "$VM_RG" -n "snap-$VM_NAME-{_disk_tag(d)}"' for d in disks]
    if cross_region:
        cleanup += ['az account set --subscription "$TGT_SUB"']
        cleanup += [f'az snapshot delete -g "$TGT_RG" -n "snap-$VM_NAME-{_disk_tag(d)}-$TGT_LOCATION"' for d in disks]

    prepare = [
        'az account set --subscription "$SRC_SUB"',
        'az vm start --ids "$VM_ID"',
        "cat > prepare.ps1 <<'PS1'", _PREPARE_PS1, "PS1",
        f'OUT=$(az vm run-command invoke --ids "$VM_ID" --command-id RunPowerShellScript --scripts @prepare.ps1 --parameters "MovePagefile={str(move_pagefile).lower()}" --query "value[].message" -o tsv)',
        'echo "$OUT"; rm -f prepare.ps1',
        'if grep -q "VTPM-LOCKED" <<< "$OUT"; then exit 1; fi',
    ]

    n = iter(range(1, 100))
    steps = [
        f"### Step {next(n)} - Pre-flight checks in the target",
        "Resource providers, free names, subnet addresses, disk encryption set, marketplace terms, and an Azure Policy validation "
        "of the target resources. Nothing is created (except accepting the marketplace terms, if any).",
        _code(_move_preflight(a, c, disks)),
    ]
    steps += _drain_steps(next(n))
    steps += [
        f"### Step {next(n)} - Prepare the guest OS",
        "Checks the vTPM (a locked vTPM makes Azure refuse the disk), escrows the BitLocker recovery passwords, "
        + ("moves the page file to C: (the target size has no temporary disk), " if move_pagefile else "")
        + "and records the drive letters. The vTPM state travels with the OS disk, so BitLocker and the Entra join keys survive the move.",
        _code(prepare),
        f"### Step {next(n)} - Stop the VM and snapshot every disk", _code(snap),
    ]
    if cross_region:
        steps += [f"### Step {next(n)} - Copy the snapshots to the target region",
                  "Incremental snapshot copy across regions (and subscriptions of the same tenant). It can take a while: the progress is printed every minute.",
                  _code(copy)]
    steps += [
        f"### Step {next(n)} - Re-create the network in the target", _code(_move_network(a, c)),
        f"### Step {next(n)} - Re-create the disks and the VM",
        "Same security type, license, plan, identities, tags, zone and placement as the source (TGT_* variables). "
        + ("The disks are created directly from the source snapshots (same region)." if not cross_region else ""),
        _code(_move_create(a, c, disks, cross_region)),
        f"### Step {next(n)} - Re-apply the VM configuration",
        "Extensions, monitoring, update schedules, auto-shutdown, backup and the roles of the VM identity. Failures are reported as warnings.",
        _code(_move_configure(a, c)),
        f"### Step {next(n)} - Validate identity, BitLocker and connectivity",
        "Runs inside the new VM before any user is moved: Entra/domain join and secure channel, DNS and domain controllers, BitLocker protection, "
        "FSLogix share reachability, AVD/Entra endpoints and agent services from the target network. Application dependencies are tested by the user sign-in in 'Verify'.",
        _code(_move_validate(a)),
        f"### Step {next(n)} - Move the AVD registration to the target host pool",
        _code(_remove_source_lines() + [""] + _token_lines() + [""] + _reregister_script_lines("$NEW_VM_ID")),
    ]
    verify = _verify_lines("$COMPUTER_NAME") + [
        'az rest --method get --url "$ARM$TGT_HP_ID/sessionHosts/$NEW_SH?api-version=$API" \\',
        "  --query \"properties.sessionHostHealthCheckResults[?healthCheckResult!='HealthCheckSucceeded'].{check:healthCheckName, result:healthCheckResult}\" -o table",
        "# Then sign in with a test user and check the profile, drive letters and applications.",
    ]
    steps += [f"### Step {next(n)} - Verify", _code(verify)]
    steps += _access_steps(next(n), a, c, "$NEW_VM_ID", "$COMPUTER_NAME")
    steps += _decommission(next(n), a, identity_kept=True)
    steps += [f"### Step {next(n)} - Clean up the migration snapshots",
              "Only once the new VM has been validated for a while: the snapshots are the last way back.", _code(cleanup)]
    steps += ["### Rollback",
              "Until the decommission step the source VM is only deallocated. The script below takes the new VM out of service "
              "(deallocated, not deleted), starts the source VM and puts it back in the source host pool.",
              _code(_move_rollback())]
    return steps


def _arm_lines():
    """`arm METHOD PATH [BODY]`: ARM REST call through curl that follows long-running operations (az rest does not)."""
    return [
        "arm() {  # arm METHOD URL-PATH [JSON-BODY] - waits for long-running operations, prints the final response body",
        "  case $- in *x*) local trace=1;; esac; { set +x; } 2>/dev/null",
        '  local method=$1 path=$2 body=${3:-} hdr out code poll status rc=0',
        '  [ -n "$body" ] || [ "$method" != POST ] || body="{}"  # ARM rejects a POST without a body (HTTP 411)',
        "  hdr=$(mktemp); out=$(mktemp)",
        '  code=$(curl -sS -X "$method" "$ARM$path" -H "Authorization: Bearer $(az account get-access-token --query accessToken -o tsv)" \\',
        '    -H "Content-Type: application/json" ${body:+--data "$body"} -D "$hdr" -o "$out" -w "%{http_code}")',
        "  poll=$(grep -i '^azure-asyncoperation:' \"$hdr\" | cut -d' ' -f2- | tr -d '\\r' || true)",
        "  [ -n \"$poll\" ] || poll=$(grep -i '^location:' \"$hdr\" | cut -d' ' -f2- | tr -d '\\r' || true)",
        '  if [ "${code:0:1}" != 2 ]; then',
        '    cat "$out" >&2; echo >&2; echo "ERROR: $method ${path%%\\?*} returned HTTP $code" >&2; rc=1',
        '  elif [ -n "$poll" ] && { [ "$code" = 202 ] || [ "$code" = 201 ]; }; then',
        "    while :; do",
        "      sleep 15",
        '      code=$(curl -sS "$poll" -H "Authorization: Bearer $(az account get-access-token --query accessToken -o tsv)" -o "$out" -w "%{http_code}")',
        "      status=$(jq -r '.status // empty' \"$out\" 2>/dev/null || true)",
        '      echo "  $(date +%H:%M:%S) $method $(basename "${path%%\\?*}"): ${status:-HTTP $code}" >&2',
        '      case "$status" in Succeeded) break;; Failed|Canceled|Cancelled) cat "$out" >&2; echo >&2; rc=1; break;; esac',
        '      if [ -z "$status" ] && [ "$code" != 202 ]; then [ "${code:0:1}" = 2 ] || { cat "$out" >&2; rc=1; }; break; fi',
        "    done",
        "  fi",
        '  [ "$rc" = 0 ] && cat "$out"; rm -f "$hdr" "$out"',
        '  [ -n "${trace:-}" ] && set -x',
        "  return $rc",
        "}",
        'fail() { echo "ERROR: $*" >&2; exit 1; }',
        "exempt() {  # exempt RESOURCE-ID POLICY-ASSIGNMENT-ID... - Waiver exemptions scoped to the resource only",
        "  local res=$1 pa; shift",
        '  for pa in "$@"; do',
        '    echo "Exempting ${res##*/} from the policy assignment ${pa##*/}"',
        '    arm PUT "$res/providers/Microsoft.Authorization/policyExemptions/avd-migration-$(echo -n "${pa,,}" | md5sum | cut -c1-8)?api-version=2022-07-01-preview" \\',
        "      \"$(jq -nc --arg p \"$pa\" '{properties: {policyAssignmentId: $p, exemptionCategory: \"Waiver\", description: \"Site Recovery / Resource Mover cache account of an AVD migration (temporary)\"}}')\" > /dev/null \\",
        '      || echo "WARNING: cannot create the exemption (Resource Policy Contributor required on the storage account)" >&2',
        "  done",
        "}",
        "open_cache() {  # open_cache STORAGE-ACCOUNT-ID - the replication cache must be reachable by Site Recovery (public endpoint, shared key)",
        "  local sa=$1 i err pas",
        "  for i in 1 2 3 4 5; do",
        "    if jq -e '.p == \"Enabled\" and .d == \"Allow\" and .k != false' <<< \"$(az storage account show --ids \"$sa\" \\",
        '        --query "{p:publicNetworkAccess, d:networkRuleSet.defaultAction, k:allowSharedKeyAccess}" -o json)" > /dev/null; then',
        '      echo "Cache ${sa##*/}: reachable by Site Recovery"; return 0',
        "    fi",
        '    echo "Cache ${sa##*/} is locked (public network access / shared key disabled, probably by an Azure Policy): opening it"',
        "    # Modify policies that rewrote the account (activity log)",
        "    pas=$(az monitor activity-log list --resource-id \"$sa\" --offset 7d \\",
        "      --query \"[?operationName.value=='Microsoft.Authorization/policies/modify/action'].properties.policies\" -o tsv 2>/dev/null \\",
        "      | jq -r '.[]?.policyAssignmentId' 2>/dev/null | sort -u || true)",
        "    [ -z \"$pas\" ] || exempt \"$sa\" $pas",
        '    if ! err=$(az storage account update --ids "$sa" --public-network-access Enabled --default-action Allow --bypass AzureServices --allow-shared-key-access true -o none 2>&1); then',
        '      echo "$err" >&2',
        "      # Deny policies: the assignments are listed in the RequestDisallowedByPolicy error",
        "      pas=$(grep -oE '(/subscriptions/[^\"/]+|/providers/Microsoft.Management/managementGroups/[^\"/]+)/providers/Microsoft.Authorization/policyAssignments/[^\"/ ]+' <<< \"$err\" | sort -u || true)",
        '      [ -n "$pas" ] || { echo "WARNING: cannot update ${sa##*/}" >&2; return 1; }',
        "      exempt \"$sa\" $pas",
        "    fi",
        "    sleep 60  # exemptions take a moment to apply",
        "  done",
        '  echo "WARNING: ${sa##*/} is still locked: allow public network access and shared key on it (policy exemption), then retry" >&2; return 1',
        "}",
    ]


def _service_preflight(a, c, providers):
    lines = _arm_lines() + [
        "",
        'az account set --subscription "$TGT_SUB"',
        'az group show -n "$TGT_RG" --query "{rg:name, location:location}" -o table || fail "target resource group $TGT_RG not found"',
        f'for NS in {" ".join(providers)}; do',
        '  for SUB in $(printf "%s\\n" "$SRC_SUB" "$TGT_SUB" | sort -u); do',
        '    STATE=$(az provider show --subscription "$SUB" -n "$NS" --query registrationState -o tsv)',
        '    echo "Provider $NS in $SUB: $STATE"',
        '    if [ "$STATE" != "Registered" ]; then az provider register --subscription "$SUB" -n "$NS" --wait || fail "register $NS in $SUB (needs Contributor on the subscription)"; fi',
        "  done",
        "done",
        'az network vnet subnet show --ids "$TGT_SUBNET_ID" --query "{subnet:name, prefix:addressPrefix}" -o table || fail "target subnet $TGT_SUBNET_ID not found"',
        'if az vm show -g "$TGT_RG" -n "$NEW_VM_NAME" -o none 2>/dev/null; then fail "a VM named $NEW_VM_NAME already exists in $TGT_RG"; fi',
        'RESTRICTED=$(az vm list-skus -l "$TGT_LOCATION" --size "$TGT_SIZE" --resource-type virtualMachines --query "[?name==\'$TGT_SIZE\'] | [0].restrictions[].reasonCode" -o tsv)',
        '[ -z "$RESTRICTED" ] || fail "$TGT_SIZE is restricted in $TGT_LOCATION ($RESTRICTED): set TGT_SIZE to another size"',
        "",
        "# The VM must reach Microsoft Entra ID, Azure Storage and Site Recovery over HTTPS (service tags AzureActiveDirectory, Storage, AzureSiteRecovery)",
        'az account set --subscription "$SRC_SUB"',
        "POWER=$(az vm get-instance-view --ids \"$VM_ID\" --query \"instanceView.statuses[?starts_with(code,'PowerState/')].displayStatus | [0]\" -o tsv)",
        'echo "Source VM: $POWER"; [ "$POWER" = "VM running" ] || az vm start --ids "$VM_ID"',
        "cat > outbound.ps1 <<'PS1'",
        "foreach ($h in 'login.microsoftonline.com', 'management.azure.com') {",
        "  $r = Test-NetConnection -ComputerName $h -Port 443 -WarningAction SilentlyContinue",
        "  '{0}: {1}' -f $h, $(if ($r.TcpTestSucceeded) { 'OK' } else { 'UNREACHABLE' })",
        "}",
        "PS1",
        'az vm run-command invoke --ids "$VM_ID" --command-id RunPowerShellScript --scripts @outbound.ps1 --query "value[0].message" -o tsv | tee outbound.txt',
        'rm -f outbound.ps1; if grep -q "login.microsoftonline.com: UNREACHABLE" outbound.txt; then fail "the VM cannot reach Microsoft Entra ID"; fi; rm -f outbound.txt',
    ]
    return lines


def _service_configure(a, c):
    """What the failed-over / moved VM does not inherit from the source, then the usual re-configuration of the move strategy."""
    vm = a["vm"]
    lines = ['az account set --subscription "$TGT_SUB"', 'NEW_VM_ID=$(az vm show -g "$TGT_RG" -n "$NEW_VM_NAME" --query id -o tsv)',
             'echo "New VM: $NEW_VM_ID"']
    ident = vm.get("identity") or ""
    if "SystemAssigned" in ident:
        lines += ["# System-assigned identity (a new principal: its roles are granted again below)",
                  'az vm identity assign --ids "$NEW_VM_ID" -o none']
    if vm.get("userAssignedIdentities") and c["strategy"] == STRATEGY_ASR:
        lines += ["# User-assigned identities", f'az vm identity assign --ids "$NEW_VM_ID" --identities {" ".join(shlex.quote(i) for i in vm["userAssignedIdentities"])} -o none']
    if vm.get("licenseType"):
        lines += [f'az vm update --ids "$NEW_VM_ID" --license-type {vm["licenseType"]} -o none']
    tags = {k: v for k, v in (vm.get("tags") or {}).items() if k != "avd-migrated-from"}
    if vm.get("adminUsername"):
        tags["localAdminUsername"] = vm["adminUsername"]
    pairs = " ".join(shlex.quote(f"{k}={v}") for k, v in tags.items())
    lines += ["# Tags of the source VM (+ origin)", f'az tag update --resource-id "$NEW_VM_ID" --operation Merge --tags {pairs} avd-migrated-from="$VM_ID" -o none'.replace("  ", " ")]
    if vm.get("encryptionAtHost"):
        lines += ["# Encryption at host is not carried over: re-enable it (the VM must be deallocated)",
                  'az vm deallocate --ids "$NEW_VM_ID"', 'az vm update --ids "$NEW_VM_ID" --set securityProfile.encryptionAtHost=true -o none',
                  'az vm start --ids "$NEW_VM_ID"']
    return lines + [""] + _move_configure(a, c)


def _service_tail(n, a, c):
    """Steps shared by the ASR and Resource Mover runbooks once the new VM exists."""
    verify = _verify_lines("$COMPUTER_NAME") + [
        'az rest --method get --url "$ARM$TGT_HP_ID/sessionHosts/$NEW_SH?api-version=$API" \\',
        "  --query \"properties.sessionHostHealthCheckResults[?healthCheckResult!='HealthCheckSucceeded'].{check:healthCheckName, result:healthCheckResult}\" -o table",
        "# Then sign in with a test user and check the profile, drive letters and applications.",
    ]
    steps = [
        f"### Step {next(n)} - Re-apply the VM configuration",
        "Identity, license, tags and encryption at host, then extensions, monitoring, update schedules, auto-shutdown, backup and the roles "
        "of the VM identity - none of them are carried over. Failures are reported as warnings.",
        _code(_service_configure(a, c)),
        f"### Step {next(n)} - Validate identity, BitLocker and connectivity",
        "Runs inside the new VM before any user is moved: Entra/domain join and secure channel, DNS and domain controllers, BitLocker protection, "
        "FSLogix share reachability, AVD/Entra endpoints and agent services from the target network. Application dependencies are tested by the user sign-in in 'Verify'.",
        _code(_move_validate(a)),
        f"### Step {next(n)} - Move the AVD registration to the target host pool",
        _code(_remove_source_lines() + [""] + _token_lines() + [""] + _reregister_script_lines("$NEW_VM_ID")),
        f"### Step {next(n)} - Verify", _code(verify),
    ]
    return steps + _access_steps(next(n), a, c, "$NEW_VM_ID", "$COMPUTER_NAME")


def _asr_disks_jq(a):
    """jq program building vmManagedDisks of the enable-replication request."""
    disks = []
    for d in a["disks"]:
        if d.get("id"):
            sku = d.get("sku") or "Premium_LRS"
            disks.append({"diskId": d["id"], "sku": "Premium_LRS" if sku in ("UltraSSD_LRS", "PremiumV2_LRS") else sku})
    return (json.dumps(disks) + " | map({diskId, primaryStagingAzureStorageAccountId: $cache, recoveryResourceGroupId: $rg, "
            "recoveryReplicaDiskAccountType: .sku, recoveryTargetDiskAccountType: .sku} + (if $des != \"\" then {recoveryDiskEncryptionSetId: $des} else {} end))")


def _asr(a, c):
    vm = a["vm"]
    if not vm.get("managedOsDisk", True):
        return ["> ⛔ The OS disk is unmanaged: convert it to managed disks first (`az vm convert`), then re-run the assessment."]
    vault = ['VAULT="/subscriptions/$TGT_SUB/resourceGroups/$VAULT_RG/providers/Microsoft.RecoveryServices/vaults/$VAULT_NAME"']
    item = vault + ['ITEM="$VAULT/replicationFabrics/$SRC_FABRIC/replicationProtectionContainers/$SRC_CONTAINER/replicationProtectedItems/$VM_NAME"']
    infra = _arm_lines() + [
        'az account set --subscription "$TGT_SUB"',
        'az group show -n "$VAULT_RG" -o none || fail "resource group $VAULT_RG not found"',
        'if ! az backup vault show -g "$VAULT_RG" -n "$VAULT_NAME" -o none 2>/dev/null; then',
        '  az backup vault create -g "$VAULT_RG" -n "$VAULT_NAME" -l "$TGT_LOCATION" -o none',
        "fi",
        *vault,
        "",
        "# Fabric (one per region) and protection container: reused when the vault already has them",
        "fabric() {",
        '  local f; f=$(arm GET "$VAULT/replicationFabrics?api-version=$ASR_API" | jq -r --arg l "$1" \\',
        "    '.value[] | select(.properties.customDetails.instanceType == \"Azure\" and (.properties.customDetails.location | ascii_downcase | gsub(\" \"; \"\")) == $l) | .name' | head -1)",
        '  if [ -z "$f" ]; then',
        '    f="asr-a2a-default-$1"',
        '    arm PUT "$VAULT/replicationFabrics/$f?api-version=$ASR_API" "{\\"properties\\":{\\"customDetails\\":{\\"instanceType\\":\\"Azure\\",\\"location\\":\\"$1\\"}}}" > /dev/null',
        "  fi",
        '  echo "$f"',
        "}",
        "container() {",
        '  local p; p=$(arm GET "$VAULT/replicationFabrics/$1/replicationProtectionContainers?api-version=$ASR_API" | jq -r ".value[0].name // empty")',
        '  if [ -z "$p" ]; then',
        '    p="$1-container"',
        '    arm PUT "$VAULT/replicationFabrics/$1/replicationProtectionContainers/$p?api-version=$ASR_API" \'{"properties":{"providerSpecificInput":[{"instanceType":"A2A"}]}}\' > /dev/null',
        "  fi",
        '  echo "$p"',
        "}",
        'SRC_FABRIC=$(fabric "$SRC_LOCATION"); TGT_FABRIC=$(fabric "$TGT_LOCATION")',
        'SRC_CONTAINER=$(container "$SRC_FABRIC"); TGT_CONTAINER=$(container "$TGT_FABRIC")',
        'TGT_CONTAINER_ID="$VAULT/replicationFabrics/$TGT_FABRIC/replicationProtectionContainers/$TGT_CONTAINER"',
        "",
        "# Replication policy: 24 h of crash-consistent recovery points, no app-consistent snapshots",
        'if ! arm GET "$VAULT/replicationPolicies/$ASR_POLICY?api-version=$ASR_API" > /dev/null 2>&1; then',
        '  arm PUT "$VAULT/replicationPolicies/$ASR_POLICY?api-version=$ASR_API" \\',
        '    \'{"properties":{"providerSpecificInput":{"instanceType":"A2A","recoveryPointHistory":1440,"crashConsistentFrequencyInMinutes":5,"appConsistentFrequencyInMinutes":0,"multiVmSyncStatus":"Disable"}}}\' > /dev/null',
        "fi",
        "",
        "# Container mapping source -> target (its policy is the one used by the replication)",
        'MAPPINGS="$VAULT/replicationFabrics/$SRC_FABRIC/replicationProtectionContainers/$SRC_CONTAINER/replicationProtectionContainerMappings"',
        'MAPPING_POLICY_ID=$(arm GET "$MAPPINGS?api-version=$ASR_API" | jq -r --arg t "${TGT_CONTAINER_ID,,}" \\',
        "  '.value[] | select((.properties.targetProtectionContainerId | ascii_downcase) == $t) | .properties.policyId' | head -1)",
        'if [ -z "$MAPPING_POLICY_ID" ]; then',
        '  MAPPING_POLICY_ID="$VAULT/replicationPolicies/$ASR_POLICY"',
        '  arm PUT "$MAPPINGS/$SRC_CONTAINER-to-$TGT_LOCATION?api-version=$ASR_API" "$(jq -nc --arg t "$TGT_CONTAINER_ID" --arg p "$MAPPING_POLICY_ID" \\',
        "    '{properties: {targetProtectionContainerId: $t, policyId: $p, providerSpecificInput: {instanceType: \"A2A\", agentAutoUpdateStatus: \"Disabled\"}}}')\" > /dev/null",
        "fi",
        'echo "Vault $VAULT_NAME: $SRC_FABRIC/$SRC_CONTAINER -> $TGT_FABRIC/$TGT_CONTAINER, policy ${MAPPING_POLICY_ID##*/}"',
    ]
    cache = _arm_lines() + [
        'az account set --subscription "$SRC_SUB"',
        'ASR_CACHE_ID="$CACHE_SA_ID"',
        'if [ -z "$ASR_CACHE_ID" ]; then',
        '  CACHE_NAME="asrcache$(echo -n "${VM_ID,,}" | md5sum | cut -c1-12)"',
        '  if ! az storage account show -g "$VM_RG" -n "$CACHE_NAME" -o none 2>/dev/null; then',
        '    az storage account create -g "$VM_RG" -n "$CACHE_NAME" -l "$SRC_LOCATION" --sku Standard_LRS --kind StorageV2 --min-tls-version TLS1_2 \\',
        '      --allow-blob-public-access false --public-network-access Disabled --tags avd-migration=asr-cache -o none \\',  # created closed (passes deny policies), opened below
        '      || fail "cannot create the cache storage account (an Azure Policy may deny public network access): create one in $SRC_LOCATION that the VM and Site Recovery can reach, set CACHE_SA_ID and retry"',
        "  fi",
        '  ASR_CACHE_ID=$(az storage account show -g "$VM_RG" -n "$CACHE_NAME" --query id -o tsv)',
        "fi",
        'open_cache "$ASR_CACHE_ID" || true',
        'az storage account show --ids "$ASR_CACHE_ID" --query "{name:name, location:location, publicNetworkAccess:publicNetworkAccess, defaultAction:networkRuleSet.defaultAction}" -o table',
    ]
    enable = _arm_lines() + item + [
        'az account set --subscription "$TGT_SUB"',
        f"DISKS=$(jq -nc --arg cache \"$ASR_CACHE_ID\" --arg rg \"/subscriptions/$TGT_SUB/resourceGroups/$TGT_RG\" --arg des \"${{TGT_DES_ID:-}}\" '{_asr_disks_jq(a)}')",
        'if arm GET "$ITEM?api-version=$ASR_API" > /dev/null 2>&1; then',
        '  echo "Replication already enabled for $VM_NAME"',
        "else",
        '  BODY=$(jq -nc --arg policy "$MAPPING_POLICY_ID" --arg vm "$VM_ID" --arg rc "$VAULT/replicationFabrics/$TGT_FABRIC/replicationProtectionContainers/$TGT_CONTAINER" \\',
        '    --arg rg "/subscriptions/$TGT_SUB/resourceGroups/$TGT_RG" --arg net "${TGT_SUBNET_ID%/subnets/*}" --arg subnet "${TGT_SUBNET_ID##*/}" \\',
        '    --arg zone "$TGT_ZONE" --argjson disks "$DISKS" \\',
        "    '{properties: {policyId: $policy, providerSpecificDetails: ({instanceType: \"A2A\", fabricObjectId: $vm, recoveryContainerId: $rc,",
        "      recoveryResourceGroupId: $rg, recoveryAzureNetworkId: $net, recoverySubnetName: $subnet, vmManagedDisks: $disks}",
        "      + (if $zone != \"\" then {recoveryAvailabilityZone: $zone} else {} end))}}')",
        '  echo "Enabling replication (installs the Site Recovery extension in the VM - 5 to 15 minutes)"',
        '  arm PUT "$ITEM?api-version=$ASR_API" "$BODY" > /dev/null',
        "fi",
        "# Name and size of the VM created by the failover",
        'arm PATCH "$ITEM?api-version=$ASR_API" "$(jq -nc --arg n "$NEW_VM_NAME" --arg s "$TGT_SIZE" --arg net "${TGT_SUBNET_ID%/subnets/*}" \\',
        "  '{properties: {recoveryAzureVMName: $n, recoveryAzureVMSize: $s, selectedRecoveryAzureNetworkId: $net, providerSpecificDetails: {instanceType: \"A2A\"}}}')\" > /dev/null",
        'arm GET "$ITEM?api-version=$ASR_API" | jq \'.properties | {state: .protectionStateDescription, health: .replicationHealth, vm: .recoveryAzureVMName, size: .recoveryAzureVMSize}\'',
    ]
    wait = _arm_lines() + item + [
        'az account set --subscription "$TGT_SUB"',
        "# Initial replication copies every disk to the target region; then recovery points are created every 5 minutes",
        "while :; do",
        '  J=$(arm GET "$ITEM?api-version=$ASR_API")',
        "  echo \"$(date +%H:%M:%S) $(jq -r '.properties | \"\\(.protectionStateDescription) - initial replication \\(.providerSpecificDetails.monitoringPercentageCompletion // 0)% - health \\(.replicationHealth)\"' <<< \"$J\")\"",
        "  jq -e '.properties.allowedOperations | index(\"UnplannedFailover\")' <<< \"$J\" > /dev/null && break",
        "  if jq -e '.properties.replicationHealth == \"Critical\"' <<< \"$J\" > /dev/null; then",
        "    jq '.properties.healthErrors[]? | {code: .errorCode, message: .errorMessage, action: .recommendedAction}' <<< \"$J\"",
        "  fi",
        "  sleep 60",
        "done",
        "jq '.properties.providerSpecificDetails | {rpoInSeconds, lastRpoCalculatedTime}' <<< \"$J\"",
    ]
    failover = _arm_lines() + item + [
        'az account set --subscription "$TGT_SUB"',
        "# Shuts the source VM down, then creates the VM in the target from the latest recovery point (all pending data processed)",
        'arm POST "$ITEM/unplannedFailover?api-version=$ASR_API" \\',
        '  \'{"properties":{"failoverDirection":"PrimaryToRecovery","sourceSiteOperations":"Required","providerSpecificDetails":{"instanceType":"A2A"}}}\' > /dev/null',
        'NEW_VM_ID=$(arm GET "$ITEM?api-version=$ASR_API" | jq -r ".properties.providerSpecificDetails.recoveryFabricObjectId // empty")',
        '[ -n "$NEW_VM_ID" ] || NEW_VM_ID=$(az vm show -g "$TGT_RG" -n "$NEW_VM_NAME" --query id -o tsv)',
        'echo "Failover VM: $NEW_VM_ID"',
        'az vm get-instance-view --ids "$NEW_VM_ID" --query "instanceView.statuses[].displayStatus" -o tsv',
        'az vm get-instance-view --ids "$VM_ID" --query "instanceView.statuses[].displayStatus" -o tsv',
    ]
    commit = _arm_lines() + item + [
        'az account set --subscription "$TGT_SUB"',
        "# After the commit the failover cannot be changed to another recovery point any more",
        'if arm GET "$ITEM?api-version=$ASR_API" | jq -e \'.properties.allowedOperations | index("CompleteMigration") or index("Commit")\' > /dev/null; then',
        '  arm POST "$ITEM/failoverCommit?api-version=$ASR_API" > /dev/null',
        "fi",
        "# Disable the replication: removes the Site Recovery configuration of the source VM (the new VM is not affected)",
        'arm POST "$ITEM/remove?api-version=$ASR_API" \'{"properties":{"disableProtectionReason":"MigrationComplete"}}\' > /dev/null',
        'echo "Replication of $VM_NAME removed from $VAULT_NAME"',
    ]
    cleanup = [
        'az account set --subscription "$SRC_SUB"',
        "# The cache storage account created by this runbook (an account set in CACHE_SA_ID is kept)",
        'if [ -z "$CACHE_SA_ID" ]; then',
        '  CACHE_NAME="asrcache$(echo -n "${VM_ID,,}" | md5sum | cut -c1-12)"',
        '  az storage account delete -g "$VM_RG" -n "$CACHE_NAME" --yes',
        "fi",
        "# The vault, its fabrics, policy and mapping are reused by the next migrations between these regions.",
        "# Delete the vault from the portal when every migration is done (Site Recovery infrastructure first).",
    ]
    n = iter(range(1, 100))
    steps = [
        f"### Step {next(n)} - Pre-flight checks",
        "Resource providers (registered if needed), target resource group, subnet, VM name and size, and the outbound connectivity of the VM "
        "required by Site Recovery. The VM is started if it is stopped: it must run during the replication.",
        _code(_service_preflight(a, c, ["Microsoft.RecoveryServices"])),
        f"### Step {next(n)} - Create the Recovery Services vault and the replication infrastructure",
        "Vault in the target region, Site Recovery fabrics and protection containers for both regions, replication policy and container mapping. "
        "Existing ones are reused, so later migrations between the same regions skip this work.",
        _code(infra),
        f"### Step {next(n)} - Cache storage account",
        "Site Recovery stages the changes of the source disks in a storage account of the source region before sending them to the target.",
        _code(cache),
        f"### Step {next(n)} - Enable the replication",
        "Installs the Site Recovery extension in the VM and starts the initial replication of every managed disk to the target region "
        "(replica disks in the target resource group). The users keep working on the source VM.",
        _code(enable),
        f"### Step {next(n)} - Wait for the initial replication",
        "Can take from minutes to hours depending on the size of the disks: the progress is printed every minute. "
        "The users keep working on the source VM.",
        _code(wait),
    ]
    steps += _drain_steps(next(n))
    steps += [
        f"### Step {next(n)} - Fail over to the target region",
        "Shuts the source VM down and creates the new VM in the target region from the latest recovery point.",
        _code(failover),
    ]
    steps += _service_tail(n, a, c)
    steps += [
        f"### Step {next(n)} - Commit the failover and disable the replication",
        "Point of no return for Site Recovery: run it once the new host has been validated.",
        _code(commit),
    ]
    steps += _decommission(next(n), a, identity_kept=True)
    steps += [f"### Step {next(n)} - Clean up the replication resources", _code(cleanup)]
    steps += ["### Rollback",
              "Before *Commit the failover*: the script takes the new VM out of service (deallocated, not deleted), starts the source VM and puts it "
              "back in the source host pool. Then disable the replication of the VM in the vault (Replicated items) and delete the failover VM and its disks.",
              _code(_move_rollback())]
    return steps


def _mover_lines():
    """Helpers driving Resource Mover move resources through prepare -> initiate move -> commit."""
    return _arm_lines() + [
        'MC="/subscriptions/$SRC_SUB/resourceGroups/$MC_RG/providers/Microsoft.Migrate/moveCollections/$MC_NAME"',
        'act() {  # act ACTION MOVE-RESOURCE-NAME... - prepare | initiateMove | commit | discard',
        '  local action=$1; shift',
        '  local ids; ids=$(for r in "$@"; do echo "$MC/moveResources/$r"; done | jq -R . | jq -sc .)',
        '  echo "$action: $*"',
        '  arm POST "$MC/$action?api-version=$MOVER_API" "{\\"validateOnly\\":false,\\"moveResourceInputType\\":\\"MoveResourceId\\",\\"moveResources\\":$ids}" > /dev/null',
        "}",
        "rank() { case \"$1\" in PreparePending|PrepareFailed) echo 1;; MovePending|MoveFailed) echo 2;; CommitPending|CommitFailed) echo 3;; Committed|DeleteSourcePending|ResourceMoveCompleted) echo 4;; *) echo 0;; esac; }",
        "commit_mapped() {  # resources mapped to an existing target (VNet) must be committed before initiateMove of their dependents",
        "  local r; r=$(arm GET \"$MC/moveResources?api-version=$MOVER_API\" | jq -r '.value[] | select(.properties.existingTargetId != null and .properties.moveStatus.moveState == \"CommitPending\") | .name')",
        '  [ -z "$r" ] || { act commit $r && sleep 30; }  # nothing is changed on the source or the existing target',
        "}",
        "mover_caches() {  # open the cache storage accounts created by Resource Mover in the VM resource group",
        "  local id",
        "  for id in $(az storage account list --subscription \"$SRC_SUB\" -g \"$VM_RG\" --query \"[?starts_with(name, 'resmovecache')].id\" -o tsv); do open_cache \"$id\"; done",
        "}",
        'drive() {  # drive TARGET-STATE MOVE-RESOURCE-NAME... - runs the actions until every resource reaches the target state',
        '  local want r s j left busy prep move commit failed tries=0; want=$(rank "$1"); shift',
        "  while :; do",
        "    left=0; busy=0; failed=0; prep=(); move=(); commit=()",
        '    for r in "$@"; do',
        '      j=$(arm GET "$MC/moveResources/$r?api-version=$MOVER_API")',
        "      s=$(jq -r '.properties.moveStatus.moveState' <<< \"$j\")",
        "      echo \"  $(date +%H:%M:%S) $r: $s $(jq -r '.properties.moveStatus.jobStatus | select(. != null) | \"(\\(.jobName) \\(.jobProgress // \"\"))\"' <<< \"$j\")\"",
        '      case "$s" in',
        "        *Failed) jq -c '.properties.moveStatus.errors' <<< \"$j\" >&2; failed=1;;",
        "        *InProgress|AssignmentPending) busy=1; continue;;",
        "      esac",
        '      [ "$(rank "$s")" -ge "$want" ] && continue',
        "      left=1",
        '      case "$(rank "$s")" in 1) prep+=("$r");; 2) move+=("$r");; 3) commit+=("$r");; esac',
        "    done",
        '    [ "$left" = 0 ] && [ "$busy" = 0 ] && return 0',
        '    [ "$busy" = 1 ] && { sleep 30; continue; }',
        "    # A failed action is retried twice: the cache storage account is re-opened first (the most common cause is an Azure Policy locking it)",
        '    if [ "$failed" = 1 ]; then',
        "      tries=$((tries + 1))",
        '      [ "$tries" -gt 2 ] && { echo "ERROR: the move keeps failing, see the errors above" >&2; return 1; }',
        '      echo "Retrying the failed action ($tries/2)"; mover_caches',
        "    fi",
        '    if [ ${#prep[@]} -gt 0 ]; then act prepare "${prep[@]}" && continue',
        '    elif [ ${#move[@]} -gt 0 ]; then commit_mapped && act initiateMove "${move[@]}" && continue',
        '    elif [ ${#commit[@]} -gt 0 ]; then act commit "${commit[@]}" && continue; fi',
        "    tries=$((tries + 1))",
        '    [ "$tries" -gt 2 ] && { echo "ERROR: the move keeps failing, see the errors above" >&2; return 1; }',
        '    echo "Retrying the failed action ($tries/2)"; mover_caches; sleep 30',
        "  done",
        "}",
        "names() {  # move resources of the collection",
        "  arm GET \"$MC/moveResources?api-version=$MOVER_API\" | jq -r '.value[].name'",
        "}",
    ]


def _mover(a, c):
    vm = a["vm"]
    if not vm.get("managedOsDisk", True):
        return ["> ⛔ The OS disk is unmanaged: convert it to managed disks first (`az vm convert`), then re-run the assessment."]
    collection = _mover_lines() + [
        'az account set --subscription "$SRC_SUB"',
        'az group show -n "$MC_RG" -o none || fail "resource group $MC_RG not found"',
        'if ! arm GET "$MC?api-version=$MOVER_API" > /dev/null 2>&1; then',
        '  arm PUT "$MC?api-version=$MOVER_API" "$(jq -nc --arg l "$MC_LOCATION" --arg s "$SRC_LOCATION" --arg t "$TGT_LOCATION" \\',
        "    '{location: $l, identity: {type: \"SystemAssigned\"}, properties: {sourceRegion: $s, targetRegion: $t, moveType: \"RegionToRegion\"}}')\" > /dev/null",
        "fi",
        'MC_PRINCIPAL=$(arm GET "$MC?api-version=$MOVER_API" | jq -r .identity.principalId)',
        'echo "Move collection $MC_NAME, identity $MC_PRINCIPAL"',
        "# The collection identity creates the target resources: Contributor + User Access Administrator on the subscription",
        "# (filtered on principalId: a new identity is not resolvable in Entra ID for a few minutes)",
        'for ROLE in "Contributor" "User Access Administrator"; do',
        '  if [ -z "$(az role assignment list --scope "/subscriptions/$SRC_SUB" --role "$ROLE" --query "[?principalId==\'$MC_PRINCIPAL\'].id" -o tsv)" ]; then',
        "    for i in 1 2 3 4 5 6; do",
        '      az role assignment create --assignee-object-id "$MC_PRINCIPAL" --assignee-principal-type ServicePrincipal --role "$ROLE" --scope "/subscriptions/$SRC_SUB" -o none && break',
        '      [ "$i" = 6 ] && fail "cannot grant $ROLE to the move collection identity (Owner or User Access Administrator required)"',
        "      sleep 20",
        "    done",
        "    sleep 30",
        "  fi",
        "done",
    ]
    tags = {k: v for k, v in (vm.get("tags") or {}).items() if k != "avd-migrated-from"}
    vm_settings = ("{resourceType: \"Microsoft.Compute/virtualMachines\", targetResourceName: $name, targetResourceGroupName: $rg, targetVmSize: $size, "
                   f"targetAvailabilityZone: (if $zone == \"\" then \"NA\" else $zone end), tags: ({json.dumps(tags)} + {{\"avd-migrated-from\": $src}})"
                   + (f", userManagedIdentities: {json.dumps(vm['userAssignedIdentities'])}" if vm.get("userAssignedIdentities") else "") + "}")
    add = _mover_lines() + [
        'az account set --subscription "$SRC_SUB"',
        'TGT_VNET_ID="${TGT_SUBNET_ID%/subnets/*}"',
        'put() { arm PUT "$MC/moveResources/$1?api-version=$MOVER_API" "$2" > /dev/null; echo "Added $1"; }',
    ]
    vnets = sorted({cfg["subnetId"].split("/subnets/")[0] for n_ in a["nics"] for cfg in n_["ipConfigurations"] if cfg.get("subnetId")})
    for i, v in enumerate(vnets):
        add += [f"# Source VNet {parse_id(v)['name']} -> existing target VNet (not copied)",
                f'put vnet-{i} "$(jq -nc --arg s "{v}" --arg t "$TGT_VNET_ID" \\',
                "  '{properties: {sourceId: $s, existingTargetId: $t, resourceSettings: {resourceType: \"Microsoft.Network/virtualNetworks\", targetResourceName: ($t | split(\"/\") | last)}}}')\""]
    for i, x in enumerate(_move_names(a)):
        nic = x["nic"]
        cfgs = ", ".join(
            "{" + f"name: {json.dumps(cfg.get('name') or 'ipconfig1')}, privateIpAllocationMethod: \"Dynamic\", primary: {json.dumps(bool(cfg.get('primary', True)))}, "
            f"subnet: {{sourceArmResourceId: {json.dumps(cfg.get('subnetId') or '')}, name: $subnet}}"
            + (f", publicIp: {{sourceArmResourceId: {json.dumps(cfg['publicIp']['id'])}}}" if cfg.get("publicIp") else "") + "}"
            for cfg in nic["ipConfigurations"])
        add += [f"# NIC {nic['name']} -> {x['name']} in the target subnet (dynamic IP)",
                f'put nic-{i} "$(jq -nc --arg s "{nic["id"]}" --arg name "{x["name"]}" --arg rg "$TGT_RG" --arg subnet "${{TGT_SUBNET_ID##*/}}" \\',
                f"  '{{properties: {{sourceId: $s, resourceSettings: {{resourceType: \"Microsoft.Network/networkInterfaces\", targetResourceName: $name, "
                f"targetResourceGroupName: $rg, enableAcceleratedNetworking: {json.dumps(bool(nic.get('acceleratedNetworking')))}, ipConfigurations: [{cfgs}]}}}}}}')\""]
    add += [
        "# The VM (must be running: Resource Mover reads the VM agent information)",
        'az vm start --ids "$VM_ID" -o none',
        'put vm "$(jq -nc --arg src "$VM_ID" --arg name "$NEW_VM_NAME" --arg rg "$TGT_RG" --arg size "$TGT_SIZE" --arg zone "$TGT_ZONE" \\',
        f"  '{{properties: {{sourceId: $src, resourceSettings: {vm_settings}}}}}')\"",
        "",
        "# Other dependencies (NSG, public IP): copied to the target resource group as <name>-<target region>",
        "for i in 1 2 3 4 5; do",
        '  arm POST "$MC/resolveDependencies?api-version=$MOVER_API" > /dev/null',
        "  UNRESOLVED=$(arm GET \"$MC/unresolvedDependencies?api-version=$MOVER_API\" | jq -r '.value[]?.id')",
        '  [ -z "$UNRESOLVED" ] && break',
        "  for DEP in $UNRESOLVED; do",
        '    case "$(echo "$DEP" | cut -d/ -f7-8 | tr "[:upper:]" "[:lower:]")" in',
        "      microsoft.network/networksecuritygroups|microsoft.network/publicipaddresses)",
        '        put "dep-$(echo -n "${DEP,,}" | md5sum | cut -c1-8)" "$(jq -nc --arg s "$DEP" --arg t "$(echo "$DEP" | cut -d/ -f7-8)" \\',
        "          --arg n \"${DEP##*/}-$TGT_LOCATION\" --arg rg \"$TGT_RG\" '{properties: {sourceId: $s, resourceSettings: {resourceType: $t, targetResourceName: $n, targetResourceGroupName: $rg}}}')\";;",
        '      *) fail "unsupported dependency $DEP: add it to the move collection $MC_NAME in the portal (or map it to an existing resource), then retry";;',
        "    esac",
        "  done",
        "done",
        '[ -z "$UNRESOLVED" ] || fail "dependencies still unresolved: $UNRESOLVED"',
        "arm GET \"$MC/moveResources?api-version=$MOVER_API\" | jq -r '.value[] | [.name, .properties.resourceSettings.resourceType, .properties.resourceSettings.targetResourceName, .properties.moveStatus.moveState] | @tsv'",
    ]
    prepare = _mover_lines() + [
        'az account set --subscription "$SRC_SUB"',
        "# The cache storage account created by Resource Mover (resmovecache*) must stay reachable by Site Recovery:",
        "# an Azure Policy disabling its public network access / shared key makes the prepare fail (exempted and re-opened here)",
        "mover_caches || true",
        'drive MovePending $(names)',
    ]
    initiate = _mover_lines() + [
        'az account set --subscription "$SRC_SUB"',
        'drive CommitPending $(names)',
        'NEW_VM_ID=$(arm GET "$MC/moveResources/vm?api-version=$MOVER_API" | jq -r ".properties.targetId // empty")',
        '[ -n "$NEW_VM_ID" ] || NEW_VM_ID=$(az vm show --subscription "$TGT_SUB" -g "$TGT_RG" -n "$NEW_VM_NAME" --query id -o tsv)',
        'echo "New VM: $NEW_VM_ID"',
        'az vm get-instance-view --ids "$NEW_VM_ID" --query "instanceView.statuses[].displayStatus" -o tsv',
    ]
    commit = _mover_lines() + ['az account set --subscription "$SRC_SUB"', 'drive Committed $(names)']
    cleanup = _mover_lines() + [
        'az account set --subscription "$SRC_SUB"',
        'MC_PRINCIPAL=$(arm GET "$MC?api-version=$MOVER_API" | jq -r .identity.principalId)',
        "for i in 1 2 3 4 5 6; do  # the move resources can take a moment to disappear after bulkRemove",
        '  ALL=$(arm GET "$MC/moveResources?api-version=$MOVER_API" | jq -c "[.value[].id]")',
        '  if [ "$ALL" != "[]" ]; then',
        '    arm POST "$MC/bulkRemove?api-version=$MOVER_API" "{\\"validateOnly\\":false,\\"moveResourceInputType\\":\\"MoveResourceId\\",\\"moveResources\\":$ALL}" > /dev/null',
        "  fi",
        '  arm DELETE "$MC?api-version=$MOVER_API" > /dev/null && break',
        '  [ "$i" = 6 ] && fail "the move collection $MC_NAME could not be deleted"',
        "  sleep 30",
        "done",
        'for ID in $(az role assignment list --scope "/subscriptions/$SRC_SUB" --query "[?principalId==\'$MC_PRINCIPAL\'].id" -o tsv); do',
        '  az role assignment delete --ids "$ID" || true',
        "done",
        'echo "Move collection $MC_NAME removed"',
    ]
    rollback = _mover_lines() + [
        'az account set --subscription "$SRC_SUB"',
        "# 0. Discard the move (only possible before the commit): deletes the VM created in the target region",
        "MOVED=$(arm GET \"$MC/moveResources?api-version=$MOVER_API\" | jq -r '.value[] | select(.properties.moveStatus.moveState == \"CommitPending\") | .name')",
        'if [ -n "$MOVED" ]; then act discard $MOVED; fi',
        "",
    ] + _move_rollback()
    n = iter(range(1, 100))
    steps = [
        f"### Step {next(n)} - Pre-flight checks",
        "Resource providers (registered if needed), target resource group, subnet, VM name and size, and the outbound connectivity of the VM "
        "(Resource Mover replicates the disks with Site Recovery).",
        _code(_service_preflight(a, c, ["Microsoft.Migrate"])),
        f"### Step {next(n)} - Create the move collection",
        "Move collection for the source/target region pair, with a system-assigned identity granted Contributor and User Access Administrator "
        "on the subscription (requires Owner). An existing collection is reused. "
        "Resource Mover always performs the prepare, move and commit as the move collection's managed identity (a service requirement, it cannot run as a user); every other step runs as the signed-in user. To run every action as the signed-in user, use the **move** strategy.",
        _code(collection),
        f"### Step {next(n)} - Add the VM and its dependencies",
        "The source VNet is mapped to the existing target VNet; the NIC and the VM are created in the target resource group (`TGT_RG`), the NIC in the target subnet "
        "with a dynamic IP; NSGs and public IPs are copied.",
        _code(add),
        f"### Step {next(n)} - Prepare the move",
        "Starts the replication of the disks to the target region. Can take from minutes to hours: the state is printed every 30 seconds. "
        "The users keep working on the source VM. The cache storage account created by Resource Mover (`resmovecache*`, in the VM resource group) "
        "is exempted from the storage policies (scope: that account only) and opened to Site Recovery first; a failed prepare is retried twice.",
        _code(prepare),
    ]
    steps += _drain_steps(next(n))
    steps += [
        f"### Step {next(n)} - Initiate the move",
        "Shuts the source VM down and creates the VM, its NIC and dependencies in the target region. Can still be discarded (see Rollback).",
        _code(initiate),
    ]
    steps += _service_tail(n, a, c)
    steps += [
        f"### Step {next(n)} - Commit the move",
        "Point of no return for Resource Mover (discard is no longer possible): run it once the new host has been validated.",
        _code(commit),
    ]
    steps += _decommission(next(n), a, identity_kept=True)
    steps += [f"### Step {next(n)} - Clean up the move collection",
              "Removes the move resources, the collection and the roles granted to its identity.", _code(cleanup)]
    steps += ["### Rollback",
              "Before *Commit the move*: discards the move (the target VM created by Resource Mover is deleted), starts the source VM and "
              "puts it back in the source host pool. After the commit, the source VM is still there until the decommission step: "
              "the script then deallocates the new VM instead.",
              _code(rollback)]
    return steps


def _blocking(candidate, strategy):
    return candidate["blocking"] if strategy == candidate["strategy"] else candidate.get("strategies", {}).get(strategy, {}).get("blocking", False)


def _vm_section(item):
    a, c, strategy = item["assessment"], item["candidate"], item["strategy"]
    vm, src, sh = a["vm"], a["sourceHostPool"], a["sessionHost"] or {}
    c = {**c, "strategy": strategy}
    out = [
        f"## {vm['name']} ({vm['computerName']})",
        f"**{src['name']} → {c['hostPool']['name']}** · strategy: **{STRATEGIES[strategy]}**",
        "### Current state",
        _table(["Property", "Value"], [
            ["Subscription / RG", f"{vm['subscriptionId']} / {vm['resourceGroup']}"],
            ["Region", vm["location"]], ["Size", f"{vm['size']} ({vm['vcpus']} vCPU, {vm['memoryGb']} GiB)"],
            ["Power state", vm["powerState"]], ["Image", _image_ref(vm["image"])],
            ["Security type", f"{vm['securityType']} (Gen {vm['hyperVGeneration']})"], ["Identity / join", f"{vm['identity']} / {vm['joinType']}"],
            ["Zones", ", ".join(vm["zones"]) or "-"], ["License type", vm.get("licenseType")],
            ["Source host pool", f"{src['name']} ({src['hostPoolType']}, {src['joinType']})"],
            ["Session host", f"{sh.get('name')} - {sh.get('status')}, {sh.get('sessions')} session(s), allowNewSession={sh.get('allowNewSession')}"],
        ]),
        "#### Associated resources",
        _table(["Type", "Name", "Details", "Resource ID"], [[r["type"], r["name"], r["details"], f"`{r['id']}`"] for r in a["resources"]]),
    ]
    if a["roleAssignments"]:
        out += ["#### Role assignments on the VM", _table(["Role", "Principal", "Type"], [[r["role"], r["principalId"], r["principalType"]] for r in a["roleAssignments"]])]
    dev = a.get("entraDevice")
    if dev:
        found = ", ".join(f"{d['displayName']} ({d.get('trustType')}, created {d.get('createdDateTime')})" for d in dev["devices"])
        out.append(f"**Entra device lookup:** {found or 'no device found' if dev['lookup'] == 'ok' else 'not available - ' + dev.get('error', '')}")

    quota = c["quota"]
    fam = quota.get("family") or {}
    out += [
        "### Target assessment",
        _table(["Item", "Value"], [
            ["Target host pool", f"{c['hostPool']['name']} ({c['hostPool']['hostPoolType']}, {c['hostPool']['joinType']})"],
            ["Target region", f"{c['targetLocation']} (" + ("selected for this migration" if c.get("regionOverride") else f"from {c['hostPool']['locationSource']}") + ")"],
            ["Target subnet", c["targetSubnetId"]],
            ["SKU availability", f"{c['sku']['size']}: {c['sku']['detail']}"],
            ["Suggested size", c.get("suggestedSize")],
            ["Quota (family)", f"{fam.get('label') or fam.get('name')}: {fam.get('current')}/{fam.get('limit')} used, {fam.get('free')} free" if fam else "-"],
            ["vCPUs needed", quota.get("neededVcpus")],
        ]),
        "\n".join(f"- {ICON[x['level']]} {x['message']}" for x in c["checks"]),
    ]
    if c["alternatives"]:
        out += ["#### Alternative sizes in the target region",
                _table(["Size", "Family", "Quota free", "Fits"], [[x["size"], (x.get("family") or {}).get("name", "-"), (x.get("family") or {}).get("free", "-"), "yes" if x["ok"] else "no"] for x in c["alternatives"]])]
    if _blocking(item["candidate"], strategy):
        out.append("> ⛔ **Blocking issues must be fixed first** (quota increase or another size/region).")

    out += ["### Procedure", "Run in Bash with Azure CLI and `jq`, signed in **as yourself** (`az login`).", "#### Variables", _code(_variables(a, c))]
    out += _procedure(a, c, strategy)
    return "\n\n".join(out)


def _procedure(a, c, strategy):
    parts = {STRATEGY_REREGISTER: _reregister, STRATEGY_REBUILD: _rebuild, STRATEGY_MOVE: _move,
             STRATEGY_ASR: _asr, STRATEGY_MOVER: _mover}[strategy](a, {**c, "strategy": strategy})
    return _merge_removal(parts, a, c)


REMOVAL_TITLE = "Remove the old resources (manual)"
WARNING = '> **⚠ FOR TEST PURPOSES ONLY - NOT FOR PRODUCTION**\n>\n> This project is a test/sample tool provided AS-IS, without warranty of any kind, only to HELP a migration team evaluate migration approaches. It is NOT intended for production use, has NOT been validated for production and is NOT a Microsoft supported product. Review the code, run it only against test or non-production VMs, and have the customer / integrator validate it before any use in production. You remain responsible for backups, change management and for every action executed in your Azure environment.\n'
_REMOVAL = ("Decommission", "Clean up")


def _removal_portal(title, a, c):
    """The Azure portal actions equivalent to a removal step."""
    vm, rg = a["vm"]["name"], a["vm"]["resourceGroup"]
    if title.startswith("Decommission"):
        steps = [f"Host pool **{a['sourceHostPool']['name']}** > *Session hosts*: check that **{a['vm']['computerName']}** is no longer listed "
                 "(removed by the AVD registration step; otherwise select it > *Remove*) - *Desktop Virtualization Contributor*."]
        if a.get("backup"):
            steps.append(f"Recovery Services vault **{parse_id(a['backup']['vaultId'])['name']}** > *Backup items* > *Azure Virtual Machine* > **{vm}** > "
                         "*Stop backup* > *Retain backup data* - *Backup Contributor*.")
        steps.append(f"*Virtual machines* > **{vm}** > *Delete*: tick *OS disk*, *Data disks*, *Network interfaces* and *Public IP addresses*, confirm - "
                     "*Virtual Machine Contributor* (+ *Network Contributor* for the NICs and public IPs).")
        left = [f"`{n['name']}`" for n in a["nics"]] + [f"`{d.get('name') or parse_id(d['id'])['name']}`" for d in a["disks"] if d.get("id")]
        left += [f"`{parse_id(cfg['publicIp']['id'])['name']}`" for n in a["nics"] for cfg in n["ipConfigurations"] if cfg["publicIp"]]
        if a["autoShutdown"]:
            left.append(f"`{parse_id(a['autoShutdown']['id'])['name']}` (auto-shutdown schedule, *Show hidden types*)")
        steps.append(f"Resource group **{rg}**: check that these resources are gone and delete the remaining ones: " + ", ".join(left) + ".")
        if c.get("strategy") != STRATEGY_REBUILD:
            steps.append(f"Do **not** delete the Microsoft Entra device or the Active Directory computer object **{a['vm']['computerName']}**: "
                         "the migrated VM kept the same OS disk, computer name and identity.")
        elif a["vm"]["joinType"] == "Entra ID":
            steps.append(f"Microsoft Entra admin center > *Devices* > *All devices* > search **{a['vm']['computerName']}**: delete the device of the old VM "
                         "(the one that is not the new host, check the *Registered* date) - *Cloud Device Administrator*.")
        else:
            steps.append(f"*Active Directory Users and Computers*: delete the computer object **{a['vm']['computerName']}** of the old VM "
                         "(skip it if the new host reuses the same computer name).")
        return steps
    if "snapshots" in title:
        rgs = f"**{rg}**" + (" and the target resource group (`TGT_RG`)" if c.get("targetLocation", "").lower() != a["vm"]["location"].lower() else "")
        return [f"*Snapshots*: filter on the name `snap-{vm}-` in {rgs}, select them > *Delete* - *Disk Snapshot Contributor*. "
                "Keep them until the new VM has been validated for a while: they are the last way back."]
    if "replication" in title:
        return [f"*Storage accounts*: the cache account `asrcache…` in **{rg}** (tag `avd-migration=asr-cache`, created by this runbook) > *Delete* - "
                "*Storage Account Contributor*. An account you set in `CACHE_SA_ID` is yours: keep it.",
                "The Recovery Services vault (`VAULT_NAME`) is reused by the next migrations between these regions. When every migration is done: "
                "vault > *Site Recovery infrastructure* > remove the container mappings, containers and fabrics, then delete the vault."]
    if "move collection" in title:
        return ["*Azure Resource Mover* > *Across regions*: select the resources of this migration > *Remove* from the collection - *Contributor* (collection RG).",
                "Resource group `MC_RG` > *Show hidden types* > the move collection `MC_NAME` > *Delete*.",
                "Subscription > *Access control (IAM)* > *Role assignments*: remove the *Contributor* and *User Access Administrator* assignments of the move "
                "collection identity (named after the collection) - *User Access Administrator*.",
                f"When every move between these regions is done: delete the hidden vault `ResourceMove-…` and the cache storage account `resmovecache…` "
                f"created by Resource Mover in **{rg}**."]
    return []


def _merge_removal(parts, a, c):
    """The removal steps (decommission, clean-up) are merged into one manual step: never run by the app, procedure to follow by hand."""
    out, removal, at, num, cur = [], [], None, None, None
    for p in parts:
        m = _HEADING.match(p)
        if m:
            cur = None
            if m.group(3) and m.group(3).startswith(_REMOVAL):
                cur = {"title": m.group(3), "parts": []}
                removal.append(cur)
                if at is None:
                    at, num = len(out), int(m.group(1))
                continue
        if cur is not None:
            cur["parts"].append(p)
        else:
            out.append(p)
    if not removal:
        return parts
    block = [f"### Step {num} - {REMOVAL_TITLE}",
             "**Not run by the app.** Only once the users have validated the new host, an operator removes the old resources by hand, "
             "in the Azure portal or with the Azure CLI commands below (review them, then run them yourself). Mark this step as done when finished: "
             "until then the old resources stay in place and remain the way back."]
    for i, r in enumerate(removal):
        block.append(f"#### {chr(65 + i)}. {r['title']}")
        block += [x for x in r["parts"] if not x.startswith("```")]
        portal = _removal_portal(r["title"], a, c)
        if portal:
            block += ["Azure portal:", "\n".join(f"{k}. {x}" for k, x in enumerate(portal, 1))]
        code = [x for x in r["parts"] if x.startswith("```bash\n")]
        if code:
            block += ["Azure CLI (same variables as the other steps):"] + ["```sh\n" + x[len("```bash\n"):] for x in code]
    out[at:at] = block
    return out


_HEADING = re.compile(r"^### (?:Step (\d+)( \(optional\))? - (.+)|(Rollback))$")
_VAR = re.compile(r'^([A-Z][A-Z0-9_]*)="((?:[^"\\]|\\.)*)"(?:\s*#\s*(.*))?$')
PLACEHOLDER = re.compile(r"<[a-z][a-z0-9 .,/=@\\-]*>", re.I)
EDITABLE = ("TGT_RG", "TGT_SUBNET_ID", "TGT_SIZE", "NEW_VM_NAME", "NEW_COMPUTER_NAME", "IMAGE", "ADMIN_USER",
            "DOMAIN_FQDN", "DOMAIN_OU", "DOMAIN_JOIN_USER", "GRACE_SECONDS", "TGT_ZONE", "TGT_DES_ID", "TGT_AVSET_ID",
            "TGT_PPG_ID", "TGT_HOST_GROUP_ID", "TGT_CRG_ID", "TGT_BACKUP_VAULT_ID", "TGT_BACKUP_POLICY",
            "VAULT_RG", "VAULT_NAME", "ASR_POLICY", "CACHE_SA_ID", "MC_RG", "MC_NAME", "MC_LOCATION")


def plan(item):
    """The runbook of one VM as executable steps: the very scripts of the README, split per step."""
    a, c, strategy = item["assessment"], item["candidate"], item["strategy"]
    c = {**c, "strategy": strategy}
    variables = []
    for line in _variables(a, c):
        m = _VAR.match(line)
        if m:
            value = re.sub(r'\\(["\\$`])', r"\1", m.group(2))
            variables.append({"name": m.group(1), "value": value, "comment": m.group(3) or "",
                              "editable": m.group(1) in EDITABLE or bool(PLACEHOLDER.search(value))})
    secrets = []
    if strategy == STRATEGY_REBUILD:
        secrets.append({"name": "ADMIN_PASSWORD", "label": "Local admin password of the new VM"})
        if c["hostPool"]["joinType"] != "Entra ID":
            secrets.append({"name": "DJ_PWD", "label": "Domain join account password"})

    steps, notes, rollback, rollback_script, current, in_rollback = [], [], [], "", None, False
    for part in _procedure(a, c, strategy):
        m = _HEADING.match(part)
        if m and m.group(4):
            in_rollback, current = True, None
        elif m:
            current = {"n": int(m.group(1)), "title": m.group(3), "optional": bool(m.group(2)), "description": [], "script": ""}
            steps.append(current)
        elif in_rollback and part.startswith("```bash\n"):
            rollback_script += part[len("```bash\n"):-len("\n```")] + "\n"
        elif in_rollback:
            rollback.append(part)
        elif current is None:
            notes.append(part)
        elif part.startswith("```bash\n"):
            current["script"] += part[len("```bash\n"):-len("\n```")] + "\n"
        else:
            current["description"].append(part)
    for st in steps:
        st["description"] = "\n\n".join(st["description"])
        st["kind"] = ("optional" if st["optional"] else "manual" if not st["script"] else
                      "confirm" if st["title"].startswith(("Decommission", "Clean up", "Commit")) else "auto")
        del st["optional"]
    return {"vm": a["vm"]["name"], "vmId": a["vm"]["id"], "strategy": strategy, "targetHostPool": c["hostPool"]["name"],
            "targetLocation": c["targetLocation"], "variables": variables, "secrets": secrets, "steps": steps, "notes": "\n\n".join(notes), "rollback": "\n\n".join(rollback),
            "rollbackScript": rollback_script}


def generate(items, user=None):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    who = (user or {}).get("upn") or (user or {}).get("name") or "unknown user"
    summary = _table(
        ["VM", "Source host pool", "Target host pool", "Region", "Strategy", "Blocking"],
        [[i["assessment"]["vm"]["name"], i["assessment"]["sourceHostPool"]["name"], i["candidate"]["hostPool"]["name"],
          f"{i['assessment']['vm']['location']} → {i['candidate']['targetLocation']}", i["strategy"], "yes" if _blocking(i["candidate"], i["strategy"]) else "no"]
         for i in items],
    )
    head = [
        "# Azure Virtual Desktop - session host migration runbook",
        f"Generated {now} by {who} with the AVD Migration Assessor.",
        WARNING,
        "## Summary", summary,
        "## Prerequisites",
        "- Azure CLI ≥ 2.60 and `jq`; sign in with your own account: `az login` (add `--tenant <id>` if needed).",
        "- Rights: *Desktop Virtualization Contributor* on both host pools, *Virtual Machine Contributor* (+ *Network Contributor* on the target subnet) "
        "for VM operations, *Disk Snapshot Contributor* on source and target resource groups (snapshots), *Role Based Access Control Administrator* or "
        "*User Access Administrator* for role assignments, *Cloud Device Administrator* to delete Entra devices. "
        "See the assessor README *Permissions reference* for the role required by each step.",
        "- Azure Site Recovery (`asr`): *Site Recovery Contributor* on the vault resource group, *Virtual Machine Contributor* on the source VM, "
        "*Contributor* on the target resource group, *Storage Account Contributor* for the cache storage account. "
        "Azure Resource Mover (`resourcemover`): *Owner* on the subscription the first time (the move collection identity gets Contributor + User Access Administrator).",
        "- A maintenance window communicated to the users; FSLogix/profile storage reachable from the target.",
        "- Strategies: " + "; ".join(f"**{k}** = {v}" for k, v in STRATEGIES.items()) + ".",
    ]
    return "\n\n".join(head + [_vm_section(i) for i in items]) + "\n"
