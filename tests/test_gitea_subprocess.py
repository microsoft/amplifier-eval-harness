"""Focused tests for subprocess credential handling and diagnostic redaction."""

from __future__ import annotations

import shlex
import subprocess
import traceback
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import quote, quote_plus

import pytest

from amplifier_eval_harness import gitea

_TOKEN = "sentinel+token/with 'quotes' & spaces=1"
_OUTPUT_SECRET = "sentinel-only-in-child-output"


@pytest.fixture(autouse=True)
def offline_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use isolated env and fail closed on unmocked subprocess or HTTP calls."""
    monkeypatch.setattr(gitea.os, "environ", {"PRESERVED_ENV": "kept", "GITEA_TOKEN": "ambient-profile-token"})
    monkeypatch.setattr(gitea.subprocess, "run", Mock(side_effect=AssertionError("Unexpected subprocess")))
    monkeypatch.setattr(gitea.urllib.request, "urlopen", Mock(side_effect=AssertionError("Unexpected network request")))


def _assert_absent_in_error(exc: BaseException, *needles: str) -> None:
    rendered = "".join(traceback.format_exception(exc))
    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    while pending:
        cur = pending.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        rendered += str(cur) + repr(cur) + repr(vars(cur)) + repr(cur.args)
        pending.extend(e for e in (cur.__cause__, cur.__context__) if e is not None)
    for needle in needles:
        assert needle not in rendered


@pytest.mark.parametrize("joined", [False, True])
def test_run_masks_github_token_and_omits_sensitive_failure_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], joined: bool
) -> None:
    cmd = ["amplifier-gitea", "mirror-from-github", "inst", "--github-repo", "https://example.invalid/repo"]
    cmd += [f"--github-token={_TOKEN}"] if joined else ["--github-token", _TOKEN]
    original = list(cmd)
    run = Mock(return_value=subprocess.CompletedProcess(cmd, 7, stdout=_TOKEN, stderr=_OUTPUT_SECRET))
    monkeypatch.setattr(gitea.subprocess, "run", run)

    with pytest.raises(subprocess.CalledProcessError) as raised:
        gitea._run(cmd)

    assert cmd == original
    run.assert_called_once_with(cmd, capture_output=True, text=True, check=False, cwd=None)
    assert raised.value.returncode == 7
    assert raised.value.stdout is None
    assert raised.value.stderr is None
    _assert_absent_in_error(raised.value, _TOKEN, "sentinel", _OUTPUT_SECRET)
    logs = capsys.readouterr().err
    assert "<redacted>" in logs
    assert "captured output omitted" in logs
    assert _TOKEN not in logs and "sentinel" not in logs and _OUTPUT_SECRET not in logs


def test_run_preserves_nonsensitive_diagnostics_and_raw_success(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cmd = ["amplifier-gitea", "list"]
    ok = subprocess.CompletedProcess(cmd, 0, stdout="[]")
    run = Mock(return_value=ok)
    monkeypatch.setattr(gitea.subprocess, "run", run)
    assert gitea._run(cmd) is ok

    run.return_value = subprocess.CompletedProcess(cmd, 9, stdout="useful stdout", stderr="useful stderr")
    with pytest.raises(subprocess.CalledProcessError) as raised:
        gitea._run(cmd)
    assert raised.value.stdout == "useful stdout"
    assert raised.value.stderr == "useful stderr"
    assert "useful stderr" in capsys.readouterr().err


def test_mirror_from_github_omits_output_with_token_and_keeps_without(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    session = gitea.GiteaSession("inst", 10110, "http://example.invalid:10110", "gitea-tok")
    monkeypatch.setattr(gitea, "_gitea_repo_exists", lambda *_: False)
    run = Mock(return_value=subprocess.CompletedProcess("mirror", 3, stdout=_TOKEN, stderr=_OUTPUT_SECRET))
    monkeypatch.setattr(gitea.subprocess, "run", run)

    with pytest.raises(RuntimeError, match="Captured output omitted") as raised:
        gitea.mirror_from_github(session, "https://example.invalid/repo", github_token=_TOKEN)
    assert isinstance(raised.value.__cause__, subprocess.CalledProcessError)
    _assert_absent_in_error(raised.value, _TOKEN, "sentinel", _OUTPUT_SECRET)
    assert run.call_args.args[0][-2:] == ["--github-token", _TOKEN]
    assert "sentinel" not in capsys.readouterr().err

    # Without a token, ordinary failure diagnostics remain visible.
    run.return_value = subprocess.CompletedProcess("mirror", 3, stdout="out-info", stderr="404 not found")
    with pytest.raises(RuntimeError, match="stdout: out-info \\| stderr: 404 not found"):
        gitea.mirror_from_github(session, "https://example.invalid/repo")


def test_mirror_from_github_still_recovers_when_repo_exists_after_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    session = gitea.GiteaSession("inst", 10110, "http://example.invalid:10110", "gitea-tok")
    exists = Mock(side_effect=[False, True])
    ready = Mock()
    monkeypatch.setattr(gitea, "_gitea_repo_exists", exists)
    monkeypatch.setattr(gitea, "_wait_for_mirror_ready", ready)
    monkeypatch.setattr(gitea.subprocess, "run", Mock(return_value=subprocess.CompletedProcess("m", 3, stdout=_TOKEN)))

    gitea.mirror_from_github(session, "https://example.invalid/repo", github_token=_TOKEN)
    assert exists.call_count == 2
    ready.assert_called_once_with(session, "repo")
    assert "sentinel" not in capsys.readouterr().err


@pytest.mark.parametrize("returncode", [0, 7])
def test_token_generation_omits_failure_output_and_parses_success(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], returncode: int
) -> None:
    run = Mock(side_effect=[
        subprocess.CompletedProcess("list", 0, stdout='[{"id": "inst", "port": 10110}]'),
        subprocess.CompletedProcess("token", returncode, stdout=_OUTPUT_SECRET, stderr=_OUTPUT_SECRET),
    ])
    monkeypatch.setattr(gitea.subprocess, "run", run)

    if returncode:
        with pytest.raises(subprocess.CalledProcessError) as raised:
            gitea.ensure_gitea()
        assert raised.value.stdout is None and raised.value.stderr is None
        _assert_absent_in_error(raised.value, _OUTPUT_SECRET)
    else:
        assert gitea.ensure_gitea().token == _OUTPUT_SECRET
    assert _OUTPUT_SECRET not in capsys.readouterr().err


def test_snapshot_push_uses_harness_env_and_scrubs_encoded_and_quoted_failure_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    (tmp_path / ".git").mkdir()
    session = gitea.GiteaSession("inst", 10110, "http://example.invalid:10110", _TOKEN)
    monkeypatch.setattr(gitea, "_gitea_repo_exists", lambda *_: True)

    encoded_stderr = (
        f"fatal: unable to access 'http://admin:{quote(_TOKEN, safe='')}@example.invalid:10110/admin/r.git/': "
        f"HTTP 500\n"
        f"raw={_TOKEN}\n"
        f"quoted={shlex.quote(_TOKEN)}\n"
        f"plus={quote_plus(_TOKEN)}\n"
        "Authorization: Basic YWRtaW46c2VjcmV0\n"
        "Authorization: Bearer another-header-secret\n"
    )
    run = Mock(return_value=subprocess.CompletedProcess("bash", 128, stdout="push started", stderr=encoded_stderr))
    monkeypatch.setattr(gitea.subprocess, "run", run)

    with pytest.raises(subprocess.CalledProcessError) as raised:
        gitea.snapshot_push(session, tmp_path, "r")

    cmd = run.call_args.args[0]
    assert cmd[:2] == ["bash", "-lc"]
    assert _TOKEN not in cmd[-1]
    assert '"$_EVAL_GITEA_TOKEN"' in cmd[-1]
    assert run.call_args.kwargs["env"]["_EVAL_GITEA_TOKEN"] == _TOKEN
    assert run.call_args.kwargs["env"]["GITEA_TOKEN"] == "ambient-profile-token"

    # Option 2: actionable failure context survives while all secret forms are scrubbed.
    assert "HTTP 500" in (raised.value.stderr or "")
    assert "http://<redacted>@example.invalid:10110/admin/r.git/" in (raised.value.stderr or "")
    assert "Authorization: Basic <redacted>" in (raised.value.stderr or "")
    assert "Authorization: Bearer <redacted>" in (raised.value.stderr or "")
    _assert_absent_in_error(
        raised.value, _TOKEN, quote(_TOKEN, safe=""), quote_plus(_TOKEN), shlex.quote(_TOKEN),
        "sentinel", "YWRtaW46c2VjcmV0", "another-header-secret",
    )
    logs = capsys.readouterr().err
    assert "HTTP 500" in logs
    for leaked in (_TOKEN, quote(_TOKEN, safe=""), shlex.quote(_TOKEN), "sentinel", "YWRtaW46c2VjcmV0"):
        assert leaked not in logs


def test_scrub_text_handles_overlapping_and_placeholder_substring_secrets() -> None:
    cleaned = gitea._scrub_text("a=redacted b=red c=https://u:p%2F1@host/x", secrets=("redacted", "red"))
    assert cleaned == "a=<redacted> b=<redacted> c=https://<redacted>@host/x"
