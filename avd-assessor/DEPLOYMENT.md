# AVD Migration Assessor - deployment guide

> **⚠ FOR TEST PURPOSES ONLY - NOT FOR PRODUCTION**
>
> This project is a test/sample tool provided AS-IS, without warranty of any kind, only to HELP a migration team evaluate migration approaches. It is NOT intended for production use, has NOT been validated for production and is NOT a Microsoft supported product. Review the code, run it only against test or non-production VMs, and have the customer / integrator validate it before any use in production. You remain responsible for backups, change management and for every action executed in your Azure environment.

The app is a local web application. It runs on the operator's workstation, listens on `http://127.0.0.1` only, and makes every Azure call **as the signed-in user**. No server, service principal or managed identity is deployed.

Supported workstations:

| OS | Shell used to start the app | Shell used to run the migration steps |
|---|---|---|
| **Windows 10/11** (x64 or ARM64) | PowerShell: `.\run.ps1` | **Git Bash** (from Git for Windows), started by the app |
| Linux / WSL | bash: `./run.sh` | bash |
| macOS | bash/zsh: `./run.sh` | bash |

---

## 1. Prerequisites

| Component | Version | Used for | Required for |
|---|---|---|---|
| **Python** | 3.10 or later (3.12 recommended) | The app itself (Flask, azure-identity) | Everything |
| **Azure CLI** (`az`) | 2.60 or later | Every command of the migration steps, run as you | Applying migrations (not needed for assessment and runbooks only) |
| **jq** | 1.6 or later | JSON parsing in the migration steps | Applying migrations |
| **bash** + `curl` | bash 4+ | Runs the migration steps. **On Windows: Git for Windows** (Git Bash, includes `curl`). The WSL `bash.exe` is **not** used | Applying migrations |
| **Git** | any | Getting the code | Install only |
| Web browser | Edge, Chrome, Firefox | The user interface and the interactive sign-in | Everything |

Network access from the workstation (HTTPS, port 443):

| Endpoint | Purpose |
|---|---|
| `login.microsoftonline.com` | Sign-in (app and Azure CLI) |
| `management.azure.com` | Azure Resource Manager (assessment and migration) |
| `graph.microsoft.com` | Entra device lookup and deletion (optional) |
| `pypi.org`, `files.pythonhosted.org` | Python packages, at the first start only |
| `aka.ms`, `azcliprod.blob.core.windows.net`, `github.com` | Installers (Azure CLI, jq, Git) |

### 1.1 Install on Windows (PowerShell)

