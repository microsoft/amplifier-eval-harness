"""Offline checks for subprocess diagnostics and credential transport."""

from __future__ import annotations

import errno
import shlex
import shutil
import subprocess
import tempfile
import traceback
from pathlib import Path
from unittest.mock import Mock

import pytest

from amplifier_eval_harness import gitea

_TOKEN = "sentinel-credential with 'quotes' $and; metacharacters"
_OUTPUT_SECRET = "sentinel-only-in-child-output"
_REAL_RUN = subprocess.run
_TEMPORARY_DIRECTORY = tempfile.TemporaryDirectory


@pytest.fixture(autouse=True)
def offline_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use synthetic environment values and fail closed on unmocked I/O."""
    monkeypatch.setattr(gitea.os, "environ", {"PRESERVED_ENV": "kept", "GITEA_TOKEN": "old-sentinel"})
    monkeypatch.setattr(
        gitea.subprocess, "run", Mock(side_effect=AssertionError("Unexpected subprocess"))
    )
    monkeypatch.setattr(
        gitea.urllib.request, "urlopen", Mock(side_effect=AssertionError("Unexpected network request"))
    )


def _assert_safe_error(exc: BaseException, *secrets: str) -> None:
    """Check public exception text, fields, and the entire exception chain."""
    rendered = "".join(traceback.format_exception(exc))
    seen: set[int] = set()
    pending = [exc]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        rendered += str(current) + repr(current) + repr(vars(current)) + repr(current.args)
        pending.extend(e for e in (current.__cause__, current.__context__) if e is not None)
    for secret in secrets:
        assert secret not in rendered
        # The unique marker also detects shell-quoted and repr-escaped forms.
        assert secret.split()[0] not in rendered


@pytest.mark.parametrize("joined", [False, True])
@pytest.mark.parametrize("returncode,check", [(0, True), (7, True), (7, False)])
def test_run_redacts_diagnostics_without_changing_argv(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    joined: bool,
    returncode: int,
    check: bool,
) -> None:
    cmd = ["amplifier-gitea", "mirror-from-github", "test-instance", "--github-repo", "https://example.invalid/repo"]
    cmd += [f"--github-token={_TOKEN}"] if joined else ["--github-token", _TOKEN]
    cmd += [f"--note=repeated {_TOKEN}", f"--quoted={shlex.quote(_TOKEN)}"]
    original_cmd = cmd.copy()
    result = subprocess.CompletedProcess(
        cmd, returncode, stdout=f"stdout {_TOKEN} {_OUTPUT_SECRET}", stderr=f"stderr {_TOKEN} {_OUTPUT_SECRET}"
    )
    run = Mock(return_value=result)
    monkeypatch.setattr(gitea.subprocess, "run", run)

    if returncode and check:
        with pytest.raises(subprocess.CalledProcessError) as raised:
            gitea._run(cmd, check=check, cwd=tmp_path)
        exc = raised.value
        assert exc.returncode == returncode
        assert exc.stdout is None
        assert exc.stderr is None
        assert exc.__cause__ is None
        assert exc.__context__ is None
        _assert_safe_error(exc, _TOKEN, _OUTPUT_SECRET)
    else:
        # Raw successful/unchecked output is needed by internal callers, e.g. token parsing.
        assert gitea._run(cmd, check=check, cwd=tmp_path) is result
        assert result.stdout == f"stdout {_TOKEN} {_OUTPUT_SECRET}"

    assert cmd == original_cmd
    run.assert_called_once_with(
        cmd, capture_output=True, text=True, check=False, cwd=str(tmp_path)
    )
    logs = capsys.readouterr().err
    assert _TOKEN not in logs
    assert "sentinel-credential" not in logs
    assert _OUTPUT_SECRET not in logs
    assert "--github-token" in logs
    assert "<redacted>" in logs
    assert "https://example.invalid/repo" in logs


@pytest.mark.parametrize("explicit", [False, True])
def test_sensitive_run_cannot_stream_credentials(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], explicit: bool
) -> None:
    cmd = (
        ["amplifier-gitea", "token", "test-instance"] if explicit
        else ["amplifier-gitea", "mirror-from-github", "--github-token", _TOKEN]
    )
    run = Mock(return_value=subprocess.CompletedProcess(cmd, 0, stdout=_TOKEN, stderr=_TOKEN))
    monkeypatch.setattr(gitea.subprocess, "run", run)

    gitea._run(cmd, capture=False, sensitive_output=explicit)

    assert run.call_args.kwargs["capture_output"] is True
    assert _TOKEN not in capsys.readouterr().err


def test_run_redacts_repeated_options(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    cmd = ["tool", "--github-token", _TOKEN, f"--github-token={_OUTPUT_SECRET}"]
    run = Mock(return_value=subprocess.CompletedProcess(cmd, 0))
    monkeypatch.setattr(gitea.subprocess, "run", run)

    gitea._run(cmd)

    assert run.call_args.args[0] == cmd
    assert capsys.readouterr().err == "+ tool --github-token '<redacted>' '--github-token=<redacted>'\n"


def test_display_redacts_overlapping_values_once() -> None:
    cmd = ["tool", "--github-token=redacted", "--github-token", "red", "--note=redacted/red"]

    display, sensitive = gitea._display_command(cmd)

    assert sensitive
    assert display == [
        "tool", "--github-token=<redacted>", "--github-token", "<redacted>", "--note=<redacted>/<redacted>"
    ]
    assert cmd[-1] == "--note=redacted/red"


def test_nonsensitive_run_keeps_failure_diagnostics(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cmd = ["amplifier-gitea", "list"]
    run = Mock(return_value=subprocess.CompletedProcess(cmd, 9, stdout="useful stdout", stderr="useful stderr"))
    monkeypatch.setattr(gitea.subprocess, "run", run)

    with pytest.raises(subprocess.CalledProcessError) as raised:
        gitea._run(cmd)

    assert raised.value.cmd == cmd
    assert raised.value.stdout == "useful stdout"
    assert raised.value.stderr == "useful stderr"
    assert "useful stdout" in capsys.readouterr().err

    run.return_value = subprocess.CompletedProcess(cmd, 0)
    gitea._run(cmd, capture=False)
    assert run.call_args.kwargs["capture_output"] is False


@pytest.mark.parametrize("returncode", [0, 7])
@pytest.mark.parametrize("quoted", [False, True])
def test_shell_preserves_script_and_environment_but_not_sensitive_diagnostics(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], returncode: int, quoted: bool
) -> None:
    # Also defend against a future caller accidentally interpolating the env token.
    literal = shlex.quote(_TOKEN) if quoted else _TOKEN
    script = f'printf "%s" "$GITEA_TOKEN"\n# accidental literal: {literal}\n'
    cmd = ["bash", "-lc", script]
    env = {"GITEA_TOKEN": _TOKEN, "EXTRA_ENV": "extra"}
    original_env = env.copy()
    inherited_env = dict(gitea.os.environ)
    result = subprocess.CompletedProcess(cmd, returncode, stdout=_TOKEN, stderr=_OUTPUT_SECRET)
    run = Mock(return_value=result)
    monkeypatch.setattr(gitea.subprocess, "run", run)

    if returncode:
        with pytest.raises(subprocess.CalledProcessError) as raised:
            gitea._run_shell(script, env=env)
        assert raised.value.stdout is None
        assert raised.value.stderr is None
        _assert_safe_error(raised.value, _TOKEN, _OUTPUT_SECRET)
    else:
        assert gitea._run_shell(script, env=env) is result

    run.assert_called_once_with(
        cmd, capture_output=True, text=True, check=False,
        env={**inherited_env, **env},
    )
    assert env == original_env
    assert gitea.os.environ == inherited_env
    logs = capsys.readouterr().err
    assert _TOKEN not in logs
    assert "sentinel-credential" not in logs
    assert _OUTPUT_SECRET not in logs
    assert "$GITEA_TOKEN" in logs


def test_shell_with_inherited_token_omits_failure_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cmd = ["bash", "-lc", 'echo "$GITEA_TOKEN"']
    monkeypatch.setattr(
        gitea.subprocess, "run", Mock(return_value=subprocess.CompletedProcess(cmd, 2, stdout="old-sentinel"))
    )

    with pytest.raises(subprocess.CalledProcessError) as raised:
        gitea._run_shell(cmd[-1])

    _assert_safe_error(raised.value, "old-sentinel")
    assert "old-sentinel" not in capsys.readouterr().err


def test_inherited_token_deliberately_withholds_unrelated_shell_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cmd = ["bash", "-lc", "exit 4"]
    monkeypatch.setattr(
        gitea.subprocess, "run",
        Mock(return_value=subprocess.CompletedProcess(cmd, 4, stdout="ordinary stdout", stderr="ordinary stderr")),
    )

    with pytest.raises(subprocess.CalledProcessError) as raised:
        gitea._run_shell(cmd[-1])

    assert raised.value.cmd == cmd
    assert raised.value.stdout is None
    assert raised.value.stderr is None
    logs = capsys.readouterr().err
    assert "exit 4" in logs
    assert "rc=4" in logs
    assert "stdout=15 chars, stderr=15 chars" in logs
    assert "ordinary stdout" not in logs
    assert "ordinary stderr" not in logs


def test_nonsensitive_shell_still_raises_with_diagnostics(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GITEA_TOKEN")
    cmd = ["bash", "-lc", "exit 4"]
    run = Mock(return_value=subprocess.CompletedProcess(cmd, 4, stdout="useful stdout", stderr="useful stderr"))
    monkeypatch.setattr(gitea.subprocess, "run", run)

    with pytest.raises(subprocess.CalledProcessError) as raised:
        gitea._run_shell(cmd[-1])

    assert raised.value.cmd == cmd
    assert raised.value.stdout == "useful stdout"
    assert raised.value.stderr == "useful stderr"
    assert "useful stderr" in capsys.readouterr().err


@pytest.mark.parametrize("returncode", [0, 7])
def test_snapshot_passes_token_only_in_environment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, returncode: int
) -> None:
    (tmp_path / ".git").mkdir()
    inherited_env = dict(gitea.os.environ)
    session = gitea.GiteaSession("test-instance", 10110, "http://example.invalid:10110", _TOKEN)
    monkeypatch.setattr(gitea, "_gitea_repo_exists", lambda *_: True)
    run = Mock(return_value=subprocess.CompletedProcess("bash", returncode, stdout=_TOKEN, stderr=_OUTPUT_SECRET))
    monkeypatch.setattr(gitea.subprocess, "run", run)

    if returncode:
        with pytest.raises(subprocess.CalledProcessError) as raised:
            gitea.snapshot_push(session, tmp_path, "test-repo")
        _assert_safe_error(raised.value, _TOKEN, _OUTPUT_SECRET)
    else:
        gitea.snapshot_push(session, tmp_path, "test-repo")

    run.assert_called_once()
    cmd = run.call_args.args[0]
    assert cmd[:2] == ["bash", "-lc"]
    assert _TOKEN not in cmd[-1]
    assert "GITEA_TOKEN=" not in cmd[-1]
    assert '"$GITEA_TOKEN"' in cmd[-1]
    assert run.call_args.kwargs["env"] == {**inherited_env, "GITEA_TOKEN": _TOKEN}
    logs = capsys.readouterr().err
    assert _TOKEN not in logs
    assert "sentinel-credential" not in logs
    assert _OUTPUT_SECRET not in logs


def test_mirror_failure_chain_is_safe(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    session = gitea.GiteaSession("test-instance", 10110, "http://example.invalid:10110", "test-gitea-token")
    monkeypatch.setattr(gitea, "_gitea_repo_exists", lambda *_: False)
    run = Mock(return_value=subprocess.CompletedProcess("mirror", 3, stdout=_TOKEN, stderr=_OUTPUT_SECRET))
    monkeypatch.setattr(gitea.subprocess, "run", run)

    with pytest.raises(RuntimeError, match="mirror-from-github failed") as raised:
        gitea.mirror_from_github(session, "https://example.invalid/repo", github_token=_TOKEN)

    assert isinstance(raised.value.__cause__, subprocess.CalledProcessError)
    assert "Captured output omitted for sensitive command." in str(raised.value)
    _assert_safe_error(raised.value, _TOKEN, _OUTPUT_SECRET)
    assert run.call_args.args[0][-2:] == ["--github-token", _TOKEN]
    logs = capsys.readouterr().err
    assert _TOKEN not in logs
    assert _OUTPUT_SECRET not in logs


def test_mirror_still_accepts_repo_present_after_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    session = gitea.GiteaSession("test-instance", 10110, "http://example.invalid:10110", "test-gitea-token")
    exists = Mock(side_effect=[False, True])
    ready = Mock()
    monkeypatch.setattr(gitea, "_gitea_repo_exists", exists)
    monkeypatch.setattr(gitea, "_wait_for_mirror_ready", ready)
    monkeypatch.setattr(
        gitea.subprocess, "run", Mock(return_value=subprocess.CompletedProcess("mirror", 3, stdout=_TOKEN))
    )

    gitea.mirror_from_github(session, "https://example.invalid/repo", github_token=_TOKEN)

    assert exists.call_count == 2
    ready.assert_called_once_with(session, "repo")
    logs = capsys.readouterr().err
    assert "present after mirror call" in logs
    assert "sentinel-credential" not in logs


def test_mirror_without_token_keeps_failure_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    session = gitea.GiteaSession("test-instance", 10110, "http://example.invalid:10110", "test-gitea-token")
    monkeypatch.setattr(gitea, "_gitea_repo_exists", lambda *_: False)
    monkeypatch.setattr(
        gitea.subprocess, "run",
        Mock(return_value=subprocess.CompletedProcess("mirror", 3, stdout="useful stdout", stderr="useful stderr")),
    )

    with pytest.raises(RuntimeError, match="mirror-from-github failed") as raised:
        gitea.mirror_from_github(session, "https://example.invalid/repo")

    assert "stdout: useful stdout | stderr: useful stderr" in str(raised.value)
    assert raised.value.__cause__.stdout == "useful stdout"
    assert raised.value.__cause__.stderr == "useful stderr"
    assert "useful stderr" in capsys.readouterr().err


@pytest.mark.parametrize("returncode", [0, 7])
def test_token_generation_output_is_parsed_only_on_success(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], returncode: int
) -> None:
    run = Mock(side_effect=[
        subprocess.CompletedProcess("list", 0, stdout='[{"id": "test-instance", "port": 10110}]'),
        subprocess.CompletedProcess("token", returncode, stdout=_OUTPUT_SECRET, stderr=_OUTPUT_SECRET),
    ])
    monkeypatch.setattr(gitea.subprocess, "run", run)

    if returncode:
        with pytest.raises(subprocess.CalledProcessError) as raised:
            gitea.ensure_gitea()
        _assert_safe_error(raised.value, _OUTPUT_SECRET)
        assert raised.value.stdout is None
        assert raised.value.stderr is None
    else:
        assert gitea.ensure_gitea().token == _OUTPUT_SECRET

    assert run.call_args.args[0] == ["amplifier-gitea", "token", "test-instance"]
    assert _OUTPUT_SECRET not in capsys.readouterr().err


@pytest.mark.parametrize("error_number", [errno.ENOENT, errno.EACCES])
def test_run_startup_oserror_does_not_retain_credential_arguments(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, error_number: int
) -> None:
    executable = tmp_path / "unavailable-executable"
    if error_number == errno.EACCES:
        executable.write_text("not executable\n")
        executable.chmod(0o600)
    monkeypatch.setattr(gitea.subprocess, "run", _REAL_RUN)

    with pytest.raises(OSError) as raised:
        gitea._run([str(executable), "--github-token", _TOKEN, f"--note={_TOKEN}"])

    assert raised.value.errno == error_number
    assert raised.value.filename == str(executable)
    assert raised.value.__context__ is None
    _assert_safe_error(raised.value, _TOKEN)
    assert "sentinel-credential" not in capsys.readouterr().err


def test_shell_startup_file_not_found_does_not_retain_script_or_env(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setattr(gitea.subprocess, "run", _REAL_RUN)

    with pytest.raises(FileNotFoundError) as raised:
        gitea._run_shell(f'echo "$GITEA_TOKEN"\n# {_TOKEN}', env={"PATH": str(tmp_path), "GITEA_TOKEN": _TOKEN})

    assert raised.value.filename == "bash"
    _assert_safe_error(raised.value, _TOKEN)
    assert "sentinel-credential" not in capsys.readouterr().err


@pytest.mark.parametrize("returncode", [0, 7])
def test_real_snapshot_script_keeps_credentials_in_cleaned_temp_clone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, returncode: int
) -> None:
    """Run real local git/rsync, intercept push, and inspect the still-live clone."""
    if not all(shutil.which(tool) for tool in ("git", "bash", "rsync")):
        pytest.skip("Local snapshot check requires git, bash, and rsync")
    home = tmp_path / "home"
    home.mkdir()
    # Never load user Git settings, hooks, credentials, or shell profiles.
    isolated_env = {
        "PATH": "/usr/bin:/bin", "HOME": str(home), "XDG_CONFIG_HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "file",
    }
    monkeypatch.setattr(gitea.os, "environ", isolated_env)
    src = tmp_path / "source"
    src.mkdir()

    def git(*args: str) -> subprocess.CompletedProcess:
        return _REAL_RUN(
            ["/usr/bin/git", *args], cwd=src, env=isolated_env, capture_output=True, text=True, check=True
        )

    git("init", "--initial-branch=main")
    (src / "tracked.txt").write_text("committed\n")
    (src / ".gitignore").write_text("ignored.txt\n")
    git("add", ".")
    git("-c", "user.email=eval@local", "-c", "user.name=Test", "commit", "-m", "Fixture")
    (src / "tracked.txt").write_text("working tree\n")
    (src / "untracked.txt").write_text("include me\n")
    (src / "ignored.txt").write_text("exclude me\n")
    source_config = (src / ".git/config").read_bytes()
    source_status = git("status", "--porcelain").stdout
    token = "sentinel-snapshot-credential-123"
    session = gitea.GiteaSession("test-instance", 10110, "http://example.invalid:10110", token)
    monkeypatch.setattr(gitea, "_gitea_repo_exists", lambda *_: True)
    monkeypatch.setattr(
        gitea.tempfile, "TemporaryDirectory",
        lambda **kwargs: _TEMPORARY_DIRECTORY(dir=tmp_path, **kwargs),
    )
    observed: list[Path] = []

    def run_snapshot(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
        assert cmd[:2] == ["bash", "-lc"]
        assert token not in cmd[-1]
        assert kwargs["env"]["GITEA_TOKEN"] == token
        # Execute the production script verbatim after this interception function.
        # Skip login profiles so no user shell settings/credentials are consulted.
        intercept = f"""
