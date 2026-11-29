"""Portable, minimal-disk per-workspace keepalive helper installer.

The remote helper lives under each server/group's ``workspace_path`` as:

- ``<workspace>/serverpilot-keepalive`` — a path-independent POSIX shell wrapper
- ``<workspace>/.serverpilot/keepalive/current/serverpilot/`` — the three
  stdlib-only helper modules (~75 KB total, no virtualenv duplicated)
- ``<workspace>/.serverpilot/keepalive/python`` — optional per-workspace list
  of preferred Python interpreters (one path per line)

No user-specific path is ever embedded in the wrapper script.  When a pinned
environment is removed (for example during disk cleanup), the wrapper falls
back through remaining pinned paths, a dedicated ``.serverpilot/keepalive/venv``,
and compatible CUDA PyTorch interpreters discovered on the host.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import shlex
import subprocess
import tarfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from serverpilot import __version__
from serverpilot.adapters import (
    AdapterCommandError,
    endpoint_ssh_argv,
)
from serverpilot.config import (
    EndpointConfig,
    absolute_single_line_path,
    default_control_dir,
)
from serverpilot.keepalive_protocol import (
    KEEPALIVE_PROTOCOL_INFO_CAPABILITIES,
    KEEPALIVE_PROTOCOL_INFO_COMMAND,
    KEEPALIVE_SCHEMA_VERSION,
)

KEEPALIVE_BUNDLE_MODULES = (
    "__init__.py",
    "keepalive_protocol.py",
    "server_keepalive.py",
)

# Inline Python probe run with CUDA_VISIBLE_DEVICES="" (pure CPU import check,
# zero GPU allocation) to confirm torch has a CUDA build compatible with the
# host's NVIDIA driver.
_TORCH_CUDA_CHECK = (
    "import os,sys,torch;"
    "c=getattr(torch.version,'cuda',None);"
    "sys.exit(1) if not c else None;"
    "p=lambda s:tuple(int(''.join(x for x in t if x.isdigit())) "
    "for t in s.strip().split('.')[:2] if any(x.isdigit() for x in t));"
    "m=os.environ.get('SERVERPILOT_MAX_CUDA','').strip();"
    "sys.exit(1) if m and p(c) and p(m) and p(c)>p(m) else sys.exit(0)"
)

_WRAPPER_TEMPLATE = f"""#!/bin/sh
# Portable per-workspace ServerPilot keepalive entrypoint.
# Resolves its own directory and a compatible CUDA PyTorch interpreter
# dynamically, so no user-specific path is embedded in this script.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
KEEPALIVE_BASE="$SCRIPT_DIR/.serverpilot/keepalive"
KEEPALIVE_ROOT="$KEEPALIVE_BASE/current"
PYTHON_CONFIG="$KEEPALIVE_BASE/python"
RESOLVED_CACHE="$KEEPALIVE_BASE/.resolved-python"

if [ ! -d "$KEEPALIVE_ROOT/serverpilot" ]; then
  printf '%s\\n' "serverpilot-keepalive: missing helper package under $KEEPALIVE_ROOT/serverpilot" >&2
  exit 127
fi

driver_cuda_version() {{
  if ! command -v nvidia-smi >/dev/null 2>&1; then
    return 0
  fi
  nvidia-smi </dev/null 2>/dev/null | sed -n 's/.*CUDA Version: *\\([0-9][0-9]*\\.[0-9][0-9]*\\).*/\\1/p' | head -n 1
}}

python_has_torch_files() {{
  py="$1"
  dir=$(dirname -- "$py")
  root=$(dirname -- "$dir")
  for p in "$root"/lib/python*/site-packages/torch/__init__.py "$root"/lib64/python*/site-packages/torch/__init__.py; do
    if [ -f "$p" ]; then
      return 0
    fi
  done
  return 1
}}

python_supports_cuda_torch() {{
  py="$1"
  max_cuda="$2"
  [ -n "$py" ] && [ -x "$py" ] && [ ! -d "$py" ] || return 1
  CUDA_VISIBLE_DEVICES="" SERVERPILOT_MAX_CUDA="$max_cuda" "$py" -c {_TORCH_CUDA_CHECK!r} </dev/null >/dev/null 2>&1
}}

