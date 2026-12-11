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
"""Offline unit tests for :mod:`cop_ard_processor.structure`."""

from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest
import xarray as xr

from cop_ard_processor.structure import (
    check_ARD_outputs,
    check_attributes,
    check_coordinates,
    check_data,
    check_data_variables,
    check_dimensions,
    check_groups,
    check_map,
    check_structure,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# check_map
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("keyword", "expected_func"),
    [
        ("attributes", check_attributes),
        ("coords", check_coordinates),
        ("groups", check_groups),
        ("data_variables", check_data_variables),
        ("data", check_data),
        ("dimensions", check_dimensions),
    ],
)
def test_check_map_valid_keywords(keyword, expected_func):
    """Map every reserved structure keyword to its validator function."""
    assert check_map(keyword) is expected_func


def test_check_map_invalid_keyword_raises():
    """Raise ValueError when an unknown template keyword is requested."""
    with pytest.raises(ValueError, match="Invalid keyword in structure template"):
        check_map("unknown_keyword")


# ---------------------------------------------------------------------------
# check_attributes
# ---------------------------------------------------------------------------


def test_check_attributes_nominal_nested_and_list():
    """Validate nested dictionaries, LIST-indexed attributes, and optional keys."""
    attrs = {
        "title": "ARD",
        "meta": {"version": "1.0"},
        "history": [
            {"processor": "Ingestion"},
            {"processor": "Coregistration"},
        ],
    }
    template = {
        "title": {},
        "optional_key": {"optional": True},
        "meta": {"version": {}},
        "history": {
            "LIST0": {"processor": {}},
            "LIST1": {"processor": {}},
        },
    }
    dt = xr.DataTree(xr.Dataset(attrs=attrs))
    assert check_attributes(dt, template) == []


def test_check_attributes_non_dict_container():
    """Report an error when the attribute container itself is not a dict."""
    bad_container: Any = "not-a-dict"
    errors = check_attributes(bad_container, {"a": {}}, path="root")
    assert len(errors) == 1
    assert "not a valid dictionary" in errors[0]


def test_check_attributes_missing_extra_and_wrong_nested_type():
    """Detect missing required keys, extra keys, and non-dict nested values."""
    attrs = {"nested": "should-be-dict", "extra": 123}
    template = {
        "required_key": {},
        "nested": {"child": {}},
        "size": 10,
    }
    errors = check_attributes(attrs, template, allow_extra=False)
    assert any("Missing attribute key: required_key" in err for err in errors)
    assert any("Incorrect type for attribute key 'nested'" in err for err in errors)
    assert any("Unexpected extra attribute" in err and "extra" in err for err in errors)

    errors_allow_extra = check_attributes(attrs, template, allow_extra=True)
    assert not any("Unexpected extra attribute" in err for err in errors_allow_extra)


def test_check_attributes_list_index_error():
    """Report list access failures when LIST index is out of range."""
    attrs = {"items": [{"ok": True}]}
    template = {"items": {"LIST0": {"ok": {}}, "LIST5": {"ok": {}}}}
    errors = check_attributes(attrs, template)
    assert len(errors) == 1
    assert "Cannot access list index 'LIST5'" in errors[0]


# ---------------------------------------------------------------------------
# check_coordinates, check_data_variables, check_dimensions, check_groups
# ---------------------------------------------------------------------------


def _build_sample_datatree() -> xr.DataTree:
    """Build a small hierarchical DataTree for structural validation tests."""
    ds = xr.Dataset(
        data_vars={"signal": (("y", "x"), np.zeros((2, 3), dtype=np.float32))},
        coords={"y": [0, 1], "x": [10, 20, 30]},
        attrs={"version": "0.0.1"},
    )
    root = xr.DataTree(xr.Dataset(attrs={"product": "test"}))
    root["measurements"] = xr.DataTree(ds)
    return root


def test_check_coordinates_missing_optional_and_extra():
    """Validate required, optional, and unexpected coordinates."""
    dt = _build_sample_datatree()["measurements"]
    template = {
        "y": {"dimensions": {"y": {}}},
        "x": {"dimensions": {"x": {}}},
        "z": {"optional": True},
    }
    assert check_coordinates(dt, template) == []

    missing_errors = check_coordinates(dt, {"y": {}, "x": {}, "missing_coord": {}})
    assert any("Missing coordinate" in err and "missing_coord" in err for err in missing_errors)

    extra_errors = check_coordinates(dt, {"y": {}}, allow_extra=False)
    assert any("Unexpected extra coordinate" in err and "x" in err for err in extra_errors)
    assert check_coordinates(dt, {"y": {}}, allow_extra=True) == []


