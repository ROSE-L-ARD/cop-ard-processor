# Copyright 2026 B-Open
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Offline unit tests for :mod:`cop_ard_processor.breakpoints`."""

import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import xarray as xr
from eopf.exceptions.errors import EOConfigurationError, InvalidConfigurationError

from cop_ard_processor.breakpoints import _inspection_sandbox, resumable_breakpoint

pytestmark = pytest.mark.unit


class _FakeEOConfiguration:
    """Isolated EOConfiguration stub preventing global singleton side effects."""

    def __init__(self, values: dict[str, Any] | None = None) -> None:
        self._registered_params: dict[str, Any] = {}
        self._values: dict[str, Any] = dict(values or {})

    def register_requested_parameter(
        self,
        name: str,
        default_value: Any = False,
        param_is_optional: bool = True,
        description: str | None = None,
    ) -> None:
        self._registered_params[name] = {
            "default_value": default_value,
            "param_is_optional": param_is_optional,
            "description": description,
        }

    def get(self, key: str, default: Any = None) -> Any:
        return self._values.get(key, default)


# ---------------------------------------------------------------------------
# _inspection_sandbox
# ---------------------------------------------------------------------------


def test_inspection_sandbox_calls_ipython_embed(monkeypatch):
    """Invoke IPython.embed when IPython is importable."""
    mock_embed = MagicMock()
    monkeypatch.setitem(sys.modules, "IPython", SimpleNamespace(embed=mock_embed))

    _inspection_sandbox({"slcs": xr.DataTree()}, "unit_a", MagicMock())
    mock_embed.assert_called_once_with()


def test_inspection_sandbox_warns_when_ipython_missing(monkeypatch):
    """Log a warning instead of failing when IPython is not installed."""
    monkeypatch.setitem(sys.modules, "IPython", None)
    mock_logger = MagicMock()

    _inspection_sandbox({"slcs": xr.DataTree()}, "unit_a", mock_logger)
    mock_logger.warning.assert_called_once()
    assert "IPython package not available" in mock_logger.warning.call_args.args[0]


# ---------------------------------------------------------------------------
# Registration validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reserved", ["activate_all", "folder", "persist"])
def test_resumable_breakpoint_rejects_reserved_identifiers(reserved):
    """Raise InvalidConfigurationError for reserved breakpoint names."""
    with pytest.raises(InvalidConfigurationError):
        resumable_breakpoint(identifier=reserved)


def test_resumable_breakpoint_rejects_duplicate_registration(monkeypatch):
    """Raise EOConfigurationError if the same identifier is registered twice."""
    fake_cfg = _FakeEOConfiguration()
    monkeypatch.setattr("cop_ard_processor.breakpoints.EOConfiguration", lambda: fake_cfg)

    resumable_breakpoint(identifier="dup_unit")
    with pytest.raises(EOConfigurationError, match="already registered"):
        resumable_breakpoint(identifier="dup_unit")


# ---------------------------------------------------------------------------
# Deactivated & inspection-only execution
# ---------------------------------------------------------------------------


def test_breakpoint_deactivated_runs_function_and_optional_inspection(monkeypatch):
    """Run wrapped callable directly when breakpoint is off; trigger sandbox if inspection is on."""
    fake_cfg = _FakeEOConfiguration(
        {
            "breakpoints__unit_off": False,
            "inspections__unit_off": True,
        }
    )
    monkeypatch.setattr("cop_ard_processor.breakpoints.EOConfiguration", lambda: fake_cfg)

    calls = 0

    @resumable_breakpoint(identifier="unit_off")
    def _run() -> dict[str, xr.DataTree]:
        nonlocal calls
        calls += 1
        return {"out": xr.DataTree()}

    with patch("cop_ard_processor.breakpoints._inspection_sandbox") as mock_sandbox:
        res = _run()

    assert calls == 1
    assert "out" in res
    mock_sandbox.assert_called_once()


# ---------------------------------------------------------------------------
# Activated cache miss, validation, writing, and error handling
# ---------------------------------------------------------------------------


def test_breakpoint_activated_cache_miss_writes_output(monkeypatch, tmp_path):
    """Execute function on cache miss and persist outputs via writers dispatcher."""
    fake_cfg = _FakeEOConfiguration(
        {
            "breakpoints__unit_write": True,
            "breakpoints__folder": str(tmp_path),
            "breakpoints__storage_options": None,
        }
    )
    monkeypatch.setattr("cop_ard_processor.breakpoints.EOConfiguration", lambda: fake_cfg)

    @resumable_breakpoint(identifier="unit_write")
    def _run() -> dict[str, xr.DataTree]:
        return {"slcs": xr.DataTree()}

    with patch("cop_ard_processor.breakpoints.TypeFunctionWritersDispatcher.handle_value") as mock_write:
        res = _run()

    assert "slcs" in res
    mock_write.assert_called_once()
    assert (tmp_path / "unit_write").is_dir()


def test_breakpoint_default_folder_uses_cwd(monkeypatch, tmp_path):
    """Fall back to <cwd>/breakpoints/<identifier> when breakpoints__folder is unset."""
    monkeypatch.chdir(tmp_path)
    fake_cfg = _FakeEOConfiguration({"breakpoints__unit_cwd": True})
    monkeypatch.setattr("cop_ard_processor.breakpoints.EOConfiguration", lambda: fake_cfg)

    @resumable_breakpoint(identifier="unit_cwd")
    def _run() -> dict[str, xr.DataTree]:
        return {"slcs": xr.DataTree()}

    with patch("cop_ard_processor.breakpoints.TypeFunctionWritersDispatcher.handle_value") as mock_write:
        _run()

    mock_write.assert_called_once()
    assert (tmp_path / "breakpoints" / "unit_cwd").is_dir()


def test_breakpoint_remote_folder_touches_placeholder(monkeypatch):
    """Create placeholder.txt when the breakpoint folder is non-local."""
    fake_cfg = _FakeEOConfiguration(
        {
            "breakpoints__unit_remote": True,
            "breakpoints__folder": "s3://bucket/bp",
        }
    )
    monkeypatch.setattr("cop_ard_processor.breakpoints.EOConfiguration", lambda: fake_cfg)

    mock_folder = MagicMock()
    mock_folder.islocal.return_value = False
    mock_folder.glob.return_value = []
    mock_placeholder = MagicMock()
    mock_folder.__truediv__.return_value = mock_placeholder

    @resumable_breakpoint(identifier="unit_remote")
    def _run() -> dict[str, xr.DataTree]:
        return {"slcs": xr.DataTree()}

    with (
        patch("cop_ard_processor.breakpoints.AnyPath.cast", return_value=mock_folder),
        patch("cop_ard_processor.breakpoints.TypeFunctionWritersDispatcher.handle_value"),
    ):
        _run()

    mock_folder.__truediv__.assert_called_with("placeholder.txt")
    mock_placeholder.touch.assert_called_once_with()


def test_breakpoint_invalid_outputs_raise_value_error(monkeypatch, tmp_path):
    """Reject non-dict outputs and dicts containing non-DataTree values."""
    fake_cfg = _FakeEOConfiguration(
        {
            "breakpoints__activate_all": True,
            "breakpoints__folder": str(tmp_path),
        }
    )
    monkeypatch.setattr("cop_ard_processor.breakpoints.EOConfiguration", lambda: fake_cfg)

    @resumable_breakpoint(identifier="bad_non_dict")
    def _non_dict() -> list[int]:
        return [1, 2, 3]

    @resumable_breakpoint(identifier="bad_val_type")
    def _bad_val() -> dict[str, str]:
        return {"slcs": "not-a-datatree"}

    with pytest.raises(ValueError, match="Only dict breakpoint outputs are supported"):
        _non_dict()

    with pytest.raises(ValueError, match="Only DataTrees allowed as breakpoint dict values"):
        _bad_val()


def test_breakpoint_write_failure_is_logged_and_reraised(monkeypatch, tmp_path):
    """Log an error and propagate exceptions raised while writing a breakpoint."""
    fake_cfg = _FakeEOConfiguration(
        {
            "breakpoints__unit_fail_write": True,
            "breakpoints__folder": str(tmp_path),
        }
    )
    monkeypatch.setattr("cop_ard_processor.breakpoints.EOConfiguration", lambda: fake_cfg)

    @resumable_breakpoint(identifier="unit_fail_write")
    def _run() -> dict[str, xr.DataTree]:
        return {"slcs": xr.DataTree()}

    with (
        patch(
            "cop_ard_processor.breakpoints.TypeFunctionWritersDispatcher.handle_value",
            side_effect=RuntimeError("disk full"),
        ),
        patch("cop_ard_processor.breakpoints.logger") as mock_logger,
    ):
        with pytest.raises(RuntimeError, match="disk full"):
            _run()

    mock_logger.error.assert_called_once()


# ---------------------------------------------------------------------------
# Activated cache hit & inspection persistence
# ---------------------------------------------------------------------------


def test_breakpoint_cache_hit_skips_execution_and_populates_optionals(monkeypatch, tmp_path):
    """Restore DataTrees from existing Zarr files, skip execution, and populate optional outputs."""
    bp_dir = tmp_path / "unit_hit"
    (bp_dir / "breakpoint_unit_hit_slcs_None.zarr").mkdir(parents=True)

    fake_cfg = _FakeEOConfiguration(
        {
            "breakpoints__unit_hit": True,
            "breakpoints__folder": str(tmp_path),
        }
    )
    monkeypatch.setattr("cop_ard_processor.breakpoints.EOConfiguration", lambda: fake_cfg)

    called = False

    @resumable_breakpoint(identifier="unit_hit", expected_outputs=1, optional_outputs=["optional_key"])
    def _run() -> dict[str, xr.DataTree]:
        nonlocal called
        called = True
        return {"slcs": xr.DataTree()}

    restored_tree = xr.DataTree()
    with (
        patch("cop_ard_processor.breakpoints.xr.open_datatree", return_value=restored_tree) as mock_open,
        patch("cop_ard_processor.breakpoints.TypeFunctionWritersDispatcher.handle_value") as mock_write,
    ):
        res = _run()

    assert called is False
    mock_open.assert_called_once()
    mock_write.assert_not_called()
    assert res["slcs"] is restored_tree
    assert res["optional_key"] is None


def test_breakpoint_cache_hit_with_inspection_persist_rewrites(monkeypatch, tmp_path):
    """Re-persist restored outputs when both inspection and persist flags are enabled."""
    bp_dir = tmp_path / "unit_persist"
    (bp_dir / "breakpoint_unit_persist_slcs_None.zarr").mkdir(parents=True)

    fake_cfg = _FakeEOConfiguration(
        {
            "breakpoints__unit_persist": True,
            "breakpoints__folder": str(tmp_path),
            "inspections__activate_all": True,
            "inspections__persist_all": True,
        }
    )
    monkeypatch.setattr("cop_ard_processor.breakpoints.EOConfiguration", lambda: fake_cfg)

    @resumable_breakpoint(identifier="unit_persist", expected_outputs=1)
    def _run() -> dict[str, xr.DataTree]:
        raise AssertionError("Should not execute on cache hit")

    with (
        patch("cop_ard_processor.breakpoints.xr.open_datatree", return_value=xr.DataTree()),
        patch("cop_ard_processor.breakpoints._inspection_sandbox") as mock_sandbox,
        patch("cop_ard_processor.breakpoints.TypeFunctionWritersDispatcher.handle_value") as mock_write,
    ):
        res = _run()

    assert "slcs" in res
    mock_sandbox.assert_called_once()
    mock_write.assert_called_once()
