"""A named goal for a host's authoring workers.

A goal's items, `goals/NAME-items.md` in the roadmap repository, are a target list that each worker
reads from its own round's roadmap checkout (TauCetiWorker docs/target-lists.md). Fleet stores only
the name and never opens that file.
"""

import re

from .store import FleetError, config_dir, host_config, locked, update_host
from .targets import holders, require_support

# The worker's rule for a name that can stand in `goals/NAME-items.md`.
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
KEYS = ("goal",)
FEATURE = "goal"


def support(*, clearing=False):
    return require_support(clearing=clearing, keys=KEYS, feature=FEATURE)


def status(config, workers):
    """The controller's report block: the goal and the rounds holding one of its items."""
    if not config.get("goal"):
        return None
    return dict(name=config["goal"], only=bool(config.get("goal_only")), rounds=holders(workers))


def describe(config, workers):
    notes = []
    if config.get("goal") and (config.get("roadmap_focus") or {}).get("percent"):
        notes.append(f"Roadmap focus ({config['roadmap_focus']['percent']}%) is not applied: workers under a goal take no focus")
    return dict(goal=status(config, workers), notes=notes)


def configure(payload, workers):
    with locked(config_dir() / "worker-policy.lock"):
        return _configure(payload, workers)


def _configure(payload, workers):
    config = host_config()
    before = (config.get("goal"), bool(config.get("goal_only")))
    name, only = payload.get("name"), payload.get("only")
    if only is not None and type(only) is not bool:
        raise FleetError("only must be true or false")
    if payload.get("clear"):
        if name is not None or only is not None:
            raise FleetError("Give --clear alone")
        if before[0]:
            support(clearing=True)
        config = update_host(goal=None, goal_only=None)
    elif name is not None or only is not None:
        name = config.get("goal") if name is None else name
        if not name:
            raise FleetError("This host has no goal; name one with goal HOST NAME")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise FleetError("A goal name is letters, digits, '_' and '-', starting with a letter or digit")
        if config.get("roadmap_targets"):
            raise FleetError("This host's workers follow a target list; remove it first with targets HOST --clear")
        support()
        only = bool(config.get("goal_only")) if only is None else only
        config = update_host(goal=name, goal_only=only)
    result = describe(config, workers)
    if (config.get("goal"), bool(config.get("goal_only"))) != before and config["workers_enabled"]:
        result["notes"].append("Worker definitions follow on the controller's next pass; the worker manager restarts a worker whose definition changes")
    return result


def summary_lines(report):
    lines = [f"Goal: {report['name']}" + (", only its items" if report["only"] else "")]
    if report["rounds"]:
        lines.append("  Rounds in progress: " + ", ".join(f"{r['worker']} {r['item']}" for r in report["rounds"]))
    return lines


def display(value):
    if not value["goal"]:
        print("Goal: none")
    else:
        for line in summary_lines(value["goal"]):
            print(line)
        print("  Items are read by each round from its roadmap checkout; Fleet shows no counts")
    for note in value["notes"]:
        print("Note: " + note)
