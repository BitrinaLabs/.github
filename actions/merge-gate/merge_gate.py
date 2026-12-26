"""FIFO squash queue and verified-tree consumer. Python 3.12+, standard library."""

import argparse
import base64
import io
import json
import os
import re
import stat
import time
import tomllib
import zipfile
import zlib
from collections import namedtuple
from datetime import UTC, datetime, timedelta
from http.client import HTTPException
from pathlib import Path
from subprocess import DEVNULL, CalledProcessError, check_output
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

REPO = os.getenv("GITHUB_REPOSITORY")
Run = namedtuple("Run", "id attempt sha conclusion")
LIMIT = 64 * 1024
ERRORS = (OSError, ValueError, TypeError, KeyError, HTTPException, CalledProcessError)
ARCHIVE_ERRORS = (zipfile.BadZipFile, zlib.error, RuntimeError, EOFError)
DEFAULTS = {
    "schema_version": 1,
    "ready_label": "ready-to-merge",
    "revert_label": "revert-fix",
    "main_red_label": "main-red",
    "green_branch": "green",
    "pr_workflow": ".github/workflows/pr.yml",
    "main_workflow": ".github/workflows/main.yml",
    "required_jobs": [],
    "high_risk_globs": [],
    "low_risk_allowlist_globs": [],
    "separate_from_ci_paths": [],
    "max_low_risk_files": 300,
    "proof_schema": "",
    "proof_artifact_name": "verified-tree-proof",
    "proof_job": "required",
    "proof_bypass_exclude_globs": [".github/**"],
    "main_proof_invalidate_paths": [],
}


def config(raw):
    data = tomllib.loads(raw.decode())
    if data.keys() - DEFAULTS.keys() or data.get("schema_version") != 1:
        raise SystemExit("Unknown configuration key or schema version")
    for key, value in data.items():
        if type(value) is not type(DEFAULTS[key]):
            raise SystemExit(f"Wrong type for {key}")
        for item in value if isinstance(value, list) else [value]:
            if type(value) is not int and (
                not isinstance(item, str) or not item.strip()
            ):
                raise SystemExit(f"Expected nonempty strings in {key}")
    cfg = SimpleNamespace(**(DEFAULTS | data))
    for name in cfg.separate_from_ci_paths:
        if name in (".", "..", ".github") or re.search(r"[/\\*?\[\]]", name):
            raise SystemExit("Use top-level names in separate_from_ci_paths")
    if not cfg.proof_schema or not cfg.required_jobs or cfg.max_low_risk_files < 0:
        raise SystemExit("Invalid proof_schema, required_jobs or max_low_risk_files")
    modes = data.keys() & {"high_risk_globs", "low_risk_allowlist_globs"}
    if len(modes) != 1 or not (cfg.high_risk_globs or cfg.low_risk_allowlist_globs):
        raise SystemExit("Choose exactly one nonempty risk policy")
    return cfg


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


http = build_opener(NoRedirect())


def request(path, method="GET", body=None):
    req = Request(f"https://api.github.com/repos/{REPO}/{path}", method=method)
    req.add_unredirected_header("Authorization", "Bearer " + os.environ["GH_TOKEN"])
    if body is not None:
        req.add_header("Content-Type", "application/json")
        req.data = json.dumps(body).encode()
    return http.open(req, timeout=30)


def api(path, *args):
    with request(path, *args) as response:
        return json.load(response) if response.status != 204 else None


def pages(path, key=None, **params):
    for page in range(1, 101):
        query = urlencode(dict(params, per_page=100, page=page))
        data = api(f"{path}?{query}")
        items = data[key] if key else data
        yield from items
        if len(items) < 100:
            if key and data["total_count"] != 100 * (page - 1) + len(items):
                raise ValueError("Incomplete result")
            return
    raise ValueError("Too many results")


def tip(branch):
    return api("git/ref/heads/" + quote(branch))["object"]["sha"]


