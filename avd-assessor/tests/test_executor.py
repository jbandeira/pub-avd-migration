import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import executor  # noqa: E402


def _plan(steps):
    return {"vm": "vm1", "vmId": "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm1", "strategy": "rebuild",
            "targetHostPool": "hp", "rollback": "", "notes": "",
            "variables": [{"name": "VM_NAME", "value": "vm1", "editable": False, "comment": ""},
                          {"name": "NEW_VM_NAME", "value": "vm1-new", "editable": True, "comment": ""}],
            "secrets": [{"name": "ADMIN_PASSWORD", "label": "pwd"}],
            "steps": [{"n": i + 1, "title": t, "description": "", "kind": k, "script": sc} for i, (t, k, sc) in enumerate(steps)]}


def _wait(job, statuses, timeout=20):
    end = time.time() + timeout
    while job.status not in statuses:
        assert time.time() < end, f"job stuck in {job.status}: {job.public()}"
        time.sleep(0.05)
    return job.public()


@pytest.fixture
def ex(tmp_path, monkeypatch):
    profile = tmp_path / "azprofile"
    profile.mkdir()
    (profile / "azureProfile.json").write_text("{}")
    monkeypatch.setenv("AZURE_CONFIG_DIR", str(profile))
    return executor.Executor(tmp_path / "logs")


def test_steps_share_variables_mask_secrets_and_isolate_the_cli_profile(ex):
    tricky = 'a"b$c\\d`e\'f'
    plan = _plan([
        ("set", "auto", f"NEW_VM_ID={executor.shlex.quote(tricky)}\nMULTI=$'l1\\nl2'\necho \"pwd is $ADMIN_PASSWORD\"\nTOKEN=eyJhbGciOiJSUzI1.eyJzdWIiOiIx.c2ln"),
        ("check", "manual", ""),
        ("use", "auto", f'[ "$NEW_VM_ID" = {executor.shlex.quote(tricky)} ] && [ "$MULTI" = $\'l1\\nl2\' ] && echo "ok $NEW_VM_NAME $AZURE_CONFIG_DIR"'),
    ])
    job = ex.start(plan, {"NEW_VM_NAME": "custom", "VM_NAME": "ignored"}, {"ADMIN_PASSWORD": "S3cret-Passw0rd!"}, "auto", {"upn": "me"})
    state = _wait(job, ("waiting",))
    first = state["steps"][0]["log"]
    assert state["steps"][0]["status"] == "done" and "S3cret" not in first and "********" in first
    assert "+ echo 'pwd is ********'" in first and "eyJ" not in first
    assert state["steps"][1]["status"] == "waiting"
    ex.act(job.id, "continue")
    state = _wait(job, ("done",))
    output = [line for line in state["steps"][2]["log"].splitlines() if not line.startswith("+")]
    assert output == [f"ok custom {job.workdir / 'azure'}"]
    assert not job.workdir.exists()
    audit = next((ex.log_dir).glob("*.log")).read_text()
    assert "S3cret" not in audit and "eyJ" not in audit and "Job done" in audit
    feed = [e for e in executor.activity.since(0)["entries"] if e["source"].startswith(plan["vm"])]
    text = "\n".join(e["text"] for e in feed)
    assert {"kind": "cmd", "text": "$ echo 'pwd is ********'"}.items() <= next(e for e in feed if "pwd is" in e["text"] and e["kind"] == "cmd").items()
    assert any(e["kind"] == "out" and e["text"] == "pwd is ********" for e in feed)
    assert "S3cret" not in text and "eyJ" not in text and any(e["kind"] == "ok" and "Job done" in e["text"] for e in feed)


def test_failure_retry_skip_and_cancel(ex, tmp_path):
    flag = tmp_path / "flag"
    plan = _plan([("flaky", "auto", f"test -f {flag.as_posix()}"), ("fails", "auto", "exit 3"), ("slow", "auto", "sleep 30")])
    job = ex.start(plan, {}, {"ADMIN_PASSWORD": "S3cret-Passw0rd!"}, "auto", {})
    assert _wait(job, ("failed",))["steps"][0]["rc"] == 1
    flag.touch()
    ex.act(job.id, "retry")
    end = time.time() + 10
    while job.steps[1]["rc"] != 3:
        assert time.time() < end
        time.sleep(0.05)
    state = _wait(job, ("failed",))
    assert state["steps"][0]["status"] == "done" and state["steps"][1]["rc"] == 3
    with pytest.raises(ValueError):
        ex.act(job.id, "continue")
    ex.act(job.id, "skip")
    end = time.time() + 10
    while job.steps[2]["status"] != "running":
        assert time.time() < end
        time.sleep(0.05)
    ex.act(job.id, "cancel")
    state = _wait(job, ("cancelled",))
    assert [s["status"] for s in state["steps"]] == ["done", "skipped", "failed"]