def test_check_data_variables_missing_optional_and_extra():
    """Validate required, optional, and unexpected data variables."""
    dt = _build_sample_datatree()["measurements"]
    template = {
        "signal": {"dimensions": {"y": {}, "x": {}}},
        "phase_iono": {"optional": True},
    }
    assert check_data_variables(dt, template) == []

    missing_errors = check_data_variables(dt, {"signal": {}, "required_var": {}})
    assert any("Missing data variable" in err and "required_var" in err for err in missing_errors)

    extra_errors = check_data_variables(dt, {}, allow_extra=False)
    assert any("Unexpected extra data variable" in err and "signal" in err for err in extra_errors)
    assert check_data_variables(dt, {}, allow_extra=True) == []


def test_check_dimensions_size_mismatch_missing_and_extra():
    """Validate dimension presence, expected sizes, and unexpected dimensions."""
    dt = _build_sample_datatree()["measurements"]
    assert check_dimensions(dt, {"y": {"size": 2}, "x": {"size": 3}, "z": {"optional": True}}) == []

    size_errors = check_dimensions(dt, {"y": {"size": 99}, "x": {"size": 3}})
    assert any("Incorrect size for dimension" in err and "expected 99, got 2" in err for err in size_errors)

    missing_errors = check_dimensions(dt, {"y": {}, "x": {}, "time": {}})
    assert any("Missing dimension" in err and "time" in err for err in missing_errors)

    extra_errors = check_dimensions(dt, {"y": {}}, allow_extra=False)
    assert any("Unexpected extra dimension" in err and "x" in err for err in extra_errors)


def test_check_groups_missing_optional_and_extra():
    """Validate child groups bidirectionally."""
    root = _build_sample_datatree()
    template = {
        "measurements": {
            "coords": {"y": {}, "x": {}},
            "data_variables": {"signal": {"dimensions": {"y": {}, "x": {}}}},
            "attributes": {"version": {}},
        },
        "optional_group": {"optional": True},
    }
    assert check_groups(root, template) == []

    missing_errors = check_groups(root, {"measurements": {}, "quality": {}})
    assert any("Missing group" in err and "quality" in err for err in missing_errors)

    extra_errors = check_groups(root, {}, allow_extra=False)
    assert any("Unexpected extra group" in err and "measurements" in err for err in extra_errors)
    assert check_groups(root, {}, allow_extra=True) == []


def test_check_data_validates_all_children():
    """Apply a shared schema to all immediate child nodes via check_data."""
    root = xr.DataTree()
    root["burst_0"] = xr.DataTree(xr.Dataset(attrs={"id": 0}))
    root["burst_1"] = xr.DataTree(xr.Dataset(attrs={"id": 1}))

    assert check_data(root, {"attributes": {"id": {}}}) == []

    errors = check_data(root, {"attributes": {"missing_attr": {}}}, allow_extra=True)
    assert len(errors) == 2
    assert any("burst_0/missing_attr" in err for err in errors)
    assert any("burst_1/missing_attr" in err for err in errors)


def test_check_structure_non_dict_template_returns_empty():
    """Return no errors when check_structure receives a non-dict template."""
    bad_template: Any = None
    assert check_structure(xr.DataTree(), bad_template) == []


# ---------------------------------------------------------------------------
# check_ARD_outputs
# ---------------------------------------------------------------------------


def test_check_ard_outputs_unsupported_product_id_raises():
    """Raise ValueError when product_id is neither CSLC nor GMLP."""
    with pytest.raises(ValueError, match="Unsupported product ID"):
        check_ARD_outputs(xr.DataTree(), "COP_ARD_UNKNOWN")


@pytest.mark.parametrize("product_id", ["COP_ARD_CSLC", "COP_ARD_GMLP"])
def test_check_ard_outputs_raises_on_invalid_tree(product_id):
    """Fail validation against the bundled YAML template for an empty DataTree."""
    with pytest.raises(ValueError, match="ARD DataTree structure validation failed"):
        check_ARD_outputs(xr.DataTree(), product_id)


def test_check_ard_outputs_passes_when_no_errors():
    """Succeed silently when check_structure reports no structural errors."""
    with patch("cop_ard_processor.structure.check_structure", return_value=[]) as mock_check:
        check_ARD_outputs(xr.DataTree(), "COP_ARD_CSLC", allow_extra=True)
    mock_check.assert_called_once()


def test_check_ard_outputs_missing_template_raises():
    """Raise FileNotFoundError if the resolved YAML template does not exist."""
    with patch.object(Path, "exists", return_value=False):
        with pytest.raises(FileNotFoundError, match="Structure template file not found"):
            check_ARD_outputs(xr.DataTree(), "COP_ARD_CSLC")
