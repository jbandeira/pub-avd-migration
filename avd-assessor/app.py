"""AVD Migration Assessor - local web app (binds to 127.0.0.1 only)."""
import os
import re
import threading
import zipfile
from datetime import datetime
from pathlib import Path

from flask import Flask, abort, jsonify, request, send_from_directory

import activity
import readme_gen
import version
from assessment import STRATEGIES, Assessor, _pmap
from azure_client import AzureError, AzureRest, UserSession
from executor import Executor, preflight

BASE = Path(__file__).resolve().parent
OUTPUT = BASE / "output"
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "5001"))
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}

app = Flask(__name__, static_folder=str(BASE / "static"), static_url_path="/static")
session = UserSession()
rest = AzureRest(session)
assessor = Assessor(rest)
executor = Executor(OUTPUT / "jobs")
state = {"discovery": None, "assessments": {}}
state_lock = threading.Lock()


@app.before_request
def guard():
    # DNS-rebinding protection: only answer to the loopback host names.
    if request.host not in ALLOWED_HOSTS:
        abort(403)
    # CSRF protection: browsers cannot add custom headers to cross-site requests without CORS preflight.
    if request.path.startswith("/api/") and request.headers.get("X-Requested-With") != "avd-assessor":
        abort(403)


@app.after_request
def security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.errorhandler(AzureError)
def azure_error(exc):
    return jsonify(error=exc.message, status=exc.status), 401 if exc.status == 401 else 502


@app.errorhandler(ValueError)
def value_error(exc):
    return jsonify(error=str(exc)), 400


def require_signed_in():
    if session.status()["state"] != "signed_in":
        raise AzureError(401, "Not signed in")


def body():
    return request.get_json(silent=True) or {}


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/version")
def app_version():
    return jsonify(version.INFO)


@app.get("/api/console")
def console_feed():
    try:
        seq = int(request.args.get("since", 0))
    except ValueError:
        seq = 0
    return jsonify(activity.since(seq))


@app.post("/api/auth/start")
def auth_start():
    b = body()
    session.start(b.get("method", "browser"), b.get("tenantId"))
    with state_lock:
        state.update(discovery=None, assessments={})
    return jsonify(session.status())


@app.get("/api/auth/status")
def auth_status():
    return jsonify(session.status())


@app.post("/api/auth/signout")
def auth_signout():
    session.reset()
    with state_lock:
        state.update(discovery=None, assessments={})
    return jsonify(session.status())


@app.get("/api/subscriptions")
def subscriptions():
    require_signed_in()
    return jsonify(subscriptions=assessor.list_subscriptions())


@app.post("/api/discover")
def discover():
    require_signed_in()
    subs = [s for s in body().get("subscriptionIds", []) if re.fullmatch(r"[0-9a-fA-F-]{36}", s or "")]
    if not subs:
        raise ValueError("Select at least one subscription")
    activity.log("app", "info", f"Discovery of the host pools and session hosts in {len(subs)} subscription(s)")
    result = assessor.discover(subs)
    activity.log("app", "ok", f"Discovery done: {len(result.get('hostPools', []))} host pool(s)")
    with state_lock:
        state.update(discovery=result, assessments={})
    return jsonify(result)


@app.get("/api/locations")
def locations():
    require_signed_in()
    sub = request.args.get("subscriptionId") or ""
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", sub):
        raise ValueError("subscriptionId is required")
    return jsonify(locations=assessor.list_locations(sub))


