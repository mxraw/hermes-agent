"""OpenBSD gateway boot registration: the packaged rc.d(8) service or crontab.

When the OpenBSD package's ``hermes_gateway`` rc.d script is installed it is
the supervisor and lifecycle commands go through rcctl(8). Otherwise OpenBSD
has no user service manager and ``@reboot`` starts the invoking user's
gateway. A failed ``crontab -l`` that is not "no crontab" must not be written
back, or the user's other jobs disappear.
"""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path
from typing import Callable

CRON_TAG = "hermes-gateway"
CRON_PATH = "/usr/local/bin:/usr/bin:/bin"
CRONTAB_TIMEOUT = 15.0
RCD_SERVICE = "hermes_gateway"
RCD_SCRIPT = Path("/etc/rc.d") / RCD_SERVICE
_RC_CONF_PATHS = (Path("/etc/rc.conf"), Path("/etc/rc.conf.local"))


class CrontabReadError(RuntimeError):
    """``crontab -l`` failed for a reason other than a missing crontab."""


class RcctlError(RuntimeError):
    """``rcctl(8)`` failed to manage the packaged hermes_gateway service."""


def rc_d_service_installed(script: str | Path = RCD_SCRIPT) -> bool:
    """True when the OpenBSD rc.d(8) script for the gateway is installed."""
    try:
        return Path(script).is_file()
    except OSError:
        return False