git() {{
  if [[ "$1" == push ]]; then
    [[ "$*" == 'push gitea HEAD:main --force' ]] || return 90
    printf 'intercepted token: %s\\n' "$GITEA_TOKEN"
    printf 'intercepted remote: %s\\n' "$(command /usr/bin/git config --get remote.gitea.url)" >&2
    return {returncode}
  fi
  command /usr/bin/git "$@"
}}
"""
        result = _REAL_RUN(
            ["/usr/bin/bash", "--noprofile", "--norc", "-c", intercept + cmd[-1]], **kwargs
        )
        assert result.returncode == returncode, result.stderr
        # Deliberately echoed credentials must be withheld by the actual helper.
        assert token in result.stdout
        assert f"http://admin:{token}@example.invalid:10110/admin/test-repo.git" in result.stderr
        roots = list(tmp_path.glob("eval-harness-snap-*"))
        assert len(roots) == 1
        root = roots[0]
        assert root.stat().st_mode & 0o777 == 0o700
        snap = root / "test-repo"
        assert token in (snap / ".git/config").read_text()
        assert (snap / "tracked.txt").read_text() == "working tree\n"
        assert (snap / "untracked.txt").read_text() == "include me\n"
        assert not (snap / "ignored.txt").exists()
        observed.append(root)
        return result

    monkeypatch.setattr(gitea.subprocess, "run", run_snapshot)
    if returncode:
        with pytest.raises(subprocess.CalledProcessError) as raised:
            gitea.snapshot_push(session, src, "test-repo")
        _assert_safe_error(raised.value, token)
        assert raised.value.returncode == returncode
        assert raised.value.stdout is None
        assert raised.value.stderr is None
    else:
        gitea.snapshot_push(session, src, "test-repo")

    assert len(observed) == 1
    assert not observed[0].exists()
    assert not list(tmp_path.glob("eval-harness-snap-*"))
    assert (src / ".git/config").read_bytes() == source_config
    assert git("status", "--porcelain").stdout == source_status
    logs = capsys.readouterr().err
    assert token not in logs
    if returncode:
        assert f"rc={returncode}" in logs
        assert "captured output omitted" in logs
    else:
        assert "snapshot-pushed" in logs