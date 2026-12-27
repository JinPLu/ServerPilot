"""One SSH address parser and explicit, address-scoped OpenSSH host key trust."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from ipaddress import ip_address
from pathlib import Path
from typing import Any


def normalize_host(host: str) -> str:
    """Only a single host is valid, never a pattern, option or address range."""
    if not isinstance(host, str) or not host:
        raise ValueError("provide one host")
    host = host.strip()
    if host.startswith("[") and host.endswith("]") and ":" in host:
        host = host[1:-1]
    if ":" in host:
        if "%" in host:
            raise ValueError("IPv6 zone IDs are not supported")
        return str(ip_address(host))
    host = host.removesuffix(".")
    if re.fullmatch(r"[0-9.]+", host):
        return str(ip_address(host))
    if len(host) > 253 or not all(
        re.fullmatch(r"[a-zA-Z0-9_](?:[a-zA-Z0-9_-]{0,61}[a-zA-Z0-9_])?", label)
        for label in host.split(".")
    ):
        raise ValueError("provide one IP address or host name")
    return host.lower()


def _port(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,5}", value) or not 1 <= int(value) <= 65535:
        raise ValueError("SSH port must be between 1 and 65535")
    return int(value)


def split_address(value: str) -> tuple[str, int]:
    """Require an explicit port. A bare IPv6 address has no unambiguous port."""
    host, _, port = value.rpartition(":")
    if ":" in host and not (host.startswith("[") and host.endswith("]")):
        raise ValueError("use [IPv6]:port")
    return normalize_host(host), _port(port)


def parse_ssh(ssh: str) -> tuple[str, int, str]:
    """Read a destination as data. No shell, SSH options or remote command."""
    if not isinstance(ssh, str) or len(ssh) > 512 or "\n" in ssh or "\r" in ssh:
        raise ValueError("provide a single SSH command")
    words = ssh.split()
    if not words or words.pop(0) != "ssh":
        raise ValueError("use ssh [-p PORT] USER@HOST")
    port = 22
    if len(words) == 3 and words[0] == "-p":
        port = _port(words[1])
        words = words[2:]
    elif len(words) == 2 and words[0].startswith("-p"):
        port = _port(words[0][2:])
        words = words[1:]
    if len(words) != 1 or words[0].count("@") != 1:
        raise ValueError("use ssh [-p PORT] USER@HOST without other options or commands")
    user, host = words[0].split("@")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,31}", user):
        raise ValueError("invalid SSH user")
    return normalize_host(host), port, user


def server_id(host: str, port: int) -> str:
    slug = re.sub("[^a-z0-9]+", "-", host).strip("-") or "host"
    if not slug[0].isalpha():
        slug = "server-" + slug
    if len(slug) > 105 or ":" in host or "_" in host:
        slug = slug[:104] + "-" + hashlib.sha256(host.encode()).hexdigest()[:12]
    return f"{slug}-p{port}"


class HostKeyError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class HostKey:
    algorithm: str
    blob: str

    @property
    def fingerprint(self) -> str:
        digest = hashlib.sha256(base64.b64decode(self.blob, validate=True)).digest()
        return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def scan_host_key(host: str, port: int) -> HostKey:
    """Ask OpenSSH for the one registered address, with no login or command."""
    try:
        result = subprocess.run(
            [
                "ssh-keyscan",
                "-T",
                "5",
                "-p",
                str(_port(str(port))),
                "-t",
                "ed25519,ecdsa,rsa",
                normalize_host(host),
            ],
            capture_output=True,
            timeout=8,
            stdin=subprocess.DEVNULL,
            check=True,
        )
        lines = [line.split() for line in result.stdout.decode("ascii").splitlines()]
        for algorithm in ("ssh-ed25519", "ecdsa-sha2-nistp256", "ssh-rsa"):
            keys = {row[2] for row in lines if len(row) == 3 and row[1] == algorithm}
            if not keys:
                continue
            if len(keys) != 1:
                raise HostKeyError(
                    "host_key_conflict", "different public keys answered at this address"
                )
            key = HostKey(algorithm, keys.pop())
            # Validate the wire key, not just its base64 wrapping.
            verified = subprocess.run(
                ["ssh-keygen", "-lf", "-", "-E", "sha256"],
                input=f"{algorithm} {key.blob}\n".encode(),
                capture_output=True,
                check=True,
                timeout=3,
            )
            if key.fingerprint.encode() in verified.stdout.split():
                return key
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    raise HostKeyError("host_key_unavailable", "could not read a public key for this SSH address")


@dataclass(frozen=True)
class _Pending:
    endpoint: tuple[str, str, int, str, str]
    key: HostKey
    previous: tuple[bytes, ...]
    confirmation: str
    expires: float
    accepted: bool = False

    def challenge(self) -> dict[str, Any]:
        return {
            "host": self.endpoint[1],
            "port": self.endpoint[2],
            "algorithm": self.key.algorithm,
            "fingerprint": self.key.fingerprint,
            "confirmation": self.confirmation,
            "replacing": any(line.split()[2] != self.key.blob.encode() for line in self.previous),
        }


class HostTrust:
    """The domain thread owns the pending decisions. Only the scan runs away from it."""

    def __init__(
        self, path: Path | None = None, *, scan: Callable[[str, int], HostKey] = scan_host_key
    ):
        self.path = path or Path.home() / ".ssh" / "known_hosts"
        self.scan = scan
        self._pending: dict[str, _Pending] = {}

    @staticmethod
    def _identity(endpoint: dict[str, Any]) -> tuple[str, str, int, str, str]:
        return (
            endpoint["id"],
            normalize_host(endpoint["host"]),
            endpoint["port"],
            endpoint["ssh_user"],
            endpoint["created_at"],
        )

    @staticmethod
    def _target(host: str, port: int) -> str:
        return host if port == 22 else f"[{host}]:{port}"

    def _current(self, target: str) -> tuple[bytes, tuple[bytes, ...]]:
        """Use OpenSSH's lookup for both cleartext and hashed entries."""
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return b"", ()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise HostKeyError("host_key_conflict", "review this known_hosts file manually")
        current = self.path.read_bytes()
        try:
            lookup = subprocess.run(
                ["ssh-keygen", "-F", target, "-f", str(self.path)],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=3,
            )
        except subprocess.SubprocessError as exc:
            raise HostKeyError("host_key_unavailable", "could not inspect known_hosts") from exc
        if lookup.returncode not in (0, 1) or lookup.stderr:
            raise HostKeyError("host_key_conflict", "could not inspect known_hosts safely")
        matching = tuple(
            line for line in lookup.stdout.splitlines() if line and not line.startswith(b"#")
        )
        for line in matching:
            fields = line.split()
            # Do not rewrite another host, a wildcard, an authority or a revocation.
            if (
                len(fields) < 3
                or line not in current.splitlines()
                or (fields[0].lower() != target.encode() and not fields[0].startswith(b"|1|"))
            ):
                raise HostKeyError(
                    "host_key_conflict", "review the shared or marked host entry manually"
                )
        return current, matching

    def offer(self, endpoint: dict[str, Any], key: HostKey) -> dict[str, Any]:
        identity = self._identity(endpoint)
        server, host, port, _, _ = identity
        _, previous = self._current(self._target(host, port))
        if any(
            line.split()[1:3] == [key.algorithm.encode(), key.blob.encode()] for line in previous
        ):
            raise HostKeyError(
                "host_key_conflict",
                "this key is already in known_hosts; review the SSH configuration for this address",
            )
        pending = self._pending.get(server)
        now = time.monotonic()
        if (
            not pending
            or pending.accepted
            or pending.endpoint != identity
            or pending.key != key
            or pending.previous != previous
            or pending.expires <= now
        ):
            pending = _Pending(identity, key, previous, secrets.token_urlsafe(24), now + 900)
            self._pending[server] = pending
        return pending.challenge()

    def pending(self, endpoint: dict[str, Any]) -> dict[str, Any] | None:
        """Read the same decision across clients without a scan or extending its expiry."""
        pending = self._pending.get(endpoint["id"])
        if (
            pending is None
            or pending.accepted
            or pending.expires <= time.monotonic()
            or pending.endpoint != self._identity(endpoint)
        ):
            return None
        return pending.challenge()

    def withdraw(self, endpoint: dict[str, Any], confirmation: str) -> None:
        """A failed recheck must not leave an earlier fingerprint up for review."""
        current = self.pending(endpoint)
        if current and current["confirmation"] == confirmation:
            del self._pending[endpoint["id"]]

    def check(self, endpoint: dict[str, Any], confirmation: str, fingerprint: str) -> HostKey:
        pending = self._pending.get(endpoint["id"])
        if not pending or pending.expires <= time.monotonic():
            raise HostKeyError(
                "host_key_expired", "verify the server again before trusting its public key"
            )
        if (
            pending.endpoint != self._identity(endpoint)
            or confirmation != pending.confirmation
            or fingerprint != pending.key.fingerprint
        ):
            raise HostKeyError(
                "host_key_changed", "verify the current address and fingerprint again"
            )
        return pending.key

    def accept(self, endpoint: dict[str, Any], confirmation: str, key: HostKey) -> bool:
        """After a fresh scan, change only this exact address and only as shown."""
        self.check(endpoint, confirmation, key.fingerprint)
        pending = self._pending[endpoint["id"]]
        _, host, port, _, _ = pending.endpoint
        target = self._target(host, port)
        current, previous = self._current(target)
        if previous and all(
            line.split()[1:3] == [key.algorithm.encode(), key.blob.encode()] for line in previous
        ):
            return False
        if pending.accepted or previous != pending.previous or key != pending.key:
            raise HostKeyError(
                "host_key_changed", "the host key or known_hosts changed; verify again"
            )
        kept = b"".join(
            line
            for line in current.splitlines(keepends=True)
            if line.rstrip(b"\r\n") not in previous
        )
        if kept and not kept.endswith(b"\n"):
            kept += b"\n"
        # Keep a hashed address hashed when replacing its key.
        host_field = next(
            (row.split()[0] for row in previous if row.startswith(b"|1|")), target.encode()
        )
        replacement = kept + host_field + f" {key.algorithm} {key.blob}\n".encode()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as output:
            temporary = Path(output.name)
        try:
            temporary.write_bytes(replacement)
            if self._current(target)[0] != current:
                raise HostKeyError("host_key_changed", "known_hosts changed; verify again")
            os.replace(temporary, self.path)
            self._pending[endpoint["id"]] = replace(pending, accepted=True)
        finally:
            temporary.unlink(missing_ok=True)
        return True
