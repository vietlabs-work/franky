"""Franky's packaged container policies and host-policy selection."""

from contextlib import suppress
from http.client import HTTPException, HTTPResponse
import io
import json
import os
from pathlib import Path
import selectors
import signal
import stat
import subprocess
import time
from types import SimpleNamespace


# The JSON is moby/profiles/seccomp/default.json at this immutable commit. Its Apache-2.0
# notice is moby/profiles/LICENSE at the same commit. The default profile is byte-identical
# to upstream except for the repository-required final newline.
MOBY_PROFILES_COMMIT = "61eaf32614c7c71b60bd8927d3e6a4ffc8ff1f31"
# The AppArmor profiles render Moby v27.3.1's profiles/apparmor/template.go for an
# unconfined daemon. The hash pins that reviewed template; the existing Moby license applies.
MOBY_APPARMOR_TEMPLATE_SHA256 = "42130ca5908f45263facef820961d9e1a988e82f8a2937f4658e7bcccc96cc07"
_PACKAGE = Path(__file__).resolve().parent
DEFAULT_SECCOMP = _PACKAGE / "security-default.json"
TASK_SECCOMP = _PACKAGE / "security-task.json"
TASK_APPARMOR = _PACKAGE / "security-task.apparmor"
TASK_APPARMOR_NAME = "franky-task"
# Task-only additions support RootlessKit 2.3.1, slirp4netns 1.2.0, and runc 1.1.14.
# clone admits NEWUSER/NEWNS; unshare admits namespace flags plus FS/FILES, not NEWTIME.
# The kernel still requires namespace-local capabilities for mount, pivot_root, setns,
# sethostname, and umount2. Outer capabilities remain SETUID/SETGID only.
# keyctl remains blocked with ENOSYS because runc treats unavailable keyrings as optional.
# tests/test_security.py pins the complete delta; smoke-security and smoke-dind verify it.
SECCOMP_LICENSE = _PACKAGE / "security-default.LICENSE"
SECURITY_FILES = (
    DEFAULT_SECCOMP,
    TASK_SECCOMP,
    TASK_APPARMOR,
    SECCOMP_LICENSE,
)


class SecurityPolicyError(ValueError):
    """Docker host policy could not be selected safely."""


_DOCKER_PROBE_TIMEOUT = 10  # a loaded host can need more than 3 seconds to answer
_MAX_DOCKER_PROBE_BYTES = 1024 * 1024


def _docker_cli(argv: list[str], deadline: float) -> str:
    result = subprocess.run(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=True,
        timeout=max(0, deadline - time.monotonic()),
    )
    return result.stdout


def _unix_probe_host(deadline: float) -> str | None:
    # Keep Docker's request construction for custom routing and remote contexts.
    if (
        os.name != "posix"
        or os.environ.get("DOCKER_CUSTOM_HEADERS")
        or os.environ.get("DOCKER_API_VERSION")
    ):
        return None
    host = _docker_cli(
        ["docker", "context", "inspect", "--format", '{{(index .Endpoints "docker").Host}}'],
        deadline,
    ).strip()
    if not host.startswith("unix:///") or len(host.splitlines()) != 1:
        return None

    config_dir = Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker")
    try:
        fd = os.open(config_dir / "config.json", os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return host
    with os.fdopen(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = file.read(_MAX_DOCKER_PROBE_BYTES + 1)
    if len(data) > _MAX_DOCKER_PROBE_BYTES:
        return None
    config = json.loads(data or b"{}")
    if not isinstance(config, dict) or any(
        key.lower() == "httpheaders" and value for key, value in config.items()
    ):
        return None
    return host


def _docker_info_response(host: str, deadline: float) -> bytes:
    argv = ["docker", "--host", host, "system", "dial-stdio"]
    with subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as process:
        try:
            # Keep stdin open until the daemon replies. Desktop can reject a half-closed request.
            process.stdin.write(b"GET /info HTTP/1.1\r\nHost: docker\r\nConnection: close\r\n\r\n")
            process.stdin.flush()
            data = bytearray()
            with selectors.DefaultSelector() as reader:
                reader.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not reader.select(remaining):
                        raise subprocess.TimeoutExpired(argv, _DOCKER_PROBE_TIMEOUT)
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > _MAX_DOCKER_PROBE_BYTES:
                        raise ValueError("Docker info exceeds the response limit")
            if process.wait(timeout=max(0, deadline - time.monotonic())):
                raise ValueError("Docker daemon transport failed")
        except BaseException:
            # The transport can own an SSH subprocess that still holds the pipes.
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            raise
    return bytes(data)


def select_task_apparmor() -> str | None:
    """Select Franky's task profile only when Docker reports AppArmor support."""
    try:
        deadline = time.monotonic() + _DOCKER_PROBE_TIMEOUT
        host = _unix_probe_host(deadline)
        if host is None:
            options = json.loads(
                _docker_cli(["docker", "info", "--format", "{{json .SecurityOptions}}"], deadline)
            )
        else:
            raw = _docker_info_response(host, deadline)
            with HTTPResponse(SimpleNamespace(makefile=lambda *_: io.BytesIO(raw))) as response:
                response.begin()
                info = json.loads(response.read()) if response.status == 200 else None
            options = info.get("SecurityOptions") if isinstance(info, dict) else None
    except (HTTPException, OSError, RecursionError, ValueError, subprocess.SubprocessError) as exc:
        raise SecurityPolicyError("could not inspect Docker security options") from exc
    if not isinstance(options, list) or not all(isinstance(value, str) for value in options):
        raise SecurityPolicyError("could not inspect Docker security options")
    return TASK_APPARMOR_NAME if "name=apparmor" in options else None
