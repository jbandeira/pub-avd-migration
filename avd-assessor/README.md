# AVD Migration Assessor

> **⚠ FOR TEST PURPOSES ONLY - NOT FOR PRODUCTION**
>
> This project is a test/sample tool provided AS-IS, without warranty of any kind, only to HELP a migration team evaluate migration approaches. It is NOT intended for production use, has NOT been validated for production and is NOT a Microsoft supported product. Review the code, run it only against test or non-production VMs, and have the customer / integrator validate it before any use in production. You remain responsible for backups, change management and for every action executed in your Azure environment.

Local web app that assesses Azure Virtual Desktop session hosts before you migrate them to another host pool. It then generates a step-by-step runbook (`README.md`) with the commands to run.

## What it does

1. **Sign in as yourself.** Choose a browser (interactive), device code, or an existing `az login` session. Every Azure call uses your own token. The app never uses a service principal and never writes tokens to disk.
2. **List and select subscriptions.** It lists every subscription your account can see; you pick the ones to work on.
3. **Discover.** It finds all host pools and their session hosts in the selected subscriptions, then resolves each underlying VM (region, size, subnet, status, sessions, health). Each pool is a collapsible item: the collapsed line summarises its hosts (count, available, sessions, assigned users, unhealthy hosts, sizes, subnets); expand it to see and select the individual VMs.
4. **Assess.** For each selected VM it reports:
   - **Associated resources:** managed disks, NICs, private and public IPs, subnet, NSGs, NAT gateway, route table, extensions, auto-shutdown schedule, role assignments on the VM, and the Entra device with the same name.
   - **Candidate host pools:** every other discovered pool, with region, join type, pool type, target subnet, and a suggested strategy.
   - **Target SKU availability:** available, restricted, not offered, or incompatible (Trusted Launch / Gen2). Alternatives with the same vCPU count are listed.
   - **Quota:** family vCPU usage and limit in the target region and subscription, compared with the vCPUs needed.
   - **Azure Site Recovery / Azure Resource Mover feasibility:** for each target, whether the migration is possible with each service, the reason when it is not, and the points to watch (`Azure Site Recovery:` / `Azure Resource Mover:` checks).

   The candidate table stays short: the **Strategy** column only lists the compatible strategies, and the **Checks** column only shows the warnings and blocking issues that apply to the selected strategy (it updates when you change the strategy). **Click the VM name** to open a popup with all the details: VM properties, Entra device, associated resources, role assignments and, for each candidate pool, every strategy with its compatibility and reason, size and quota, and all the checks grouped by strategy.

   **Assessment options** (section 3): pick the **target host pools** in the dropdown (none ticked = every other pool), the **target subnet** and the **target region** (default: the region of the pool's session hosts). The target subnet list only contains the **subnets already used by the session hosts of the discovered pools**, grouped by region; selecting one also sets the target region. When the selected **target region has no subnet used by a discovered pool**, the app lists the session-host capable subnets of that region's VNets (same subscription; gateway, Bastion, firewall, route server and delegated subnets excluded, AVD-named ones first) in the *Target subnet* dropdown and asks you to pick one; validate its DNS, domain/Entra connectivity, outbound access and NSG rules before migrating. In a region that already has pool subnets, only those are accepted. *Auto* uses the subnet of the target pool's session hosts or, with another region, a subnet used by a pool of that region (same subscription), falling back to any VNet of the region. In each VM card, *Re-evaluate targets* (same dropdowns) recomputes the candidates without re-reading the VM.
5. **Generate the runbooks.** Once the assessment is complete, pick a target and strategy per VM. The strategy list only offers the **compatible** strategies for that VM and target; the excluded ones and their reason are in the VM details popup.
   - **Per VM:** each VM box has a *Generate runbook for this VM* button that produces `README-<vm>.md`.
   - **All VMs:** the *Migration runbook* section always produces one `README-migration.md` covering every assessed VM.

   Runbooks are previewed in the page as rendered Markdown, saved to `output/<timestamp>/`, and offered as downloads.

### Migration strategies

| Strategy | When it is suggested | What the runbook does |
|---|---|---|
| `reregister` | Same region, same join type | Snapshot, drain, remove from source pool, re-register the agent with a target token (RDInfraAgent registry + restart `RDAgentBootLoader`), access |
| `rebuild` | Different region or join type (pooled) | Deploy a new session host from the same image in the target subnet (suggested size), Entra/AD join, AVD agent DSC (the new host stays in drain mode if the VM has data disks), access, drain the old VM, copy its data disks to the new host (final snapshot after the drain, same LUN and caching), then decommission the old VM and its disks, NIC, public IP and Entra device |
| `asr` | Never pre-selected (offered when compatible) | Azure Site Recovery (A2A): pre-flight (providers, network, size, outbound connectivity of the VM), vault + fabrics/containers/policy/mapping (reused if present), cache storage account, enable replication to the target subnet with the target name and size, wait for the initial replication, drain, unplanned failover to the latest recovery point, re-apply the configuration (identity, tags, extensions, monitoring, backup, roles), validate, move the AVD registration, verify, access, **commit** the failover and disable the replication, decommission, clean up the cache. The source VM keeps running and serving users until the drain |
| `resourcemover` | Never pre-selected (offered when compatible) | Azure Resource Mover: pre-flight, move collection (identity with Contributor + User Access Administrator on the subscription), add the VM, its NICs (target subnet, dynamic IP) and dependencies (the source VNet is mapped to the existing target VNet, NSGs and public IPs are copied as `<name>-<region>`), prepare (disk replication), drain, initiate the move, re-apply the configuration, validate, move the AVD registration, verify, access, **commit**, decommission, remove the collection and its roles |
| `move` | Different region and **personal** pool (user state on the VM) | Pre-flight checks, drain, guest OS preparation, deallocate, incremental snapshots, cross-region snapshot copy, re-create the network, disks and VM with the source configuration, re-apply extensions/monitoring/backup/identity roles, validate identity and connectivity, re-register, decommission, clean up. See [What the move carries over](#what-the-move-carries-over) |

Compatibility rules:

- **reregister** needs the same join type and the same region (the VM itself does not move).
- **move** needs the same join type (the disks keep the machine identity), a managed OS disk, an available VM size in the target, and a different region or subscription.
- **rebuild** needs an available VM size in the target and a known source image (Marketplace or gallery).
- **move** is also refused for: Confidential VMs, Azure Disk Encryption, shared disks (`maxShares` > 1), Ultra/Premium SSD v2 disks across regions, and target sizes that cannot host the VM (too many data disks or NICs, no Premium storage, NVMe-only for a SCSI VM, no encryption at host). The assessment lists them as `Move:` checks, with the other points to watch.
- **move** and **rebuild** also need every data disk to be a managed disk. Unmanaged VHD data disks must first be converted with `az vm convert`. With **reregister**, data disks simply stay attached.
- The auto-shutdown schedule is recreated with its original time zone, status and e-mail notification.
- **asr** and **resourcemover** need a different region (same subscription for Resource Mover), a managed OS disk, the same join type and an available size. Both are refused for Confidential VMs, unmanaged or ephemeral disks, shared disks, a VM already protected by Site Recovery, and target sizes that cannot host the VM. Site Recovery: OS disk up to 4 TB, no Azure Disk Encryption (not automated). Resource Mover additionally: OS disk up to 2 TB, data disks of 2 GB to 8 TB, no Linux Trusted Launch, Ultra/Premium SSD v2, ADE or customer-managed keys, availability set, proximity placement group, dedicated host, capacity reservation or load balancer.
- Both services replicate through Site Recovery: the VM must **run** during the replication and reach the `AzureSiteRecovery`, `Storage` and `AzureActiveDirectory` service tags. Extensions, RBAC and boot diagnostics are not carried: the runbook re-applies them like `move`.
- The ASR cache storage account is created in the source region with public network access. If a policy denies it (for example `alz-stg-public-net` on landing zones), create an account allowed by the policy (account-scoped exemption, private endpoint) and set `CACHE_SA_ID` before applying.

The preferred compatible strategy is pre-selected. You can switch to another compatible one; the server refuses incompatible combinations.

## Run

Requirements: Python 3.10 or later. Applying migrations also needs Azure CLI, `jq` and bash (Git Bash on Windows). The full prerequisites, their install commands and the roles needed by the user are in [DEPLOYMENT.md](DEPLOYMENT.md).

```bash
./run.sh                  # creates a venv in ~/.local/share/avd-assessor-venv and starts on http://127.0.0.1:5001
PORT=8080 ./run.sh        # other port
```

Windows (PowerShell):

```powershell
.\run.ps1                 # creates a venv in %LOCALAPPDATA%\avd-assessor-venv and starts on http://127.0.0.1:5001
.\run.ps1 -Port 8080      # other port
```

On Windows the app runs natively; each migration step is still a bash script, run by **Git Bash** (Git for Windows). Set `AVD_BASH` to its `bash.exe` if Git is installed in a non-standard folder.

Open http://127.0.0.1:5001.

- **Browser** sign-in opens a Microsoft sign-in page on the machine running the app. From WSL, use **Device code** or **Azure CLI** instead.
- **Tenant ID** is optional; set it to sign in to a specific tenant.

The header shows the **version** of the running app (`git describe --tags --always --dirty`, e.g. `v1.0.0-12-g1df7b96`) and its **build date**: the commit date or, with uncommitted changes (*local changes*, `-dirty`), the time of the latest modified app file. Hover it for the commit, branch, commit date and start time (also at `GET /api/version` and in the first console line). Without a `.git` folder (GitHub ZIP download), they come from `VERSION.txt`, which `git archive` fills in (`export-subst`).

## Console

A console is docked at the bottom of every page. It shows what the app runs in the background, live (refreshed every second):

- every Azure REST call made by the app (ARM and Microsoft Graph), with its HTTP status, duration and number of items: `GET /subscriptions/.../virtualMachines/vm-1?api-version=... -> 200 (114 ms)`;
- the Azure CLI commands of the pre-flight checks (`$ az account show ...`) and their output;
- the commands of every migration step (`$ az vm deallocate ...`, from the bash trace) and their output, tagged `<vm> #<step>`, plus the job events (step started, done, failed, confirmed).

Use the selector to show only the Azure API calls, the CLI and migration steps, or the app events, and the text box to filter the lines. **Follow** keeps the view on the newest line; **Copy** copies the visible lines; **Clear** empties the view only. Collapse the console with its title (a badge counts the new lines) and drag its top edge to resize it; both are remembered by the browser.

Secrets and tokens are masked as in the step logs, and request bodies are never shown. The console keeps the last 5,000 lines in memory; the full history of each migration stays in its audit log (`output/jobs/*.log`).

## Apply a migration from the app

After the assessment, the **Migration** block (section 5) lists the migratable VMs with the target and strategy chosen in their assessment box, and the status of their last migration. Tick one VM and click **Migrate the selected VM…** (or click **Migrate this VM…** in its assessment box). The migration runs the same steps as that VM's runbook, one bash script per step, and shows the progress live.

1. **Pre-flight**: `az`, `jq` and `bash` (Git Bash on Windows) must be installed. The Azure CLI must be signed in (`az login`) **as the same user as the app** and see the source and target subscriptions. The app never uses its own token to make changes; every command runs as you through the CLI.
2. **Parameters**: review or edit the editable variables (new VM name, size, network, and so on). Enter the secrets the plan needs (for example the local admin password). Secrets go to the scripts as environment variables, are masked in the logs, and are never written to disk.
3. **Mode**:
   - *Run automatically* runs the automatic steps one after the other.
   - *Step by step* asks before every step.

   In both modes the job stops for you at manual checks, optional steps and the destructive **Commit** step (asr / resourcemover).
   The removal of the old resources is **never run by the app**: decommission and clean-up are merged into a last manual step, **Remove the old resources (manual)**. It shows the procedure in a highlighted block: for each part (decommission of the source VM, snapshots, replication cache, move collection), the Azure portal actions with the role needed, and the Azure CLI commands to review and run yourself. Mark it as done when finished.

   The panel header also lets you change the **target host pool**, **target region** and **strategy** before starting: the server re-evaluates that target (SKU, quota, subnet, compatibility) and rebuilds the plan. A batch uses the target, strategy and parameters of its own form.
4. Tick the confirmation box, then click **Start migration**.

Progress view:
- Each step shows its status, duration and script, plus an **Output** console. The console lists every command as it runs (`$ az …`, traced with `set -x`) followed by its output, refreshed every 2 s. Secrets and tokens are masked in the console and the audit log.
- When a step **fails**, choose **Retry**, **Skip and continue** or **Abort migration**. Completed steps are not rolled back automatically; the rollback procedure is shown.
- **Roll back** (move strategy, while the job waits or after a failed step) runs the runbook's rollback script as an extra step: the new host is removed from the target pool and the new VM deallocated (kept for analysis), the source VM is started, re-registered with the source pool if it was removed, and opened to new sessions. A failed rollback can be retried. After the *Decommission* step there is nothing left to roll back to.
- Values set by a step (for example the new host name) are carried over to the next steps.
- **Start at step** resumes a migration whose earlier steps already ran, for example after a failed step and an app restart. Earlier steps are marked skipped and not run.
- The steps that create the target VM tag it `avd-migrated-from=<source VM id>`. A retry reuses a VM with that tag. If another VM already uses `NEW_VM_NAME`, the step stops and asks for another name.
- Jobs survive a page reload and an app restart (see [Resume after an app restart](#resume-after-an-app-restart)).
- Each job uses a private copy of the Azure CLI profile, so jobs running at the same time don't change each other's active subscription.
- Audit log: `output/jobs/<date>-<vm>-<job id>.log`.

Permissions: applying needs the write rights listed per step in [Permissions reference](#permissions-reference).

### Migrate a batch of VMs with one set of parameters

The **4. Assessment** section starts with a summary table: one row per VM with its source pool, region, size, recommended target, strategy and status (ready / warnings / blocking). Below it, each VM has a collapsed box (click to expand) with its target options and a short candidate table (target pool, strategy, size and quota, issues for the selected strategy). **All details…** or the VM name opens the full assessment.

After assessment, tick the **Report** checkboxes and choose **Export selected VMs**, or use **Export all assessed VMs**. Export a self-contained **HTML** report (open offline, or print to PDF) or the complete **JSON** data. Both include the VM inventory, NICs, disks, identities, target candidates, all strategy alternatives, checks, quotas and unavailable-data reasons collected by the assessment, including blocked VMs and VMs without compatible targets. Failed assessments must be rerun before they can be exported. The export is a read-only snapshot, not an execution log or migration runbook. Reports contain infrastructure and identity information; handle them securely.

Each assessment also queries the VM's **Azure Activity Log** for the last **90 days**. The VM card shows the latest successful deallocation's timestamp and caller; **All details...** shows its operation/status, identity type (only when recorded), principal/client application IDs, managed identity resource, client IP and correlation ID. These details are included in both full report formats. This is historical evidence, not proof of the cause of the current power state: a caller alone cannot distinguish portal, CLI, scripts or scheduled automation. No directory lookup or additional Azure changes are performed. Missing permissions (Activity Log read access), network errors and absent successful events are shown explicitly rather than guessed. Older events may have expired; new events can take 3-20 minutes to appear. Re-assess to refresh the evidence. See [Azure Activity Log](https://learn.microsoft.com/azure/azure-monitor/fundamentals/activity-log).

To migrate several VMs at once:

1. Tick them in the **Migration** block (section 5). A batch only takes VMs of the **same source host pool**: once a VM is ticked, the VMs of the other pools are disabled. Then click **Migrate N selected VMs…**.
2. Choose **one target host pool** and **one strategy** for all of them. Only the target pools and strategies usable by every selected VM are offered. Optionally choose the target subnet (one already used by a discovered pool or, in a region without one, a subnet of that region's VNets) or the region.
3. Review the **migration parameters**, shared by all the VMs (target resource group, subnet, size, zone, grace period, vault…). A parameter whose default differs between VMs shows *differs per VM*; leave it empty to keep each VM's own value. The new VM names stay unique per VM and are listed in the VMs table. Click **Re-check with these parameters** after editing them.
4. Enter the secrets once (for example `ADMIN_PASSWORD`), choose the mode and the **number of migrations running at the same time** (1-20, default 3), tick the confirmation and click **Start**. It is only enabled when every VM passes the pre-flight. The other migrations stay *Queued* and start as soon as a slot frees up.

The **7. Migration progress** section tracks every batch and every migration still in progress: status, current step, progress bar, last message. Refreshed every 3 s while something runs.
- **Details** opens the full step-by-step view of a migration (output, retry/skip/abort, rollback).
- **Continue all waiting** releases every migration waiting at a gate (manual check, optional or destructive step). It asks for an extra confirmation when one of them waits at a destructive step (commit).
- **Abort all** cancels queued migrations and stops running ones. Completed steps are not rolled back.
- A waiting or failed migration keeps its slot, so the batch does not start more migrations than the limit.

### Resume after an app restart

The job state is saved to disk (`output/jobs/state/job-<id>.json`, `batch-<id>.json`, mode 0600) at every change, without secrets or tokens. Every step runs as a detached process (own session) writing to `output/jobs/work/<id>/`:
- If the app stops (crash, reboot of the app, closed terminal), **a running step keeps running**. When the app starts again, it re-attaches to the step if it is still running, or reads its exit code if it finished in the meantime.
- Migrations that were running are marked **Interrupted**. Queued migrations of a batch stay queued.
- Click **Resume** (on the migration, or **Resume the batch**) and re-enter the secrets, because they are never written to disk. The app checks again that the Azure CLI is signed in as the same user who started the migration; only that user can resume it.
- The migration restarts at the step where it stopped: a step that finished while the app was down is not run again; a step whose process died without an exit code is shown as *interrupted* with **Retry / Skip / Abort**; a step that was waiting for you asks again.
- Each job gets a fresh copy of the Azure CLI profile on resume, so run `az login` first if the CLI session expired.
- The VM cards need a new assessment after a restart (assessments are kept in memory), but the **Migration progress** section works directly from the saved state.

If the machine running the app reboots, the running step is lost too: it is shown as interrupted on the next start; retry it (the steps are idempotent: a retry reuses the VM tagged `avd-migrated-from`, existing snapshots and disks).

## What the move carries over

The move copies the disks, so the OS, the apps, the user data **and the vTPM state** (it is stored with the OS disk of a Trusted Launch VM) are kept. BitLocker keys sealed in the vTPM and the Entra device keys therefore survive the move: the runbook does **not** suspend BitLocker; it checks and repairs instead.

| Step | What it handles |
|---|---|
| Pre-flight checks | Target RG; resource providers (Compute, Network, and DevTestLab/Insights/Maintenance/RecoveryServices when used); EncryptionAtHost feature; free names (a resource tagged by a previous attempt of the same migration is reused); free addresses in the target subnet; disk encryption set in the target region; user-assigned identities readable; marketplace terms accepted; `az deployment group validate` of a NIC and a disk like the real ones (catches Azure Policy denials). Nothing is created |
| Drain | As before |
| Prepare the guest OS | Fails if the vTPM is locked out (Azure refuses such disks). Adds a BitLocker recovery password if missing and escrows it to Entra ID (or AD). Moves the page file to C: if the target size has no temporary disk. Prints the drive letters and the join state |
| Stop and snapshot | Incremental snapshot of every managed disk |
| Copy the snapshots | Cross-region only (`--copy-start`, progress every minute, DES set when `TGT_DES_ID` is). In the same region the disks are created directly from the source snapshots, also across subscriptions |
| Re-create the network | Every NIC (primary first, extra IP configurations), accelerated networking when the target size supports it, IP forwarding, DNS servers, NSG (copied to the target region with its ASGs when the region or subscription changes), application security groups, a new Standard static public IP if the source had one, load balancer pools (same region and subscription only), tags |
| Re-create disks and VM | Same SKU, zone (`TGT_ZONE`, not for ZRS disks), customer-managed keys (`TGT_DES_ID`), tags; VM with the same security type (Trusted Launch), license, marketplace plan, system + user-assigned identities, encryption at host, NVMe controller, availability set / PPG / dedicated host / capacity reservation (`TGT_*` variables), tags |
| Re-apply the VM configuration | Boot diagnostics, VM extensions (public settings; the AVD/join/encryption ones are handled by the runbook and MDE is onboarded by Defender), Azure Monitor data collection rule associations, Update Manager maintenance configurations, auto-shutdown, Azure Backup (`TGT_BACKUP_VAULT_ID` must be a vault in the target region), the roles granted to the VM's system identity. Best effort: failures are listed as `WARNING` lines and the step does not fail |
| Validate | Inside the new VM: dsregcmd, BitLocker (protection resumed if suspended), domain secure channel, reachability of the FSLogix shares (port 445). Re-joins Entra ID only if the join is broken (deletes the old device first; Intune enrolment kept if the device was managed). Fails before users are moved if a check fails |
| Move registration, Verify, Access | As before; Verify also lists failing session host health checks |
| Remove the old resources (manual) | Not run by the app. Decommission: also stops Azure Backup of the old VM (recovery points retained). Snapshots: delete them once the new VM has been validated |

Not carried over (shown as notes in the runbook): the OS profile, so the portal's Connect page shows no username; the move records the source local admin in a `localAdminUsername` tag instead, and the account still exists in Windows with the same password. Also not carried over: the patch orchestration mode (no OS profile on a VM attached to an existing disk), extension protected settings, Key Vault access policies of non-RBAC vaults and role grants outside the VM's subscription, static private IPs (the new NIC gets an address of the target subnet), load balancers across regions. Data collection rule, maintenance configuration and backup vault are regional resources: cross-region, re-create them in the target region if the association fails.

## Microsoft support / AVD product group guidance - coverage

| Guidance | How the app handles it |
|---|---|
| No single Microsoft tool for moving persistent personal session hosts across regions | The app chains documented building blocks (snapshot copy, ASR, Resource Mover, rebuild, agent re-registration) into a reviewed runbook. |
| Host pool and session hosts can be in different regions: keep the pool, move only the VMs | Select a **target region** different from the VM's: the **current host pool** becomes a candidate (badge *current pool*). The VM is moved with move / asr / resourcemover / rebuild and re-registered to the same pool. |
| Methods: Resource Mover, ASR, snapshot/disk copy, Azure Backup restore | `resourcemover`, `asr`, `move` (snapshot copy) and `rebuild` are automated. **Azure Backup restore** (Cross Region Restore of a GRS vault) is not automated: restore the VM in the secondary region from the portal, then use the steps *Re-apply the VM configuration* → *Access* of a `move` runbook as a checklist. |
| New host pool: remove from the old pool, reboot, register with a new token | The *Move the AVD registration* step removes the session host from the source pool, gets (or creates) a registration token for the target pool, re-registers the agent, then **reboots the VM**. |
| Export user-to-session-host assignments before the migration and re-create them | The *Drain* step exports `assignedUser` to `assigned-user-<host>.txt` in the job folder; the *Access* step re-applies it in the target personal pool (fallback: value seen at assessment). |
| Do not remove the VMs from AD / Entra ID for a pool change | `move`, `asr` and `resourcemover` keep the OS disk, so the decommission step **does not** delete the Entra device or AD computer object. Only `rebuild` (new VM, new identity) removes the old one. |
| Validate domain connectivity, networking, DNS, identity, profile access, apps, agent registration | The *Validate* step (inside the new VM, before users move) checks the Entra/domain join and secure channel, DC SRV records in DNS and `nltest /dsgetdc`, BitLocker, FSLogix share (445), `login.microsoftonline.com` / `rdbroker.wvd.microsoft.com` (443) and the AVD agent services. *Verify* waits for the host to be *Available* and lists failing health checks. Applications are checked with a test user sign-in. |

## Permissions reference

Every Azure call is made **as the signed-in user**: by the app with the user's token, and by the Apply engine through the user's `az login` session. No service principal or stored secret is involved. The roles below are Azure built-in roles, checked against their definitions with `az role definition list`. *Contributor* or *Owner* at the same scope also works, except where noted.

### Scopes used below

| Scope | Meaning |
|---|---|
| **Source RG** | Resource group of the VM being migrated (VM, disks, NICs, public IPs, auto-shutdown schedule) |
| **Target RG** | Resource group of the target host pool, where new VMs, disks, NICs and snapshot copies are created |
| **Source / target host pool** | The `Microsoft.DesktopVirtualization/hostPools` resource (or its RG) |
| **Target subnet** | Subnet of the target host pool's VNet, which the new NIC joins |

### App interactions (assessment, read-only)

| App action | Azure interaction | Minimal role / permission |
|---|---|---|
| Sign in (browser, device code or Azure CLI) | Entra ID token for ARM and Microsoft Graph, public Azure CLI client | Any tenant user. Some tenants require admin consent for Graph |
| List subscriptions | `GET /subscriptions` | Any role on the subscription. Subscriptions without a role are not listed |
| Discover VMs | `GET hostPools`, `sessionHosts`, `userSessions`, `GET virtualMachines` | **Reader**, or *Desktop Virtualization Reader* plus *Reader* on the VM RGs |
| Assess: VM and associated resources | `GET` VM + instance view, disks, NICs, public IPs, NSGs, VNets/subnets, NAT gateways, route tables, extensions | **Reader** on the source RG and on the network RGs |
| Assess: auto-shutdown | `GET Microsoft.DevTestLab/schedules/shutdown-computevm-<vm>` | **Reader** on the source RG |
| Assess: role assignments on the VM | `GET Microsoft.Authorization/roleAssignments` at VM scope | **Reader** (includes `Microsoft.Authorization/*/read`) |
| Assess: candidate host pools | `GET hostPools`, VNets of the target host pools | **Reader** on the candidate subscriptions/RGs |
| Assess: SKU availability | `GET Microsoft.Compute/skus` (restrictions, zones) | **Reader** on the target subscription |
| Assess: quota | `GET Microsoft.Compute/locations/<region>/usages` | **Reader** on the target subscription |
| Assess: Entra device | Graph `GET /v1.0/devices?$filter=displayName eq '<computer>'` | Graph **Device.Read.All** (delegated). Optional: shown as *unavailable* if missing |
| Generate runbook (single or per VM) | None, built locally from the assessment | None |
| Assess: monitoring, updates, backup, identity | `GET dataCollectionRuleAssociations`, `configurationAssignments` at VM scope; Resource Graph `POST /providers/Microsoft.ResourceGraph/resources` (Recovery Services protected items); `GET roleAssignments?$filter=principalId eq <VM identity>` at subscription scope | **Reader** on the source subscription. Missing data is skipped |
| Apply: preflight | `az account show --subscription <src/tgt>` + signed-in UPN check | Any role on both subscriptions (Reader) |

### Strategy **reregister**: same VM, agent re-registered with the target host pool

| Step | Azure operations | Required role (scope) |
|---|---|---|
| 1 Back up the disks | `az snapshot create --incremental` from each disk | **Disk Snapshot Contributor** (source RG) + disk read (*Reader*) |
| 2 Drain | `PATCH sessionHosts` (`allowNewSession=false`), `GET userSessions`, `POST …/sendMessage`, `DELETE userSessions?force` | **Desktop Virtualization Session Host Operator** + **User Session Operator** (source host pool), or *Desktop Virtualization Contributor* |
| 3 Start VM + token | `az vm start`; `POST hostPools/retrieveRegistrationToken`, `PATCH hostPools` (`registrationInfo`) if expired | **Virtual Machine Contributor** (source RG); **Desktop Virtualization Host Pool Contributor** (target host pool) |
| 4 Remove from source pool | `DELETE sessionHosts/<host>?force=true` | **Desktop Virtualization Session Host Operator** (source host pool) |
| 5 Re-register agent | `az vm run-command invoke` (`runCommand/action`) | **Virtual Machine Contributor** (source RG) |
| 6 Verify | `GET sessionHosts` | **Desktop Virtualization Reader** (target host pool) |
| 7 Access | `GET applicationGroups`; `az role assignment create` (*Virtual Machine User Login*, *Desktop Virtualization Power On Contributor* for the AVD service principal); `az ad sp show`; `PATCH sessionHosts` (`assignedUser`, personal pools) | *Reader*; **Role Based Access Control Administrator** or **User Access Administrator** (VM / RG); default Entra user rights; *Session Host Operator* (target host pool) |
| 8 (optional) Move resources | `az resource move` VM, disks, NICs, public IPs | **Contributor** on source *and* target RG (`resourceGroups/moveResources/action`) + `subnets/join/action` |

### Strategy **rebuild**: new VM in the target, data copied, source decommissioned

In every strategy the *Decommission* and *Clean up* rows below form the single manual step **Remove the old resources (manual)**: the roles are those of the operator who performs it by hand.

| Step | Azure operations | Required role (scope) |
|---|---|---|
| 1 Back up the disks | `az snapshot create --incremental` | **Disk Snapshot Contributor** (source RG) |
| 2 Deploy new host | `az vm create` (new NIC, OS disk, system-assigned identity, `avd-migrated-from` tag) | **Virtual Machine Contributor** (target RG) + **Network Contributor** or `subnets/join/action` (target subnet) |
| 3 Join identity | `az vm extension set` AADLoginForWindows or JsonADDomainExtension | **Virtual Machine Contributor** (target RG); AD: a domain account allowed to join computers |
| 4 Register with target pool | Registration token (`retrieveRegistrationToken`, `PATCH hostPools`); `az vm extension set` DSC (AVDAgentRegistration) | **Desktop Virtualization Host Pool Contributor** (target host pool) + **Virtual Machine Contributor** (target RG) |
| 5 Auto-shutdown | `az rest PUT Microsoft.DevTestLab/schedules` | **Virtual Machine Contributor** (includes `Microsoft.DevTestLab/schedules/*`) (target RG) |
| 6 Verify | `GET sessionHosts` | **Desktop Virtualization Reader** (target host pool) |
| 7 Access | As reregister step 7 | **Role Based Access Control Administrator** / **User Access Administrator** (new VM / RG) |
| 8 User data and apps | Manual | n/a |
| 9 Drain the source | As reregister step 2 | **Session Host Operator** + **User Session Operator** (source host pool) |
| 10 Copy data disks | `az vm deallocate`; `az snapshot create` (+ `--copy-start` cross-region); `az disk create --source <snapshot>`; `az vm disk attach`; `az vm run-command invoke`; `PATCH sessionHosts` | **Virtual Machine Contributor** (source + target RG); **Disk Snapshot Contributor** (source + target RG); *Session Host Operator* (target host pool) |
| 10/11 Decommission | `DELETE sessionHosts`; `az vm delete`; `az resource delete` NICs, disks, public IPs, schedule; Graph `DELETE /devices/<id>` | **Session Host Operator** (source host pool); **Virtual Machine Contributor** + **Network Contributor** for public IPs (source RG); Entra **Cloud Device Administrator** (or Intune Administrator) for the device |

### Strategy **move**: same disks copied to the target region/subscription

Step numbers are for a cross-region move; in the same region there is no *Copy the snapshots* step.

| Step | Azure operations | Required role (scope) |
|---|---|---|
| 1 Pre-flight checks | `az group show`, `az provider show`, `az feature show`, `az resource show`, `az network vnet subnet show`, `az disk-encryption-set show`, `az identity show`; `az vm image terms accept` (marketplace plan only); `az deployment group validate` | **Reader** (target subscription); `Microsoft.MarketplaceOrdering/agreements/*` (**Contributor** on the target subscription) to accept terms; **Virtual Machine Contributor** (target RG, includes `Microsoft.Resources/deployments/*`) |
| 2 Drain | As reregister step 2 | **Session Host Operator** + **User Session Operator** (source host pool) |
| 3 Prepare the guest OS | `az vm start`; `az vm run-command invoke` | **Virtual Machine Contributor** (source RG) |
| 4 Stop + snapshot | `az vm deallocate`; `az snapshot create --incremental` per disk | **Virtual Machine Contributor** + **Disk Snapshot Contributor** (source RG) |
| 5 Copy snapshots | `az snapshot create --copy-start --source <src snapshot>` in the target RG; `az snapshot show` polling | **Disk Snapshot Contributor** (source and target RG); **Reader** on the disk encryption set if `TGT_DES_ID` is set |
| 6 Re-create the network | `az rest GET/PUT networkSecurityGroups`; `az network asg create`; `az network public-ip create`; `az network nic create` / `ip-config create` | **Network Contributor** (target RG); `subnets/join/action` on the target subnet; `networkSecurityGroups/join/action`, `applicationSecurityGroups/joinIpConfiguration/action`, `publicIPAddresses/join/action`, `loadBalancers/backendAddressPools/join/action` where reused (Network Contributor on those) |
| 7 Re-create disks and VM | `az disk create --source <snapshot>`; `az vm create --attach-os-disk` (identities, plan, zone, placement); `az vm disk attach` | **Virtual Machine Contributor** (target RG) + snapshot read (**Disk Snapshot Contributor** where the snapshots are); **Managed Identity Operator** on user-assigned identities; **Reader** on the disk encryption set; **Contributor** on an availability set, PPG, host group or capacity reservation group in another RG |
| 8 Re-apply the configuration | `az vm boot-diagnostics enable`; `az vm extension show/set`; `PUT dataCollectionRuleAssociations`; `PUT configurationAssignments`; `PUT DevTestLab/schedules`; `az backup protection enable-for-vm`; `az role assignment create` | **Virtual Machine Contributor** (target RG); **Monitoring Contributor** (DCR + new VM); **Scheduled Patching Contributor** or Contributor (maintenance configuration + new VM); **Backup Contributor** (target vault) + VM Contributor; **Role Based Access Control Administrator** at the scopes of the identity's roles |
| 9 Validate | `az vm run-command invoke`; if the Entra join is broken: Graph `DELETE /devices/<id>`, `az vm extension set` AADLoginForWindows, `az vm restart` | **Virtual Machine Contributor** (target RG); Entra **Cloud Device Administrator** for the device deletion |
| 10 Move AVD registration | Token on the target pool; `DELETE sessionHosts` on the source; `az vm run-command invoke` | **Host Pool Contributor** (target host pool); **Session Host Operator** (source host pool); **Virtual Machine Contributor** (target RG) |
| 11 Verify | `GET sessionHosts` | **Desktop Virtualization Reader** (target host pool) |
| 12 Access | As reregister step 7 | **Role Based Access Control Administrator** / **User Access Administrator** |
| 13 Decommission | As rebuild decommission; `az backup protection disable` (retain data) | As rebuild decommission; **Backup Contributor** (source vault) |
| 14 Clean up snapshots | `az snapshot delete` | **Disk Snapshot Contributor** (source and target RG) |
| Rollback | `DELETE sessionHosts` (target), `az vm deallocate` (new VM), `az vm start` (source), registration token + `run-command` re-registration on the source pool, `PATCH sessionHosts` | **Session Host Operator** (both pools) + **Host Pool Contributor** (source pool); **Virtual Machine Contributor** (source and target RG) |

### Strategy **asr**: Azure Site Recovery (A2A) replication and failover

| Step | Azure operations | Required role (scope) |
|---|---|---|
| 1 Pre-flight | `az provider register Microsoft.RecoveryServices`; `az group show`, `az network vnet subnet show`, `az vm list-skus`; `az vm start`; `az vm run-command invoke` (outbound test) | Provider registration: **Contributor** on the target subscription (once); **Reader**; **Virtual Machine Contributor** (source RG) |
| 2 Vault and replication infrastructure | `az backup vault create`; `PUT replicationFabrics`, `replicationProtectionContainers`, `replicationPolicies`, `replicationProtectionContainerMappings` | **Contributor** on the vault RG (vault creation), then **Site Recovery Contributor** (vault) |
| 3 Cache storage account | `az storage account create` (source region, created with public access disabled), then *open_cache*: `az monitor activity-log list` (policies that modified it), `PUT policyExemptions` (Waiver, scope: the account only) for the modify/deny assignments that lock it, `az storage account update` (public network access, shared key) | **Storage Account Contributor** (vault RG) + **Resource Policy Contributor** on the account (exemptions) + **Monitoring Reader** |
| 4 Enable replication | `PUT replicationProtectedItems` (A2A: disks, target RG, network, subnet, name, size); installs the Site Recovery extension on the VM | **Site Recovery Contributor** (vault) + **Virtual Machine Contributor** (source RG) + **Contributor** (target RG) + `subnets/join/action` (target subnet) + `Microsoft.Storage/storageAccounts/*` on the cache account |
| 5 Wait for replication | `GET replicationProtectedItems` | **Site Recovery Reader** (vault) |
| 6 Drain | As reregister step 2 | **Session Host Operator** + **User Session Operator** (source host pool) |
| 7 Fail over | `POST …/unplannedFailover` (source VM shut down) | **Site Recovery Operator** (vault) + **Virtual Machine Contributor** (source and target RG) |
| 8 Re-apply the configuration | `az vm identity assign`, `az vm update` (license, tags, encryption at host), then as move step 8 | As move step 8 |
| 9-12 Validate, AVD registration, verify, access | As move steps 9-12 | As move steps 9-12 |
| 13 Commit + disable replication | `POST …/failoverCommit`; `POST …/remove` | **Site Recovery Operator** / **Contributor** (vault) |
| 14 Decommission | As move decommission | As move decommission |
| 15 Clean up | `az storage account delete` (cache) | **Storage Account Contributor** (vault RG) |
| Rollback | Before the commit: as move rollback (new VM deallocated, source VM restarted and re-registered) | As move rollback |

### Strategy **resourcemover**: Azure Resource Mover

Resource Mover always performs the prepare, move and commit as the move collection's managed identity (a service requirement, it cannot run as a user); every other step runs as the signed-in user. To run every action as the signed-in user, use the `move` strategy ([Resource Mover FAQ](https://learn.microsoft.com/azure/resource-mover/common-questions#how-is-managed-identity-used-in-resource-mover)).

| Step | Azure operations | Required role (scope) |
|---|---|---|
| 1 Pre-flight | As asr step 1 (`Microsoft.Migrate` provider) | As asr step 1 |
| 2 Move collection | `PUT Microsoft.Migrate/moveCollections` (system-assigned identity); `az role assignment create` *Contributor* + *User Access Administrator* for the identity on the subscription | **Contributor** (collection RG) + **Owner** or **User Access Administrator** on the subscription (role assignments, first move only) |
| 3 Add resources | `PUT moveResources` (VNet → existing target VNet, NICs, VM, NSGs, public IPs), `POST resolveDependencies`, `GET unresolvedDependencies` | **Contributor** (collection RG); the collection identity reads the source resources |
| 4 Prepare | *open_cache* on the `resmovecache*` account created by Resource Mover in the VM RG (as asr step 3), then `POST prepare` (replication starts); a failed prepare is retried twice after re-opening the cache | **Contributor** (collection RG) + **Storage Account Contributor** and **Resource Policy Contributor** on the cache account (VM RG) |
| 5 Drain | As reregister step 2 | **Session Host Operator** + **User Session Operator** (source host pool) |
| 6 Initiate the move | `POST commit` of the VNet mapped to the existing target VNet (required by Resource Mover before moving the NICs; nothing changes on either VNet), then `POST initiateMove` (source VM shut down, target VM created by the collection identity) | **Contributor** (collection RG) |
| 7-11 Configuration, validate, AVD registration, verify, access | As asr steps 8-12 | As move steps 8-12 |
| 12 Commit | `POST commit` | **Contributor** (collection RG) |
| 13 Decommission | As move decommission | As move decommission |
| 14 Clean up | `POST bulkRemove`, `DELETE moveCollections`, `az role assignment delete` | **Contributor** (collection RG) + **User Access Administrator** (subscription) |
| Rollback | `POST discard` (before the commit), then as move rollback | **Contributor** (collection RG) + as move rollback |

### Minimal role set to apply any strategy

| Scope | Role(s) |
|---|---|
| Source and target subscriptions | **Reader** (assessment, preflight) |
| Source and target host pools | **Desktop Virtualization Contributor**, or the finer **Host Pool Contributor** (target) + **Session Host Operator** + **User Session Operator** (both) |
| Source RG | **Virtual Machine Contributor** + **Disk Snapshot Contributor** (+ **Network Contributor** to delete public IPs at decommission) |
| Target RG | **Virtual Machine Contributor** + **Disk Snapshot Contributor** (+ **Network Contributor**, **Monitoring Contributor**, **Backup Contributor** for the move configuration steps) |
| User-assigned identities of the VM (move) | **Managed Identity Operator** |
| Target subscription (move with a marketplace plan) | **Contributor**, or a role with `Microsoft.MarketplaceOrdering/agreements/*`, to accept the image terms once |
| Target subnet / VNet | **Network Contributor**, or a custom role with `Microsoft.Network/virtualNetworks/subnets/join/action` (VM Contributor includes it only where it is assigned) |
| New VM or target RG | **Role Based Access Control Administrator** (can be constrained to the two roles used) or **User Access Administrator** |
| Entra ID | **Cloud Device Administrator** to delete stale devices; Graph **Device.Read.All** to look them up |
| Active Directory (AD DS join only) | A domain account allowed to create/join computer objects in the target OU |
| Recovery Services vault RG (asr) | **Contributor** (vault + cache storage account), or **Site Recovery Contributor** on an existing vault + **Storage Account Contributor** |
| Subscription (resourcemover) | **Owner** (or Contributor + User Access Administrator) for the first move of a region pair: the collection identity gets Contributor + User Access Administrator |
| Replication cache storage account (asr, resourcemover) | **Resource Policy Contributor** when an Azure Policy disables public network access or shared key on storage accounts (the runbook exempts the cache account only, then re-opens it: Site Recovery cannot write to a locked cache — error *Recovery Services vault does not have permission to access storage account*) |

Notes:
- **Contributor** on the RGs and host pools covers every ARM step **except** role assignments (step *Access*): Contributor cannot write `Microsoft.Authorization/roleAssignments`. **Owner** covers both.
- No Azure role covers Entra device deletion. Without *Cloud Device Administrator* the Graph call returns `Authorization_RequestDenied`. Have an admin delete the device, otherwise the computer name cannot be reused for an Entra join.
- *Virtual Machine Contributor* does **not** include `Microsoft.Compute/snapshots/*`, hence *Disk Snapshot Contributor*.
- Role assignments can take up to 10 minutes to apply. Re-run `az login` (or `az account get-access-token`) after a new grant.
- The registration token is a secret: the app masks it in output and logs. Anyone with *Host Pool Contributor* can retrieve it.

## Security

- Listens on `127.0.0.1` only.
- Rejects requests whose `Host` header is not `127.0.0.1` or `localhost`, to block DNS rebinding.
- API calls must carry a custom `X-Requested-With` header, to block CSRF.
- Sets a strict Content-Security-Policy, and all values are HTML-escaped in the UI.
- Tokens stay in the memory of the process; sign out or stop the app to drop them. Assessment data is kept in memory; only generated runbooks, job audit logs and job state (no secrets, no tokens, mode 0600) are written to `output/`. A job's copy of the Azure CLI profile is kept in `output/jobs/work/<id>/` while the job is unfinished and deleted when it ends.
- Applying a migration needs an explicit confirmation, and the Azure CLI identity must match the signed-in user.

## Tests

```bash
~/.local/share/avd-assessor-venv/bin/pip install pytest
~/.local/share/avd-assessor-venv/bin/python -m pytest -q tests
```

Windows (PowerShell, after a first `.\run.ps1`):

```powershell
& "$env:LOCALAPPDATA\avd-assessor-venv\Scripts\python.exe" -m pip install pytest
& "$env:LOCALAPPDATA\avd-assessor-venv\Scripts\python.exe" -m pytest -q tests
```

## Files

| File | Purpose |
|---|---|
| `app.py` | Flask API and static file server |
| `azure_client.py` | User sign-in (browser, device code, CLI) and the ARM/Graph REST client (paging, throttling retries) |
| `assessment.py` | Discovery, SKU/quota/candidate logic, per-VM assessment |
| `readme_gen.py` | Markdown runbook generator and executable step plan (`plan()`) |
| `activity.py` | In-memory feed of the background commands and their output, shown in the console |
| `executor.py` | Runs the plan step by step through the Azure CLI (pre-flight, gates, retry/skip/cancel, audit log), batches with a parallel limit, persisted state and resume after a restart |
| `version.py`, `VERSION.txt` | Git version and build date shown in the header |
| `static/` | Single-page UI |
| `run.sh` / `run.ps1` | Launchers for Linux/macOS (bash) and Windows (PowerShell) |
| `install-prereqs.ps1` / `install-prereqs.sh` | Install the prerequisites missing or older than the minimum version |
| `DEPLOYMENT.md` | Workstation prerequisites with install commands, roles needed by the user, troubleshooting |
