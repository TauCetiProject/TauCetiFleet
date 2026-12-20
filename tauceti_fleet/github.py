"""Small bounded GitHub client. Privileged runner credentials stay on the host."""

import http.client
import json
import re
import urllib.error
import urllib.request
from pathlib import Path

from .store import FleetError


def request(path, *, token_file=None, method="GET", data=None):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "TauCetiFleet/0.1",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token_file:
        token = Path(token_file).read_text().strip()
        if not token or any(c.isspace() for c in token):
            raise FleetError("GitHub credential file must contain one token")
        headers["Authorization"] = "Bearer " + token
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(
        "https://api.github.com/" + path.lstrip("/"), data=body, headers=headers, method=method
    )
    try:
        # The CLI may run under a standalone Python whose default CA bundle path is absent on
        # NixOS; the status client's context falls back to the distribution's bundle.
        from .ci_overview import status_ssl_context

        with urllib.request.urlopen(req, timeout=20, context=status_ssl_context()) as response:
            if response.status == 204:
                return None
            raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise FleetError("GitHub response exceeds the observation limit")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        error = FleetError(
            f"GitHub {method} returned HTTP {exc.code}; check the selected account's repository/runner permissions"
        )
        error.status = exc.code
        raise error from None
    except (OSError, ValueError, http.client.HTTPException):
        raise FleetError("GitHub request unavailable; check network access and retry") from None


def runners(config):
    if config.get("ci_broker_url"):
        from .broker import request as broker_request

        return broker_request(config, "/v1/runners")["runners"]
    found = []
    total = None
    for page in range(1, 21):
        data = request(
            f"orgs/TauCetiProject/actions/runners?per_page=100&page={page}",
            token_file=config.get("ci_token_file") or config.get("github_token_file"),
        )
        batch = data["runners"]
        if (not isinstance(batch, list) or type(data.get("total_count")) is not int
                or data["total_count"] < 0 or total is not None and total != data["total_count"]):
            break
        total = data["total_count"]
        found.extend(batch)
        if len(found) == total and len({r["id"] for r in found}) == total:
            return found
        if not batch or len(found) >= total:
            break
    raise FleetError("GitHub runner inventory was incomplete; CI capacity remains unavailable")


def runner_policy(config):
    if config.get("ci_broker_url"):
        from .broker import request as broker_request

        policy = broker_request(config, "/v1/policy")
        group = policy["runner_group_id"]
        if group != config.get("runner_group_id"):
            raise FleetError("CI broker returned a different runner group")
        if config.get("ci_slot_runner_group_id") is not None:
            # A special slot (for_slot): its kind must map to the configured group.
            from .capacity import broker_slot_group

            return broker_slot_group(config.get("ci_slot", 0), dict(kind=config["ci_kinds"][0],
                                     runner_group_id=config["ci_slot_runner_group_id"]), policy)
        return group
    group = config.get("ci_slot_runner_group_id", config.get("runner_group_id"))
    if not isinstance(group, int) or group <= 0:
        raise FleetError(
            "Set runner_group_id to a GitHub runner group restricted to trusted main-defined fleet workflows"
        )
    data = request(
        f"orgs/TauCetiProject/actions/runner-groups/{group}",
        token_file=config.get("ci_token_file") or config.get("github_token_file"),
    )
    if kinds := config.get("ci_kinds"):
        if kinds in (["roadmap"], ["control"], ["queue-control"], ["pr-status"], ["docs"], ["nightly"]):
            return protected_policy(config, data)
    required = "TauCetiProject/TauCeti/.github/workflows/pr-build.yml@refs/heads/main"
    allowed = {required, "TauCetiProject/TauCeti/.github/workflows/nightly-verify.yml@refs/heads/main",
               "TauCetiProject/TauCeti/.github/workflows/pick-runner.yml@refs/heads/main",
               "TauCetiProject/TauCeti/.github/workflows/full-lint-label.yml@refs/heads/main",
               "TauCetiProject/TauCeti/.github/workflows/api-docs.yml@refs/heads/main"}
    selected = set(data.get("selected_workflows", []))
    if (
        data.get("name") != "TauCetiFleet"
        or not data.get("restricted_to_workflows")
        or required not in selected
        or not trusted_entries(selected - allowed, ("pr-build.yml", "api-docs.yml", "nightly-verify.yml"))
    ):
        raise FleetError("Runner group must allow only trusted main project workflows and the shared harness at main")
    return group


HARNESS = "TauCetiProject/TauCetiTools"


def trusted_entries(entries, workflows):
    """Every entry names one of `workflows` in the shared harness at TauCetiTools main."""
    return set(entries) <= {f"{HARNESS}/.github/workflows/{name}@refs/heads/main" for name in workflows}


