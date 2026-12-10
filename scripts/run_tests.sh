#!/usr/bin/env bash

# Exit immediately if an uninitialized variable is accessed
set -u

# ==============================================================================
# SCRIPT PARAMETERS & ARGUMENT PARSING
# ==============================================================================

TEST_NAME=""
RUN_REFERENCE=true   # Default behavior: run REFERENCE if present
DRY_RUN=false        # Default behavior: execute tests normally
START_FROM=""        # Optional: test name from which to start/restart execution

usage() {
    cat << EOF
Usage: $0 <TEST_NAME> [OPTIONS]

Options:
  --skip-reference, --no-ref, --skip-ref
      Skip executing REFERENCE.py if present (default: run it)
  --with-reference, --ref
      Include REFERENCE.py if present (default)
  --dry-run, --dry
      Show which tests would be executed or skipped without running them
      or modifying any files
  --start-from <TEST>, --from <TEST>, --restart-from <TEST>
      Start/restart execution from the specified test name (e.g., 2023-08-08)
  -h, --help
      Show this help message

Examples:
  $0 TC-ST-FUNC-009
  $0 SURAT_LOCAL --skip-ref
  $0 SURAT_LOCAL --skip-ref --dry-run
  $0 SURAT_LOCAL --start-from 2023-08-08
  $0 SURAT_LOCAL --start-from 2023-08-08 --dry-run
EOF
}

# Parse flags and positional arguments
while [[ $# -gt 0 ]]; do
    case "$1" in
        --skip-reference|--no-ref|--skip-ref)
            RUN_REFERENCE=false
            shift
            ;;
        --with-reference|--ref)
            RUN_REFERENCE=true
            shift
            ;;
        --dry-run|--dry)
            DRY_RUN=true
            shift
            ;;
        --start-from|--from|--restart-from)
            if [[ $# -lt 2 ]] || [[ "$2" == -* ]]; then
                echo "Error: Option '$1' requires a test name argument."
                exit 1
            fi
            START_FROM="$2"
            shift 2
            ;;
        --start-from=*|--from=*|--restart-from=*)
            START_FROM="${1#*=}"
            if [ -z "$START_FROM" ]; then
                echo "Error: Option '${1%%=*}' requires a non-empty test name argument."
                exit 1
            fi
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        -*)
            echo "Error: Unknown option '$1'"
            usage
            exit 1
            ;;
        *)
            if [ -z "$TEST_NAME" ]; then
                TEST_NAME="$1"
            else
                echo "Error: Unknown argument or multiple test names supplied: '$1'"
                exit 1
            fi
            shift
            ;;
    esac
done

# Check if the test name argument was supplied
if [ -z "$TEST_NAME" ]; then
    usage
    exit 1
fi

# Normalize START_FROM if the user passed a filename/path (e.g., 2023-08-08.py or 2023-08-08.yaml)
if [ -n "$START_FROM" ]; then
    START_FROM=$(basename "$START_FROM")
    START_FROM="${START_FROM%.py}"
    START_FROM="${START_FROM%.yaml}"
fi

# Set up directory paths relative to the project root
LAUNCH_DIR="tests/vt/launch/$TEST_NAME"
TRIGGER_DIR="tests/vt/triggering/$TEST_NAME"
LOG_DIR="logs/$TEST_NAME"
INPUT_DATA_DIR="/data/scratch/external/DATA-ROSEL"

# Track active resources for safe cleanup on exit or Ctrl+C
ACTIVE_YAML_FILE=""
PODMAN_CMD=""
COMPOSE_FILE=""

cleanup() {
    if [ -n "$ACTIVE_YAML_FILE" ] && [ -f "${ACTIVE_YAML_FILE}.bak" ]; then
        mv "${ACTIVE_YAML_FILE}.bak" "$ACTIVE_YAML_FILE"
        ACTIVE_YAML_FILE=""
    fi
    if [ -n "$PODMAN_CMD" ] && [ -n "$COMPOSE_FILE" ]; then
        $PODMAN_CMD -f "$COMPOSE_FILE" down
    fi
}
trap cleanup EXIT

# Validate that the requested test folder exists in the launch directory
if [ ! -d "$LAUNCH_DIR" ]; then
    echo "Error: Launch folder '$LAUNCH_DIR' does not exist."
    exit 1
