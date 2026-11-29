from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
import tarfile
from io import BytesIO
from pathlib import Path

import pytest
from typer.testing import CliRunner

from serverpilot import __version__
from serverpilot.cli import app
from serverpilot.config import EndpointConfig
from serverpilot.keepalive_install import (
    KEEPALIVE_BUNDLE_MODULES,
    _install_remote_command,
    build_keepalive_tarball,
    install_keepalive_helper,
    keepalive_bundle_files,
    render_keepalive_wrapper,
)
from serverpilot.keepalive_protocol import (
    KEEPALIVE_PROTOCOL_INFO_CAPABILITIES,
    KEEPALIVE_SCHEMA_VERSION,
)

runner = CliRunner()


def _install_local_workspace(workspace: Path, *, python_paths: tuple[str, ...] = ()) -> Path:
    """Unpack the installer tarball into an arbitrary local workspace directory."""

    tarball = build_keepalive_tarball(python_paths=python_paths)
    base = workspace / ".serverpilot" / "keepalive"
    current = base / "current"
    current.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=BytesIO(tarball), mode="r") as archive:
        for member in archive.getmembers():
            extracted = archive.extractfile(member)
            assert extracted is not None
            data = extracted.read()
            if member.name == "serverpilot-keepalive":
                target = workspace / "serverpilot-keepalive"
                target.write_bytes(data)
                target.chmod(0o755)
            elif member.name == "python":
                (base / "python").write_bytes(data)
            else:
                target = current / member.name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
    return workspace / "serverpilot-keepalive"


