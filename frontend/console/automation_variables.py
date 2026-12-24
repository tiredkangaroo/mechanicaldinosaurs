"""The types of the variables that automations can read, for the automation builder.

Conditions and {{ templates }} read dotted paths from the context the automation engine
builds. Keep this in step with newContext (automation-engine/context.go), the Map methods
in automation-engine/state.go, Info.Map (server/server.go) and the events made in
automation-engine/watch.go and automation.go.

A field is a dict:
  type      "text", "number", "boolean", "any" (free-form JSON), the name of one of TYPES,
            or "map:<type>" (names chosen by the user -> that type)
  doc       what it is, in a few words
  values    the only values it takes, as [value, label] pairs
  suggest   "deployments", "namespaces" or "machines": known names to offer as values
  unit      shown after a number
  nullable  it can be empty (a condition on it then fails with "has no value")
  events    it is only there for these trigger.event values
  note      something else to know before using it
"""

from .automation_schema import DEPLOYMENT_METRICS, DEPLOYMENT_STATUSES, MACHINE_METRICS, TRIGGER_EVENTS, TRIGGERS, VM_STATUSES


def _field(type_, doc, *, values=None, **extra):
    if values is not None:
        extra["values"] = [list(v) if isinstance(v, (tuple, list)) else [v, str(v)] for v in values]
    return {"type": type_, "doc": doc, **extra}


def _text(doc, **extra):
    return _field("text", doc, **extra)


def _number(doc, unit="", **extra):
    return _field("number", doc, **({"unit": unit} if unit else {}), **extra)


def _boolean(doc, **extra):
    return _field("boolean", doc, **extra)


DEPLOYMENT = {
    "deployment": _text("Its name", suggest="deployments"),
    "namespace": _text("Its namespace", suggest="namespaces"),
    "status": _text("Its status", values=DEPLOYMENT_STATUSES),
    "image": _text("Image of its first container"),
    "ready_replicas": _number("Pods that are ready"),
    "desired_replicas": _number("Pods it should have"),
    "current_replicas": _number("Pods it has, ready or not"),
    "unavailable_replicas": _number("Pods it should have that are not ready"),
    "health_check": _text("Result of its HTTP health check; empty when it has none", values=["healthy", "failing"], nullable=True),
    "rollout": _text("State of the latest rollout", values=["progressing", "complete", "failed"]),
    "restarts": _number("Container restarts, over all its pods"),
    "crash_looping": _boolean("Whether a pod is crash-looping"),
    "last_termination_reason": _text("Why a container last exited, such as OOMKilled or Error"),
    "cpu_percent_of_limit": _number("CPU use, of its limit", "%", nullable=True),
    "cpu_percent_of_request": _number("CPU use, of its request", "%", nullable=True),
    "cpu_millicores": _number("CPU use", "millicores", nullable=True),
    "memory_percent_of_limit": _number("Memory use, of its limit", "%", nullable=True),
    "memory_percent_of_request": _number("Memory use, of its request", "%", nullable=True),
    "memory_mib": _number("Memory use", "MiB", nullable=True),
}

# What a machine's daemon reports: missing while the machine is offline.
MACHINE_INFO = {
    "cpu_usage": _number("CPU use", "%"),
    "cpu_temp": _number("CPU temperature", "°C"),
    "memory_percent": _number("Memory use", "%"),
    "storage_percent": _number("Disk use", "%"),
    "hostname": _text("Its hostname"),
    "uptime": _number("Time since it booted", "seconds"),
    "os": _text("Operating system"),
    "os_release": _text("Operating system release"),
    "version": _text("Commit its daemon was built from"),
    "cpu": _text("CPU model"),
    "arch": _text("CPU architecture"),
    "cpu_num": _number("CPU cores"),
    "memory": _number("Total memory", "bytes"),
    "memory_used": _number("Used memory", "bytes"),
    "storage_capacity": _number("Disk size", "bytes"),
    "storage_used": _number("Used disk space", "bytes"),
    "has_battery": _boolean("Whether it has a battery"),
    "battery": _text("Battery model"),
}
MACHINE = {
    "machine": _text("Its name", suggest="machines"),
    "online": _boolean("Whether its daemon answers"),
    **MACHINE_INFO,
}

VM = {
    "machine": _text("The machine it is on", suggest="machines"),
    "vm": _text("Its name"),
    "status": _text("Its status", values=VM_STATUSES),
    "memory_used_mib": _number("Memory it uses", "MiB"),
    "disk_used_gib": _number("Disk space it uses", "GiB"),
}