def _rcctl_ok(args: list[str], run: Callable | None, timeout: float) -> bool:
    runner = run or subprocess.run
    try:
        result = runner(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                        timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def rc_d_service_enabled(run: Callable | None = None, timeout: float = CRONTAB_TIMEOUT) -> bool:
    """True when rcctl(8) lists the hermes_gateway service as enabled."""
    runner = run or subprocess.run
    try:
        result = runner(["rcctl", "ls", "on"], capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and RCD_SERVICE in (result.stdout or "").splitlines()


def rc_d_service_running(run: Callable | None = None, timeout: float = CRONTAB_TIMEOUT) -> bool:
    """True when rcctl(8) reports the hermes_gateway service running."""
    return _rcctl_ok(["rcctl", "check", RCD_SERVICE], run, timeout)


def rc_d_service_home(run: Callable | None = None, timeout: float = CRONTAB_TIMEOUT) -> Path | None:
    """HERMES_HOME served by the packaged rc.d(8) service, when it can be determined."""
    import pwd
    runner = run or subprocess.run
    home = None
    try:
        result = runner(["rcctl", "get", RCD_SERVICE, "user"], capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=timeout, check=False)
        user = (result.stdout or "").strip()
        if result.returncode == 0 and user:
            home = Path(pwd.getpwnam(user).pw_dir) / ".hermes"
    except (KeyError, OSError, subprocess.SubprocessError):
        pass
    for path in _RC_CONF_PATHS:
        try:
            lines = path.read_text().splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.split("#", 1)[0].strip()
            if line.startswith("hermes_gateway_execdir="):
                value = line.split("=", 1)[1].strip().strip("'\"")
                if value:
                    home = Path(value)
    return home


def rcctl_service_command(verb: str, *, root: bool = False) -> list[str]:
    """rcctl(8) command for the packaged service, using doas when not root."""
    return ([] if root else ["doas"]) + ["rcctl", verb, RCD_SERVICE]


def cron_marker(hermes_home: str, profile: str) -> str:
    """Return the comment that identifies one user's gateway line."""
    return f"# {CRON_TAG} home={hermes_home} profile={profile}"


def system_boot_command(username: str, hermes_home: str, command: list[str]) -> list[str]:
    """Boot the gateway as ``username``, not as root.

    OpenBSD ``su`` has no GNU ``-c``. The command is a shell argument after the
    login name: ``su -s /bin/sh user -c '...'``. ``-s /bin/sh`` avoids the
    user's login shell.
    """
    inner = "export HERMES_HOME=" + shlex.quote(hermes_home) + "; exec " + " ".join(shlex.quote(part) for part in command)
    return ["/usr/bin/su", "-s", "/bin/sh", username, "-c", inner]


def missing_crontab(returncode: int, stderr: str) -> bool:
    """True only for crontab's own "no crontab for this user" failure."""
    return returncode != 0 and "no crontab for" in stderr


def render_cron_line(command: list[str], hermes_home: str, profile: str) -> str:
    """One ``@reboot`` line. The command is absolute; cron's default PATH is not used."""
    cmd_dir = str(Path(command[0]).parent) if command else ""
    path = CRON_PATH if not cmd_dir or cmd_dir in CRON_PATH.split(":") else f"{CRON_PATH}:{cmd_dir}"
    quoted = " ".join(shlex.quote(part) for part in command)
    log = shlex.quote(f"{hermes_home}/logs/gateway.log")
    return f"@reboot PATH={shlex.quote(path)} {quoted} >> {log} 2>&1 {cron_marker(hermes_home, profile)}"


def _has_marker(line: str, marker: str) -> bool:
    """True for this exact marker, not a longer profile name sharing its prefix."""
    stripped = line.rstrip()
    return stripped == marker or stripped.endswith(" " + marker) or stripped.endswith("\t" + marker)


def _has_active_marker(line: str, marker: str) -> bool:
    return not line.lstrip().startswith("#") and _has_marker(line, marker)


def merge_crontab(existing: str, line: str, marker: str) -> str:
    """Replace any line carrying ``marker`` and keep every other line."""
    kept = [item for item in existing.splitlines() if not _has_marker(item, marker)]
    kept.append(line)
    return "\n".join(kept) + "\n"


def remove_marked_lines(existing: str, marker: str) -> str:
    """Drop lines carrying ``marker``. Other lines stay, including their order."""
    kept = [item for item in existing.splitlines() if not _has_marker(item, marker)]
    if not kept:
        return ""
    return "\n".join(kept) + "\n"


def _read_crontab(run: Callable, timeout: float | None = None) -> str:
    timeout = CRONTAB_TIMEOUT if timeout is None else timeout
    kwargs = {"capture_output": True, "encoding": "utf-8", "errors": "surrogateescape", "timeout": timeout}
    try:
        result = run(["crontab", "-l"], **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise CrontabReadError(f"crontab -l timed out after {timeout:g}s") from exc
    stderr = result.stderr or ""
    if missing_crontab(result.returncode, stderr):
        return ""
    if result.returncode != 0:
        raise CrontabReadError(stderr.strip() or "crontab -l failed")
    return result.stdout or ""


def _write_crontab(text: str, run: Callable, timeout: float = CRONTAB_TIMEOUT) -> None:
    try:
        result = run(["crontab", "-"], input=text, encoding="utf-8", errors="surrogateescape",
                     capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise CrontabReadError(f"crontab write timed out after {timeout:g}s") from exc
    if getattr(result, "returncode", 0) != 0:
        stderr = getattr(result, "stderr", "") or ""
        raise CrontabReadError(stderr.strip() or "crontab write failed")


def boot_line_installed(hermes_home: str, profile: str, run: Callable = subprocess.run) -> bool:
    """Whether this profile's active ``@reboot`` line is in the user's crontab."""
    marker = cron_marker(hermes_home, profile)
    return any(_has_active_marker(line, marker) for line in _read_crontab(run).splitlines())


def boot_line_homes(run: Callable = subprocess.run) -> set[str]:
    """Return every Hermes home named by a boot line in the user's crontab."""
    prefix = f"# {CRON_TAG} home="
    homes: set[str] = set()
    for line in _read_crontab(run).splitlines():
        stripped = line.rstrip()
        if stripped.lstrip().startswith("#"):
            continue
        index = stripped.rfind(prefix)
        if index == -1:
            continue
        home, sep, profile = stripped[index + len(prefix):].partition(" profile=")
        if sep and home and profile:
            homes.add(home)
    return homes


def boot_line_profile(hermes_home: str, run: Callable = subprocess.run, timeout: float | None = None) -> str | None:
    """Return the profile named by a boot line for ``hermes_home``, or None."""
    marker = f"# {CRON_TAG} home={hermes_home} profile="
    for line in _read_crontab(run, timeout=timeout).splitlines():
        stripped = line.rstrip()
        if stripped.lstrip().startswith("#"):
            continue
        index = stripped.rfind(marker)
        if index != -1:
            profile = stripped[index + len(marker):]
            if profile:
                return profile
    return None


def install_boot_line(command: list[str], hermes_home: str, profile: str, run: Callable = subprocess.run) -> None:
    """Insert or replace this profile's ``@reboot`` line. Does not write on a bad read."""
    existing = _read_crontab(run)
    marker = cron_marker(hermes_home, profile)
    merged = merge_crontab(existing, render_cron_line(command, hermes_home, profile), marker)
    if merged != existing:
        _write_crontab(merged, run)


def uninstall_boot_line(hermes_home: str, profile: str, run: Callable = subprocess.run) -> bool:
    """Remove this profile's line. Does not write on a bad read or when it is absent."""
    existing = _read_crontab(run)
    updated = remove_marked_lines(existing, cron_marker(hermes_home, profile))
    if updated == existing:
        return False
    _write_crontab(updated, run)
    return True
