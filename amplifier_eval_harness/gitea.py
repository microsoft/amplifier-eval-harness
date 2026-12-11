"""Gitea session manager: list/create instance, generate token, mirror upstream, snapshot push.

The harness ALWAYS routes installs through Gitea — both upstream-only and
local-override repos go through the same proxy mechanism in DTU. This module
owns the Gitea side of that pipeline.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import subprocess
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from ._log import log

# ---------------------------------------------------------------------------
# Per-(instance, repo) lock directory — prevents concurrent harness processes
# from racing on ``git push --force`` to the same Gitea remote.
# ---------------------------------------------------------------------------

_LOCK_DIR = Path("/tmp/eval-harness-locks")


@dataclass
class GiteaSession:
    """A live Gitea instance + auth, used for the lifetime of one harness run."""

    instance_id: str
    port: int
    url: str
    token: str

    @property
    def admin_user(self) -> str:
        return "admin"


# ---------------------------------------------------------------------------
# Subprocess helpers
# ---------------------------------------------------------------------------


def _display_command(cmd: list[str], *, secrets: tuple[str, ...] = ()) -> tuple[list[str], bool]:
    """Return diagnostic-only argv and whether captured output may contain credentials."""
    known_secrets = set(secrets)
    masked: dict[int, str] = {}
    sensitive = any(secrets)
    for i, arg in enumerate(cmd):
        if arg == "--github-token":
            sensitive = True
            if i + 1 < len(cmd):
                known_secrets.add(cmd[i + 1])
                masked[i + 1] = "<redacted>"
        elif arg.startswith("--github-token="):
            sensitive = True
            known_secrets.add(arg.partition("=")[2])
            masked[i] = "--github-token=<redacted>"
    # Known token values may repeat elsewhere in argv or be shell-quoted in a
    # script. Replace longest matches in one pass over original strings: neither
    # overlapping secrets nor secrets such as "red" may reprocess placeholders.
    redactions = {value for s in known_secrets if s for value in (s, shlex.quote(s))}
    if redactions:
        pattern = re.compile("|".join(re.escape(s) for s in sorted(redactions, key=len, reverse=True)))
        display = [pattern.sub("<redacted>", arg) for arg in cmd]
    else:
        display = cmd.copy()
    for i, replacement in masked.items():
        display[i] = replacement
    return display, sensitive


def _check_returncode(
    result: subprocess.CompletedProcess, display_cmd: list[str], *, sensitive_output: bool
) -> None:
    if result.returncode == 0:
        return
    log(f"  command failed (rc={result.returncode})")
    if sensitive_output:
        # Children may echo credentials (including escaped/encoded forms or a
        # newly generated token). Withhold all output, not just known literals.
        log(
            "  captured output omitted for sensitive command "
            f"(stdout={len(result.stdout or '')} chars, stderr={len(result.stderr or '')} chars)"
        )
        stdout = stderr = None
    else:
        stdout, stderr = result.stdout, result.stderr
        if stdout and stdout.strip():
            log(f"  stdout: {stdout.strip()[:1000]}")
        if stderr and stderr.strip():
            log(f"  stderr: {stderr.strip()[:1000]}")
    # Do not call result.check_returncode(): it retains the raw argv/output in
    # str/repr and chained tracebacks. Construct only the safe diagnostic error.
    raise subprocess.CalledProcessError(result.returncode, display_cmd, output=stdout, stderr=stderr)


def _run(
    cmd: list[str],
    *,
    capture: bool = True,
    check: bool = True,
    cwd: Path | None = None,
    sensitive_output: bool = False,
) -> subprocess.CompletedProcess:
    """Run unchanged argv; raw return values remain sensitive internal data.

    Sensitive commands always capture, even with capture=False, and checked
    failures retain only redacted argv and returncode (stdout/stderr are None).
    Ordinary commands retain output diagnostics. Startup OSErrors propagate.
    """
    display_cmd, has_credentials = _display_command(cmd)
    sensitive_output = sensitive_output or has_credentials
    log(f"+ {' '.join(shlex.quote(c) for c in display_cmd)}")
    result = subprocess.run(
        cmd,
        # Never let a credential-bearing child bypass the diagnostic boundary.
        capture_output=capture or sensitive_output,
        text=True,
        check=False,
        cwd=str(cwd) if cwd else None,
    )
    if check:
        _check_returncode(result, display_cmd, sensitive_output=sensitive_output)
    return result


def _run_shell(script: str, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Run unchanged script with merged env; raw return values are internal only.

    Any nonempty GITEA_TOKEN in the merged environment, including an inherited
    one, makes all failure output sensitive: the shell/children can access it
    even if the script never mentions it. Logs retain redacted script, exit code
    and output lengths, not captured contents. Startup OSErrors propagate.
    """
    subprocess_env = {**os.environ, **(env or {})}
    cmd = ["bash", "-lc", script]
    display_cmd, sensitive_output = _display_command(cmd, secrets=(subprocess_env.get("GITEA_TOKEN", ""),))
    log("+ bash -lc <<<")
    log(display_cmd[-1].strip())
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        env=subprocess_env,
    )
    _check_returncode(result, display_cmd, sensitive_output=sensitive_output)
    return result


