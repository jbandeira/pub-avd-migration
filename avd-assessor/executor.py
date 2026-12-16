"""Runs VM migration plans (the runbook steps) with the Azure CLI signed in as the current user.

Each step runs in its own detached `bash` process (Git Bash on Windows) (`set -eo pipefail`) with the runbook variables; its output goes to a
file that the app follows, so a step keeps running when the app stops and is picked up again at the next start.
Variables assigned by a step (NEW_VM_ID, ...) are carried over to the next steps. Every job uses a private copy of the
Azure CLI profile (AZURE_CONFIG_DIR), so `az account set` in one job never changes the subscription of another job or
of the user's own terminals. Secrets are passed through the environment only, masked in the logs and never written
to disk.

Jobs and batches are saved to <log_dir>/state after every change. When the app starts, unfinished jobs are restored
as "interrupted" and resume where they stopped once the user (the same identity) resumes them.
"""
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import activity
from readme_gen import PLACEHOLDER

MAX_LOG_LINES = 1500
SAVE_EVERY = 3  # seconds between saves while a step prints output
_ASSIGN = re.compile(r"(?:^|[\s;(])([A-Z][A-Z0-9_]*)=")
_STEP_LINE = re.compile(r"  \[(\w+)\] (.*)", re.S)
_PROFILE_FILES = ("azureProfile.json", "msal_token_cache.json", "msal_token_cache.bin", "msal_http_cache.bin", "clouds.config",
                  "config", "az.json", "az.sess", "service_principal_entries.json", "service_principal_entries.bin", "commandIndex.json")
ACTIVE = ("running", "waiting")
TERMINAL = ("done", "cancelled", "error")
BUSY = ("queued", "running", "waiting", "failed", "interrupted")  # a VM with such a job cannot get another one
NOT_PERSISTED_STATE = ("TOKEN",)  # host pool registration token: re-fetched by the step that needs it


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


WINDOWS = os.name == "nt"


def bash_path():
    """bash used for the steps: $AVD_BASH, Git Bash on Windows (never the WSL launcher of System32/WindowsApps), else bash."""
    forced = os.environ.get("AVD_BASH")
    if forced:
        return forced if Path(forced).is_file() else None
    if not WINDOWS:
        return shutil.which("bash")
    candidates = [Path(os.environ[v]) / "Git" / "bin" / "bash.exe" for v in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)") if os.environ.get(v)]
    if os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(os.environ["LOCALAPPDATA"]) / "Programs" / "Git" / "bin" / "bash.exe")
    git = shutil.which("git")
    if git:
        candidates.append(Path(git).resolve().parents[1] / "bin" / "bash.exe")
    return next((str(c) for c in candidates if c.is_file()), None)


def _az_config_dir():
    return Path(os.environ.get("AZURE_CONFIG_DIR") or Path.home() / ".azure")


def _run(cmd, timeout=60):
    activity.log("cli", "cmd", "$ " + shlex.join(cmd))
    try:
        # shutil.which finds az.cmd on Windows
        r = subprocess.run([shutil.which(cmd[0]) or cmd[0], *cmd[1:]], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        rc, out, err = r.returncode, r.stdout.strip(), r.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        rc, out, err = 1, "", str(exc)
    shown = (out + "\n" + err).strip().splitlines()
    activity.log("cli", "err" if rc else "out", "\n".join(shown[:40] + ([f"... {len(shown) - 40} more line(s)"] if len(shown) > 40 else [])))
    activity.log("cli", "err" if rc else "ok", f"exit code {rc}")
    return rc, out, err


def preflight(user, subscription_ids):
    """The Azure CLI must be installed and signed in as the very user of the app, with access to the subscriptions."""
    checks = []
    upn = ((user or {}).get("upn") or "").lower()
    for tool in ("az", "jq"):
        checks.append({"level": "ok" if shutil.which(tool) else "block", "message": f"{tool}: {'found' if shutil.which(tool) else 'not found in PATH'}"})
    bash = bash_path()
    checks.append({"level": "ok" if bash else "block",
                   "message": f"bash: {bash}" if bash else "bash: not found" + (" - install Git for Windows (Git Bash) or set AVD_BASH" if WINDOWS else "")})
    if not shutil.which("az"):
        return checks
    for sub in dict.fromkeys(subscription_ids):
        rc, out, err = _run(["az", "account", "show", "--subscription", sub, "-o", "json"])
        if rc:
            checks.append({"level": "block", "message": f"Azure CLI cannot use subscription {sub}: {err.splitlines()[-1] if err else 'not signed in'}. "
                                                        f"Run `az login --tenant {(user or {}).get('tenantId', '<tenant>')}` as {upn or 'yourself'}."})
            continue
        acct = json.loads(out)
        cli_user = (acct.get("user") or {})
        same = cli_user.get("type") == "user" and cli_user.get("name", "").lower() == upn
        checks.append({"level": "ok" if same else "block",
                       "message": f"Azure CLI on {acct.get('name')}: {cli_user.get('name')} ({cli_user.get('type')})"
                                  + ("" if same else f" - must be the signed-in user {upn}: run `az login` as yourself")})
    return checks


def _write_private(path, text):
    """Atomic write readable by the owner only."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _pid_alive(pid, marker):
    """True if `pid` still runs and its command line contains `marker` (guards against PID reuse)."""
    if not pid:
        return False
    if WINDOWS:
        return _win_alive(pid)
    try:
        os.kill(pid, 0)
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except (OSError, ProcessLookupError):
        return False
    return marker in cmdline


def _win_alive(pid):
    """Windows: the process runs and is a bash (the command line of another process cannot be read cheaply)."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code, size = wintypes.DWORD(), wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
            return False
        return bool(k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))) and buf.value.lower().endswith("bash.exe")
    finally:
        k32.CloseHandle(handle)


