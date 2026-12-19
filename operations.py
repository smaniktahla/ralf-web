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