# ---------------------------------------------------------------------------
# Gitea lifecycle
# ---------------------------------------------------------------------------


def ensure_gitea(
    preferred_port: int = 10110,
    *,
    pinned_instance_id: str | None = None,
) -> GiteaSession:
    """Find a Gitea instance or create one. Always returns a fresh token.

    Selection precedence:
      0. If ``AMPLIFIER_EVAL_HARNESS_GITEA_URL`` **and** a token are set in the
         environment, return an externally-provided session immediately — no
         Docker interaction at all.  This is the no-Docker bypass for Resolve
         workers (Incus), which can reach the per-instance Gitea sidecar via the
         URL the broker injects, but have no access to the Docker daemon.
      1. If `pinned_instance_id` is provided, pin to that specific instance. It
         must exist; we never silently fall back to a different one. This is
         the workspace-isolation knob: pin to your own dedicated instance and
         the harness will not touch any other Gitea on the host.
      2. Otherwise, reuse the first instance returned by `amplifier-gitea list`.
         (Greedy default; fine for solo dev machines, dangerous when multiple
         workspaces share a host.)
      3. Otherwise, create a new instance on `preferred_port`.

    Env vars for the no-Docker bypass (precedence 0):
      AMPLIFIER_EVAL_HARNESS_GITEA_URL        — required, full URL e.g. ``http://10.x.x.x:55807``
      AMPLIFIER_EVAL_HARNESS_GITEA_TOKEN      — token value directly, OR
      AMPLIFIER_EVAL_HARNESS_GITEA_TOKEN_ENV  — name of an env var holding the token
                                                (mirrors Resolve's GIT_PROVIDER_TOKEN_ENV pattern)
      AMPLIFIER_EVAL_HARNESS_GITEA_INSTANCE_ID — optional label, defaults to ``"external"``
    """
    # ------------------------------------------------------------------
    # Env-var bypass: reuse an externally-provided Gitea without Docker.
    # Use when the harness runs in a sandbox that has no Docker access but
    # a reachable Gitea — e.g. Resolve workers (Incus) that can reach the
    # per-instance Gitea sidecar inside the DTU via an env-injected URL.
    # ------------------------------------------------------------------
    external_url = os.environ.get("AMPLIFIER_EVAL_HARNESS_GITEA_URL", "").strip()
    external_token = os.environ.get("AMPLIFIER_EVAL_HARNESS_GITEA_TOKEN", "").strip()
    external_token_env = os.environ.get("AMPLIFIER_EVAL_HARNESS_GITEA_TOKEN_ENV", "").strip()
    if not external_token and external_token_env:
        external_token = os.environ.get(external_token_env, "").strip()
    if external_url and external_token:
        parsed = urlparse(external_url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        instance_id = os.environ.get("AMPLIFIER_EVAL_HARNESS_GITEA_INSTANCE_ID", "").strip() or "external"
        log(f"Reusing externally-provided Gitea: {external_url} (no Docker)")
        return GiteaSession(
            instance_id=instance_id,
            port=port,
            url=external_url,
            token=external_token,
        )

    result = _run(["amplifier-gitea", "list"], check=False)
    instances: list[dict] = []
    if result.returncode == 0 and result.stdout.strip():
        try:
            parsed = json.loads(result.stdout)
            if isinstance(parsed, list):
                instances = parsed
        except json.JSONDecodeError:
            pass

    instance_id: str
    port: int
    if pinned_instance_id:
        match = next((i for i in instances if i.get("id") == pinned_instance_id), None)
        if match is None:
            available = [i.get("id", "?") for i in instances] or ["(none running)"]
            raise RuntimeError(
                f"Pinned Gitea instance {pinned_instance_id!r} not found. "
                f"Running instances: {', '.join(available)}. "
                f"Create one with: amplifier-gitea create"
            )
        instance_id = pinned_instance_id
        port = int(match.get("port", preferred_port))
        log(f"Using pinned Gitea instance: {instance_id} on port {port}")
    elif instances:
        first = instances[0]
        instance_id = str(first["id"])
        port = int(first.get("port", preferred_port))
        log(f"Reusing existing Gitea instance: {instance_id} on port {port}")
    else:
        log(f"No existing Gitea instance found; creating one on port {preferred_port}...")
        result = _run(["amplifier-gitea", "create", "--port", str(preferred_port)])
        created = json.loads(result.stdout)
        instance_id = str(created["id"])
        port = int(created.get("port", preferred_port))

    # Generate a fresh token (uniform across reuse and create paths)
    result = _run(["amplifier-gitea", "token", instance_id], sensitive_output=True)
    try:
        token_data = json.loads(result.stdout)
        token = token_data.get("token") or token_data.get("api_token") or result.stdout.strip()
    except json.JSONDecodeError:
        token = result.stdout.strip()

    return GiteaSession(
        instance_id=instance_id,
        port=port,
        url=f"http://localhost:{port}",
        token=token,
    )


# ---------------------------------------------------------------------------
# Repo population: upstream mirror + local snapshot push
# ---------------------------------------------------------------------------


def _is_external_gitea() -> bool:
    """Return True when the harness is using an externally-provided Gitea (no Docker)."""
    return bool(os.environ.get("AMPLIFIER_EVAL_HARNESS_GITEA_URL", "").strip())


def _mirror_via_api(
    session: GiteaSession,
    github_url: str,
    github_token: str | None = None,
) -> None:
    """Mirror a GitHub repo to Gitea via REST API — no Docker, no CLI.

    Used when the harness operates with an externally-provided Gitea
    (``AMPLIFIER_EVAL_HARNESS_GITEA_URL`` is set).  The
    ``amplifier-gitea mirror-from-github`` CLI calls ``docker_ops`` internally
    and will fail in no-Docker environments (e.g. Resolve workers in Incus).

    HTTP 201 (created) and 409 (already exists) are both treated as success.
    Any other status raises ``RuntimeError``.
    """
    repo_name = github_url.rstrip("/").split("/")[-1].removesuffix(".git")
    endpoint = f"{session.url}/api/v1/repos/migrate"
    payload = json.dumps(
        {
            "clone_addr": github_url,
            "repo_owner": "admin",
            "repo_name": repo_name,
            "mirror": False,
            "private": False,
            "auth_token": github_token or "",
        }
    ).encode()
    req = urllib.request.Request(
        endpoint,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"token {session.token}",
        },
        data=payload,
    )
    log(f"  · mirror via API: POST {endpoint} (repo={repo_name})")
    try:
        with urllib.request.urlopen(req) as resp:
            status = resp.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    if status not in (201, 409):
        raise RuntimeError(f"_mirror_via_api: unexpected HTTP {status} from {endpoint} (github_url={github_url!r})")
    log(f"  · mirror API returned HTTP {status} ({'created' if status == 201 else 'already exists'})")