class Job:
    def __init__(self, plan, variables, secrets, mode, user, workdir, job_id=None, batch_id=None):
        self.id = job_id or uuid.uuid4().hex[:12]
        self.plan = plan
        self.vm_id = plan["vmId"]
        self.variables = variables
        self.secrets = secrets
        self.mode = mode
        self.user = user
        self.batch_id = batch_id
        self.created = _now()
        self.status = "running"  # queued | running | waiting | failed | interrupted | done | cancelled | error
        self.message = ""
        self.state = {}  # variables assigned by previous steps
        self.steps = [{**s, "status": "pending", "log": [], "started": None, "ended": None, "rc": None} for s in plan["steps"]]
        self.current = 0
        self.action = None
        self.rolling_back = False
        self.proc = None
        self.pid = None  # step process (also set after a restart while a detached step still runs)
        self.follower = None  # thread following a step that survived an app restart
        self.env = None
        self.cond = threading.Condition()
        self.save_lock = threading.Lock()
        self.workdir = Path(workdir)
        names = {n for s in plan["steps"] for n in _ASSIGN.findall(s["script"])} - set(variables) - {x["name"] for x in plan["secrets"]}
        self.tracked = sorted(names)

    def masked(self, text):
        for value in list(self.secrets.values()) + [self.state.get("TOKEN", "")]:
            if value and len(value) >= 4:
                text = text.replace(value, "********")
        return _JWT.sub("********", text)

    def can_roll_back(self):
        return bool(self.plan.get("rollbackScript")) and not self.rolling_back and self.status in ("waiting", "failed")

    def secrets_needed(self):
        return [s for s in self.plan["secrets"] if not self.secrets.get(s["name"])]

    def public(self):
        step = self.steps[self.current] if self.current < len(self.steps) else {}
        return {
            "id": self.id, "vmId": self.vm_id, "vm": self.plan["vm"], "strategy": self.plan["strategy"], "batchId": self.batch_id,
            "targetHostPool": self.plan["targetHostPool"], "mode": self.mode, "created": self.created, "status": self.status,
            "message": self.message, "current": self.current, "currentTitle": step.get("title"), "rollback": self.plan.get("rollback", ""),
            "rollbackAvailable": self.can_roll_back(),
            "secretsNeeded": self.secrets_needed() if self.status in ("interrupted", "queued") else [],
            "steps": [{k: s[k] for k in ("n", "title", "description", "kind", "status", "started", "ended", "rc", "script")}
                      | {"log": "\n".join(list(s["log"]))} for s in self.steps],
        }

    def summary(self):
        done = sum(s["status"] in ("done", "skipped") for s in self.steps)
        step = self.steps[self.current] if self.current < len(self.steps) else {}
        return {"id": self.id, "vmId": self.vm_id, "vm": self.plan["vm"], "strategy": self.plan["strategy"],
                "targetHostPool": self.plan["targetHostPool"], "status": self.status, "message": self.message,
                "step": step.get("n"), "stepTitle": step.get("title"), "stepStatus": step.get("status"), "stepKind": step.get("kind"),
                "done": done, "total": len(self.steps), "batchId": self.batch_id, "created": self.created,
                "secretsNeeded": self.secrets_needed() if self.status in ("interrupted", "queued") else []}

    def record(self):
        return {
            "id": self.id, "plan": self.plan, "variables": self.variables, "mode": self.mode, "user": self.user,
            "batchId": self.batch_id, "created": self.created, "status": self.status, "message": self.message,
            "state": {k: v for k, v in self.state.items() if k not in NOT_PERSISTED_STATE},
            "steps": [{**s, "log": list(s["log"])} for s in list(self.steps)],
            "current": self.current, "rollingBack": self.rolling_back, "pid": self.pid, "workdir": str(self.workdir),
        }

    @classmethod
    def from_record(cls, r):
        job = cls(r["plan"], r["variables"], {}, r["mode"], r["user"], r["workdir"], job_id=r["id"], batch_id=r.get("batchId"))
        job.created, job.status, job.message = r["created"], r["status"], r.get("message", "")
        job.state, job.steps, job.current = r.get("state") or {}, r["steps"], r.get("current", 0)
        job.rolling_back, job.pid = r.get("rollingBack", False), r.get("pid")
        return job