`install-prereqs.ps1` (in the `avd-assessor` folder, see [2. Get the app](#2-get-the-app); without Git yet, download the file from the repository) checks the installed version of each component first and **only installs or upgrades what is missing or older than the minimum** of the table above. Components already at that version or newer are left untouched. Open **PowerShell** (no admin rights needed for the user-scope packages; winget asks for elevation when a package needs it):

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass   # this session only
.\install-prereqs.ps1 -CheckOnly      # report only: [ok] / [missing] per component, installs nothing
.\install-prereqs.ps1                 # install the missing components, upgrade the older ones
```

| Component | Check | If missing | If older |
|---|---|---|---|
| Python 3.10+ | `py -3` (or `python`, except the Microsoft Store stub) | `winget install -e --id Python.Python.3.12` | same: installed side by side, `py -3` picks the newest |
| Azure CLI 2.60+ | `az version` | `winget install -e --id Microsoft.AzureCLI` | `winget upgrade -e --id Microsoft.AzureCLI` (falls back to `install` if it was not installed by winget) |
| jq 1.6+ | `jq --version` | `winget install -e --id jqlang.jq` | `winget upgrade -e --id jqlang.jq` |
| Git Bash 4+ with curl, Git 2+ | `bash --version` of Git for Windows (`$env:AVD_BASH`, `C:\Program Files\Git`, `%LOCALAPPDATA%\Programs\Git`), `git --version` | `winget install -e --id Git.Git` | `winget upgrade -e --id Git.Git` |

The script reloads the `PATH` after each installation and re-checks the version; it ends with exit code 1 and the list of the components still missing. **Close and reopen PowerShell** if something was installed, so the new `PATH` is loaded everywhere.

Manual equivalent, one component at a time (check first, install only if the check fails or shows an older version):

```powershell
py --version                                   # Python 3.10+   else: winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
az version -o json                             # 2.60+          else: winget install (or upgrade) -e --id Microsoft.AzureCLI
jq --version                                   # 1.6+           else: winget install (or upgrade) -e --id jqlang.jq
& "$env:ProgramFiles\Git\bin\bash.exe" --version   # 4+      else: winget install (or upgrade) -e --id Git.Git
git --version
```

Without winget (locked-down workstations), download the installers instead:

| Component | Download |
|---|---|
| Python | https://www.python.org/downloads/windows/ (tick *Add python.exe to PATH*) |
| Azure CLI | https://aka.ms/installazurecliwindowsx64 (MSI) |
| jq | https://github.com/jqlang/jq/releases (`jq-windows-amd64.exe`, rename to `jq.exe` and put it in a folder of the `PATH`) |
| Git for Windows | https://git-scm.com/download/win |

Git Bash installed somewhere else than `C:\Program Files\Git` or `%LOCALAPPDATA%\Programs\Git`? Point the app to it before starting:

```powershell
$env:AVD_BASH = 'D:\Tools\Git\bin\bash.exe'
```

### 1.2 Install on Linux / WSL / macOS

`install-prereqs.sh` checks Python 3.10+ (with `venv`), curl, jq 1.6+, git, Azure CLI 2.60+ and bash 4+, and only installs what is missing or older, with `apt` (Ubuntu, Debian), `dnf` (RHEL, Azure Linux) or `brew` (macOS):

```bash
./install-prereqs.sh --check     # report only
./install-prereqs.sh             # install the missing / older components (sudo for apt and dnf)
```

Manual equivalent (Ubuntu, Debian), after checking `python3 --version`, `az version`, `jq --version`:

```bash
sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-pip jq curl git
curl -sL https://aka.ms/InstallAzureCLIDeb | sudo bash      # Azure CLI (Microsoft repository)
```

RHEL / Azure Linux: `sudo dnf install -y python3 jq curl git` then follow https://learn.microsoft.com/cli/azure/install-azure-cli-linux?pivots=dnf for the Azure CLI. macOS: `brew install python jq azure-cli git bash` (macOS ships bash 3.2).

---

## 2. Get the app

```powershell
git clone https://github.com/jbandeira/pub-avd-migration.git
cd pub-avd-migration\avd-assessor               # Linux/macOS: cd pub-avd-migration/avd-assessor
```

## 3. Start the app

### Windows (PowerShell)

```powershell
.\run.ps1                 # http://127.0.0.1:5001
.\run.ps1 -Port 8080      # other port
```

`run.ps1` creates a virtual environment in `%LOCALAPPDATA%\avd-assessor-venv` at the first start, installs the Python packages, warns if `az`, `jq` or Git Bash are missing, and starts the app. Stop it with **Ctrl+C**.

If PowerShell refuses to run the script (*running scripts is disabled on this system*), allow it for this session only, or unblock the downloaded file:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
Unblock-File .\run.ps1
```

### Linux / WSL / macOS

```bash
./run.sh                  # http://127.0.0.1:5001 (virtual environment in ~/.local/share/avd-assessor-venv)
PORT=8080 ./run.sh
```

From WSL, open the URL in the Windows browser; use **Device code** or **Azure CLI** sign-in in the app (the browser sign-in opens on the machine running the app).

## 4. Sign in

1. In the app, sign in with **Browser**, **Device code** or **Existing Azure CLI session**.
2. To apply migrations, also sign the Azure CLI in **as the same user**, in the same OS session that runs the app:

   ```powershell
   az login --tenant <tenant-id-or-domain>
   az account show --query user                 # must be the user signed in to the app
   ```

   The app refuses to run a migration if the Azure CLI account is not the app user or cannot see the source and target subscriptions (pre-flight check). Each migration job uses a private copy of the CLI profile, so your own terminals are not affected.

---

## 5. Roles needed by the user running the app

All the calls are made with the identity of the person using the app. Grant the roles to that user (or to a group they belong to). Role assignments can take up to 10 minutes to apply; sign in again afterwards (`az login`, and sign out/in in the app).

### 5.1 Assessment and runbook generation (read-only)

| Scope | Role | Why |
|---|---|---|
| Source and target subscriptions (or the RGs of host pools, VMs and VNets) | **Reader** | List subscriptions, host pools, session hosts, VMs, disks, network, SKUs, quotas, role assignments, monitoring/backup associations |
| Microsoft Graph (delegated) | **Device.Read.All** (optional; may need admin consent) | Look up stale Entra devices with the same computer name. Shown as *unavailable* when missing |

Nothing is written to Azure during the assessment. Runbooks are generated locally.

### 5.2 Applying migrations

Minimal set covering every strategy:

| Scope | Role(s) | Needed by |
|---|---|---|
| Source and target subscriptions | **Reader** | Assessment, pre-flight |
| Source and target host pools | **Desktop Virtualization Contributor** (or the finer **Desktop Virtualization Host Pool Contributor** on the target + **Desktop Virtualization Session Host Operator** + **Desktop Virtualization User Session Operator** on both) | Drain, registration token, remove/add session hosts, user assignment |
| Source VM resource group | **Virtual Machine Contributor** + **Disk Snapshot Contributor** (+ **Network Contributor** to delete public IPs) | Stop/start, snapshots, run commands, decommission |
| Target resource group | **Virtual Machine Contributor** + **Disk Snapshot Contributor** + **Network Contributor** (+ **Monitoring Contributor**, **Backup Contributor** when the VM had them) | New VM, disks, NIC, NSG, monitoring and backup re-configuration |
| Target subnet / VNet | **Network Contributor** (or a custom role with `Microsoft.Network/virtualNetworks/subnets/join/action`) | Attach the new NIC |
| New VM or target RG | **Role Based Access Control Administrator** (constrained to the roles used) or **User Access Administrator** | Re-create the role assignments (e.g. *Virtual Machine User Login*) |
| User-assigned identities of the VM | **Managed Identity Operator** | Re-attach identities (move) |
| Recovery Services vault RG (**asr**) | **Contributor**, or **Site Recovery Contributor** on an existing vault + **Storage Account Contributor** | Vault, replication policy, cache storage account |
| Subscription (**resourcemover**) | **Owner** (or Contributor + User Access Administrator) for the first move of a region pair | The move collection's managed identity gets Contributor + User Access Administrator |
| Cache storage account (**asr**, **resourcemover**), when a policy denies public access | **Resource Policy Contributor** | Account-scoped policy exemption |
| Target subscription (marketplace image with a plan) | **Contributor**, or `Microsoft.MarketplaceOrdering/agreements/*` | Accept the image terms once |
| Entra ID | **Cloud Device Administrator** | Delete a stale Entra device (rebuild). Otherwise an admin deletes it |
| Active Directory (AD DS joined VMs) | Domain account allowed to join computers in the target OU | Domain join of rebuilt VMs (password typed in the app, never stored) |

Simplest equivalent: **Owner** on the source and target resource groups and host pools (Owner covers the role assignments that *Contributor* cannot write), plus the Entra and AD rights above. The per-step detail is in [README.md - Permissions reference](README.md#permissions-reference).

Required per strategy (on top of **Reader** and the host pool roles):

| Strategy | Additional roles |
|---|---|
| reregister | Virtual Machine Contributor + Disk Snapshot Contributor (source RG) |
| rebuild | Virtual Machine Contributor, Disk Snapshot Contributor, Network Contributor (target RG/subnet), RBAC Administrator, Cloud Device Administrator |
| move | Same as rebuild on the target + Managed Identity Operator; Disk Snapshot Contributor on the source RG |
| asr | move roles + Site Recovery / vault roles |
| resourcemover | move roles + Owner (or Contributor + User Access Administrator) on the subscription |

---

## 6. Check the installation

1. Open `http://127.0.0.1:5001`, sign in, select the subscriptions and run **Discover**.
2. Assess one VM, open **Apply migration…** on it: the pre-flight list must show `az: found`, `jq: found`, `bash: <path>` and *Azure CLI on <subscription>: <you> (user)* for the source and target subscriptions. Close without starting.

## 7. Troubleshooting

| Symptom | Fix |
|---|---|
| `Failed building wheel for cryptography` / `link.exe not found` (Windows ARM64 or a brand-new Python) | `run.ps1` already installs with `--only-binary=cryptography`. If it still fails, install Python 3.12 (`winget install -e --id Python.Python.3.12`), delete `%LOCALAPPDATA%\avd-assessor-venv` and start again |
| *running scripts is disabled on this system* | `Set-ExecutionPolicy -Scope Process Bypass`, then `.\run.ps1` |
| Pre-flight `bash: not found` on Windows | Install Git for Windows, or set `$env:AVD_BASH` to its `bin\bash.exe`. The WSL launcher `C:\Windows\System32\bash.exe` is never used |
| `az` / `jq` not found right after the install | Open a new PowerShell window (the `PATH` is read at start) |
| Pre-flight *must be the signed-in user* | `az login --tenant <tenant>` with the same account as the app, then `az account show --query user` |
| `AuthorizationFailed` in a step | A role of section 5 is missing on that scope. Grant it, wait, `az login` again, then **Retry** the step |
| `Authorization_RequestDenied` when deleting an Entra device | Cloud Device Administrator missing: ask an Entra admin to delete the device |
| Port already used | `.\run.ps1 -Port 5002` (Windows) or `PORT=5002 ./run.sh` |

## 8. Update and uninstall

```powershell
git pull                                                          # update the code, then start run.ps1 again
Remove-Item -Recurse -Force "$env:LOCALAPPDATA\avd-assessor-venv" # uninstall the Python environment (Windows)
```

Linux/macOS: `rm -rf ~/.local/share/avd-assessor-venv`. The `output\` folder of the app holds the generated runbooks, audit logs and job state: keep it as long as the migrations need to be traced.