@app.get("/api/region-subnets")
def region_subnets():
    """Session-host capable subnets of a region's VNets, proposed when no discovered pool uses a subnet in that region."""
    require_signed_in()
    sub = request.args.get("subscriptionId") or ""
    location = (request.args.get("location") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", sub) or not re.fullmatch(r"[a-z0-9]{2,40}", location):
        raise ValueError("subscriptionId and location are required")
    return jsonify(subnets=assessor.region_subnets(sub, location))


def _target_options(b):
    """(target pool ids, target region, target subnet) of an assess/candidates request; the region is validated against the subscription's regions."""
    pools = [p for p in (b.get("targetHostPoolIds") or []) if isinstance(p, str) and p.startswith("/subscriptions/")]
    location = (b.get("targetLocation") or "").strip().lower() or None
    if location and not re.fullmatch(r"[a-z0-9]{2,40}", location):
        raise ValueError(f"Invalid region {location}")
    subnet = b.get("targetSubnetId") or None
    if subnet and not (isinstance(subnet, str) and subnet.startswith("/subscriptions/") and "/subnets/" in subnet):
        raise ValueError("Invalid target subnet")
    return pools, location, subnet


def _check_location(location, sub):
    if location and location not in {l["name"] for l in assessor.list_locations(sub)}:
        raise ValueError(f"{location} is not a region available in subscription {sub}")


@app.post("/api/assess")
def assess():
    require_signed_in()
    with state_lock:
        discovery = state["discovery"]
    if not discovery:
        raise ValueError("Run a discovery first")
    b = body()
    items = b.get("items", [])
    if not items:
        raise ValueError("Select at least one VM")
    target_pools, target_location, target_subnet = _target_options(b)
    if target_location:
        _check_location(target_location, discovery["hostPools"][0]["subscriptionId"] if discovery["hostPools"] else "")
    if target_subnet:
        assessor.find_subnet(target_subnet, discovery)
    user_oid = (session.status()["user"] or {}).get("objectId")

    def run(item):
        try:
            return {"ok": True, "assessment": assessor.assess(item["vmId"], item["hostPoolId"], discovery, user_oid,
                                                              target_pools or None, target_location, target_subnet)}
        except AzureError as exc:
            return {"ok": False, "vmId": item.get("vmId"), "error": exc.message}
        except Exception as exc:  # report unexpected failures per VM instead of failing the whole batch
            app.logger.exception("Assessment failed for %s", item.get("vmId"))
            return {"ok": False, "vmId": item.get("vmId"), "error": f"{type(exc).__name__}: {exc}"}

    activity.log("app", "info", f"Assessment of {len(items)} VM(s)")
    results = _pmap(run, items)
    activity.log("app", "ok", f"Assessment done: {sum(r['ok'] for r in results)}/{len(results)} VM(s) assessed")
    with state_lock:
        for r in results:
            if r["ok"]:
                state["assessments"][r["assessment"]["vm"]["id"].lower()] = r["assessment"]
    return jsonify(results=results, strategies=STRATEGIES)


@app.post("/api/candidates")
def recompute_candidates():
    """Re-evaluates the targets of an assessed VM for another region and/or host pool selection (no new VM inventory)."""
    require_signed_in()
    b = body()
    with state_lock:
        discovery = state["discovery"]
        a = state["assessments"].get((b.get("vmId") or "").lower())
    if not discovery or not a:
        raise ValueError("Assess the VM first")
    target_pools, target_location, target_subnet = _target_options(b)
    _check_location(target_location, a["vm"]["subscriptionId"])
    a = {**a}
    a["candidates"] = assessor.candidates(a, discovery, target_pools or None, target_location, target_subnet)
    with state_lock:
        state["assessments"][a["vm"]["id"].lower()] = a
    return jsonify(assessment=a, strategies=STRATEGIES)


def _safe_name(value):
    return re.sub(r"[^A-Za-z0-9._-]", "_", value)[:80]


def _resolve(sel):
    """Validated {assessment, candidate, strategy} for a UI selection."""
    with state_lock:
        a = state["assessments"].get((sel.get("vmId") or "").lower())
    if not a:
        raise ValueError(f"No assessment for {sel.get('vmId')}")
    cand = next((c for c in a["candidates"] if c["hostPool"]["id"].lower() == (sel.get("targetHostPoolId") or "").lower()), None)
    if not cand:
        raise ValueError(f"{a['vm']['name']}: select a target host pool")
    location = (sel.get("targetLocation") or "").strip().lower()
    wanted_subnet = sel.get("targetSubnetId") or None
    with state_lock:
        discovery = state["discovery"]
    if wanted_subnet:
        _, _, wanted_subnet = _target_options({"targetSubnetId": wanted_subnet})
        location = assessor.find_subnet(wanted_subnet, discovery)["location"]
    if (location and location != cand["targetLocation"]) or (wanted_subnet and wanted_subnet.lower() != (cand.get("targetSubnetId") or "").lower()):
        _, location, _ = _target_options({"targetLocation": location or cand["targetLocation"]})
        _check_location(location, a["vm"]["subscriptionId"])
        subnet = wanted_subnet or (a.get("targetSelection") or {}).get("subnetId")
        try:
            subnet = subnet and assessor.find_subnet(subnet, discovery)
        except ValueError:
            subnet = None
        subnet = subnet["id"] if subnet and subnet["location"] == location else None
        cand = assessor.candidates({**a}, discovery, [cand["hostPool"]["id"]], location, subnet)[0]
        with state_lock:
            stored = state["assessments"].get(a["vm"]["id"].lower())
            if stored:
                stored["candidates"] = [cand if c["hostPool"]["id"].lower() == cand["hostPool"]["id"].lower() else c for c in stored["candidates"]]
    strategy = sel.get("strategy") or cand["strategy"]
    compat = cand["strategies"].get(strategy)
    if not compat:
        raise ValueError(f"Unknown strategy {strategy}")
    if not compat["compatible"]:
        raise ValueError(f"{a['vm']['name']} -> {cand['hostPool']['name']}: '{strategy}' is not compatible ({compat['reason']})")
    return {"assessment": a, "candidate": cand, "strategy": strategy}


def _plan_subscriptions(item):
    return [item["assessment"]["vm"]["subscriptionId"], item["candidate"]["hostPool"]["subscriptionId"]]


def _execution_plan(sel, cli_checks=None):
    item = _resolve(sel)
    plan = readme_gen.plan(item)
    checks = list(cli_checks) if cli_checks is not None else preflight(session.status()["user"], _plan_subscriptions(item))
    if readme_gen._blocking(item["candidate"], item["strategy"]):
        checks.append({"level": "block", "message": "The assessment has blocking issues (quota or VM size): fix them and re-assess first"})
    if not plan["steps"]:
        checks.append({"level": "block", "message": plan["notes"] or "Nothing to execute"})
    return plan, checks


@app.post("/api/execute/plan")
def execute_plan():
    require_signed_in()
    sel = body().get("selection") or {}
    plan, checks = _execution_plan(sel)
    cand = _resolve(sel)["candidate"]
    return jsonify(plan=plan, checks=checks, ready=not any(c["level"] == "block" for c in checks), candidate=cand)


@app.post("/api/execute/start")
def execute_start():
    require_signed_in()
    b = body()
    if b.get("confirm") is not True:
        raise ValueError("Confirm that you want to modify the Azure resources")
    plan, checks = _execution_plan(b.get("selection") or {})
    blocking = [c["message"] for c in checks if c["level"] == "block"]
    if blocking:
        raise ValueError("Pre-flight checks failed: " + " | ".join(blocking))
    job = executor.start(plan, b.get("variables") or {}, b.get("secrets") or {}, b.get("mode", "auto"), session.status()["user"],
                         b.get("startStep", 1))
    return jsonify(job.public())


def _same_pools(items):
    """A batch migrates VMs of one source host pool to one target host pool."""
    sources = {i["assessment"]["sourceHostPool"]["id"].lower() for i in items}
    targets = {i["candidate"]["hostPool"]["id"].lower() for i in items}
    if len(sources) > 1:
        raise ValueError("A batch migration only takes VMs of the same source host pool")
    if len(targets) > 1:
        raise ValueError("A batch migration moves all its VMs to the same target host pool")


def _batch_plans(selections):
    """Execution plan + checks for each selection; the Azure CLI is checked once for all subscriptions."""
    if not selections:
        raise ValueError("No VM selected")
    items = [_resolve(sel) for sel in selections]
    _same_pools(items)
    subs = [s for i in items for s in _plan_subscriptions(i)]
    cli = preflight(session.status()["user"], subs)
    out = []
    for sel in selections:
        plan, checks = _execution_plan(sel, cli)
        placeholders = [v["name"] for v in plan["variables"] if readme_gen.PLACEHOLDER.search(v["value"])]
        if placeholders:
            checks.append({"level": "block", "message": f"Parameters to fill in: {', '.join(placeholders)} - use Apply migration in the VM box"})
        out.append((sel, plan, checks))
    return out


@app.post("/api/execute/batch/plan")
def execute_batch_plan():
    require_signed_in()
    rows = []
    for sel, plan, checks in _batch_plans(body().get("selections") or []):
        rows.append({"selection": sel, "vm": plan["vm"], "vmId": plan["vmId"], "targetHostPool": plan["targetHostPool"], "targetLocation": plan["targetLocation"],
                     "strategy": plan["strategy"], "steps": len(plan["steps"]), "secrets": plan["secrets"],
                     "checks": [c for c in checks if c["level"] in ("block", "warn")],
                     "ready": not any(c["level"] == "block" for c in checks)})
    secrets = list({s["name"]: s for r in rows if r["ready"] for s in r["secrets"]}.values())
    return jsonify(items=rows, secrets=secrets)


# Shared migration parameters of a group: every editable variable except the names of the new VM (unique per VM)
PER_VM_VARIABLES = ("NEW_VM_NAME", "NEW_COMPUTER_NAME")


def _group(b):
    """Plans of a group migration: VMs of one source pool -> one target pool, one strategy, one set of parameters."""
    vm_ids = [v for v in (b.get("vmIds") or []) if isinstance(v, str)]
    if not vm_ids:
        raise ValueError("Select at least one VM")
    if len({v.lower() for v in vm_ids}) != len(vm_ids):
        raise ValueError("A VM is selected more than once")
    with state_lock:
        assessed = [state["assessments"].get(v.lower()) for v in vm_ids]
    missing = [v for v, a in zip(vm_ids, assessed) if not a]
    if missing:
        raise ValueError(f"Assess these VMs first: {', '.join(m.rsplit('/', 1)[-1] for m in missing)}")
    if len({a["sourceHostPool"]["id"].lower() for a in assessed}) > 1:
        raise ValueError("A batch migration only takes VMs of the same source host pool")

    # Targets offered to every VM, with the strategies compatible for all of them
    def usable(c):
        return {k for k, v in c["strategies"].items() if v["compatible"]}
    per_vm = [{c["hostPool"]["id"].lower(): c for c in a["candidates"] if usable(c)} for a in assessed]
    common = [c for c in assessed[0]["candidates"] if all(c["hostPool"]["id"].lower() in m for m in per_vm)]
    if not common:
        raise ValueError("No target host pool is usable by all the selected VMs: select fewer VMs or re-evaluate their targets")
    target = (b.get("targetHostPoolId") or "").lower()
    target = next((c for c in common if c["hostPool"]["id"].lower() == target), common[0])
    tid = target["hostPool"]["id"].lower()
    strategies = set.intersection(*(usable(m[tid]) for m in per_vm))
    order = [st for st in STRATEGIES if st in strategies]
    if not order:
        raise ValueError(f"No strategy is compatible with all the selected VMs for {target['hostPool']['name']}")
    strategy = b.get("strategy") if b.get("strategy") in order else (target["strategy"] if target["strategy"] in order else order[0])

    shared = {k: str(v).strip() for k, v in (b.get("variables") or {}).items() if k not in PER_VM_VARIABLES and str(v).strip()}
    cli = preflight(session.status()["user"], [assessed[0]["vm"]["subscriptionId"], target["hostPool"]["subscriptionId"]])
    rows, plans, params = [], [], {}
    for a in assessed:
        sel = {"vmId": a["vm"]["id"], "targetHostPoolId": target["hostPool"]["id"], "strategy": strategy,
               "targetLocation": b.get("targetLocation") or "", "targetSubnetId": b.get("targetSubnetId") or ""}
        try:
            plan, checks = _execution_plan(sel, cli)
        except ValueError as exc:
            rows.append({"vmId": a["vm"]["id"], "vm": a["vm"]["name"], "ready": False, "checks": [{"level": "block", "message": str(exc)}], "names": {}})
            continue
        for v in plan["variables"]:
            if v["editable"] and v["name"] not in PER_VM_VARIABLES:
                params.setdefault(v["name"], {"name": v["name"], "comment": v["comment"], "values": []})["values"].append(v["value"])
        todo = [v["name"] for v in plan["variables"] if readme_gen.PLACEHOLDER.search(v["value"]) and not shared.get(v["name"])
                and v["name"] not in PER_VM_VARIABLES]
        if todo:
            checks.append({"level": "block", "message": f"Fill in the migration parameters: {', '.join(todo)}"})
        names = {v["name"]: v["value"] for v in plan["variables"] if v["name"] in PER_VM_VARIABLES + ("TGT_SIZE",)}
        ready = not any(c["level"] == "block" for c in checks)
        rows.append({"vmId": a["vm"]["id"], "vm": a["vm"]["name"], "ready": ready, "steps": len(plan["steps"]), "names": names,
                     "checks": [c for c in checks if c["level"] in ("block", "warn")], "secrets": plan["secrets"],
                     "targetLocation": plan["targetLocation"]})
        plans.append((plan, ready))
    parameters = []
    for p in params.values():
        values = list(dict.fromkeys(p["values"]))
        same = len(values) == 1
        parameters.append({"name": p["name"], "comment": p["comment"], "value": shared.get(p["name"], values[0] if same else ""),
                           "varies": not same, "values": values[:5], "required": any(readme_gen.PLACEHOLDER.search(x) for x in values)})
    return {
        "sourceHostPool": assessed[0]["sourceHostPool"]["name"],
        "targets": [{"id": c["hostPool"]["id"], "name": c["hostPool"]["name"], "location": c["targetLocation"]} for c in common],
        "targetHostPoolId": target["hostPool"]["id"], "targetHostPool": target["hostPool"]["name"],
        "targetLocation": rows[0].get("targetLocation") if rows else target["targetLocation"],
        "targetSubnetId": b.get("targetSubnetId") or "",
        "strategies": order, "strategy": strategy, "items": rows, "parameters": parameters,
        "secrets": list({s["name"]: s for r in rows if r["ready"] for s in r.get("secrets", [])}.values()),
    }, plans, shared


@app.post("/api/execute/group/plan")
def execute_group_plan():
    require_signed_in()
    data, _, _ = _group(body())
    return jsonify(data)


@app.post("/api/execute/group/start")
def execute_group_start():
    require_signed_in()
    b = body()
    if b.get("confirm") is not True:
        raise ValueError("Confirm that you want to modify the Azure resources")
    data, plans, shared = _group(b)
    blocked = [f"{r['vm']}: " + " | ".join(c["message"] for c in r["checks"] if c["level"] == "block") for r in data["items"] if not r["ready"]]
    if blocked:
        raise ValueError("Pre-flight checks failed - " + " / ".join(blocked))
    batch = executor.start_batch([p for p, _ in plans], b.get("secrets") or {}, b.get("mode", "auto"), session.status()["user"],
                                 b.get("maxParallel", 3), overrides=shared)
    return jsonify(executor.batch_public(batch))


@app.post("/api/execute/batch/start")
def execute_batch_start():
    require_signed_in()
    b = body()
    if b.get("confirm") is not True:
        raise ValueError("Confirm that you want to modify the Azure resources")
    plans = []
    for sel, plan, checks in _batch_plans(b.get("selections") or []):
        blocking = [c["message"] for c in checks if c["level"] == "block"]
        if blocking:
            raise ValueError(f"{plan['vm']}: " + " | ".join(blocking))
        plans.append(plan)
    batch = executor.start_batch(plans, b.get("secrets") or {}, b.get("mode", "auto"), session.status()["user"], b.get("maxParallel", 3))
    return jsonify(executor.batch_public(batch))


@app.get("/api/batches")
def batches():
    return jsonify(batches=executor.list_batches(), jobs=executor.summaries())


@app.get("/api/batches/<batch_id>")
def batch_status(batch_id):
    try:
        return jsonify(executor.batch_public(executor.get_batch(batch_id)))
    except KeyError:
        abort(404)


def _cli_ready(jobs):
    """Resuming runs Azure CLI commands again: it must still be signed in as the user."""
    subs = [j.variables[k] for j in jobs for k in ("SRC_SUB", "TGT_SUB") if j.variables.get(k)]
    blocking = [c["message"] for c in preflight(session.status()["user"], subs) if c["level"] == "block"]
    if blocking:
        raise ValueError("Pre-flight checks failed: " + " | ".join(blocking))


@app.post("/api/batches/<batch_id>/action")
def batch_action(batch_id):
    require_signed_in()
    b = body()
    try:
        batch = executor.get_batch(batch_id)
    except KeyError:
        abort(404)
    if b.get("action") == "resume":
        _cli_ready([executor.jobs[i] for i in batch.job_ids if i in executor.jobs and executor.jobs[i].status in ("interrupted", "queued")])
    executor.batch_act(batch_id, b.get("action"), b.get("secrets") or {}, session.status()["user"])
    return jsonify(executor.batch_public(batch))


@app.get("/api/jobs")
def jobs():
    return jsonify(jobs=executor.list())


@app.get("/api/jobs/<job_id>")
def job_status(job_id):
    try:
        return jsonify(executor.get(job_id).public())
    except KeyError:
        abort(404)


@app.post("/api/jobs/<job_id>/resume")
def job_resume(job_id):
    require_signed_in()
    try:
        job = executor.get(job_id)
    except KeyError:
        abort(404)
    _cli_ready([job])
    return jsonify(executor.resume(job_id, body().get("secrets") or {}, session.status()["user"]).public())


@app.post("/api/jobs/<job_id>/action")
def job_action(job_id):
    require_signed_in()
    try:
        return jsonify(executor.act(job_id, body().get("action")).public())
    except KeyError:
        abort(404)


@app.post("/api/readme")
def readme():
    require_signed_in()
    b = body()
    mode = b.get("mode", "per-vm")
    if mode not in ("per-vm", "combined"):
        raise ValueError(f"Unknown mode {mode}")
    items = [_resolve(sel) for sel in b.get("selections", [])]
    if not items:
        raise ValueError("Nothing to document")

    user = session.status()["user"]
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    run_dir = OUTPUT / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    if mode == "combined":
        docs = [("README-migration.md", None, readme_gen.generate(items, user))]
    else:
        docs = [(f"README-{_safe_name(i['assessment']['vm']['name'])}.md", i["assessment"]["vm"]["name"], readme_gen.generate([i], user))
                for i in items]
    files = []
    for name, vm_name, markdown in docs:
        (run_dir / name).write_text(markdown, encoding="utf-8")
        files.append({"vm": vm_name, "file": name, "url": f"/download/{run_id}/{name}", "markdown": markdown})
    archive = None
    if len(files) > 1:
        with zipfile.ZipFile(run_dir / "runbooks.zip", "w", zipfile.ZIP_DEFLATED) as zf:
            for f in files:
                zf.write(run_dir / f["file"], f["file"])
        archive = f"/download/{run_id}/runbooks.zip"
    return jsonify(mode=mode, files=files, zip=archive, path=str(run_dir))


@app.get("/download/<run_id>/<name>")
def download(run_id, name):
    if not re.fullmatch(r"\d{8}-\d{6}-\d{6}", run_id) or not re.fullmatch(r"(README-[A-Za-z0-9._-]+\.md|runbooks\.zip)", name) or ".." in name:
        abort(404)
    mimetype = "application/zip" if name.endswith(".zip") else "text/markdown"
    return send_from_directory(OUTPUT / run_id, name, as_attachment=True, download_name=name, mimetype=mimetype)


if __name__ == "__main__":
    print(f"AVD Migration Assessor {version.label()} on http://{HOST}:{PORT}")
    activity.log("app", "info", f"AVD Migration Assessor {version.label()} started")
    app.run(host=HOST, port=PORT, debug=False, threaded=True)