def _make_fake_torch_venv(venv_root: Path, *, cuda_version: str | None) -> Path:
    """Create a tiny fake venv whose python imports a stub torch with the given CUDA version."""

    bin_dir = venv_root / "bin"
    site_torch = venv_root / "lib" / "python3.12" / "site-packages" / "torch"
    bin_dir.mkdir(parents=True, exist_ok=True)
    site_torch.mkdir(parents=True, exist_ok=True)
    (site_torch / "__init__.py").write_text(
        f"class _V:\n    cuda = {cuda_version!r}\nversion = _V()\n__version__ = '2.9.0'\n",
        encoding="utf-8",
    )
    py_wrapper = bin_dir / "python"
    py_wrapper.write_text(
        f"#!/bin/sh\n"
        f'PYTHONPATH="{venv_root}/lib/python3.12/site-packages${{PYTHONPATH:+:$PYTHONPATH}}" '
        f'exec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    py_wrapper.chmod(py_wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return py_wrapper


def test_wrapper_and_install_commands_pass_posix_shell_syntax_check() -> None:
    wrapper = render_keepalive_wrapper()
    for script in (
        wrapper,
        _install_remote_command("/srv/user workspace/project", write_python_config=True),
        _install_remote_command("/srv/user-b", write_python_config=False),
    ):
        result = subprocess.run(["/bin/sh", "-n"], input=script, text=True, capture_output=True)
        assert result.returncode == 0, result.stderr


def test_bundle_is_minimal_and_contains_no_user_specific_paths() -> None:
    files = keepalive_bundle_files()
    assert tuple(files) == KEEPALIVE_BUNDLE_MODULES
    tarball = build_keepalive_tarball()
    assert len(tarball) < 200_000
    wrapper = render_keepalive_wrapper()
    assert "/media/" not in wrapper
    assert "/Users/" not in wrapper


def test_wrapper_works_in_arbitrary_workspace_and_falls_through_deleted_python(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "user a" / "group workspace"
    workspace.mkdir(parents=True)
    deleted = str(workspace / "env" / "deleted_project" / "bin" / "python")
    wrapper = _install_local_workspace(workspace, python_paths=(deleted, sys.executable))

    result = subprocess.run(
        [str(wrapper), "--protocol-info"],
        cwd=workspace,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    info = json.loads(result.stdout)
    assert info["kind"] == "serverpilot-keepalive"
    assert info["schema_version"] == KEEPALIVE_SCHEMA_VERSION
    assert info["implementation_version"] == __version__
    assert set(KEEPALIVE_PROTOCOL_INFO_CAPABILITIES) <= set(info["capabilities"])
    assert {"target_utilization", "target_gpu_memory", "target_cpu", "target_memory"} <= set(
        info["capabilities"]
    )


def test_wrapper_self_heals_by_discovering_driver_compatible_cuda_torch(tmp_path: Path) -> None:
    """When pinned envs are gone, discovery skips CPU-only and incompatible CUDA builds."""

    workspace = tmp_path / "group-b"
    workspace.mkdir()
    _make_fake_torch_venv(workspace / "env" / "a_cpu_only", cuda_version=None)
    _make_fake_torch_venv(workspace / "env" / "b_too_new_cu130", cuda_version="13.0")
    good_py = _make_fake_torch_venv(workspace / "env" / "c_compat_cu128", cuda_version="12.8")

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_smi = fake_bin / "nvidia-smi"
    fake_smi.write_text(
        "#!/bin/sh\n"
        "echo '| NVIDIA-SMI 535.161.08 Driver Version: 535.161.08 CUDA Version: 12.9 |'\n",
        encoding="utf-8",
    )
    fake_smi.chmod(0o755)

    deleted = str(workspace / "env" / "removed" / "bin" / "python")
    wrapper = _install_local_workspace(workspace, python_paths=(deleted,))

    env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(tmp_path / "empty-home"),
        "SERVERPILOT_KEEPALIVE_RESOLVE_ONLY": "1",
    }
    resolved = subprocess.run(
        [str(wrapper)],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert resolved.returncode == 0, resolved.stderr
    assert Path(resolved.stdout.strip()) == good_py
    cache = workspace / ".serverpilot" / "keepalive" / ".resolved-python"
    assert cache.read_text(encoding="utf-8").strip() == str(good_py)

    # Stdin is preserved intact for --schema-version 3 callers even during discovery.
    env_run = {k: v for k, v in env.items() if k != "SERVERPILOT_KEEPALIVE_RESOLVE_ONLY"}
    info = subprocess.run(
        [str(wrapper), "--protocol-info"],
        cwd=workspace,
        env=env_run,
        input='{"ignored_for_info": true}',
        capture_output=True,
        text=True,
        check=False,
    )
    assert info.returncode == 0, info.stderr
    assert json.loads(info.stdout)["kind"] == "serverpilot-keepalive"


def test_wrapper_prefers_dedicated_keepalive_venv_over_discovery(tmp_path: Path) -> None:
    workspace = tmp_path / "group-c"
    workspace.mkdir()
    dedicated = _make_fake_torch_venv(
        workspace / ".serverpilot" / "keepalive" / "venv", cuda_version="12.8"
    )
    _make_fake_torch_venv(workspace / "env" / "other", cuda_version="12.8")
    wrapper = _install_local_workspace(workspace)

    resolved = subprocess.run(
        [str(wrapper)],
        cwd=workspace,
        env={**os.environ, "SERVERPILOT_KEEPALIVE_RESOLVE_ONLY": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert resolved.returncode == 0, resolved.stderr
    assert Path(resolved.stdout.strip()) == dedicated


def test_install_keepalive_helper_deploys_via_ssh_and_validates_response(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, object] = {}

    class FakeProcess:
        returncode = 0

        async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:  # noqa: A002
            captured["stdin"] = input
            payload = {
                "protocol_info": {
                    "kind": "serverpilot-keepalive",
                    "schema_version": KEEPALIVE_SCHEMA_VERSION,
                    "implementation_version": __version__,
                    "capabilities": list(KEEPALIVE_PROTOCOL_INFO_CAPABILITIES),
                },
                "python": "/srv/work/env/main/bin/python",
                "torch_version": "2.8.0+cu128",
                "torch_cuda": "12.8",
                "driver_cuda": "12.9",
            }
            return json.dumps(payload).encode("utf-8"), b""

    async def fake_exec(*argv: str, **_kwargs: object) -> FakeProcess:
        captured["argv"] = argv
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    endpoint = EndpointConfig(
        id="server-test",
        host="10.0.0.5",
        port=2222,
        ssh_user="alice",
        workspace_path="/srv/alice/work",
    )
    result = asyncio.run(
        install_keepalive_helper(
            endpoint,
            python_paths=("/srv/alice/env/bin/python",),
            control_dir=tmp_path,
        )
    )
    assert result["endpoint_id"] == "server-test"
    assert result["workspace_path"] == "/srv/alice/work"
    assert result["python"] == "/srv/work/env/main/bin/python"
    assert result["torch_cuda"] == "12.8"
    assert isinstance(captured["stdin"], bytes)
    assert "alice@10.0.0.5" in captured["argv"]  # type: ignore[operator]


def test_cli_keepalive_wrapper_prints_portable_script() -> None:
    result = runner.invoke(app, ["keepalive", "wrapper"])
    assert result.exit_code == 0, result.output
    assert result.output == render_keepalive_wrapper()