fi

# Ensure output log directory and input scratch directory exist (skip filesystem changes in dry-run)
if [ "$DRY_RUN" = false ]; then
    mkdir -p "$LOG_DIR"
    mkdir -p "$INPUT_DATA_DIR"
fi

# ==============================================================================
# SPECIAL HANDLING: TC-ST-FUNC-003 (Start Podman Compose Dask Cluster)
# ==============================================================================
if [ "$DRY_RUN" = false ] && { [ "$TEST_NAME" = "TC-ST-FUNC-003" ] || [ "$TEST_NAME" = "TC-ST-003" ]; }; then
    echo "=========================================="
    echo "Starting Dask cluster via Podman Compose for $TEST_NAME..."
    echo "=========================================="
    COMPOSE_FILE="$LAUNCH_DIR/docker-compose.yml"

    # Write docker-compose.yml template if not present in launch directory
    if [ ! -f "$COMPOSE_FILE" ]; then
        cat << 'EOF' > "$COMPOSE_FILE"
x-base-node: &base-node
  image: localhost/cop-ard-processor:latest
  pull_policy: missing
  user: root
  shm_size: "2gb"
  volumes:
    - /data/SENTINEL1/SURAT:/data/SENTINEL1/SURAT:z

x-worker-node: &worker-node
  <<: *base-node
  depends_on:
    scheduler:
      condition: service_started
  deploy:
    resources:
      limits:
        cpus: "4"
        memory: 32G

services:
  scheduler:
    <<: *base-node
    command: dask scheduler
    ports:
      - "127.0.0.1:8786:8786"
      - "127.0.0.1:8787:8787"

  worker-1:
    <<: *worker-node
    command: dask worker tcp://scheduler:8786 --nworkers 4 --nthreads 1 --memory-limit 8GB

  worker-2:
    <<: *worker-node
    command: dask worker tcp://scheduler:8786 --nworkers 4 --nthreads 1 --memory-limit 8GB
EOF
    fi

    # Determine whether 'podman compose' or 'podman-compose' is available
    if podman compose version &>/dev/null; then
        PODMAN_CMD="podman compose"
    elif command -v podman-compose &>/dev/null; then
        PODMAN_CMD="podman-compose"
    else
        echo "Error: Neither 'podman compose' nor 'podman-compose' binary was found."
        exit 1
    fi

    echo "Spinning up Podman Compose services..."
    $PODMAN_CMD -f "$COMPOSE_FILE" up -d

    echo "Waiting for Dask scheduler (127.0.0.1:8786) to become ready..."
    until python3 -c "import socket; s = socket.socket(); s.connect(('127.0.0.1', 8786))" 2>/dev/null; do
        sleep 2
    done
    echo "✓ Dask cluster is active and healthy."
fi

# ==============================================================================
# 1. BUILD ORDERED TEST LIST
# ==============================================================================

TEST_LIST=()

# Append 'REFERENCE' first ONLY if enabled by flag AND REFERENCE.py exists
if [ "$RUN_REFERENCE" = true ] && [ -f "$LAUNCH_DIR/REFERENCE.py" ]; then
    TEST_LIST+=("REFERENCE")
elif [ "$RUN_REFERENCE" = false ] && [ -f "$LAUNCH_DIR/REFERENCE.py" ]; then
    echo "ℹ REFERENCE.py found but skipped due to --skip-reference flag."
fi

if [ "$TEST_NAME" = "TC-ST-FUNC-014" ] || [ "$TEST_NAME" = "TC-ST-014" ]; then
    # SPECIAL HANDLING: TC-ST-FUNC-014 runs REFERENCE.py first (if present), then run.sh
    if [ -f "$LAUNCH_DIR/run.sh" ]; then
        TEST_LIST+=("run")
    else
        echo "Error: Launch script '$LAUNCH_DIR/run.sh' not found for $TEST_NAME."
        exit 1
    fi
