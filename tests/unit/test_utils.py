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
"""Offline unit tests for :mod:`cop_ard_processor.utils`."""

import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
import xarray as xr
from eopf.computing.types import AuxiliaryDataFile

from cop_ard_processor.utils import (
    _extract_reference_history,
    _get_slcs_path,
    _is_multiburst,
    _json_safe,
    check_output,
    get_adf,
    get_config,
    get_instrument_mode,
    get_wdir_dynamic,
    get_wdir_static,
    log_processing_parameters,
    log_time,
    read_input_from_kwargs,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Logging and small helpers
# ---------------------------------------------------------------------------


def test_log_time_logs_start_and_completion():
    """Emit start/completion timing logs and preserve return value."""
    mock_logger = MagicMock()

    @log_time("Sample Block", mock_logger)
    def _sample(x: int) -> int:
        return x * 2

    assert _sample(21) == 42
    assert _sample.__name__ == "_sample"
    assert mock_logger.info.call_count == 2
    assert "Started : Sample Block" in mock_logger.info.call_args_list[0].args[0]
    assert "Completed : Sample Block" in mock_logger.info.call_args_list[1].args[0]


def test_get_slcs_path():
    """Build the standardized dynamic SLC path."""
    assert _get_slcs_path("/tmp/dynamic") == os.path.join("/tmp/dynamic", "slcs")


def test_is_multiburst():
    """Detect multiburst DataTrees by presence of the 'bursts' group."""
    single = xr.DataTree()
    assert _is_multiburst(single) is False

    multi = xr.DataTree()
    multi["bursts"] = xr.DataTree()
    assert _is_multiburst(multi) is True


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"x": 10}, '{"x": 10}'),
        ([1, 2], "[1, 2]"),
        ((3, 4), "[3, 4]"),
        ("plain", "plain"),
        (42, 42),
        (None, None),
    ],
)
def test_json_safe(raw, expected):
    """Serialize collections to JSON strings and keep primitives unchanged."""
    assert _json_safe(raw) == expected


def test_log_processing_parameters_filters_metadata_and_decodes_json():
    """Filter global metadata by default and pretty-print JSON-encoded values."""
    mock_logger = MagicMock()
    params = {
        "mode": "IW",
        "chunks": json.dumps({"y": 100, "x": 100}),
        "bad_json": "{not-valid-json",
        "facility": "ESA",
        "atbd_link": "https://example.org",
    }

    class DummyUnit:
        pass

    log_processing_parameters(params, DummyUnit(), mock_logger, show_global_metadata=False)
    msg_filtered = mock_logger.debug.call_args.args[0]
    assert "[DummyUnit]" in msg_filtered
    assert '"mode": "IW"' in msg_filtered
    assert '"y": 100' in msg_filtered
    assert '"bad_json": "{not-valid-json"' in msg_filtered
    assert "atbd_link" not in msg_filtered
    assert "facility" not in msg_filtered

    log_processing_parameters(params, "CustomUnit", mock_logger, show_global_metadata=True)
    msg_full = mock_logger.debug.call_args.args[0]
    assert "[CustomUnit]" in msg_full
    assert '"facility": "ESA"' in msg_full


# ---------------------------------------------------------------------------
# Configuration, ADFs, and working directories
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["IW", "EW", "SM", "ROSEL", "SAOCOM"])
def test_get_config_valid_modes(mode):
    """Load the baseline configuration section for each supported sensor/mode."""
    cfg = get_config(mode)
    assert "Global" in cfg
    assert "Ingestion" in cfg
    assert "Coregistration" in cfg


def test_get_config_unknown_mode_raises():
    """Raise KeyError when an unsupported mode is requested from CONFIG.json."""
    with pytest.raises(KeyError):
        get_config("NON_EXISTENT_MODE")


def test_get_adf_extracts_storage_options_and_ensure_local():
    """Pass storage_options to Path and invoke ensure_local when requested."""
    adf = SimpleNamespace(path="s3://bucket/file.nc", adf_params={"storage_options": {"anon": True}})
    with patch("cop_ard_processor.utils.Path") as mock_path_cls:
        mock_instance = MagicMock()
        mock_instance.ensure_local.return_value = "local_path"
        mock_path_cls.return_value = mock_instance

        res = get_adf(adf, ensure_local=True)

    mock_path_cls.assert_called_once_with(path="s3://bucket/file.nc", storage_options={"anon": True})
    mock_instance.ensure_local.assert_called_once_with()
    assert res == "local_path"


def test_get_wdir_static_nominal_and_errors():
    """Return static/dynamic REFDB paths and validate missing inputs."""
    with pytest.raises(ValueError, match="got None"):
        get_wdir_static(None)

    with pytest.raises(KeyError, match="REFDB"):
        get_wdir_static({})

    adfs = {"REFDB": AuxiliaryDataFile(name="REFDB", path="/data/work")}
    static_dir, dynamic_dir, storage_opts = get_wdir_static(adfs)
    assert static_dir == "/data/work/reference_db_static"
    assert dynamic_dir == "/data/work/reference_db_dynamic"
    assert storage_opts is None