resolve_candidate_path() {{
  raw="$1"
  case "$raw" in
    /*) printf '%s\\n' "$raw" ;;
    *) printf '%s\\n' "$SCRIPT_DIR/$raw" ;;
  esac
}}

select_python() {{
  # 1. Explicit environment override (fast path)
  if [ -n "${{SERVERPILOT_KEEPALIVE_PYTHON:-}}" ]; then
    cand=$(resolve_candidate_path "$SERVERPILOT_KEEPALIVE_PYTHON")
    if [ -x "$cand" ] && [ ! -d "$cand" ]; then
      printf '%s\\n' "$cand"
      return 0
    fi
  fi

  # 2. Per-workspace ordered Python list (.serverpilot/keepalive/python)
  if [ -f "$PYTHON_CONFIG" ]; then
    while IFS= read -r raw_line || [ -n "$raw_line" ]; do
      line=$(printf '%s' "$raw_line" | tr -d '\\r' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
      case "$line" in
        ""|\\#*) continue ;;
      esac
      cand=$(resolve_candidate_path "$line")
      if [ -x "$cand" ] && [ ! -d "$cand" ]; then
        printf '%s\\n' "$cand"
        return 0
      fi
    done < "$PYTHON_CONFIG"
  fi

  # 3. Dedicated isolated keepalive venv inside this workspace
  for cand in "$KEEPALIVE_BASE/venv/bin/python" "$KEEPALIVE_BASE/venv/bin/python3"; do
    if [ -x "$cand" ] && [ ! -d "$cand" ]; then
      printf '%s\\n' "$cand"
      return 0
    fi
  done

  # 4. Cached auto-discovered interpreter
  if [ -f "$RESOLVED_CACHE" ]; then
    IFS= read -r cached < "$RESOLVED_CACHE" || cached=""
    if [ -n "$cached" ] && [ -x "$cached" ] && [ ! -d "$cached" ]; then
      printf '%s\\n' "$cached"
      return 0
    fi
  fi

  # 5. Self-healing discovery across system, conda/miniforge, and workspace venvs
  max_cuda=$(driver_cuda_version || true)
  for cand in \\
    "$(command -v python3 2>/dev/null || true)" \\
    "$(command -v python 2>/dev/null || true)" \\
    /opt/conda/bin/python3 \\
    /opt/conda/bin/python \\
    /root/miniforge/bin/python3 \\
    /root/miniconda3/bin/python3 \\
    "${{HOME:-/root}}/miniforge3/bin/python3" \\
    "${{HOME:-/root}}/miniconda3/bin/python3" \\
    "${{HOME:-/root}}/conda/bin/python3"
  do
    if python_supports_cuda_torch "$cand" "$max_cuda"; then
      printf '%s\\n' "$cand" > "$RESOLVED_CACHE" 2>/dev/null || true
      printf '%s\\n' "$cand"
      return 0
    fi
  done

  for cand in \\
    /opt/conda/envs/*/bin/python \\
    /root/miniforge/envs/*/bin/python \\
    /root/miniconda3/envs/*/bin/python \\
    "${{HOME:-/root}}"/miniforge3/envs/*/bin/python \\
    "${{HOME:-/root}}"/miniconda3/envs/*/bin/python \\
    "$SCRIPT_DIR"/.venv/bin/python \\
    "$SCRIPT_DIR"/venv/bin/python \\
    "$SCRIPT_DIR"/env/*/bin/python \\
    "$SCRIPT_DIR"/env/*/*/bin/python \\
    "$SCRIPT_DIR"/envs/*/bin/python
  do
    [ -x "$cand" ] && [ ! -d "$cand" ] || continue
    python_has_torch_files "$cand" || continue
    if python_supports_cuda_torch "$cand" "$max_cuda"; then
      printf '%s\\n' "$cand" > "$RESOLVED_CACHE" 2>/dev/null || true
      printf '%s\\n' "$cand"
      return 0
    fi
  done

  return 1
}}

PYTHON=$(select_python </dev/null || true)
if [ -z "$PYTHON" ]; then
  printf '%s\\n' "serverpilot-keepalive: no Python interpreter with compatible CUDA PyTorch found; set $PYTHON_CONFIG or create $KEEPALIVE_BASE/venv" >&2
  exit 127
fi

if [ "${{SERVERPILOT_KEEPALIVE_RESOLVE_ONLY:-}}" = "1" ]; then
  printf '%s\\n' "$PYTHON"
  exit 0
fi

PYTHONPATH="$KEEPALIVE_ROOT${{PYTHONPATH:+:$PYTHONPATH}}"
export PYTHONPATH
cd -- "$SCRIPT_DIR"
exec "$PYTHON" -m serverpilot.server_keepalive "$@"
"""


def render_keepalive_wrapper() -> str:
    """Return the path-independent POSIX shell entrypoint for remote workspaces."""

    return _WRAPPER_TEMPLATE


def keepalive_bundle_files(package_dir: Path | None = None) -> dict[str, bytes]:
    """Read the minimal stdlib-only helper files from this ServerPilot package."""

    root = package_dir or Path(__file__).resolve().parent
    files: dict[str, bytes] = {}
    for module in KEEPALIVE_BUNDLE_MODULES:
        path = root / module
        if not path.is_file():
            raise RuntimeError(f"missing keepalive helper module: {path}")
        files[module] = path.read_bytes()
    return files


def build_keepalive_tarball(
    *,
    python_paths: Sequence[str] = (),
    package_dir: Path | None = None,
) -> bytes:
    """Build an in-memory tar archive containing the wrapper, helper modules, and optional config."""

    validated_pythons = [absolute_single_line_path(item.strip()) for item in python_paths if item.strip()]
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        wrapper_bytes = render_keepalive_wrapper().encode("utf-8")
        wrapper_info = tarfile.TarInfo(name="serverpilot-keepalive")
        wrapper_info.size = len(wrapper_bytes)
        wrapper_info.mode = 0o755
        archive.addfile(wrapper_info, io.BytesIO(wrapper_bytes))

        for name, data in keepalive_bundle_files(package_dir).items():
            info = tarfile.TarInfo(name=f"serverpilot/{name}")
            info.size = len(data)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(data))

        if validated_pythons:
            header = (
                "# Preferred Python interpreters with CUDA PyTorch for ServerPilot keepalive.\n"
                "# Checked in order; missing paths fall through automatically.\n"
            )
            config_bytes = (header + "\n".join(validated_pythons) + "\n").encode("utf-8")
            config_info = tarfile.TarInfo(name="python")
            config_info.size = len(config_bytes)
            config_info.mode = 0o644
            archive.addfile(config_info, io.BytesIO(config_bytes))
    return buffer.getvalue()


_RUNTIME_VERIFY_SCRIPT = (
    "import json,os,re,subprocess,sys;"
    "info=json.loads(os.environ['SP_PROTOCOL_INFO']);"
    "driver=None;"
    "p=subprocess.run(['nvidia-smi'],capture_output=True,text=True);"
    "m=re.search(r'CUDA Version:\\s*([0-9]+\\.[0-9]+)',p.stdout) if p.returncode==0 else None;"
    "driver=m.group(1) if m else None;"
    "out={'protocol_info':info,'python':sys.executable,'driver_cuda':driver};"
    "import torch;"
    "cuda=getattr(torch.version,'cuda',None);"
    "out['torch_version']=torch.__version__;"
    "out['torch_cuda']=cuda;"
    "ver=lambda s:tuple(int(x) for x in s.split('.')[:2]) if s else ();"
    "assert cuda,'torch has no CUDA support';"
    "assert not (driver and ver(cuda)>ver(driver)),f'torch CUDA {cuda} exceeds driver CUDA {driver}';"
    "print(json.dumps(out,separators=(',',':')))"
)


def _install_remote_command(workspace_path: str, *, write_python_config: bool) -> str:
    quoted_ws = shlex.quote(workspace_path)
    config_install = (
        'mv -f "$stage/python" "$base/python" && '
        if write_python_config
        else ""
    )
    quoted_verify = shlex.quote(_RUNTIME_VERIFY_SCRIPT)
    return (
        f"set -eu; ws={quoted_ws}; "
        'mkdir -p "$ws/.serverpilot/keepalive"; '
        'base="$ws/.serverpilot/keepalive"; '
        'stage=$(mktemp -d "$base/.stage.XXXXXX"); '
        'trap \'rm -rf "$stage"\' EXIT; '
        'tar -xf - -C "$stage"; '
        'rm -rf "$base/current.new"; '
        'mkdir -p "$base/current.new"; '
        'mv "$stage/serverpilot" "$base/current.new/serverpilot"; '
        'if [ -d "$base/current" ]; then rm -rf "$base/current.prev"; mv "$base/current" "$base/current.prev"; fi; '
        'mv "$base/current.new" "$base/current"; '
        f"{config_install}"
        'rm -f "$base/.resolved-python"; '
        'chmod 0755 "$stage/serverpilot-keepalive"; '
        'mv -f "$stage/serverpilot-keepalive" "$ws/serverpilot-keepalive"; '
        'cd -- "$ws"; '
        f'SP_PROTOCOL_INFO=$({KEEPALIVE_PROTOCOL_INFO_COMMAND}); '
        'export SP_PROTOCOL_INFO; '
        'resolved=$(SERVERPILOT_KEEPALIVE_RESOLVE_ONLY=1 ./serverpilot-keepalive); '
        f'CUDA_VISIBLE_DEVICES="" "$resolved" -c {quoted_verify}'
    )


async def install_keepalive_helper(
    endpoint: EndpointConfig,
    *,
    python_paths: Sequence[str] = (),
    control_dir: Path | None = None,
    timeout_seconds: float = 45.0,
) -> dict[str, Any]:
    """Deploy the portable keepalive helper to an endpoint workspace and verify protocol-info."""

    if not endpoint.workspace_path:
        raise AdapterCommandError("endpoint workspace_path is required for keepalive install")
    tarball = build_keepalive_tarball(python_paths=python_paths)
    remote_command = _install_remote_command(
        endpoint.workspace_path,
        write_python_config=bool([item for item in python_paths if item.strip()]),
    )
    argv = endpoint_ssh_argv(
        endpoint,
        control_dir=control_dir or default_control_dir(),
        remote_command=remote_command,
    )
    process: Any | None = None
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(
            process.communicate(input=tarball),
            timeout=timeout_seconds,
        )
    except TimeoutError as exc:
        if process is not None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            with contextlib.suppress(Exception):
                await process.wait()
        raise AdapterCommandError("keepalive helper install timed out") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise AdapterCommandError(f"keepalive helper install failed to launch: {exc}") from exc

    if process.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip()
        raise AdapterCommandError(
            f"keepalive helper install exited with code {process.returncode}: {detail[-1000:]}"
        )

    try:
        verified = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AdapterCommandError("keepalive helper install returned invalid verification JSON") from exc

    info = verified.get("protocol_info") if isinstance(verified, dict) else None
    if (
        not isinstance(info, dict)
        or info.get("kind") != "serverpilot-keepalive"
        or info.get("schema_version") != KEEPALIVE_SCHEMA_VERSION
        or not set(KEEPALIVE_PROTOCOL_INFO_CAPABILITIES) <= set(info.get("capabilities") or ())
    ):
        raise AdapterCommandError(f"keepalive helper protocol-info verification failed: {info!r}")

    return {
        "endpoint_id": endpoint.id,
        "workspace_path": endpoint.workspace_path,
        "bundle_bytes": len(tarball),
        "installed_version": __version__,
        "python": verified.get("python"),
        "torch_version": verified.get("torch_version"),
        "torch_cuda": verified.get("torch_cuda"),
        "driver_cuda": verified.get("driver_cuda"),
        "protocol_info": info,
    }