def test_start_validation(ex):
    plan = _plan([("x", "auto", "true")])
    with pytest.raises(ValueError, match="password"):
        ex.start(plan, {}, {"ADMIN_PASSWORD": "short"}, "auto", {})
    plan["variables"].append({"name": "TGT_SUBNET_ID", "value": "<target-subnet-resource-id>", "editable": True, "comment": ""})
    with pytest.raises(ValueError, match="placeholder"):
        ex.start(plan, {}, {"ADMIN_PASSWORD": "S3cret-Passw0rd!"}, "auto", {})
    job = ex.start(plan, {"TGT_SUBNET_ID": "/subscriptions/x/subnets/y"}, {"ADMIN_PASSWORD": "S3cret-Passw0rd!"}, "step", {})
    assert _wait(job, ("waiting",))["steps"][0]["status"] == "waiting"
    with pytest.raises(ValueError, match="already in progress"):
        ex.start(plan, {"TGT_SUBNET_ID": "/x"}, {"ADMIN_PASSWORD": "S3cret-Passw0rd!"}, "auto", {})
    ex.act(job.id, "cancel")
    _wait(job, ("cancelled",))


def test_start_at_a_later_step(ex, tmp_path):
    marker = tmp_path / "ran"
    plan = _plan([("one", "auto", f"touch {marker.as_posix()}"), ("two", "auto", "echo two")])
    with pytest.raises(ValueError, match="Start step"):
        ex.start(plan, {}, {"ADMIN_PASSWORD": "S3cret-Passw0rd!"}, "auto", {}, start_step=3)
    job = ex.start(plan, {}, {"ADMIN_PASSWORD": "S3cret-Passw0rd!"}, "auto", {}, start_step=2)
    state = _wait(job, ("done",))
    assert [s["status"] for s in state["steps"]] == ["skipped", "done"] and not marker.exists()


def test_rollback_runs_the_rollback_script_and_can_be_retried(ex, tmp_path):
    flag = tmp_path / "rb"
    plan = _plan([("fails", "auto", "exit 2"), ("never", "auto", "echo never")])
    plan["rollbackScript"] = f'test -f {flag.as_posix()}\necho "rolled back $VM_NAME"'
    job = ex.start(plan, {}, {"ADMIN_PASSWORD": "S3cret-Passw0rd!"}, "auto", {})
    assert _wait(job, ("failed",))["rollbackAvailable"]
    ex.act(job.id, "rollback")
    end = time.time() + 10
    while not (len(job.steps) == 3 and job.status == "failed"):
        assert time.time() < end, (job.status, job.message, len(job.steps))
        time.sleep(0.05)
    state = job.public()
    assert state["steps"][2]["n"] == "R" and not state["rollbackAvailable"]
    with pytest.raises(ValueError):
        ex.act(job.id, "skip")
    flag.touch()
    ex.act(job.id, "retry")
    state = _wait(job, ("cancelled",))
    assert "rolled back vm1" in state["steps"][2]["log"] and state["steps"][1]["status"] == "pending"
    assert state["message"].startswith("Rolled back")

    plan.pop("rollbackScript")
    job = ex.start(plan, {}, {"ADMIN_PASSWORD": "S3cret-Passw0rd!"}, "step", {})
    assert not _wait(job, ("waiting",))["rollbackAvailable"]
    with pytest.raises(ValueError):
        ex.act(job.id, "rollback")
    ex.act(job.id, "cancel")


PWD = {"ADMIN_PASSWORD": "S3cret-Passw0rd!"}


def _vm_plan(name, steps):
    plan = _plan(steps)
    plan["vm"], plan["vmId"] = name, plan["vmId"].replace("/vm1", f"/{name}")
    return plan


def _until(cond, timeout=20):
    end = time.time() + timeout
    while not cond():
        assert time.time() < end
        time.sleep(0.05)


def test_an_interrupted_job_resumes_after_an_app_restart(ex):
    plan = _plan([("set", "auto", "X=from-step-1"), ("use", "auto", 'echo "got $X"')])
    job = ex.start(plan, {}, PWD, "step", {"upn": "me@x"})
    ex.act(job.id, "continue")
    _until(lambda: job.steps[1]["status"] == "waiting")

    ex2 = executor.Executor(ex.log_dir)  # the app restarted
    restored = ex2.get(job.id)
    assert restored.status == "interrupted" and restored.steps[0]["status"] == "done" and restored.steps[1]["status"] == "pending"
    assert restored.public()["secretsNeeded"]
    with pytest.raises(ValueError, match="only that user"):
        ex2.resume(job.id, PWD, {"upn": "other@x"})
    with pytest.raises(ValueError, match="required"):
        ex2.resume(job.id, {}, {"upn": "me@x"})
    ex2.resume(job.id, PWD, {"upn": "me@x"})
    _wait(restored, ("waiting",))
    ex2.act(job.id, "continue")
    state = _wait(restored, ("done",))
    assert "got from-step-1" in state["steps"][1]["log"]
    assert executor.Executor(ex.log_dir).get(job.id).status == "done"