def _gitea_repo_exists(session: GiteaSession, repo_name: str) -> bool:
    """Return True if admin/<repo_name> exists in Gitea (HTTP 200 to its API endpoint)."""
    cmd = [
        "curl",
        "-s",
        "-o",
        "/dev/null",
        "-w",
        "%{http_code}",
        "-H",
        f"Authorization: token {session.token}",
        f"{session.url}/api/v1/repos/admin/{repo_name}",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    code = (result.stdout or "").strip()
    exists = code == "200"
    log(f"  · existence check {repo_name}: HTTP {code or '?'} → {'exists' if exists else 'not found'}")
    return exists


def _wait_for_mirror_ready(session: GiteaSession, repo_name: str, *, timeout: int = 120) -> None:
    """Poll until ``git ls-remote`` succeeds against the Gitea repo.

    ``amplifier-gitea mirror-from-github`` returns after Gitea *accepts* the
    mirror request, but Gitea clones the upstream repo asynchronously.  Until
    that background clone finishes, ``git fetch`` against the repo returns 502.
    If a DTU is launched immediately after the mirror call, its provisioning
    step (``uv tool install``) can fail because the git objects aren't
    fetchable yet.

    This helper blocks until the repo is actually servable.
    """
    import time as _time

    url = f"{session.url}/admin/{repo_name}.git"
    deadline = _time.time() + timeout
    while _time.time() < deadline:
        r = subprocess.run(
            ["git", "ls-remote", url, "HEAD"],
            capture_output=True,
            timeout=15,
        )
        if r.returncode == 0 and r.stdout.strip():
            return
        _time.sleep(3)
    log(f"  WARNING: mirror readiness poll timed out after {timeout}s for {repo_name}")


def mirror_from_github(session: GiteaSession, github_url: str, *, github_token: str | None = None) -> None:
    """Mirror a GitHub repo to Gitea. Idempotent against pre-existing repos.

    Persistent Docker volumes mean a "fresh" Gitea instance can have repos from
    previous runs. The amplifier-gitea CLI surfaces this as a 409 from Gitea's
    migrate API. We treat any failure where the repo ends up existing as a no-op.
    """
    repo_name = github_url.rstrip("/").split("/")[-1].removesuffix(".git")

    if _gitea_repo_exists(session, repo_name):
        log(f"  → {repo_name} already in Gitea, skipping mirror.")
        _wait_for_mirror_ready(session, repo_name)
        return

    # When using an externally-provided Gitea (no Docker), bypass the CLI and
    # call the Gitea REST API directly.  ``amplifier-gitea mirror-from-github``
    # uses docker_ops internally and will fail in no-Docker environments.
    if _is_external_gitea():
        _mirror_via_api(session, github_url, github_token)
        log(f"  → mirrored {github_url} → admin/{repo_name} (via API)")
        _wait_for_mirror_ready(session, repo_name)
        return

    cmd = ["amplifier-gitea", "mirror-from-github", session.instance_id, "--github-repo", github_url]
    if github_token:
        cmd.extend(["--github-token", github_token])

    try:
        _run(cmd)
        log(f"  → mirrored {github_url} → admin/{repo_name}")
        _wait_for_mirror_ready(session, repo_name)
    except subprocess.CalledProcessError as e:
        if _gitea_repo_exists(session, repo_name):
            log(f"  → {repo_name} present after mirror call (likely 409 already-exists); proceeding.")
            _wait_for_mirror_ready(session, repo_name)
            return
        output_details = (
            "Captured output omitted for sensitive command."
            if e.stdout is None and e.stderr is None
            else f"stdout: {(e.stdout or '').strip()[:500]} | stderr: {(e.stderr or '').strip()[:500]}"
        )
        raise RuntimeError(
            f"mirror-from-github failed for {github_url} (rc={e.returncode}). "
            f"Gitea does not contain admin/{repo_name} after the call. "
            f"{output_details}"
        ) from e


def snapshot_push(session: GiteaSession, local_path: Path, repo_name: str) -> None:
    """Push a local working tree (incl. uncommitted changes, excl. .gitignore'd) to Gitea.

    Critical safety properties:
      - The user's working tree is never mutated.
      - All git mutations happen in a temp clone.
      - .gitignore'd files are NOT pushed (--exclude-standard).
      - Only HEAD is force-pushed to main.
    """
    local_path = local_path.resolve()
    if not (local_path / ".git").exists():
        raise RuntimeError(f"Not a git repo: {local_path}")

    # Ensure the target Gitea repo exists (create empty if needed; we can't push to nothing).
    if not _gitea_repo_exists(session, repo_name):
        for endpoint in (
            f"{session.url}/api/v1/admin/users/{session.admin_user}/repos",
            f"{session.url}/api/v1/user/repos",
        ):
            create_cmd = [
                "curl",
                "-sf",
                "-X",
                "POST",
                "-H",
                f"Authorization: token {session.token}",
                "-H",
                "Content-Type: application/json",
                "-d",
                json.dumps({"name": repo_name, "auto_init": False}),
                endpoint,
            ]
            r = subprocess.run(create_cmd, capture_output=True, text=True)
            if r.returncode == 0:
                log(f"  → created empty admin/{repo_name} in Gitea (via {endpoint.split('/api')[-1]})")
                break
        else:
            raise RuntimeError(f"Could not create empty admin/{repo_name} in Gitea via any endpoint.")

    with tempfile.TemporaryDirectory(prefix="eval-harness-snap-") as tmp:
        snap = Path(tmp) / repo_name
        script = f"""
set -euo pipefail
SRC={shlex.quote(str(local_path))}
SNAP={shlex.quote(str(snap))}
REPO={shlex.quote(repo_name)}
GITEA_URL={shlex.quote(session.url)}

git clone --local --no-hardlinks "$SRC" "$SNAP"

(
  cd "$SRC"
  git ls-files -z --cached --modified --others --exclude-standard
) | rsync -a --files-from=- --from0 "$SRC/" "$SNAP/"

(
  cd "$SRC"
  git ls-files -z --deleted
) | (cd "$SNAP" && xargs -0 --no-run-if-empty rm -f)

cd "$SNAP"
git -c user.email=eval@local -c user.name="Eval Snapshot" add -A
git -c user.email=eval@local -c user.name="Eval Snapshot" \\
    commit --allow-empty -m "Eval harness snapshot of working tree"
git remote add gitea "$(echo "$GITEA_URL" | sed -E 's|^http://|http://admin:'"$GITEA_TOKEN"'@|')/admin/$REPO.git"
git push gitea HEAD:main --force
"""
        _run_shell(script, env={"GITEA_TOKEN": session.token})
    log(f"  → snapshot-pushed {local_path} → admin/{repo_name}")


def populate_repo(session: GiteaSession, *, repo_owner: str, repo_name: str, local_path: Path | None) -> None:
    """Ensure admin/<repo_name> in Gitea reflects the right source.

    - If local_path is set: snapshot-push the working tree.
    - Otherwise: mirror from github.com/<repo_owner>/<repo_name> (idempotent).

    Concurrent invocations for the same (Gitea instance, repo) pair are
    serialised with ``fcntl.flock`` on a per-key lock file under ``_LOCK_DIR``
    so that two harness processes cannot race on ``git push --force`` to the
    same remote.  The lock is released automatically when the ``with`` block
    exits (file closed), including on exception.
    """
    _LOCK_DIR.mkdir(parents=True, exist_ok=True)
    safe_key = f"{session.instance_id}-{repo_name}".replace("/", "_")
    lock_path = _LOCK_DIR / f"{safe_key}.lock"

    with open(lock_path, "w") as _lf:
        fcntl.flock(_lf, fcntl.LOCK_EX)  # blocks until this process holds the lock
        if local_path is not None:
            snapshot_push(session, local_path, repo_name)
        else:
            github_url = f"https://github.com/{repo_owner}/{repo_name}"
            gh_token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
            mirror_from_github(session, github_url, github_token=gh_token)