class Batch:
    def __init__(self, user, job_ids, max_parallel, batch_id=None):
        self.id = batch_id or "b" + uuid.uuid4().hex[:11]
        self.user = user
        self.job_ids = job_ids
        self.max_parallel = max_parallel
        self.created = _now()
        self.status = "running"  # running | interrupted | done | cancelled
        self.thread = None

    def record(self):
        return {"id": self.id, "user": self.user, "jobIds": self.job_ids, "maxParallel": self.max_parallel,
                "created": self.created, "status": self.status}

    @classmethod
    def from_record(cls, r):
        b = cls(r["user"], r["jobIds"], r["maxParallel"], batch_id=r["id"])
        b.created, b.status = r["created"], r["status"]
        return b


class Executor:
    def __init__(self, log_dir):
        self.jobs = {}
        self.batches = {}
        self.lock = threading.Lock()
        self.log_dir = Path(log_dir)
        self.state_dir = self.log_dir / "state"
        self.work_dir = self.log_dir / "work"
        for d in (self.state_dir, self.work_dir):
            d.mkdir(parents=True, exist_ok=True)
            d.chmod(0o700)
        self._load()

    # ------------------------------------------------------------------ API
    def prepare(self, plan, overrides, secrets, mode, user, start_step=1, batch_id=None):
        """Validated job (not started yet)."""
        if mode not in ("auto", "step"):
            raise ValueError(f"Unknown mode {mode}")
        if not plan["steps"]:
            raise ValueError(plan.get("notes") or "Nothing to execute for this VM")
        numbers = [s["n"] for s in plan["steps"]]
        try:
            start_step = int(start_step)
        except (TypeError, ValueError):
            raise ValueError("Start step must be a step number") from None
        if start_step not in numbers:
            raise ValueError(f"Start step must be one of {numbers}")
        variables = {}
        for v in plan["variables"]:
            value = v["value"]
            if v["editable"] and v["name"] in overrides:
                value = str(overrides[v["name"]]).strip()
                if "\n" in value or "\r" in value or "\x00" in value:
                    raise ValueError(f"{v['name']}: invalid characters")
            if PLACEHOLDER.search(value):
                raise ValueError(f"{v['name']}: replace the placeholder {value}")
            variables[v["name"]] = value
        if not re.fullmatch(r"\d{1,5}", variables.get("GRACE_SECONDS", "0")):
            raise ValueError("GRACE_SECONDS must be a number of seconds")
        if variables.get("NEW_COMPUTER_NAME") and not re.fullmatch(r"[A-Za-z0-9-]{1,15}", variables["NEW_COMPUTER_NAME"]):
            raise ValueError("NEW_COMPUTER_NAME: 1-15 letters, digits or hyphens")
        clean_secrets = _check_secrets(plan, secrets)
        job_id = uuid.uuid4().hex[:12]
        job = Job(plan, variables, clean_secrets, mode, user, self.work_dir / job_id, job_id=job_id, batch_id=batch_id)
        job.current = numbers.index(start_step)
        for step in job.steps[: job.current]:
            step["status"] = "skipped"
            step["log"].append(f"Not run: the job was started at step {start_step}")
        return job

    def start(self, plan, overrides, secrets, mode, user, start_step=1):
        job = self.prepare(plan, overrides, secrets, mode, user, start_step)
        self._register([job])
        self._audit(job, f"Job created by {(user or {}).get('upn')} - {plan['vm']} -> {plan['targetHostPool']} ({plan['strategy']}, mode {mode}"
                         f"{f', starting at step {start_step}' if job.current else ''})")
        self._launch(job)
        return job

    def start_batch(self, plans, secrets, mode, user, max_parallel=3, overrides=None):
        """Queue one job per plan; up to `max_parallel` run at the same time."""
        if not plans:
            raise ValueError("No migration to start")
        try:
            max_parallel = int(max_parallel)
        except (TypeError, ValueError):
            raise ValueError("Parallel migrations must be a number") from None
        if not 1 <= max_parallel <= 20:
            raise ValueError("Parallel migrations: 1 to 20")
        batch = Batch(user, [], max_parallel)
        jobs = []
        for plan in plans:
            try:
                jobs.append(self.prepare(plan, overrides or {}, secrets, mode, user, batch_id=batch.id))
            except ValueError as exc:
                raise ValueError(f"{plan['vm']}: {exc}") from None
        if len({j.vm_id.lower() for j in jobs}) != len(jobs):
            raise ValueError("A VM is selected more than once")
        for job in jobs:
            job.status, job.message = "queued", "Waiting for a free slot"
        batch.job_ids = [j.id for j in jobs]
        self._register(jobs)
        with self.lock:
            self.batches[batch.id] = batch
        self._save_batch(batch)
        self._run_batch(batch)
        for job in jobs:
            self._audit(job, f"Job queued by {(user or {}).get('upn')} in batch {batch.id} - {job.plan['vm']} -> {job.plan['targetHostPool']} "
                             f"({job.plan['strategy']}, mode {mode})")
        return batch

    def get(self, job_id):
        job = self.jobs.get(job_id)
        if not job:
            raise KeyError(job_id)
        return job

    def get_batch(self, batch_id):
        batch = self.batches.get(batch_id)
        if not batch:
            raise KeyError(batch_id)
        return batch

    def list(self):
        with self.lock:
            return [j.public() for j in sorted(self.jobs.values(), key=lambda j: j.created)]

    def summaries(self):
        with self.lock:
            return [j.summary() for j in sorted(self.jobs.values(), key=lambda j: j.created)]

    def batch_public(self, batch):
        jobs = [self.jobs[i].summary() for i in batch.job_ids if i in self.jobs]
        counts = {}
        for j in jobs:
            counts[j["status"]] = counts.get(j["status"], 0) + 1
        return {**batch.record(), "jobs": jobs, "counts": counts,
                "secretsNeeded": next((j["secretsNeeded"] for j in jobs if j["secretsNeeded"]), [])}

    def list_batches(self):
        with self.lock:
            batches = sorted(self.batches.values(), key=lambda b: b.created, reverse=True)
        return [self.batch_public(b) for b in batches]

    def act(self, job_id, action):
        job = self.get(job_id)
        if action not in ("continue", "skip", "retry", "cancel", "rollback"):
            raise ValueError(f"Unknown action {action}")
        with job.cond:
            if action == "cancel":
                if job.status in ("queued", "interrupted"):
                    self._kill(job)
                    job.status = "cancelling"
                elif job.status not in ACTIVE + ("failed",):
                    raise ValueError("The job is not active")
                else:
                    job.action = "cancel"
                    self._kill(job)
            elif action == "rollback":
                if not job.can_roll_back():
                    raise ValueError("Rollback is only possible while the job waits or after a failed step")
                job.action = action
            else:
                allowed = {"waiting": ("continue", "skip"), "failed": ("retry",) if job.rolling_back else ("retry", "skip")}.get(job.status, ())
                if action not in allowed:
                    raise ValueError(f"'{action}' is not possible while the job is {job.status}")
                job.action = action
            job.cond.notify_all()
        if job.status == "cancelling":
            self._finish(job, "cancelled", "Cancelled by the user")
        return job

    def resume(self, job_id, secrets, user):
        """Continue an interrupted job where it stopped (same user, fresh copy of the Azure CLI profile)."""
        job = self.get(job_id)
        self._check_resume(job, user)
        job.secrets = _check_secrets(job.plan, secrets)
        self._prepare_profile(job)
        self._audit(job, f"Job resumed by {(user or {}).get('upn')} at step {job.steps[job.current]['n'] if job.current < len(job.steps) else '-'}")
        self._launch(job)
        return job

    def batch_act(self, batch_id, action, secrets, user):
        batch = self.get_batch(batch_id)
        jobs = [self.jobs[i] for i in batch.job_ids if i in self.jobs]
        if action == "resume":
            pending = [j for j in jobs if j.status in ("interrupted", "queued")]
            if not pending:
                raise ValueError("Nothing to resume in this batch")
            for job in pending:
                self._check_owner(job, user)
            for job in pending:
                try:
                    job.secrets = _check_secrets(job.plan, {**job.secrets, **(secrets or {})})
                except ValueError as exc:
                    raise ValueError(f"{job.plan['vm']}: {exc}") from None
            for job in pending:
                self._prepare_profile(job)
                if job.status == "interrupted":
                    self._audit(job, f"Job resumed by {(user or {}).get('upn')} with batch {batch.id}")
                    self._launch(job)
            batch.status = "running"
            self._save_batch(batch)
            self._run_batch(batch)
        elif action == "continue-waiting":
            waiting = [j for j in jobs if j.status == "waiting"]
            if not waiting:
                raise ValueError("No migration is waiting")
            for job in waiting:
                self.act(job.id, "continue")
        elif action == "cancel":
            batch.status = "cancelled"
            self._save_batch(batch)
            for job in jobs:
                if job.status in BUSY:
                    try:
                        self.act(job.id, "cancel")
                    except ValueError:
                        pass
        else:
            raise ValueError(f"Unknown action {action}")
        return batch

    # ------------------------------------------------------------------ persistence
    def _save(self, job):
        with job.save_lock:
            _write_private(self.state_dir / f"job-{job.id}.json", json.dumps(job.record()))

    def _save_batch(self, batch):
        _write_private(self.state_dir / f"batch-{batch.id}.json", json.dumps(batch.record()))

    def _load(self):
        for path in sorted(self.state_dir.glob("job-*.json")):
            try:
                job = Job.from_record(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError, KeyError) as exc:
                print(f"Ignoring unreadable job record {path.name}: {exc}")
                continue
            self.jobs[job.id] = job
            if job.status in TERMINAL:
                continue
            self._restore(job)
        for path in sorted(self.state_dir.glob("batch-*.json")):
            try:
                batch = Batch.from_record(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError, KeyError) as exc:
                print(f"Ignoring unreadable batch record {path.name}: {exc}")
                continue
            self.batches[batch.id] = batch
            if batch.status == "running":
                batch.status = "interrupted"
                self._save_batch(batch)

    def _restore(self, job):
        """An unfinished job found at start-up: the app stopped while it ran."""
        was = job.status
        step = job.steps[job.current] if job.current < len(job.steps) else None
        if was == "queued":
            job.message = "Not started yet - resume the batch to run it"
            self._save(job)
            return
        job.status = "interrupted"
        if step and step["status"] == "waiting":
            step["status"] = "pending"
            job.message = f"The app stopped while step {step['n']} waited for you - resume to continue"
        elif step and step["status"] == "running":
            if _pid_alive(job.pid, str(job.workdir)):
                job.message = f"The app stopped during step {step['n']}; the step is still running and its output is followed - resume to continue after it"
                job.follower = threading.Thread(target=self._follow_detached, args=(job, step), daemon=True, name=f"follow-{job.id}")
                job.follower.start()
            else:
                rc = self._read_rc(job, step)
                if rc is None:
                    step.update(status="interrupted", ended=_now())
                    step["log"].append("[The app stopped while this step ran and the step process is gone - retry it (steps are safe to re-run) or skip it]")
                    job.message = f"Step {step['n']} was interrupted - resume, then retry or skip it"
                else:
                    self._collect(job, step, rc)
                    job.message = f"The app stopped after step {step['n']} {'completed' if rc == 0 else 'failed'} - resume to continue"
        else:
            job.message = f"The app stopped during this migration (step {step['n'] if step else '-'}) - resume to continue"
        self._audit(job, f"App restarted: job {was} -> interrupted. {job.message}")
        self._save(job)

    def _check_resume(self, job, user):
        if job.status != "interrupted":
            raise ValueError(f"{job.plan['vm']}: only an interrupted migration can be resumed (it is {job.status})")
        self._check_owner(job, user)

    def _check_owner(self, job, user):
        owner = ((job.user or {}).get("upn") or "").lower()
        if owner and owner != ((user or {}).get("upn") or "").lower():
            raise ValueError(f"{job.plan['vm']}: started by {owner} - only that user can resume it")

    # ------------------------------------------------------------------ worker
    def _register(self, jobs):
        created = []
        try:
            for job in jobs:
                self._prepare_profile(job)
                created.append(job)
            with self.lock:
                for job in jobs:
                    if any(j.vm_id.lower() == job.vm_id.lower() and j.status in BUSY for j in self.jobs.values()):
                        raise ValueError(f"A migration of {job.plan['vm']} is already in progress")
                for job in jobs:
                    self.jobs[job.id] = job
        except Exception:
            for job in created:
                shutil.rmtree(job.workdir, ignore_errors=True)
            raise
        for job in jobs:
            self._save(job)

    def _launch(self, job):
        with job.cond:
            if job.status not in ("running", "queued", "interrupted"):
                return  # cancelled in the meantime
            job.status, job.message, job.action = "running", "", None
        self._save(job)
        threading.Thread(target=self._worker, args=(job,), daemon=True, name=f"job-{job.id}").start()

    def _run_batch(self, batch):
        if batch.thread and batch.thread.is_alive():
            return
        batch.thread = threading.Thread(target=self._batch_loop, args=(batch,), daemon=True, name=f"batch-{batch.id}")
        batch.thread.start()

    def _batch_loop(self, batch):
        while True:
            with self.lock:
                if batch.status != "running":
                    return
                jobs = [self.jobs[i] for i in batch.job_ids if i in self.jobs]
                running = sum(j.status == "running" for j in jobs)
                queued = [j for j in jobs if j.status == "queued"]
                if not queued and all(j.status in TERMINAL for j in jobs):
                    batch.status = "done"
            if batch.status == "done":
                self._save_batch(batch)
                return
            for job in queued[: max(0, batch.max_parallel - running)]:
                self._launch(job)
            time.sleep(1)

    def _prepare_profile(self, job):
        src = _az_config_dir()
        job.workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        dst = job.workdir / "azure"
        dst.mkdir(mode=0o700, exist_ok=True)
        for name in _PROFILE_FILES:
            if (src / name).is_file():
                shutil.copy2(src / name, dst / name)
        job.env = {**os.environ, "AZURE_CONFIG_DIR": str(dst), "AZURE_CORE_NO_COLOR": "true", "AZURE_CORE_COLLECT_TELEMETRY": "false",
                   "AZURE_CORE_SURVEY_MESSAGE": "false", "AZURE_CORE_ONLY_SHOW_ERRORS": "true", **job.secrets}
        if (src / "cliextensions").is_dir():
            job.env["AZURE_EXTENSION_DIR"] = str(src / "cliextensions")
        if WINDOWS:
            # Git Bash must not rewrite /subscriptions/... arguments into C:/Program Files/Git/subscriptions/...
            # (temporary files get a C:/... path in the step script, understood by Git Bash tools and Windows programs)
            job.env.update(MSYS_NO_PATHCONV="1", MSYS2_ARG_CONV_EXCL="*")

    def _wait_action(self, job, status, message):
        with job.cond:
            job.status, job.message, job.action = status, message, None
        self._save(job)
        with job.cond:
            while job.action is None:
                job.cond.wait()
            action = job.action
            job.action = None
            if action != "cancel":
                job.status, job.message = "running", ""
        self._save(job)
        return action

    def _settle(self, job, step):
        """Outcome of a step that already started before (detached after a restart, or interrupted)."""
        if step["status"] == "running" and job.follower:
            job.follower.join()
            job.follower = None
        return step["status"] == "done"

    def _worker(self, job):
        try:
            if job.rolling_back:
                return self._rollback(job, resume=True)
            i = job.current
            while i < len(job.steps):
                step = job.steps[i]
                job.current = i
                if job.action == "cancel":
                    return self._finish(job, "cancelled", "Cancelled by the user")
                if step["status"] in ("done", "skipped"):
                    i += 1
                    continue
                if step["status"] in ("running", "failed", "interrupted"):
                    ok = self._settle(job, step)
                else:
                    gate = None
                    if step["kind"] == "manual":
                        gate = "Manual check - confirm when done"
                    elif step["kind"] == "confirm":
                        gate = "Destructive step - confirm to run it"
                    elif step["kind"] == "optional":
                        gate = "Optional step - run or skip"
                    elif job.mode == "step":
                        gate = "Ready - continue to run this step"
                    if gate:
                        step["status"] = "waiting"
                        action = self._wait_action(job, "waiting", f"Step {step['n']}: {gate}")
                        if action in ("cancel", "rollback"):
                            step["status"] = "pending"
                        if action == "rollback":
                            return self._rollback(job)
                        if action == "cancel":
                            return self._finish(job, "cancelled", "Cancelled by the user")
                        if action == "skip":
                            step["status"] = "skipped"
                            self._audit(job, f"Step {step['n']} skipped")
                            i += 1
                            continue
                    if step["kind"] == "manual":
                        step["status"], step["started"], step["ended"] = "done", _now(), _now()
                        self._audit(job, f"Step {step['n']} confirmed by the user")
                        i += 1
                        continue
                    ok = self._run_step(job, step)
                if ok:
                    i += 1
                    continue
                if job.action == "cancel":
                    return self._finish(job, "cancelled", "Cancelled by the user")
                why = "was interrupted by an app restart" if step["status"] == "interrupted" else f"failed (exit code {step['rc']})"
                action = self._wait_action(job, "failed", f"Step {step['n']} {why} - retry, skip or cancel")
                if action == "rollback":
                    return self._rollback(job)
                if action == "cancel":
                    return self._finish(job, "cancelled", "Cancelled after a failure")
                if action == "skip":
                    step["status"] = "skipped"
                    self._audit(job, f"Step {step['n']} skipped after failure")
                    i += 1
                else:
                    step["status"] = "pending"
            self._finish(job, "done", "Migration completed")
        except Exception as exc:  # never leave a job silently stuck in "running"
            self._finish(job, "error", f"Internal error: {type(exc).__name__}: {exc}")

    def _rollback(self, job, resume=False):
        """Run the runbook's rollback script as an extra step; on failure the user can retry it or cancel."""
        if resume and job.steps and job.steps[-1]["kind"] == "rollback":
            step = job.steps[-1]
        else:
            job.rolling_back = True
            self._audit(job, f"Rollback requested by {(job.user or {}).get('upn')}")
            step = {"n": "R", "title": "Roll back", "kind": "rollback", "description": job.plan.get("rollback", ""),
                    "script": job.plan["rollbackScript"], "status": "pending", "log": [], "started": None, "ended": None, "rc": None}
            job.steps.append(step)
        job.current = len(job.steps) - 1
        if step["status"] in ("running", "done", "failed", "interrupted"):
            ok = self._settle(job, step)
        else:
            ok = self._run_step(job, step)
        while not ok:
            if job.action == "cancel":
                return self._finish(job, "cancelled", "Cancelled during the rollback")
            if self._wait_action(job, "failed", f"Rollback failed (exit code {step['rc']}) - retry or cancel") == "cancel":
                return self._finish(job, "cancelled", "Cancelled after a failed rollback")
            ok = self._run_step(job, step)
        return self._finish(job, "cancelled", "Rolled back: the source VM is back in its host pool")

    def _script(self, job, step, state_file):
        lines = ["set -eo pipefail", f"cd {shlex.quote(job.workdir.as_posix())}"]
        if WINDOWS:
            # Windows az/jq print CRLF line ends that would stick to the values captured by the scripts
            lines += ["az() { command az \"$@\" | tr -d '\\r'; }", "jq() { command jq \"$@\" | tr -d '\\r'; }",
                      # set here: Git Bash rewrites a TMPDIR inherited from Windows into /tmp/..., unreadable by Windows programs
                      f"mkdir -p {shlex.quote((job.workdir / 'tmp').as_posix())}", f"export TMPDIR={shlex.quote((job.workdir / 'tmp').as_posix())}"]
        lines += [f"{k}={shlex.quote(v)}" for k, v in job.variables.items()]
        lines += [f"{k}={shlex.quote(v)}" for k, v in job.state.items()]
        # Trace every command (shown as "+ cmd" in the UI); tokens and secrets are masked when the output is read.
        lines += ["PS4='+ '", "set -x", step["script"], "{ set +x; } 2>/dev/null"]
        if job.tracked:
            dump = "; ".join(f'if [ -n "${{{n}+x}}" ]; then printf \'{n}=%s\\0\' "${n}"; fi' for n in job.tracked)
            lines += [f"{{ {dump}; }} > {shlex.quote(state_file.as_posix())}"]
        return "\n".join(lines) + "\n"

    @staticmethod
    def _files(job, step):
        tag = str(step["n"])
        return {k: job.workdir / f"step-{tag}.{k}" for k in ("sh", "out", "rc", "state")}

    def _run_step(self, job, step):
        step.update(status="running", started=_now(), ended=None, rc=None, log=[])
        f = self._files(job, step)
        for p in f.values():
            p.unlink(missing_ok=True)
        f["sh"].write_text(self._script(job, step, f["state"]), encoding="utf-8", newline="\n")
        f["sh"].chmod(0o600)
        self._audit(job, f"Step {step['n']} started: {step['title']}")
        with job.cond:
            if job.action == "cancel":
                step["status"] = "pending"
                return False
            # The wrapper outlives the app: output goes to a file and the exit code is written when the step ends.
            bash = bash_path()
            if not bash:
                raise RuntimeError("bash not found" + (" - install Git for Windows (Git Bash) or set AVD_BASH" if WINDOWS else ""))
            # Windows: own process group and a hidden console (the az/jq children would otherwise open windows)
            detach = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW} if WINDOWS
                      else {"start_new_session": True})
            job.proc = subprocess.Popen(
                [bash, "-c", 'bash "$1" > "$2" 2>&1; echo $? > "$3.tmp"; mv "$3.tmp" "$3"', "avd-step",
                 f["sh"].as_posix(), f["out"].as_posix(), f["rc"].as_posix()],
                cwd=job.workdir, env=job.env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **detach)
            job.pid = job.proc.pid
        self._save(job)
        self._follow(job, step, lambda: job.proc.poll() is None)
        job.proc.wait()
        return self._collect(job, step, self._read_rc(job, step))

    def _follow_detached(self, job, step):
        """Follow a step started before the app restarted, until it ends."""
        try:
            self._follow(job, step, lambda: _pid_alive(job.pid, str(job.workdir)), reread=True)
            self._collect(job, step, self._read_rc(job, step))
            if job.status == "interrupted":
                job.message = f"Step {step['n']} {'completed' if step['status'] == 'done' else 'failed'} while the app was restarting - resume to continue"
            self._save(job)
        except Exception as exc:
            step["log"].append(f"[Cannot follow the step: {exc}]")

    def _follow(self, job, step, alive, reread=False):
        """Append the step output to its log until `alive()` is false. `reread`: the log already holds the start
        of the output (step followed again after a restart) - rebuild it from the file without auditing it twice."""
        out = self._files(job, step)["out"]
        pos, partial, last_save = 0, "", time.time()
        audited = len(step["log"]) if reread else 0
        if reread:
            step["log"] = []
        seen = 0
        while True:
            finished = not alive()
            if out.exists():
                with open(out, "rb") as fh:
                    fh.seek(pos)
                    data = fh.read()
                pos += len(data)
                text = partial + data.decode("utf-8", errors="replace")
                lines = text.split("\n")
                partial = lines.pop()
                if finished and partial:
                    lines.append(partial)
                    partial = ""
                for line in lines:
                    line = job.masked(line)
                    step["log"].append(line)
                    seen += 1
                    if seen > audited:
                        self._audit(job, f"  [{step['n']}] {line}")
                if len(step["log"]) > MAX_LOG_LINES:
                    del step["log"][: len(step["log"]) - MAX_LOG_LINES]
            if finished:
                return
            if time.time() - last_save > SAVE_EVERY:
                self._save(job)
                last_save = time.time()
            time.sleep(0.2)

    def _read_rc(self, job, step):
        rc_file = self._files(job, step)["rc"]
        try:
            return int(rc_file.read_text().strip())
        except (OSError, ValueError):
            return None

    def _collect(self, job, step, rc):
        """Record the outcome of a finished step (rc None = the process was killed)."""
        f = self._files(job, step)
        if rc == 0 and f["state"].exists():
            job.state.update(_parse_state(f["state"].read_text(encoding="utf-8", errors="replace")))
        if rc is None:
            step["log"].append("[The step process was stopped before it ended]")
            rc = -1
        for p in f.values():
            p.unlink(missing_ok=True)
        with job.cond:
            job.proc, job.pid = None, None
        step.update(rc=rc, ended=_now(), status="done" if rc == 0 else "failed")
        self._audit(job, f"Step {step['n']} {'done' if rc == 0 else f'failed (exit code {rc})'}")
        self._save(job)
        return rc == 0

    def _kill(self, job):
        if job.proc and job.proc.poll() is None:
            pid = job.proc.pid
        elif _pid_alive(job.pid, str(job.workdir)):
            pid = job.pid
        else:
            return
        if WINDOWS:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, stdin=subprocess.DEVNULL)
            return
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    def _finish(self, job, status, message):
        if job.follower and job.follower.is_alive():
            job.follower.join(timeout=10)
        with job.cond:
            job.status, job.message, job.proc, job.pid = status, message, None, None
        self._audit(job, f"Job {status}: {message}")
        job.state.pop("TOKEN", None)
        shutil.rmtree(job.workdir, ignore_errors=True)
        self._save(job)

    def _audit(self, job, line):
        self.log_dir.mkdir(parents=True, exist_ok=True)
        with open(self.log_dir / f"{job.created[:10]}-{job.plan['vm']}-{job.id}.log", "a", encoding="utf-8") as fh:
            fh.write(f"{_now()} {job.masked(line)}\n")
        _feed(job, job.masked(line))