def latest(workflow, sha, events, pr=None):
    path = f"actions/workflows/{quote(Path(workflow).name)}/runs"
    branch = pr["head"]["ref"] if pr else "main"
    merged = pr and pr["merged_at"]

    def other_pr(run):
        match run["pull_requests"]:
            case [{"number": number}] if type(number) is int and number > 0:
                return number != pr["number"]
        return False

    candidates = (
        r
        for r in pages(path, "workflow_runs", head_sha=sha)
        if r["event"] in events
        and r["path"] == workflow
        and r["head_sha"] == sha
        and r["head_repository"]["full_name"] == REPO
        and r["repository"]["full_name"] == REPO
        and (r["head_branch"] == branch or (merged and not r["head_branch"]))
        and (not merged or r["conclusion"] != "skipped")
        and (not pr or not other_pr(r))
    )
    return max(candidates, key=lambda r: r["id"], default=None)


def completed_run(cfg, pr):
    sha = pr["head"]["sha"]
    run = latest(cfg.pr_workflow, sha, {"pull_request"}, pr)
    if not run or run["status"] != "completed" or run["conclusion"] == "skipped":
        return None
    if links := run["pull_requests"]:
        if len(links) != 1 or links[0]["number"] != pr["number"]:
            return None
        if links[0]["head"]["sha"] != sha or links[0]["base"]["ref"] != "main":
            return None
    elif not pr["merged_at"]:
        return None
    return Run(run["id"], run["run_attempt"], sha, run["conclusion"])


def checks(cfg, run):
    if run.conclusion != "success":
        return False
    jobs = list(pages(f"actions/runs/{run.id}/attempts/{run.attempt}/jobs", "jobs"))
    for name in set(cfg.required_jobs) | {cfg.proof_job}:
        matches = [j for j in jobs if j["name"] == name]
        if len(matches) != 1:
            return False
        job = matches[0]
        identity = job["run_id"], job["run_attempt"], job["head_sha"]
        if identity != (run.id, run.attempt, run.sha):
            return None
        if job["status"] != "completed" or job["conclusion"] != "success":
            return False
    return True


def download(artifact):
    if artifact["expired"] or not 0 < artifact["size_in_bytes"] <= LIMIT:
        return
    age = datetime.now(UTC) - datetime.fromisoformat(artifact["created_at"])
    if not timedelta() <= age <= timedelta(hours=6):
        return
    try:
        response = request(f"actions/artifacts/{artifact['id']}/zip")
    except HTTPError as exc:
        url = exc.headers.get("Location", "")
        if exc.code != 302 or not url.startswith("https://"):
            return
        response = http.open(url, timeout=30)
    with response:
        blob = response.read(LIMIT + 1)
    if len(blob) > LIMIT:
        return
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        (entry,) = archive.infolist()
        if entry.orig_filename != "verified-tree.json" or entry.file_size > LIMIT:
            return
        if stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG):
            return
        return json.loads(archive.read(entry))


def proof(cfg, pr, run, base, tree, github):
    rid = run.id
    name = cfg.proof_artifact_name
    (artifact,) = pages(f"actions/runs/{rid}/artifacts", "artifacts", name=name)
    if artifact["name"] != name or artifact["workflow_run"]["id"] != rid:
        return
    if artifact["workflow_run"]["head_sha"] != pr["head"]["sha"]:
        return
    data = download(artifact)
    if not isinstance(data, dict):
        return
    expected = {
        "schema": cfg.proof_schema,
        "repo": REPO,
        "pr": pr["number"],
        "head_sha": pr["head"]["sha"],
        "run_id": rid,
        "run_attempt": run.attempt,
        "base_sha": base,
        "head_tree": tree,
        "github_tree": github,
    }
    if any(type(data[k]) is not type(v) or data[k] != v for k, v in expected.items()):
        return
    steps = data.get("proved_steps", [])
    if isinstance(steps, list) and all(
        re.fullmatch(r"[A-Za-z0-9._:+/-]+", s) for s in steps
    ):
        return ",".join(steps)


def same_repo(pr):
    return (
        pr["base"]["ref"] == "main"
        and pr["base"]["repo"]["full_name"] == REPO
        and (pr["head"]["repo"] or {}).get("full_name") == REPO
    )


def git(*args):
    return check_output(["git", *args], stderr=DEVNULL).decode().strip()