WEEKDAYS = list(enumerate(["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"], 1))

TYPES = {
    "Deployment": DEPLOYMENT,
    "Machine": {
        "machine": MACHINE["machine"],
        "online": MACHINE["online"],
        **{name: {**field, "note": "missing while the machine is offline"} for name, field in MACHINE_INFO.items()},
    },
    "VM": VM,
    "Automation": {"name": _text("Its name"), "id": _text("Its ID")},
    "Time": {
        "iso": _text("Date and time, such as 2026-01-31T09:30:00Z (UTC)"),
        "hour": _number("Hour, 0 to 23 (UTC)"),
        "minute": _number("Minute, 0 to 59"),
        "weekday": _number("Day of the week (UTC)", values=WEEKDAYS),
        "unix": _number("Unix time", "seconds"),
    },
}

ROOTS = {
    "event": _field("Event", "What fired the trigger"),
    "deployments": _field("map:map:Deployment", "Any deployment right now, by namespace and name"),
    "machines": _field("map:Machine", "Any machine right now, by name"),
    "vms": _field("map:map:VM", "Any VM right now, by machine and name"),
    "automation": _field("Automation", "This automation"),
    "time": _field("Time", "When it runs"),
}


def _what_happened(trigger, labels):
    return _text("What happened", values=[(e, labels.get(e, e)) for e in TRIGGER_EVENTS[trigger] if e])


def _threshold(metrics):
    return {
        "metric": _text("The metric that crossed the threshold", values=list(metrics.items())),
        "value": _number("The metric's value"),
        "threshold": _number("The trigger's threshold"),
    }


def _changed(statuses):
    return {"from": _text("Status before", values=statuses), "to": _text("Status now", values=statuses)}


# trigger type -> the fields of its event. Fields that say more about the change come first.
EVENTS = {
    "schedule.once": {"time": _number("The scheduled time, as Unix time", "seconds")},
    "schedule.interval": {
        "count": _number("Runs since it was turned on"),
        "interval": _number("Time between runs", "seconds"),
    },
    "schedule.cron": {
        "time": _number("The scheduled time, as Unix time", "seconds"),
        "cron": _text("The cron expression"),
    },
    "deployment.status": {**_changed(DEPLOYMENT_STATUSES), **DEPLOYMENT},
    "deployment.metric": {**_threshold(DEPLOYMENT_METRICS), **DEPLOYMENT},
    "deployment.health": dict(DEPLOYMENT),
    "deployment.pods": {
        "event": _what_happened("deployment.pods", {"restarted": "restarted", "oom_killed": "OOM-killed", "crash_loop": "crash-looping"}),
        "reason": _text("Why, such as OOMKilled, Error or CrashLoopBackOff"),
        "new_restarts": _number("Restarts since the last check", events=["restarted"]),
        **DEPLOYMENT,
    },
    "deployment.rollout": {
        "event": _what_happened("deployment.rollout", {}),
        "previous_image": _text("The image before the change", events=["started"]),
        **DEPLOYMENT,
    },
    "deployment.lifecycle": {"event": _what_happened("deployment.lifecycle", {}), **DEPLOYMENT},
    "machine.connectivity": {
        "machine": MACHINE["machine"],
        "online": MACHINE["online"],
        "error": _text("Why its daemon can't be reached", events=["offline"]),
        **{name: {**field, "events": ["online"]} for name, field in MACHINE_INFO.items()},
    },
    "machine.metric": {**_threshold(MACHINE_METRICS), **MACHINE},
    "machine.rebooted": {"previous_uptime": _number("Uptime before the reboot", "seconds"), **MACHINE},
    "vm.status": {**_changed(VM_STATUSES), **VM},
    "webhook": {"payload": _field("any", "The body sent to the webhook URL (JSON or text)")},
    "manual": {},
    "automation.finished": {
        "automation_name": _text("The other automation's name"),
        "automation_id": _text("The other automation's ID"),
        "outcome": _text("How it finished", values=["succeeded", "failed"]),
        "run_id": _text("ID of the run"),
    },
}


def _with_kind(trigger, fields):
    return {**fields, "kind": _text("The trigger's type", values=[trigger])}


def variable_schema():
    return {
        "roots": ROOTS,
        "types": TYPES,
        "events": {trigger: _with_kind(trigger, EVENTS[trigger]) for trigger in TRIGGERS},
    }