def test_get_wdir_dynamic_resolves_storage_options_and_creates_dir():
    """Resolve temporary directory and create it with S3 storage options."""
    mock_config = MagicMock()
    mock_config.get.return_value = "my-s3-alias"

    mock_temp_root = MagicMock()
    mock_temp_sub = MagicMock()
    mock_temp_sub.url = "/tmp/eopf_temp/custom"
    mock_temp_root.__truediv__.return_value = mock_temp_sub

    mock_temp_folder = MagicMock()
    mock_temp_folder.get.return_value = mock_temp_root

    with (
        patch("cop_ard_processor.utils.EOConfiguration", return_value=mock_config),
        patch("cop_ard_processor.utils.EOTemporaryFolder", return_value=mock_temp_folder),
        patch("cop_ard_processor.utils.resolve_storage_options", return_value={"storage_options": {"anon": True}}),
        patch("cop_ard_processor.utils.makedirs") as mock_makedirs,
    ):
        wdir, storage_opts = get_wdir_dynamic("custom")

    assert wdir.endswith("/custom")
    assert storage_opts == {"anon": True}
    mock_makedirs.assert_called_once_with(wdir, exist_ok=True, storage_options={"anon": True})


def test_read_input_from_kwargs_keeps_safe_and_reads_zarr():
    """Keep .SAFE paths as strings and load non-SAFE stores via read()."""
    sentinel_obj = MagicMock()
    with patch("cop_ard_processor.utils.read", return_value=sentinel_obj) as mock_read:
        single = read_input_from_kwargs({"slcs_path": "/data/S1A_IW.SAFE"})
        assert single == ["/data/S1A_IW.SAFE"]
        mock_read.assert_not_called()

        mixed = read_input_from_kwargs(
            {
                "slcs_path": ["/data/S1A_IW.SAFE", "/data/preproc.zarr"],
                "storage_options_slc": {"anon": True},
            }
        )
        assert mixed == ["/data/S1A_IW.SAFE", sentinel_obj]
        mock_read.assert_called_once_with(
            "/data/preproc.zarr",
            consolidate_metadata=False,
            storage_options={"anon": True},
        )


# ---------------------------------------------------------------------------
# Instrument mode detection, output checks, and reference history
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("file_path", "expected_mode"),
    [
        ("/data/S1A_IW_SLC__1SDV_20230727.SAFE/", "IW"),
        ("/data/S1A_EW_SLC__1SDV_20230727.SAFE", "EW"),
        ("/data/S1A_S3_SLC__1SDV_20230727.SAFE", "SM"),
        ("/data/RL_ISLC_20260101.zarr", "ROSEL"),
        ("/data/SAOCOM_1A_EOSSP_20250101.xemt", "SAOCOM"),
    ],
)
def test_get_instrument_mode_valid(file_path, expected_mode):
    """Detect sensor/acquisition mode from filenames."""
    assert get_instrument_mode([file_path]) == expected_mode


def test_get_instrument_mode_errors():
    """Reject empty lists, unknown filenames, and mixed modes."""
    with pytest.raises(ValueError, match="cannot be empty"):
        get_instrument_mode([])

    with pytest.raises(ValueError, match="Unable to identify"):
        get_instrument_mode(["/data/unknown_product.dat"])

    with pytest.raises(ValueError, match="Mixed instrument modes"):
        get_instrument_mode(["/data/S1A_IW_SLC.SAFE", "/data/S1A_EW_SLC.SAFE"])


def test_check_output_logs_nan_and_skips_excluded_vars():
    """Log critical warning for NaNs while ignoring excluded variable names."""
    dt = xr.DataTree()
    dt["prod"] = xr.DataTree()
    dt["prod"]["measurements"] = xr.DataTree(
        xr.Dataset(
            {
                "cslc": ("x", [1.0, np.nan]),
                "gamma0": ("x", [np.nan, 2.0]),
                "clean": ("x", [1.0, 2.0]),
            }
        )
    )

    with patch("cop_ard_processor.utils.logger") as mock_logger:
        check_output(dt)

    mock_logger.critical.assert_called_once_with("prod/measurements/cslc has nan values")


def test_extract_reference_history_single_and_multiburst():
    """Extract sorted current and stable reference IDs for single-burst and multiburst trees."""
    cstack_scalar = xr.DataTree(
        xr.Dataset(
            data_vars={"v": ("x", [1.0])},
            coords={"acquisition_date": "2023-07-27"},
            attrs={
                "processing_history": {
                    "current_reference": ["2023-07-15"],
                    "stable_reference": ["2023-01-01"],
                }
            },
        )
    )
    single_ref = xr.DataTree()
    single_ref["measurements"] = xr.DataTree()
    single_ref["measurements"]["cstack"] = cstack_scalar

    hist_without_last = _extract_reference_history(single_ref, include_last_acquisition=False)
    assert hist_without_last == {
        "current_reference_ids": ["2023-07-15"],
        "stable_reference_ids": ["2023-01-01"],
    }

    hist_with_last = _extract_reference_history(single_ref, include_last_acquisition=True)
    assert hist_with_last == {
        "current_reference_ids": ["2023-07-15", "2023-07-27"],
        "stable_reference_ids": ["2023-01-01"],
    }

    cstack_1d = xr.DataTree(
        xr.Dataset(
            data_vars={"v": ("x", [1.0])},
            coords={"acquisition_date": ("acquisition_id", ["2023-08-08"])},
            attrs={
                "processing_history": {
                    "current_reference": ["2023-07-27"],
                    "stable_reference": ["2023-01-01"],
                }
            },
        )
    )
    multiburst_ref = xr.DataTree()
    multiburst_ref["bursts"] = xr.DataTree()
    multiburst_ref["bursts"]["b0"] = xr.DataTree()
    multiburst_ref["bursts"]["b0"]["measurements"] = xr.DataTree()
    multiburst_ref["bursts"]["b0"]["measurements"]["cstack"] = cstack_1d

    mb_hist = _extract_reference_history(multiburst_ref, include_last_acquisition=True)
    assert mb_hist == {
        "current_reference_ids": {"b0": ["2023-07-27", "2023-08-08"]},
        "stable_reference_ids": {"b0": ["2023-01-01"]},
    }