def main_proof(cfg, path):
    if (
        os.getenv("GITHUB_EVENT_NAME") != "push"
        or os.getenv("GITHUB_REF") != "refs/heads/main"
    ):
        return
    head = git("rev-parse", "HEAD")
    if head != os.environ["GITHUB_SHA"]:
        return
    base = git("rev-parse", "HEAD^1")
    if base != tip(cfg.green_branch):
        return
    invalidate = [".github", path, *cfg.main_proof_invalidate_paths]
    git("diff", "--quiet", base, head, "--", *invalidate)
    (pr,) = pages(f"commits/{head}/pulls")
    if not same_repo(pr) or not pr["merged_at"] or pr["merge_commit_sha"] != head:
        return
    run = completed_run(cfg, pr)
    if run and checks(cfg, run):
        tree = git("rev-parse", "HEAD^{tree}")
        github = git("rev-parse", "HEAD:.github")
        steps = proof(cfg, pr, run, base, tree, github)
        if steps is not None and run == completed_run(cfg, pr):
            return steps


def root(sha):
    tree = api(f"git/trees/{sha}")
    if tree["truncated"]:
        raise ValueError("Incomplete tree")
    return {t["path"]: (t["mode"], t["sha"]) for t in tree["tree"]}


def bypass(cfg, pr, run, main):
    merge = api(f"git/commits/{pr['merge_commit_sha']}")
    if [p["sha"] for p in merge["parents"]] != [main, pr["head"]["sha"]]:
        return
    mode, github = root(main)[".github"]
    if mode != "040000":
        return
    return proof(cfg, pr, run, main, merge["tree"]["sha"], github)


def optional_proof(check, *args):
    try:
        return check(*args)
    except ERRORS + ARCHIVE_ERRORS as exc:
        print(f"Proof unavailable ({type(exc).__name__})")
        return None


def matches(path, patterns):
    for pattern in patterns:
        regex = re.escape(pattern).replace(r"\*\*/", "(?:.*/)?").replace(r"\*\*", ".*")
        if re.fullmatch(
            regex.replace(r"\*", "[^/]*").replace(r"\?", "[^/]"), path, re.DOTALL
        ):
            return True
    return False


def admission(cfg, path, pr, run, main):
    head = pr["head"]["sha"]
    comparison = api(f"compare/{main}...{head}?per_page=1")
    behind = comparison["behind_by"] != 0
    if protected := cfg.separate_from_ci_paths:
        base, proposed = root(comparison["merge_base_commit"]["sha"]), root(head)
        if any(base.get(p) != proposed.get(p) for p in protected):
            mixed = not behind and base.get(".github") != proposed.get(".github")
            return behind, "Submit .github changes separately." if mixed else None
    if not behind:
        return False, None
    files = list(pages(f"pulls/{pr['number']}/files"))
    if len(files) != pr["changed_files"]:
        return True, None
    paths = {f[k] for f in files for k in ("filename", "previous_filename") if k in f}
    if path in paths or any(p.startswith(".github/") for p in paths):
        return True, None
    policy = cfg.high_risk_globs or cfg.low_risk_allowlist_globs
    risky = any(matches(p, policy) == bool(cfg.high_risk_globs) for p in paths)
    if not risky and len(files) <= cfg.max_low_risk_files:
        return False, None
    if any(matches(p, cfg.proof_bypass_exclude_globs) for p in paths):
        return True, None
    return optional_proof(bypass, cfg, pr, run, main) is None, None


def labeled(pr, label):
    return any(item["name"] == label for item in pr["labels"])


def pulls():
    return pages("pulls", state="open", base="main")


def eligible(pr, cfg):
    return (
        same_repo(pr)
        and pr["state"] == "open"
        and not pr["draft"]
        and labeled(pr, cfg.ready_label)
    )


def queue(cfg):
    for pr in pulls():
        if eligible(pr, cfg):
            n = pr["number"]
            times = (
                e["created_at"]
                for e in pages(f"issues/{n}/events")
                if e["event"] == "labeled" and e["label"]["name"] == cfg.ready_label
            )
            yield max(times, default=pr["created_at"]), n