def protected_policy(config, data):
    """Isolate disposable protected VMs from TauCeti without per-pin policy edits."""
    kind = config["ci_kinds"][0]
    if kind in ("infra", "docs", "nightly"):
        raise FleetError(kind.capitalize() + " runners register only through the CI broker")
    expected = {"roadmap": "TauCetiRoadmap", "control": "TauCetiControl", "queue-control": "TauCetiQueueControl", "pr-status": "TauCetiPRStatus"}[kind]
    if data.get("name") != expected or data.get("visibility") != "selected":
        raise FleetError("Protected runners require a selected-repository " + expected + " group")
    repository = "TauCetiProject/TauCeti" if kind in ("queue-control", "pr-status") else "TauCetiProject/TauCetiRoadmap"
    if kind == "queue-control":
        allowed = {repository + "/.github/workflows/" + name + "@refs/heads/main"
                   for name in ("pr-build.yml", "pick-runner.yml", "publish-lake-cache.yml")}
        required = allowed
        selected = set(data.get("selected_workflows", []))
        if (not data.get("restricted_to_workflows") or not required <= selected
                or not trusted_entries(selected - allowed, ("pr-build.yml", "publish-lake-cache.yml"))):
            raise FleetError("Queue control runners require trusted main workflows and only the shared harness at main")
    if kind == "pr-status":
        required = {repository + "/.github/workflows/" + name + "@refs/heads/main"
                    for name in ("pr-status.yml", "pr-labels.yml")}
        if not data.get("restricted_to_workflows") or set(data.get("selected_workflows", [])) != required:
            raise FleetError("PR status runners require exactly the trusted main reconciliation workflows")
    repositories = request(f"orgs/TauCetiProject/actions/runner-groups/{config['ci_slot_runner_group_id']}/repositories",
                           token_file=config.get("ci_token_file") or config.get("github_token_file"))
    if (repositories.get("total_count") != 1
            or [r.get("full_name") for r in repositories.get("repositories", [])] != [repository]):
        raise FleetError("Protected runner group must allow only " + repository)
    return config["ci_slot_runner_group_id"]


def jit_config(config, name):
    if config.get("ci_broker_url"):
        from .broker import request as broker_request
        from .capacity import kinds

        if config.get("ci_slot_runner_group_id") is not None:
            # Refuse a special slot whose kind or group differs from the broker's.
            # /v1/groups needs no group 3 check, so group 3 drift cannot stop it.
            from .capacity import broker_slot_group

            broker_slot_group(config.get("ci_slot", 0), dict(kind=config["ci_kinds"][0],
                              runner_group_id=config["ci_slot_runner_group_id"]), broker_request(config, "/v1/groups"))
        data = dict(name=name, slot=config.get("ci_slot", 0), kinds=kinds(config))
        if config.get("ci_priority_only"):
            data["priority_only"] = True
        value = broker_request(config, "/v1/runners", method="POST", data=data)
        return value["runner_id"], value["encoded_jit_config"]
    group = runner_policy(config)
    data = request(
        "orgs/TauCetiProject/actions/runners/generate-jitconfig",
        method="POST",
        token_file=config.get("ci_token_file") or config.get("github_token_file"),
        data=dict(
            name=name,
            runner_group_id=group,
            labels=runner_labels(config, name),
            work_folder="_work",
        ),
    )
    return data["runner"]["id"], data["encoded_jit_config"]


def runner_labels(config, name):
    from .capacity import kinds

    labels = ["self-hosted", "linux", "x64", "fleet-" + config["machine_id"],
              "fleet-instance-" + name.rsplit("-", 1)[-1]]
    allowed = kinds(config)
    # The broker's labels: every PR runner also offers the priority class, a priority-only
    # runner nothing else (ci_pool.PRIORITY_CLASS).
    if config.get("ci_priority_only"):
        return labels + ["tauceti-fleet-pr-priority"]
    # Legacy staging workflows match this label. PR-only runners never carry it.
    if "staging" in allowed:
        labels.append("tauceti-fleet")
    return labels + ["tauceti-fleet-" + kind for kind in allowed] + (["tauceti-fleet-pr-priority"] if "pr" in allowed else [])


def capacity_policy(config):
    if config.get("ci_broker_url"):
        from .broker import request as broker_request

        return broker_request(config, "/v1/policy")
    from .capacity import kinds

    return dict(runner_group_id=runner_policy(config), kinds=kinds(config))


def retire_runner(config, runner_id):
    if config.get("ci_broker_url"):
        from .broker import request as broker_request

        return broker_request(config, f"/v1/runners/{int(runner_id)}", method="DELETE")
    return request(f"orgs/TauCetiProject/actions/runners/{int(runner_id)}", method="DELETE",
                   token_file=config.get("ci_token_file") or config.get("github_token_file"))


def ci_read(config, path):
    if config.get("ci_broker_url"):
        import re

        from .broker import request as broker_request

        prefix = "repos/TauCetiProject/TauCeti/"
        endpoint = path.split("?", 1)[0]
        if not endpoint.startswith(prefix) or not re.fullmatch(r"actions/runs/[1-9][0-9]*(?:/jobs)?|commits/[a-f0-9]{40}/statuses", endpoint[len(prefix):]):
            raise FleetError("Unsupported CI metadata endpoint")
        return broker_request(config, "/v1/github/" + endpoint[len(prefix):])
    return request(path, token_file=config.get("github_token_file"))