else
    # Check if TRIGGER_DIR contains mod_*.yaml files or custom YAMLs that don't match launch python files
    MOD_YAML_COUNT=$(find "$TRIGGER_DIR" -maxdepth 1 -name "mod_*.yaml" 2>/dev/null | wc -l)

    PY_FILES=()
    while IFS= read -r file; do
        [ -z "$file" ] && continue
        base=$(basename "$file" .py)
        if [ "$base" != "REFERENCE" ]; then
            PY_FILES+=("$base")
        fi
    done < <(find "$LAUNCH_DIR" -maxdepth 1 -name "*.py" 2>/dev/null | sort)

    if [ "$MOD_YAML_COUNT" -gt 0 ] || { [ ${#PY_FILES[@]} -eq 1 ] && [ ! -f "$TRIGGER_DIR/${PY_FILES[0]}.yaml" ]; }; then
        # Drive execution queue by YAML files in TRIGGER_DIR
        while IFS= read -r yfile; do
            [ -z "$yfile" ] && continue
            ybase=$(basename "$yfile" .yaml)
            if [ "$ybase" != "REFERENCE" ]; then
                TEST_LIST+=("$ybase")
            fi
        done < <(find "$TRIGGER_DIR" -maxdepth 1 -name "*.yaml" 2>/dev/null | sort)
    else
        # Drive execution queue by .py files in LAUNCH_DIR
        for pbase in "${PY_FILES[@]}"; do
            TEST_LIST+=("$pbase")
        done
    fi
fi

# Fail early if no test files were detected in the queue
if [ ${#TEST_LIST[@]} -eq 0 ]; then
    echo "Error: No test files selected for execution in $LAUNCH_DIR"
    exit 1
fi

# Apply --start-from slicing if requested
if [ -n "$START_FROM" ]; then
    START_IDX=-1
    for i in "${!TEST_LIST[@]}"; do
        if [ "${TEST_LIST[$i]}" = "$START_FROM" ]; then
            START_IDX=$i
            break
        fi
    done

    if [ "$START_IDX" -eq -1 ]; then
        echo "Error: --start-from target '$START_FROM' was not found in the execution queue."
        echo "Available tests:"
        for t in "${TEST_LIST[@]}"; do
            echo "  - $t"
        done
        exit 1
    fi

    if [ "$START_IDX" -gt 0 ]; then
        echo "ℹ Skipping $START_IDX test(s) prior to '$START_FROM'."
        TEST_LIST=("${TEST_LIST[@]:$START_IDX}")
    fi
fi

echo "=========================================="
echo "Running test suite for: $TEST_NAME"
echo "Run REFERENCE: $RUN_REFERENCE"
echo "Dry run:       $DRY_RUN"
if [ -n "$START_FROM" ]; then
    echo "Start from:    $START_FROM"
fi
echo "Execution queue:"
for t in "${TEST_LIST[@]}"; do
    echo "  - $t"
done
echo "=========================================="

# Track dry-run summary statistics
DRY_WILL_RUN=()
DRY_WILL_SKIP=()
DRY_WILL_FAIL=()

# ==============================================================================
# 2. MAIN TEST EXECUTION LOOP
# Process each test file sequentially
# ==============================================================================

for TEST_BASE in "${TEST_LIST[@]}"; do
    # --------------------------------------------------------------------------
    # Determine PY_FILE & YAML_FILE dynamically
    # --------------------------------------------------------------------------
    if [ "$TEST_BASE" = "run" ]; then
        PY_FILE=""
    elif [ -f "$LAUNCH_DIR/${TEST_BASE}.py" ]; then
        PY_FILE="$LAUNCH_DIR/${TEST_BASE}.py"
    elif [ -f "$LAUNCH_DIR/${TEST_NAME}.py" ]; then
        PY_FILE="$LAUNCH_DIR/${TEST_NAME}.py"
    else
        PY_FILE=$(find "$LAUNCH_DIR" -maxdepth 1 -name "*.py" ! -name "REFERENCE.py" 2>/dev/null | sort | head -n 1)
    fi

    if [ -f "$TRIGGER_DIR/${TEST_BASE}.yaml" ]; then
        YAML_FILE="$TRIGGER_DIR/${TEST_BASE}.yaml"
    elif [ -f "$TRIGGER_DIR/${TEST_NAME}.yaml" ]; then
        YAML_FILE="$TRIGGER_DIR/${TEST_NAME}.yaml"
    else
        YAML_FILE=$(find "$TRIGGER_DIR" -maxdepth 1 -name "*.yaml" ! -name "REFERENCE.yaml" 2>/dev/null | sort | head -n 1)
    fi

    LOG_FILE="$LOG_DIR/${TEST_BASE}.log"

    echo ""
    if [ "$DRY_RUN" = true ]; then
        echo ">>> [DRY-RUN] Inspecting: $TEST_BASE"
    else
        echo ">>> Starting execution: $TEST_BASE"
    fi

    PARSE_OUT=""
    HAS_CHANGES="False"
    ALL_OUTPUTS_EXIST="False"
    REF_DATE_ERROR=""

    if [ -n "$YAML_FILE" ] && [ -f "$YAML_FILE" ]; then
        # Execute inline Python script via 'uv run' to parse YAML paths, check output
        # existence (both local and S3), and validate REFDB current_reference dates
        PARSE_OUT=$(uv run python - "$YAML_FILE" "$INPUT_DATA_DIR" "$DRY_RUN" "$TEST_BASE" << 'EOF'
import datetime
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import yaml

yaml_path = sys.argv[1]
input_base_dir = sys.argv[2]
dry_run = sys.argv[3].lower() == "true"
test_base = sys.argv[4]


def s3_to_rclone(s3_url):
    """Convert s3://bucket/path into bucket:bucket/path for rclone remote syntax."""
    if isinstance(s3_url, str) and s3_url.startswith("s3://"):
        path_without_scheme = s3_url[5:]
        parts = path_without_scheme.split("/", 1)
        bucket = parts[0]
        return f"{bucket}:{path_without_scheme}"
    return s3_url


def check_s3_exists(rclone_dst):
    """Check if an S3 target (file or directory) exists using rclone lsf."""
    try:
        res = subprocess.run(
            ["rclone", "lsf", rclone_dst],
            capture_output=True,
            text=True,
            check=False,
        )
        return res.returncode == 0 and len(res.stdout.strip()) > 0
    except Exception:
        return False


def check_local_exists(local_path):
    """Check if a local output (file or non-empty directory such as a Zarr store) exists."""
    if not local_path or not os.path.exists(local_path):
        return False
    if os.path.isdir(local_path):
        try:
            with os.scandir(local_path) as it:
                return any(it)
        except OSError:
            return False
    return os.path.getsize(local_path) > 0


def parse_input_item(item, input_base_dir):
    """Handle both dataset directories (.SAFE) and files inside product folders (.xemt, .xml, etc.)."""
    clean_item = item.rstrip("/")
    ext = os.path.splitext(clean_item)[1].lower()

    if ext in [".xemt", ".xml", ".hdr", ".nc"]:
        s3_parent = os.path.dirname(clean_item)
        parent_name = os.path.basename(s3_parent)
        file_name = os.path.basename(clean_item)

        local_parent = os.path.join(input_base_dir, parent_name)
        local_file = os.path.join(local_parent, file_name)

        return {
            "s3": item,
            "rclone_src": s3_to_rclone(s3_parent),
            "rclone_dst": local_parent,
            "local_yaml_path": local_file,
            "local_cleanup_path": local_parent,
        }
    else:
        base_name = os.path.basename(clean_item)
        local_path = os.path.join(input_base_dir, base_name)
        return {
            "s3": item,
            "rclone_src": s3_to_rclone(item),
            "rclone_dst": local_path,
            "local_yaml_path": local_path,
            "local_cleanup_path": local_path,
        }


def parse_date_from_text(text):
    """Extract a datetime.date from a filename or identifier (YYYYMMDDTHHMMSS, YYYY-MM-DD, or YYYYMMDD)."""
    if not isinstance(text, str):
        return None
    name = os.path.basename(text.rstrip("/"))
    # Prefer ISO timestamp (e.g., S1A_IW_SLC__1SDV_20230808T084125_...)
    m = re.search(r"(20\d{2})(\d{2})(\d{2})T\d{6}", name)
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    # Fallback to YYYY-MM-DD
    m = re.search(r"(20\d{2})-(\d{2})-(\d{2})", name)
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    # Fallback to standalone YYYYMMDD
    m = re.search(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)", name)
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    return None


def to_date_obj(val):
    """Convert numpy.datetime64 / string / array scalar to datetime.date."""
    try:
        if hasattr(val, "item") and getattr(val, "ndim", 0) == 0:
            val = val.item()
        elif hasattr(val, "flat"):
            val = val.flat[0]
    except Exception:
        pass
    if isinstance(val, datetime.datetime):
        return val.date()
    if isinstance(val, datetime.date):
        return val
    return parse_date_from_text(str(val))


def find_refdb_path(io_config):
    """Return the REFDB path from io.adfs if declared."""
    adfs = io_config.get("adfs", []) if isinstance(io_config, dict) else []
    if isinstance(adfs, list):
        for adf in adfs:
            if isinstance(adf, dict) and adf.get("id") == "REFDB":
                return adf.get("path")
    return None


def open_ref_dataset(store_path):
    """Open a current_reference Zarr store using cop_ard_app.io.read or xarray.open_zarr."""
    try:
        from cop_ard_app.io import read as ard_read
        return ard_read(store_path, as_type="xr.Dataset")
    except Exception:
        pass
    import xarray as xr
    try:
        return xr.open_zarr(store_path, consolidated=True)
    except Exception:
        return xr.open_zarr(store_path, consolidated=False)


def check_current_reference_dates(refdb_path, acquisition_dates):
    """
    Verify that no existing current_reference in REFDB has an acquisition_date
    strictly greater than the incoming acquisition date(s).
    Returns an error string if violated, otherwise an empty string.
    """
    if not refdb_path or not acquisition_dates:
        return ""
    # Skip remote S3 REFDB inspection when local filesystem access is unavailable
    if isinstance(refdb_path, str) and refdb_path.startswith("s3://"):
        return ""

    dynamic_dir = os.path.join(refdb_path, "reference_db_dynamic")
    if not os.path.isdir(dynamic_dir):
        return ""

    cr_stores = sorted(
        glob.glob(os.path.join(dynamic_dir, "bursts", "*", "current_reference"))
        + glob.glob(os.path.join(dynamic_dir, "data", "*", "current_reference"))
    )
    if not cr_stores:
        return ""

    min_acq_date = min(acquisition_dates)
    violations = []

    for store in cr_stores:
        try:
            ds = open_ref_dataset(store)
            acq_coord = None
            if "acquisition_date" in ds.coords or "acquisition_date" in ds:
                acq_coord = ds["acquisition_date"].values
            elif "cstack" in ds and "acquisition_date" in ds["cstack"].coords:
                acq_coord = ds["cstack"].coords["acquisition_date"].values

            if acq_coord is not None:
                ref_date = to_date_obj(acq_coord)
                if ref_date is not None and ref_date > min_acq_date:
                    rel_store = os.path.relpath(store, dynamic_dir)
                    violations.append(
                        f"{rel_store} (current_reference={ref_date} > acquisition={min_acq_date})"
                    )
            if hasattr(ds, "close"):
                ds.close()
        except Exception:
            continue

    if violations:
        details = "; ".join(violations[:3])
        if len(violations) > 3:
            details += f"; ... (+{len(violations) - 3} more)"
        return (
            f"REFDB current_reference date is newer than acquisition date ({min_acq_date}) "
            f"for CMLP/ReferenceUpdate step: {details}"
        )
    return ""


with open(yaml_path, "r") as f:
    data = yaml.safe_load(f)

gen_config = data.get("general_configuration", {}) or {}
tmp_folder = gen_config.get("temporary__folder", "/data/scratch/external/TMP")

inputs_map = []
outputs_map = []
has_changes = False
runs_cmlp_or_ref_update = False
acquisition_dates = []

workflow = data.get("workflow", [])
if isinstance(workflow, list):
    for step in workflow:
        if isinstance(step, dict):
            pu = step.get("processing_unit", "")
            if pu in ("CMLP", "ReferenceUpdate"):
                runs_cmlp_or_ref_update = True

            params = step.get("parameters", {})
            if isinstance(params, dict) and "input_slcs_files" in params:
                slcs = params["input_slcs_files"]
                if isinstance(slcs, list):
                    new_slcs = []
                    step_has_s3 = False
                    for item in slcs:
                        d = parse_date_from_text(item)
                        if d is not None:
                            acquisition_dates.append(d)
                        if isinstance(item, str) and item.startswith("s3://"):
                            step_has_s3 = True
                            parsed = parse_input_item(item, input_base_dir)
                            inputs_map.append(parsed)
                            new_slcs.append(parsed["local_yaml_path"])
                        else:
                            new_slcs.append(item)
                    if step_has_s3:
                        params["input_slcs_files"] = new_slcs
                        has_changes = True

io_config = data.get("io", {}) or {}

# Fallback: extract acquisition dates from io.input_products or test_base if not in input_slcs_files
if not acquisition_dates and isinstance(io_config, dict):
    for inp in io_config.get("input_products", []) or []:
        if isinstance(inp, dict):
            d = parse_date_from_text(inp.get("path", ""))
            if d is not None:
                acquisition_dates.append(d)
if not acquisition_dates:
    d = parse_date_from_text(test_base)
    if d is not None:
        acquisition_dates.append(d)

if isinstance(io_config, dict):
    outputs = io_config.get("output_products", [])
    if isinstance(outputs, list):
        for out in outputs:
            if isinstance(out, dict):
                out_path = out.get("path", "")
                if not isinstance(out_path, str) or not out_path:
                    continue
                if out_path.startswith("s3://"):
                    base_name = os.path.basename(out_path.rstrip("/"))
                    local_path = os.path.join(tmp_folder, base_name)
                    rclone_dst = s3_to_rclone(out_path)
                    exists = check_s3_exists(rclone_dst)
                    outputs_map.append({
                        "id": out.get("id", base_name),
                        "is_s3": True,
                        "local": local_path,
                        "path": out_path,
                        "rclone": rclone_dst,
                        "exists": exists,
                    })
                    out["path"] = local_path
                    has_changes = True
                else:
                    exists = check_local_exists(out_path)
                    outputs_map.append({
                        "id": out.get("id", os.path.basename(out_path.rstrip("/"))),
                        "is_s3": False,
                        "local": out_path,
                        "path": out_path,
                        "rclone": None,
                        "exists": exists,
                    })

all_outputs_exist = bool(outputs_map) and all(out["exists"] for out in outputs_map)
existing_outputs = [out["path"] for out in outputs_map if out["exists"]]
missing_outputs = [out["path"] for out in outputs_map if not out["exists"]]

# Only check REFDB current_reference date if the test is going to run and uses CMLP/ReferenceUpdate
ref_date_error = ""
if not all_outputs_exist and runs_cmlp_or_ref_update:
    refdb_path = find_refdb_path(io_config)
    ref_date_error = check_current_reference_dates(refdb_path, acquisition_dates)

# Create backup and rewrite YAML for S3 staging ONLY when not in dry-run and test will execute
if not dry_run and has_changes and not all_outputs_exist and not ref_date_error:
    shutil.copy2(yaml_path, f"{yaml_path}.bak")
    with open(yaml_path, "w") as f:
        yaml.dump(data, f, default_flow_style=False, sort_keys=False)

print(json.dumps({
    "has_changes": has_changes,
    "all_outputs_exist": all_outputs_exist,
    "existing_outputs": existing_outputs,
    "missing_outputs": missing_outputs,
    "inputs": inputs_map,
    "outputs": outputs_map,
    "tmp_folder": tmp_folder,
    "ref_date_error": ref_date_error,
}))
EOF
        )
        PARSE_EXIT=$?

        if [ $PARSE_EXIT -ne 0 ] || [ -z "$PARSE_OUT" ]; then
            echo "✗ ERROR: Failed to parse YAML configuration '$YAML_FILE'."
            exit 1
        fi

        HAS_CHANGES=$(echo "$PARSE_OUT" | python3 -c 'import sys, json; print(json.load(sys.stdin).get("has_changes", False))')
        ALL_OUTPUTS_EXIST=$(echo "$PARSE_OUT" | python3 -c 'import sys, json; print(json.load(sys.stdin).get("all_outputs_exist", False))')
        REF_DATE_ERROR=$(echo "$PARSE_OUT" | python3 -c 'import sys, json; print(json.load(sys.stdin).get("ref_date_error", ""))')

        if [ "$DRY_RUN" = false ] && [ "$HAS_CHANGES" = "True" ] && [ -f "${YAML_FILE}.bak" ]; then
            ACTIVE_YAML_FILE="$YAML_FILE"
        fi

        # Skip execution if all output products already exist (local or S3)
        if [ "$ALL_OUTPUTS_EXIST" = "True" ]; then
            if [ "$DRY_RUN" = true ]; then
                echo "⏭ [DRY-RUN] WOULD SKIP $TEST_BASE (all output products already exist)."
                DRY_WILL_SKIP+=("$TEST_BASE")
            else
                echo "⏭ All output products already exist for $TEST_BASE. Skipping test."
            fi
            echo "----------------------------------------"
            continue
        fi

        # Abort (or record failure in dry-run) if REFDB current_reference date > acquisition date
        if [ -n "$REF_DATE_ERROR" ]; then
            echo "✗ ERROR: $REF_DATE_ERROR"
            if [ "$DRY_RUN" = true ]; then
                echo "✗ [DRY-RUN] WOULD FAIL $TEST_BASE due to current_reference date check."
                DRY_WILL_FAIL+=("$TEST_BASE")
                echo "----------------------------------------"
                continue
            else
                echo "=========================================="
                echo "ABORTING: Script exiting immediately due to REFDB date check failure in $TEST_BASE."
                echo "=========================================="
                exit 1
            fi
        fi

        # In dry-run mode, report what would be executed (including missing outputs) and continue
        if [ "$DRY_RUN" = true ]; then
            TARGET_DESC="${PY_FILE:-$LAUNCH_DIR/run.sh}"
            echo "▶ [DRY-RUN] WOULD RUN $TEST_BASE ($TARGET_DESC | YAML: $YAML_FILE)"
            echo "$PARSE_OUT" | python3 -c '
import sys, json
data = json.load(sys.stdin)
existing = data.get("existing_outputs", [])
missing = data.get("missing_outputs", [])
if existing:
    print(f"    Existing outputs ({len(existing)}):")
    for p in existing:
        print(f"      [OK]      {p}")
if missing:
    print(f"    Missing outputs ({len(missing)}):")
    for p in missing:
        print(f"      [MISSING] {p}")
'
            DRY_WILL_RUN+=("$TEST_BASE")
            echo "----------------------------------------"
            continue
        fi

        # Download input files/folders from S3 using 'rclone copy'
        if [ "$HAS_CHANGES" = "True" ]; then
            echo "$PARSE_OUT" | python3 -c '
import sys, json, subprocess, os, zipfile

data = json.load(sys.stdin)
for item in data.get("inputs", []):
    rclone_src = item["rclone_src"]
    rclone_dst = item["rclone_dst"]
    print(f"[RCLONE DOWNLOAD] Downloading {rclone_src} -> {rclone_dst}")
    subprocess.run(["rclone", "copy", rclone_src, rclone_dst, "--transfers", "16", "--stats", "15s"], check=True)

    search_dir = rclone_dst if os.path.isdir(rclone_dst) else os.path.dirname(rclone_dst)
    if os.path.exists(search_dir):
        for root, _, files in os.walk(search_dir):
            for f in files:
                if f.lower().endswith(".zip"):
                    zip_path = os.path.join(root, f)
                    print(f"[UNZIP] Extracting {zip_path} -> {search_dir}")
                    try:
                        with zipfile.ZipFile(zip_path, "r") as zip_ref:
                            zip_ref.extractall(search_dir)
                        os.remove(zip_path)
                        print(f"[UNZIP] Successfully extracted and removed archive: {zip_path}")
                    except Exception as e:
                        print(f"[WARNING] Failed to extract {zip_path}: {e}")
'
        fi
    elif [ "$DRY_RUN" = true ]; then
        TARGET_DESC="${PY_FILE:-$LAUNCH_DIR/run.sh}"
        echo "▶ [DRY-RUN] WOULD RUN $TEST_BASE ($TARGET_DESC | no triggering YAML found)"
        DRY_WILL_RUN+=("$TEST_BASE")
        echo "----------------------------------------"
        continue
    fi

    # ==========================================================================
    # 3. RUN TEST SCRIPT
    # ==========================================================================
    if [ "$TEST_BASE" = "run" ]; then
        RUN_SCRIPT="$LAUNCH_DIR/run.sh"
        chmod +x "$RUN_SCRIPT" 2>/dev/null || true
        echo "Launching $RUN_SCRIPT via 'sudo' (log output -> $LOG_FILE)..."
        sudo "$RUN_SCRIPT" > "$LOG_FILE" 2>&1
        EXIT_CODE=$?
    else
        echo "Launching $PY_FILE via 'uv run pytest' (log output -> $LOG_FILE)..."
        uv run --extra tests pytest -s -vv -m ard "$PY_FILE" > "$LOG_FILE" 2>&1
        EXIT_CODE=$?
    fi

    if [ $EXIT_CODE -eq 0 ]; then
        echo "✓ Test $TEST_BASE completed successfully."
    else
        echo "✗ ERROR: Test $TEST_BASE failed with exit code $EXIT_CODE. Check log: $LOG_FILE"
    fi

    # ==========================================================================
    # 4. POST-TEST UPLOAD, TEMP DIR CLEANUP, AND YAML RESTORATION (S3 ONLY)
    # ==========================================================================
    if [ -n "$YAML_FILE" ] && [ -f "$YAML_FILE" ] && [ "$HAS_CHANGES" = "True" ]; then
        echo "$PARSE_OUT" | python3 -c '
import sys, json, subprocess, os, shutil

data = json.load(sys.stdin)
exit_code = int(sys.argv[1]) if len(sys.argv) > 1 else 0

for item in data.get("outputs", []):
    if not item.get("is_s3", False):
        continue
    local_src = item["local"]
    rclone_dst = item["rclone"]
    if os.path.exists(local_src):
        if exit_code == 0:
            print(f"[RCLONE UPLOAD] Uploading {local_src} -> {rclone_dst}")
            subprocess.run(["rclone", "copy", local_src, rclone_dst, "--transfers", "16", "--stats", "15s"], check=True)
        else:
            print(f"[SKIP UPLOAD] Test failed (exit code {exit_code}). Skipping upload for {local_src}")

        print(f"[CLEANUP OUTPUT] Removing local copy: {local_src}")
        if os.path.isdir(local_src):
            shutil.rmtree(local_src)
        else:
            os.remove(local_src)

for item in data.get("inputs", []):
    cleanup_path = item["local_cleanup_path"]
    if os.path.exists(cleanup_path):
        print(f"[CLEANUP INPUT] Removing local copy: {cleanup_path}")
        if os.path.isdir(cleanup_path):
            shutil.rmtree(cleanup_path)
        else:
            os.remove(cleanup_path)

tmp_folder = data.get("tmp_folder")
forbidden_dirs = ["/", "/tmp", "/var", "/home", "/data/scratch", "/data/scratch/external", "/data"]
if tmp_folder and os.path.exists(tmp_folder) and os.path.abspath(tmp_folder) not in forbidden_dirs:
    print(f"[CLEANUP TEMP DIR] Clearing temporary directory contents: {tmp_folder}")
    for entry in os.listdir(tmp_folder):
        entry_path = os.path.join(tmp_folder, entry)
        try:
            if os.path.isdir(entry_path):
                shutil.rmtree(entry_path)
            else:
                os.remove(entry_path)
        except Exception as e:
            print(f"[WARNING] Failed to remove temporary item {entry_path}: {e}")
' "$EXIT_CODE"

        # Restore original YAML file
        if [ -f "${YAML_FILE}.bak" ]; then
            mv "${YAML_FILE}.bak" "$YAML_FILE"
        fi
        ACTIVE_YAML_FILE=""
    fi

    # ==========================================================================
    # 5. IMMEDIATE EXIT ON FAILURE
    # ==========================================================================
    if [ $EXIT_CODE -ne 0 ]; then
        echo "=========================================="
        echo "ABORTING: Script exiting immediately due to failure in $TEST_BASE."
        echo "=========================================="
        exit $EXIT_CODE
    fi

    echo "----------------------------------------"
done

if [ "$DRY_RUN" = true ]; then
    echo ""
    echo "=========================================="
    echo "DRY-RUN SUMMARY for $TEST_NAME"
    echo "  Would run:  ${#DRY_WILL_RUN[@]} (${DRY_WILL_RUN[*]:-none})"
    echo "  Would skip: ${#DRY_WILL_SKIP[@]} (${DRY_WILL_SKIP[*]:-none})"
    echo "  Would fail: ${#DRY_WILL_FAIL[@]} (${DRY_WILL_FAIL[*]:-none})"
    echo "=========================================="
    if [ ${#DRY_WILL_FAIL[@]} -gt 0 ]; then
        exit 1
    fi
else
    echo "All tests for $TEST_NAME have finished processing."
fi
