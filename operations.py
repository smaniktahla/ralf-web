"""Ralf-owned ATQ records isolated from repository workers and other agents."""
import fcntl
import hashlib
import re
import json
import os
import tempfile
import uuid

KIND = "ralf_operations"


def records(lane, state):
    path = f"?status={state}&assigned_to={lane.ASSIGNEE}&type={KIND}&limit=100"
    return [t for t in lane.api(path)["tasks"] if t.get("type") == KIND
            and t.get("created_by") == "ralf" and t.get("assigned_to") == lane.ASSIGNEE
            and (t.get("context") or {}).get("source") == "ralf-web"]


def admit(lane, message, *, retry=False):
    text = message.strip()
    key = hashlib.sha256(text.encode()).hexdigest()
    title = re.sub(r"^#+\s*", "", text.splitlines()[0])[:140]
    with (lane.PROFILE / "admission.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        states = ("pending", "active", "escalated")
        if retry:
            states += ("done", "backlog")
        for state in states:
            for task in records(lane, state):
                if task["context"].get("digest") == key:
                    return task["id"], task["status"]
        task = lane.api("", "POST", {
            "type": KIND, "assigned_to": lane.ASSIGNEE, "created_by": "ralf",
            "status": "pending", "instructions": text,
            "context": {"source": "ralf-web", "owner": "Ralf", "title": title, "digest": key},
        })
        return task["id"], "pending"


def lookup(lane, message, history):
    """Match an explicit operation ID, initiative, or the last receipt for a follow-up."""
    ids = set(re.findall(r"(?i)\b[0-9a-f]{8}\b", message.lower()))
    refs = set(re.findall(r"\b[A-Z]{2,12}-\d+\b", message.upper()))
    if not ids and not refs and re.match(
            r"(?i)^\s*(?:please )?(?:continue|proceed|resume|retry|try again|go ahead|fix it|any updates?\b)", message):
        for entry in reversed(history):
            if entry["role"] == "assistant":
                receipt = re.match(r"ATQ ([a-f0-9]{8}) · \w+ · Ralf operations", entry["content"])
                if receipt:
                    ids.add(receipt[1])
                break
    if not ids and not refs:
        return None
    matches = []
    for state in ("pending", "active", "escalated", "done", "backlog"):
        for task in records(lane, state):
            if task["id"] in ids or (not ids and any(
                    re.search(r"\b" + re.escape(ref) + r"\b", task["instructions"].upper())
                    for ref in refs)):
                matches.append(task)
    if len(matches) > 1:
        raise ValueError("Ambiguous task")
    return matches[0] if matches else None


def grant_path(lane, key):
    if not re.fullmatch("[0-9a-f]{8}", key):
        raise ValueError("Invalid ATQ ID")
    return lane.PROFILE / "operations" / (key + ".json")


def matches(task, grant):
    return (task["id"] == grant["id"] and task.get("type") == KIND
            and task.get("created_by") == "ralf" and task.get("assigned_to") == "human"
            and task["context"].get("source") == "ralf-web"
            and task["context"].get("owner") == "Ralf"
            and hashlib.sha256(task["instructions"].encode()).hexdigest() == grant["digest"])


def grant_for(lane, task):
    try:
        grant = json.loads(grant_path(lane, task["id"]).read_text())
    except FileNotFoundError:
        return None
    return grant if matches(task, grant) else None


def authorize(lane, key, original, direction=""):
    """Bind private owner authority to exact instructions, never just queue metadata."""
    path = grant_path(lane, key)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    task = lane.api("/" + key)
    grant = {"id": key, "digest": hashlib.sha256(original.strip().encode()).hexdigest(),
             "direction": direction, "revision": uuid.uuid4().hex}
    if not matches(task, grant):
        raise ValueError("ATQ instructions changed")
    previous = grant_for(lane, task)
    if path.exists() and not previous:
        raise ValueError("Grant mismatch")
    if previous and previous.get("refresh_monitor_timer") is True:
        grant["refresh_monitor_timer"] = True
    if previous and not direction:
        return
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as stream:
        json.dump(grant, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)


def summary(task):
    result = task.get("result") or {}
    turns = result.get("total_turns", len(result.get("checkpoints", [])))
    latest = result.get("latest_report") or "Awaiting first checkpoint."
    if task["status"] == "active" and result.get("last_tool"):
        latest = f"Last tool: {result['last_tool']}\n\n{latest}"
    if task["status"] == "active" and result.get("plan"):
        latest = f"Current step: {result['plan']['next_step']}\n\n{latest}"
    return (f"ATQ {task['id']} · {task['status']} · Ralf operations\n\n"
            f"{task['context'].get('title', '')}\n"
            f"Turns: {turns} · Tool calls: {result.get('tool_count', 0)}\n\n{latest}")


def task_command(message, key):
    """Recognize direct owner commands only, never embedded instructions."""
    text = " ".join(message.lower().split())
    text = re.sub(r"^(?:hi|hey|hello)\b[, ]+(?:ralf\b[, ]*)?", "", text)
    ref = rf"(?:(?:task|atq) +)?{re.escape(key)}"
    if re.match(r"^(?:what(?:'s| is) the status|status|any updates?|progress|show (?:me )?(?:the )?(?:status|report|progress))\b", text):
        return "status"
    if re.fullmatch(
            rf"(?:{ref}(?: should be active)?[,.: ]+)?"
            rf"(?:(?:can|could|would) you )?(?:please )?(?:resume|continue|retry|proceed)"
            rf"(?: (?:with )?{ref})?[?.!]*"
            r"(?: (?:please )?report (?:any )?(?:blockers|issues)(?: or issues)?(?: here)?[.!]*)?", text):
        return "resume"
    return None


def resume(lane, task):
    """Resume under the original grant. A retry provides no new permissions."""
    key = task["id"]
    try:
        current = lane.api("/" + key)
        if not grant_for(lane, current):
            return "No matching owner authorization. No work started."
        if current["status"] not in ("escalated", "backlog"):
            return summary(current)
        resumed = lane.api("/" + key, "PATCH", {
            "actor": "ralf", "status": "pending",
            "reason": "Owner requested continuation under existing permissions",
        })
    except (OSError, ValueError, KeyError, TypeError):
        return "I could not verify the resume request.\n\n" + summary(task)
    return (f"ATQ {key} · {resumed['status']} · Ralf operations\n\n"
            "Ralf will recheck remaining work under the existing permissions.\n\n"
            "Last checkpoint\n" + (current.get("result") or {}).get("latest_report", "No report yet."))


def evidence_target(message, history):
    """Bind pasted results to the preceding task request before interpreting their contents."""
    if not history or history[-1]["role"] != "assistant":
        return None
    reply = history[-1]["content"]
    receipt = re.match(r"ATQ ([a-f0-9]{8}) · (?:active|pending|escalated) · Ralf operations", reply)
    if not receipt:
        return None
    text = message.strip()
    if re.match(r"(?i)^(?:here (?:is|are|you go)|output|results?|logs?)\b[^\n]*[:\n]", text):
        return receipt[1]
    if "\n" not in text:
        return None
    commands = re.findall(r"`([^`\n]+)`", reply)
    if any(len(cmd.split()) >= 2 and any(
            line.strip() == cmd or line.rstrip().endswith(("$ " + cmd, "# " + cmd, "> " + cmd))
            for line in text.splitlines()) for cmd in commands):
        return receipt[1]
    if re.search(r"(?i)\b(?:output|paste|must run|logs|command results)\b", reply) and re.match(
            r"^(?:\S+@\S+[:~].*?[$#] |[$>] |```|\d{4}-\d\d-\d\d[T ])", text):
        return receipt[1]
    return None


def record_evidence(lane, key, message):
    """Keep evidence in the private task directory, independent of in-flight ATQ writes."""
    task = lane.api("/" + key)
    if not grant_for(lane, task) or task["status"] not in ("active", "pending", "escalated"):
        return f"ATQ {key} cannot accept evidence in its current state. No changes made."
    folder = lane.PROFILE / "operations" / key / "owner-evidence"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    text = message.strip()
    digest = hashlib.sha256(text.encode()).hexdigest()
    path = folder / (digest + ".txt")
    if not path.exists():
        with tempfile.NamedTemporaryFile("w", dir=folder, delete=False) as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stream.name, path)
    return (f"ATQ {key} · {task['status']} · Ralf operations\n\n"
            "Received your output as evidence for this task. Ralf will review it under "
            "the existing permissions.")


def owner_evidence(lane, key):
    folder = lane.PROFILE / "operations" / key / "owner-evidence"
    return [p for p in sorted(folder.glob("*.txt"), key=lambda f: f.stat().st_mtime_ns)
            if re.fullmatch(r"[0-9a-f]{64}", p.stem) and not p.is_symlink()]