def test_a_step_running_when_the_app_stops_is_followed_after_the_restart(ex, monkeypatch, tmp_path):
    go = tmp_path / "go"
    plan = _plan([("long", "auto", f"echo before\nwhile [ ! -f {go.as_posix()} ]; do sleep 0.1; done\nX=late\necho after"), ("next", "auto", 'echo "x=$X"')])
    monkeypatch.setattr(ex, "_follow", lambda *a, **k: time.sleep(3600))  # the old app stops following (crash)
    job = ex.start(plan, {}, PWD, "auto", {"upn": "me@x"})
    _until(lambda: job.pid and (job.workdir / "step-1.out").exists() and (job.workdir / "step-1.out").read_text())

    ex2 = executor.Executor(ex.log_dir)
    restored = ex2.get(job.id)
    assert restored.status == "interrupted" and "still running" in restored.message
    _until(lambda: "before" in restored.public()["steps"][0]["log"])
    go.touch()
    _until(lambda: restored.steps[0]["status"] == "done")
    ex2.resume(job.id, PWD, {"upn": "me@x"})
    state = _wait(restored, ("done",))
    assert "after" in state["steps"][0]["log"] and "x=late" in state["steps"][1]["log"]


def test_a_step_whose_process_died_must_be_retried_or_skipped(ex, monkeypatch):
    plan = _plan([("long", "auto", "sleep 30"), ("next", "auto", "echo next")])
    monkeypatch.setattr(ex, "_follow", lambda *a, **k: time.sleep(3600))
    job = ex.start(plan, {}, PWD, "auto", {})
    _until(lambda: job.pid)
    if executor.WINDOWS:  # e.g. the machine rebooted
        executor.subprocess.run(["taskkill", "/PID", str(job.pid), "/T", "/F"], capture_output=True)
    else:
        executor.os.killpg(job.pid, executor.signal.SIGKILL)
    _until(lambda: not executor._pid_alive(job.pid, str(job.workdir)))
    ex2 = executor.Executor(ex.log_dir)
    restored = ex2.get(job.id)
    assert restored.steps[0]["status"] == "interrupted"
    ex2.resume(job.id, PWD, {})
    assert "interrupted" in _wait(restored, ("failed",))["message"]
    ex2.act(job.id, "skip")
    assert [s["status"] for s in _wait(restored, ("done",))["steps"]] == ["skipped", "done"]


def test_batch_runs_migrations_in_parallel_up_to_the_limit(ex, tmp_path):
    gate = tmp_path / "gate"
    plans = [_vm_plan(f"vm{i}", [("work", "auto", f"while [ ! -f {gate.as_posix()} ]; do sleep 0.05; done")]) for i in range(3)]
    with pytest.raises(ValueError, match="required"):
        ex.start_batch(plans, {}, "auto", {}, 2)
    batch = ex.start_batch(plans, PWD, "auto", {"upn": "me@x"}, 2)
    jobs = [ex.get(i) for i in batch.job_ids]
    _until(lambda: sum(j.status == "running" for j in jobs) == 2)
    time.sleep(1.5)
    assert sorted(j.status for j in jobs) == ["queued", "running", "running"]
    with pytest.raises(ValueError, match="already in progress"):
        ex.start(plans[0], {}, PWD, "auto", {})
    gate.touch()
    _until(lambda: batch.status == "done")
    assert ex.batch_public(batch)["counts"] == {"done": 3}


def test_batch_resumes_after_a_restart_and_can_be_cancelled(ex):
    plans = [_vm_plan(f"vm{i}", [("one", "auto", "echo one")]) for i in range(3)]
    batch = ex.start_batch(plans, PWD, "step", {"upn": "me@x"}, 1)
    first = ex.get(batch.job_ids[0])
    _wait(first, ("waiting",))

    ex2 = executor.Executor(ex.log_dir)
    b2 = ex2.get_batch(batch.id)
    assert b2.status == "interrupted"
    assert [ex2.get(i).status for i in batch.job_ids] == ["interrupted", "queued", "queued"]
    assert ex2.batch_public(b2)["secretsNeeded"]
    with pytest.raises(ValueError, match="required"):
        ex2.batch_act(batch.id, "resume", {}, {"upn": "me@x"})
    ex2.batch_act(batch.id, "resume", PWD, {"upn": "me@x"})
    j1, j2, j3 = (ex2.get(i) for i in batch.job_ids)
    _wait(j1, ("waiting",))
    ex2.batch_act(batch.id, "continue-waiting", {}, {})
    _wait(j1, ("done",))
    _wait(j2, ("waiting",))
    ex2.batch_act(batch.id, "cancel", {}, {})
    assert _wait(j2, ("cancelled",)) and _wait(j3, ("cancelled",))["steps"][0]["status"] == "pending"
    assert b2.status == "cancelled"
