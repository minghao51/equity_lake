"""Regression tests for bounded s5cmd subprocess waiting and cleanup (CONC-3)."""

import subprocess
from collections.abc import Callable
from inspect import unwrap
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, call, patch

import pytest

from equity_lake.storage.s3_sync import S3RetryableError, S3Syncer


def _syncer() -> S3Syncer:
    return S3Syncer(
        bucket="s3://bucket/prefix/",
        target_dir=Path("/tmp/does-not-matter"),
        tool="s5cmd",
        timeout_seconds=3,
    )


def _sync_unwrapped() -> Callable[[S3Syncer], bool]:
    """Call the undecorated method so retry backoff does not slow these tests."""
    return cast("Callable[[S3Syncer], bool]", unwrap(S3Syncer.sync_with_s5cmd))


def test_communicate_is_bounded_and_success_contract_preserved() -> None:
    process = MagicMock()
    process.communicate.return_value = ("first line\nsecond line\n", "")
    process.returncode = 0

    with patch("equity_lake.storage.s3_sync.subprocess.Popen", return_value=process):
        assert _sync_unwrapped()(_syncer()) is True

    process.communicate.assert_called_once_with(timeout=3)
    process.stdout.close.assert_called_once_with()
    process.terminate.assert_not_called()
    process.kill.assert_not_called()


def test_timeout_terminates_kills_reaps_and_closes_pipe() -> None:
    process = MagicMock()
    process.communicate.side_effect = subprocess.TimeoutExpired(cmd="s5cmd", timeout=3)
    process.wait.side_effect = [subprocess.TimeoutExpired(cmd="s5cmd", timeout=10), 0]

    with (
        patch("equity_lake.storage.s3_sync.subprocess.Popen", return_value=process),
        pytest.raises(S3RetryableError, match="timed out"),
    ):
        _sync_unwrapped()(_syncer())

    process.terminate.assert_called_once_with()
    process.kill.assert_called_once_with()
    assert process.wait.call_args_list == [call(timeout=10), call(timeout=10)]
    process.stdout.close.assert_called_once_with()


def test_generic_failure_terminates_reaps_and_closes_pipe() -> None:
    process = MagicMock()
    process.communicate.side_effect = RuntimeError("pipe failure")

    with patch("equity_lake.storage.s3_sync.subprocess.Popen", return_value=process):
        assert _sync_unwrapped()(_syncer()) is False

    process.terminate.assert_called_once_with()
    process.wait.assert_called_once_with(timeout=10)
    process.kill.assert_not_called()
    process.stdout.close.assert_called_once_with()