def held(cfg, main):
    issues = pages("issues", labels=cfg.main_red_label, state="open")
    if any("pull_request" not in issue for issue in issues):
        return True
    try:
        if tip(cfg.green_branch) != main:
            return True
    except HTTPError as exc:
        if exc.code != 404:
            raise
        return True
    run = latest(cfg.main_workflow, main, {"push", "workflow_dispatch"})
    return run and run["conclusion"] != "success"


def remove(n, cfg, reason):
    api(f"issues/{n}/labels/{quote(cfg.ready_label, safe='')}", "DELETE")
    api(f"issues/{n}/comments", "POST", {"body": "Removed from queue. " + reason})
    return reason


def candidate(cfg, path, n):
    pr = api(f"pulls/{n}")
    if not eligible(pr, cfg):
        return "No longer eligible"
    main, head = tip("main"), pr["head"]["sha"]
    if main != git("rev-parse", "HEAD"):
        return "Configuration checkout outdated"
    if held(cfg, main) and not labeled(pr, cfg.revert_label):
        return "Main on hold"
    run = None if pr["mergeable"] is False else completed_run(cfg, pr)
    passed = run and checks(cfg, run)
    update, rejection = admission(cfg, path, pr, run, main) if passed else (False, None)
    for attempt in range(3):
        current = api(f"pulls/{n}")
        if not eligible(current, cfg) or current["head"]["sha"] != head:
            return "Candidate changed"
        if tip("main") != main:
            return "Base changed"
        if not labeled(current, cfg.revert_label) and held(cfg, main):
            return "Main on hold"
        if run and run != completed_run(cfg, current):
            return "Checks changed"
        if current["mergeable"] is False:
            return remove(n, cfg, "Resolve merge conflicts.")
        if passed is None:
            return "Waiting for checks"
        if not passed:
            return remove(n, cfg, "Required checks failed.")
        if rejection:
            return remove(n, cfg, rejection)
        if attempt == 2:
            return remove(n, cfg, "Squash merge blocked.")
        try:
            if update:
                api(f"pulls/{n}/update-branch", "PUT", {"expected_head_sha": head})
                return "Updating branch"
            result = api(
                f"pulls/{n}/merge", "PUT", {"sha": head, "merge_method": "squash"}
            )
            if result["merged"]:
                return "Merged"
        except HTTPError as exc:
            if exc.code == 409:
                return "Head changed"
            if update or exc.code != 405:
                raise
        if not attempt:
            time.sleep(2)


def emit(message, key="GITHUB_OUTPUT"):
    with open(os.environ[key], "a") as out:
        print(message, file=out)


def drain(cfg, path):
    emit("### Merge queue", "GITHUB_STEP_SUMMARY")
    for _, n in sorted(queue(cfg)):
        result = candidate(cfg, path, n)
        emit(f"- #{n} — {result}", "GITHUB_STEP_SUMMARY")
        if result == "Merged":
            break


def precheck(path):
    if os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch":
        return True
    open_prs = list(pulls())
    if not open_prs:
        return False
    file = api(f"contents/{quote(path)}?ref=main")
    cfg = config(base64.b64decode(file["content"]))
    return any(eligible(pr, cfg) for pr in open_prs)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument(
        "mode", choices=("precheck", "drain", "check-main-proof", "validate-config")
    )
    args = parser.parse_args()
    path = args.config
    file = Path(path)
    if file.is_absolute() or ".." in file.parts or not re.fullmatch(r"[\w./-]+", path):
        raise SystemExit("Expected a repository-relative config path")
    if args.mode == "precheck":
        return emit(f"ready={str(precheck(path)).lower()}")
    if not file.resolve().is_relative_to(Path.cwd()):
        raise SystemExit("Config outside checkout")
    cfg = config(file.read_bytes())
    if args.mode == "drain":
        drain(cfg, path)
    elif args.mode == "check-main-proof":
        steps = optional_proof(main_proof, cfg, path)
        emit(f"proved={str(steps is not None).lower()}\nproved_steps={steps or ''}")


if __name__ == "__main__":
    try:
        main()
    except ERRORS as e:
        reason = f"HTTP {e.code}" if isinstance(e, HTTPError) else type(e).__name__
        raise SystemExit(f"Merge gate failed ({reason})") from None
