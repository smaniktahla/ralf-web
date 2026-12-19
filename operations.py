"""Ralf-owned ATQ records isolated from repository workers and other agents."""
import fcntl
import hashlib
import re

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


def save_report(lane, task_id, answer):
    task = lane.api("/" + task_id)
    if task.get("type") != KIND or task["context"].get("source") != "ralf-web":
        raise ValueError("Unexpected task")
    result = dict(task.get("result") or {})
    result["latest_report"] = answer
    lane.api("/" + task_id, "PATCH", {"actor": "ralf", "result": result})