_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")


def _feed(job, line):
    """Mirror an audit line in the app console: traced commands ("+ cmd"), their output and the job events."""
    m = _STEP_LINE.match(line)
    if m:
        source, text = f"{job.plan['vm']} #{m.group(1)}", m.group(2)
        kind = "cmd" if text.startswith("+") else "out"
        if kind == "cmd":
            text = "$ " + text.lstrip("+ ")
    else:
        source, text = job.plan["vm"], line
        kind = "err" if re.search(r"\bfailed\b|Job (error|cancelled)", line) else "ok" if re.search(r"\bdone\b|Job done", line) else "info"
    activity.log(source, kind, text)


def _check_secrets(plan, secrets):
    clean = {}
    for s in plan["secrets"]:
        value = (secrets or {}).get(s["name"]) or ""
        if not value:
            raise ValueError(f"{s['label']} is required")
        if s["name"] == "ADMIN_PASSWORD" and not _strong_password(value):
            raise ValueError("Admin password: 12-123 characters with 3 of lower case, upper case, digit, special character")
        clean[s["name"]] = value
    return clean


def _strong_password(value):
    classes = sum(bool(re.search(p, value)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
    return 12 <= len(value) <= 123 and classes >= 3


def _parse_state(text):
    """NUL-separated NAME=value records written by the step wrapper."""
    return dict(r.split("=", 1) for r in text.split("\0") if "=" in r)
