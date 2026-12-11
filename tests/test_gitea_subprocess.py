"""Offline checks for subprocess diagnostics and credential transport."""

from __future__ import annotations

import shlex
import subprocess
import traceback
from pathlib import Path
from unittest.mock import Mock

import pytest

from amplifier_eval_harness import gitea

_TOKEN = "sentinel-credential with 'quotes' $and; metacharacters"
_OUTPUT_SECRET = "sentinel-only-in-child-output"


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