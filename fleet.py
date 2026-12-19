"""Fixed diagnostic requests over AI2's existing SSH connections."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import pwd
import re
import subprocess

HOSTS = {
    "ai1": "ai1", "ai2": "ai2", "ubuntu-box": "ubuntu-box", "docker2": "docker2",
    "arr-stack": "arr-stack", "job-agent": "job-agent", "archive": "job-agent",
    "kiosk": "kiosk", "truenas": "truenas-salil", "haos": "haos", "vep1": "vep1",
    "vep2": "vep2", "hp-server": "hp-server", "n5105": "n5105",
}
CHECKS = {
    "health": ("hostname; uname -sr; uptime; df -h /",) * 2,
    "interfaces": ("ip -s link", "netstat -ibdn"),
    "routes": ("ip route show", "netstat -rn -f inet"),
    "traffic": ("ss -s", "pfctl -si"),
    "errors": ("nstat -az | grep -E 'Errors|Drops|Discards|Retrans'", "netstat -s -p tcp | grep -Ei 'drop|retrans|bad|timeout'"),
}


def scope(message):
    if re.search(r"(?i)\b(?:no ssh|offline only|without ssh|do not (?:connect|access|ssh))\b", message):
        return ()
    names = set(re.findall(r"[a-z0-9-]+", message.lower()))
    hosts = set(HOSTS).intersection(names)
    if "opnsense" in names and not hosts.intersection({"vep1", "vep2"}):
        hosts.add("vep2" if "secondary" in names else "vep1")
    if re.search(r"(?i)\b(?:entire fleet|all (?:homelab |home lab )?hosts)\b", message):
        hosts.update(HOSTS)
        hosts.discard("archive")
    return tuple(sorted(hosts))


def diagnose(host, check):
    if host not in HOSTS or check not in CHECKS:
        raise ValueError("Unknown host or check")
    command = CHECKS[check][host in ("vep1", "vep2")]
    try:
        result = subprocess.run(
            ["/usr/bin/ssh", "-nT", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
             "-oForwardAgent=no", "-oClearAllForwardings=yes", "-oConnectTimeout=5",
             "-oControlMaster=no", "-oControlPath=none", HOSTS[host], command],
            env={"HOME": pwd.getpwuid(os.getuid()).pw_dir, "PATH": os.defpath},
            stdin=subprocess.DEVNULL, capture_output=True, timeout=12)
    except (OSError, subprocess.TimeoutExpired):
        return json.dumps({"error": "SSH unavailable or timed out."})
    return json.dumps({"host": host, "check": check, "exit": result.returncode,
                       "output": result.stdout[:6000].decode(errors="replace"),
                       "error": result.stderr[:400].decode(errors="replace")})

def collect(message):
    hosts = scope(message)
    if not hosts:
        return ""
    checks = ["health"]
    if re.search(r"(?i)network|traffic|packets?|interfaces?|bandwidth|latency|opnsense", message):
        checks += ["traffic", "interfaces", "errors"]
    if re.search(r"(?i)routes?|routing", message):
        checks.append("routes")
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = [pool.submit(diagnose, h, c) for h in hosts for c in checks]
        return "\n".join(f.result() for f in results)


def register_monitor_timer(register):
    """Expose only the reversible user timer operation, never a service restart."""
    def restart(args, **kwargs):
        host = args.get("host")
        if host not in ("ai1", "ai2") or set(args) != {"host"}:
            return json.dumps({"error": "Expected ai1 or ai2 only."})
        command = """set -eu
unit=codex-health-monitor.timer
test "$(systemctl --user show "$unit" -p Triggers --value)" = codex-health-monitor.service
test "$(systemctl --user show codex-health-monitor.service -p RemainAfterExit --value)" = no
systemctl --user is-enabled --quiet "$unit"
service=codex-health-monitor.service
if [ "$(systemctl --user show "$service" -p SubState --value)" = exited ]; then
    test "$(systemctl --user show "$service" -p Type --value)" = oneshot
    test "$(systemctl --user show "$service" -p MainPID --value)" = 0
    test -z "$(systemctl --user show "$service" -p ExecStop -p ExecStopPost --value)"
    systemctl --user stop "$service"
fi
systemctl --user restart "$unit"
systemctl --user show "$unit" -p ActiveState -p SubState -p LastTriggerUSec -p NextElapseUSecRealtime -p NextElapseUSecMonotonic -p TimersCalendar
systemctl --user show "$service" -p SubState -p ExecMainStartTimestamp -p Result"""
        try:
            result = subprocess.run(
                ["/usr/bin/ssh", "-nT", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
                 "-oForwardAgent=no", "-oClearAllForwardings=yes", "-oConnectTimeout=5",
                 HOSTS[host], command], capture_output=True, text=True, timeout=30)
            response = {"host": host, "exit_code": result.returncode, "output": result.stdout}
            if result.returncode:
                response["error"] = result.stderr[:400] or "Monitor precondition failed"
            return json.dumps(response)
        except (OSError, subprocess.TimeoutExpired):
            return json.dumps({"error": "Timer state uncertain. Verify before retrying."})

    name = "ralf_refresh_monitor_timer"
    register(name=name, toolset="ralf_monitor", handler=restart, schema={
        "name": name, "description": "Clear stale exited health-monitor oneshot state and rearm the enabled user codex-health-monitor.timer. Does not restart the Codex daemon. Check service state and repeated timestamps separately.",
        "parameters": {"type": "object", "properties": {"host": {"type":"string","enum":["ai1","ai2"]}},
                       "required":["host"], "additionalProperties":False}})
