from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hermes_cli.gateway_openbsd import (
    CrontabReadError,
    boot_line_homes,
    boot_line_installed,
    boot_line_profile,
    cron_marker,
    install_boot_line,
    merge_crontab,
    missing_crontab,
    rc_d_service_installed as _real_rc_d_service_installed,
    remove_marked_lines,
    render_cron_line,
    system_boot_command,
    uninstall_boot_line,
)


@pytest.fixture(autouse=True)
def _no_host_rc_d_service(monkeypatch):
    """Keep tests hermetic when the package is installed on the build host."""
    import hermes_cli.gateway_openbsd as gateway_openbsd

    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed",
                        lambda *args, **kwargs: False)

# Same synthetic target user as tests/hermes_cli/test_gateway_service.py.
# These strings are not opened; tests that need a real directory use tmp_path / "alice".
_USER = "alice"
_HOME = "/home/alice/.hermes"
_BINARY = "/home/alice/.local/bin/hermes"


def test_render_cron_line_does_not_use_bare_hermes():
    line = render_cron_line([_BINARY, "gateway", "run"], _HOME, "default")
    assert line.startswith("@reboot ")
    assert "PATH=/usr/local/bin:/usr/bin:/bin:" in line
    assert _BINARY in line
    assert "@reboot hermes " not in line
    assert line.endswith(f">> {_HOME}/logs/gateway.log 2>&1 # hermes-gateway home={_HOME} profile=default")


def test_render_cron_line_quotes_command_dir_with_spaces():
    line = render_cron_line(["/opt/hermes app/bin/python", "-m", "hermes_cli.main"], _HOME, "default")
    assert "PATH='/usr/local/bin:/usr/bin:/bin:/opt/hermes app/bin'" in line
    assert "'/opt/hermes app/bin/python' -m hermes_cli.main" in line


def test_render_cron_line_quotes_log_path_with_spaces():
    home = "/home/al ice/.hermes"
    line = render_cron_line([_BINARY, "gateway", "run"], home, "default")
    assert f">> '{home}/logs/gateway.log' 2>&1" in line


def test_merge_replaces_existing_marker():
    marker = cron_marker(_HOME, "default")
    existing = f"0 * * * * echo keep\n@reboot old {marker}\n"
    merged = merge_crontab(existing, "@reboot new " + marker, marker)
    assert merged.count("@reboot") == 1
    assert "echo keep" in merged
    assert "old" not in merged


def test_remove_marked_line_keeps_unrelated():
    marker = cron_marker(_HOME, "default")
    existing = f"0 * * * * echo keep\n@reboot gone {marker}\n"
    assert remove_marked_lines(existing, marker).strip() == "0 * * * * echo keep"


def test_marker_does_not_match_a_profile_with_the_same_prefix():
    default = cron_marker(_HOME, "default")
    work = cron_marker(_HOME, "default-work")
    existing = f"@reboot cmd {work}\n"
    assert remove_marked_lines(existing, default).strip() == f"@reboot cmd {work}"
    merged = merge_crontab(existing, "@reboot new " + default, default)
    assert f"@reboot cmd {work}" in merged
    assert merged.count("@reboot") == 2


def test_boot_line_installed_ignores_profile_with_the_same_prefix():
    work = cron_marker(_HOME, "default-work")

    def run(argv, **kwargs):
        class R:
            returncode = 0
            stdout = f"@reboot cmd {work}\n"
            stderr = ""
        return R()

    assert not boot_line_installed(_HOME, "default", run=run)
    assert boot_line_installed(_HOME, "default-work", run=run)


def test_crontab_read_and_write_preserve_non_utf8_bytes():
    read_kwargs = {}
    write_kwargs = {}
    raw = "0 * * * * echo \udcff\n"

    def run(argv, **kwargs):
        if argv == ["crontab", "-l"]:
            read_kwargs.update(kwargs)
            stdout = raw
        else:
            write_kwargs.update(kwargs)
            stdout = ""

        class R:
            returncode = 0
            stdout = ""
            stderr = ""
        result = R()
        result.stdout = stdout
        return result

    install_boot_line([_BINARY, "gateway", "run"], _HOME, "default", run=run)
    assert read_kwargs["errors"] == "surrogateescape"
    assert write_kwargs["errors"] == "surrogateescape"
    assert "\udcff" in write_kwargs["input"]


def test_crontab_timeouts_become_readable_errors():
    import subprocess
    from hermes_cli.gateway_openbsd import CrontabReadError

    def slow_read(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

    with pytest.raises(CrontabReadError, match="crontab -l timed out"):
        install_boot_line([_BINARY, "gateway", "run"], _HOME, "default", run=slow_read)

    def slow_write(argv, **kwargs):
        if argv == ["crontab", "-l"]:
            class R:
                returncode = 0
                stdout = ""
                stderr = ""
            return R()
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

    with pytest.raises(CrontabReadError, match="crontab write timed out"):
        install_boot_line([_BINARY, "gateway", "run"], _HOME, "default", run=slow_write)


def test_runtime_discovery_maps_a_crontab_timeout_to_timeout_error(monkeypatch, tmp_path):
    import subprocess
    import time
    from hermes_cli import gateway_runtime_service as service
    from hermes_cli.gateway_openbsd import CrontabReadError

    def timeout(target, timeout=None):
        raise CrontabReadError("timed out") from subprocess.TimeoutExpired(["crontab", "-l"], timeout or 1)

    monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_profile", timeout)
    with pytest.raises(TimeoutError):
        service._openbsd((tmp_path / ".hermes").resolve(), deadline=time.monotonic() + 5)


def test_missing_crontab_is_only_that_stderr():
    assert missing_crontab(1, f"crontab: no crontab for {_USER}\n")
    assert not missing_crontab(1, f"crontab: you ({_USER}) are not allowed to use this program\n")
    assert not missing_crontab(0, "")


def test_read_failure_does_not_write():
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)

        class R:
            returncode = 1
            stdout = ""
            stderr = f"crontab: you ({_USER}) are not allowed to use this program\n"
        return R()

    with pytest.raises(CrontabReadError):
        install_boot_line([_BINARY, "gateway", "run"], _HOME, "default", run=run)
    assert calls == [["crontab", "-l"]]


def test_write_failure_raises():
    seen = {}

    def run(argv, **kwargs):
        if argv == ["crontab", "-"]:
            seen.update(kwargs)

        class R:
            returncode = 0 if argv == ["crontab", "-l"] else 1
            stdout = ""
            stderr = "crontab: permission denied\n"
        return R()

    with pytest.raises(CrontabReadError, match="permission denied"):
        install_boot_line([_BINARY, "gateway", "run"], _HOME, "default", run=run)
    assert seen["capture_output"] is True


def test_install_of_existing_line_does_not_write():
    line = render_cron_line([_BINARY, "gateway", "run"], _HOME, "default")
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)

        class R:
            returncode = 0
            stdout = line + "\n"
            stderr = ""
        return R()

    install_boot_line([_BINARY, "gateway", "run"], _HOME, "default", run=run)
    assert calls == [["crontab", "-l"]]


def test_uninstall_of_absent_line_does_not_write():
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)

        class R:
            returncode = 0
            stdout = "0 * * * * echo keep\n"
            stderr = ""
        return R()

    assert uninstall_boot_line(_HOME, "default", run=run) is False
    assert calls == [["crontab", "-l"]]


def test_crontab_read_errors_get_actionable_gateway_guidance():
    from hermes_cli.gateway_command_errors import explain_service_failure
    from hermes_cli.gateway_openbsd import CrontabReadError

    lines = explain_service_failure(CrontabReadError("crontab: permission denied"))
    assert lines is not None
    assert "crontab" in lines[0].lower()
    assert any("permission denied" in line for line in lines)
    assert "retry" in lines[-1].lower()


def test_doas_user_is_used_for_system_service_identity(monkeypatch):
    import hermes_constants
    import pwd
    from pathlib import Path
    import types
    import hermes_cli.gateway as gw

    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setenv("DOAS_USER", _USER)
    monkeypatch.setenv("USER", "root")
    monkeypatch.setenv("LOGNAME", "root")
    monkeypatch.setattr(gw, "account_identity",
                        lambda account: (account, "staff", "/home/alice", 1001))
    assert gw._system_service_identity() == (_USER, "staff", "/home/alice", 1001)
    assert gw._default_system_service_user() == _USER

    monkeypatch.setattr(hermes_constants.os, "geteuid", lambda: 0)
    monkeypatch.setattr(pwd, "getpwnam",
                        lambda name: types.SimpleNamespace(pw_dir="/home/alice"))
    assert hermes_constants.sudo_invoker_default_home() == Path("/home/alice/.hermes")


def test_openbsd_system_scope_requires_root_with_doas_hint(monkeypatch):
    import hermes_cli.gateway as gw

    monkeypatch.setattr(gw.os, "geteuid", lambda: 1000)
    with pytest.raises(gw.SystemScopeRequiresRootError, match="doas"):
        gw._openbsd_require_system_root("install")


def test_openbsd_scope_resolves_a_numeric_run_as_user(monkeypatch):
    import pwd
    import types
    import hermes_cli.gateway as gw

    monkeypatch.setattr(gw, "_openbsd_require_system_root", lambda action: None)
    monkeypatch.setattr(gw, "_system_service_identity",
                        lambda run_as_user: ("1001", "staff", "/home/alice", 1001))
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: types.SimpleNamespace(pw_name="alice"))
    monkeypatch.setattr(gw, "_hermes_home_for_target_user", lambda home: "/home/alice/.hermes")
    monkeypatch.setattr(gw, "_profile_arg", lambda *args, **kwargs: "")
    assert gw._openbsd_scope(True, None) == ("alice", "/home/alice/.hermes", "default")


def test_boot_line_homes_reads_every_marked_home():
    lines = render_cron_line([_BINARY, "gateway", "run"], _HOME, "default") + "\n" + \
        render_cron_line([_BINARY, "gateway", "run"], "/home/bob/.hermes", "default") + "\n" + \
        "# " + render_cron_line([_BINARY, "gateway", "run"], "/home/carol/.hermes", "default") + "\n"

    def run(argv, **kwargs):
        class R:
            returncode = 0
            stdout = lines
            stderr = ""
        return R()

    assert boot_line_homes(run=run) == {_HOME, "/home/bob/.hermes"}


def test_get_service_pids_includes_openbsd_crontab_services(monkeypatch):
    import hermes_cli.gateway as gw

    monkeypatch.setattr(gw, "supports_systemd_services", lambda: False)
    monkeypatch.setattr(gw, "is_macos", lambda: False)
    monkeypatch.setattr(gw, "is_windows", lambda: False)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr(gw, "get_hermes_home", lambda: Path(_HOME))
    monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_homes",
                        lambda: {_HOME, "/home/bob/.hermes"})
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home",
                        lambda home: 111 if str(home) == _HOME else 222)
    assert gw._get_service_pids() == {111}
    assert gw._get_service_pids(all_profiles=True) == {111, 222}


def test_get_service_pids_skips_openbsd_in_a_container(monkeypatch):
    import hermes_cli.gateway as gw

    monkeypatch.setattr(gw, "supports_systemd_services", lambda: False)
    monkeypatch.setattr(gw, "is_macos", lambda: False)
    monkeypatch.setattr(gw, "is_windows", lambda: False)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr(gw, "is_container", lambda: True)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_homes",
                        lambda: pytest.fail("container must not read crontab"))
    assert gw._get_service_pids() == set()


def test_get_service_pids_ignores_unreadable_openbsd_crontab(monkeypatch):
    import hermes_cli.gateway as gw

    def missing():
        raise FileNotFoundError("crontab")

    monkeypatch.setattr(gw, "supports_systemd_services", lambda: False)
    monkeypatch.setattr(gw, "is_macos", lambda: False)
    monkeypatch.setattr(gw, "is_windows", lambda: False)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_homes", missing)
    assert gw._get_service_pids() == set()


def test_boot_line_profile_finds_only_the_matching_home():
    line = render_cron_line([_BINARY, "gateway", "run"], _HOME, "default")

    def run(argv, **kwargs):
        class R:
            returncode = 0
            stdout = line + "\n"
            stderr = ""
        return R()

    assert boot_line_profile(_HOME, run=run) == "default"
    assert boot_line_profile(_HOME + "-other", run=run) is None


def test_runtime_discovery_finds_the_openbsd_crontab_service(monkeypatch, tmp_path):
    import time
    from hermes_cli import gateway_runtime_service as service

    home = (tmp_path / ".hermes").resolve()
    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_installed", lambda: False)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_profile",
                        lambda target, timeout=None: "default")
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda target: 4321)
    found = service._openbsd(home, deadline=time.monotonic() + 10)
    assert found is not None
    assert found.backend == "openbsd"
    assert found.running is True
    assert found.home == home


def test_runtime_discovery_bounds_the_crontab_read(monkeypatch, tmp_path):
    import time
    from hermes_cli import gateway_runtime_service as service

    seen = {}

    def fake_profile(target, timeout=None):
        seen["timeout"] = timeout
        return "default"

    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_installed", lambda: False)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_profile", fake_profile)
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda *args, **kwargs: None)
    service._openbsd((tmp_path / ".hermes").resolve(), deadline=time.monotonic() + 10)
    assert 0 < seen["timeout"] <= 10


def test_runtime_discovery_treats_a_missing_crontab_binary_as_unmanaged(monkeypatch, tmp_path):
    import time
    from hermes_cli import gateway_runtime_service as service

    def missing(target, timeout=None):
        raise FileNotFoundError("crontab")

    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_installed", lambda: False)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_profile", missing)
    assert service._openbsd((tmp_path / ".hermes").resolve(), deadline=time.monotonic() + 5) is None


def test_runtime_discovery_reports_a_crontab_read_failure(monkeypatch, tmp_path):
    import time
    from hermes_cli import gateway_runtime_service as service
    from hermes_cli.gateway_openbsd import CrontabReadError

    def fail(target, timeout=None):
        raise CrontabReadError("crontab: permission denied")

    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_installed", lambda: False)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_profile", fail)
    with pytest.raises(service.RuntimeStartError) as caught:
        service._openbsd((tmp_path / ".hermes").resolve(), deadline=time.monotonic() + 5)
    assert caught.value.reason == "service_manager_unavailable"
    assert "permission denied" in (caught.value.detail or "")


def test_runtime_start_targets_the_openbsd_service_home(monkeypatch, tmp_path, capsys):
    import hermes_constants
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_runtime_service as service

    home = (tmp_path / ".hermes").resolve()
    calls = []
    monkeypatch.setattr(hermes_constants, "set_hermes_home_override",
                        lambda target: calls.append(("home", target)) or "token")
    monkeypatch.setattr(hermes_constants, "reset_hermes_home_override",
                        lambda token: calls.append(("reset", token)))
    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_installed", lambda: False)
    monkeypatch.setattr(gw, "_openbsd_start_gateway", lambda **kwargs: calls.append(("start", kwargs)))
    existing = service.ExistingService("openbsd", (), False, home=home)
    service.start_existing_gateway_service(existing, deadline=0.0)
    assert calls == [("home", home), ("start", {"announce": False}), ("reset", "token")]
    assert capsys.readouterr().out == ""


def test_commented_out_boot_line_is_not_reported_as_installed():
    line = "# " + render_cron_line([_BINARY, "gateway", "run"], _HOME, "default")

    def run(argv, **kwargs):
        class R:
            returncode = 0
            stdout = line + "\n"
            stderr = ""
        return R()

    assert not boot_line_installed(_HOME, "default", run=run)
    assert boot_line_profile(_HOME, run=run) is None


def test_boot_line_installed_matches_only_its_profile():
    marker = cron_marker(_HOME, "default")

    def run(argv, **kwargs):
        class R:
            returncode = 0
            stdout = f"0 * * * * echo keep\n@reboot cmd {marker}\n"
            stderr = ""
        return R()

    assert boot_line_installed(_HOME, "default", run=run)
    assert not boot_line_installed(_HOME, "work", run=run)


def test_system_boot_command_runs_as_named_user():
    cmd = system_boot_command(_USER, _HOME, [_BINARY, "gateway", "run"])
    assert cmd[:4] == ["/usr/bin/su", "-s", "/bin/sh", _USER]
    assert cmd[4] == "-c"
    assert f"HERMES_HOME={_HOME}" in cmd[5]
    assert _BINARY in cmd[5]


def test_service_backend_is_openbsd(monkeypatch):
    import hermes_cli.gateway as gw

    monkeypatch.setattr(gw, "supports_systemd_services", lambda: False)
    monkeypatch.setattr(gw, "is_macos", lambda: False)
    monkeypatch.setattr(gw, "is_windows", lambda: False)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    assert gw._service_backend() == "openbsd"


def test_start_does_not_spawn_when_pid_is_alive(monkeypatch):
    import hermes_cli.gateway as gw

    spawned = []
    monkeypatch.setattr(gw, "_openbsd_scope", lambda system, run_as_user: (None, _HOME, "default"))
    monkeypatch.setattr(gw.subprocess, "Popen", lambda *args, **kwargs: spawned.append(args))
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda *args, **kwargs: 4242)
    gw._openbsd_start_gateway()
    assert spawned == []


def test_quiet_start_does_not_print_when_already_running(monkeypatch, capsys):
    import hermes_cli.gateway as gw

    monkeypatch.setattr(gw, "_openbsd_scope", lambda system, run_as_user: (None, _HOME, "default"))
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda *args, **kwargs: 4242)
    gw._openbsd_start_gateway(announce=False)
    assert capsys.readouterr().out == ""


def test_start_reaps_the_background_child(monkeypatch, tmp_path):
    from types import SimpleNamespace
    import hermes_cli.gateway as gw

    home = tmp_path / ".hermes"
    child = SimpleNamespace(pid=4242, wait=lambda: None)
    reaped = []
    monkeypatch.setattr(gw, "_openbsd_scope", lambda system, run_as_user: (None, str(home), "default"))
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda *args, **kwargs: None)
    monkeypatch.setattr(gw, "_openbsd_gateway_command_for", lambda target: [_BINARY, "gateway", "run"])
    monkeypatch.setattr(gw.subprocess, "Popen", lambda *args, **kwargs: child)
    monkeypatch.setattr("hermes_cli._subprocess_compat.reap_in_background",
                        lambda proc: reaped.append(proc))
    gw._openbsd_start_gateway(announce=False)
    assert reaped == [child]


def test_start_closes_the_log_after_spawning(monkeypatch, tmp_path, capsys):
    import os as os_mod
    import hermes_cli.gateway as gw

    home = tmp_path / ".hermes"
    handles = []
    real_fdopen = os_mod.fdopen

    def tracked_fdopen(*args, **kwargs):
        handle = real_fdopen(*args, **kwargs)
        handles.append(handle)
        return handle

    def fake_popen(argv, **kwargs):
        assert not kwargs["stdout"].closed
        handles.append("popen")
        return object()

    monkeypatch.setattr(gw, "_openbsd_scope", lambda system, run_as_user: (None, str(home), "default"))
    monkeypatch.setattr(gw, "_openbsd_gateway_command_for", lambda target: [_BINARY, "gateway", "run"])
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda *args, **kwargs: None)
    monkeypatch.setattr(gw.os, "fdopen", tracked_fdopen)
    monkeypatch.setattr(gw.subprocess, "Popen", fake_popen)
    gw._openbsd_start_gateway()
    assert handles[-1] == "popen"
    assert handles[0].closed
    assert "Started gateway in the background" in capsys.readouterr().out


def test_prepare_openbsd_logs_rejects_a_symlinked_log_file(tmp_path):
    import hermes_cli.gateway as gw

    home = tmp_path / ".hermes"
    (home / "logs").mkdir(parents=True)
    target = tmp_path / "target"
    target.write_text("", encoding="utf-8")
    (home / "logs" / "gateway.log").symlink_to(target)
    with pytest.raises(OSError):
        gw._prepare_openbsd_logs(None, str(home))


def test_prepare_openbsd_logs_rejects_a_symlinked_log_dir(tmp_path):
    import hermes_cli.gateway as gw

    home = tmp_path / ".hermes"
    home.mkdir()
    real = tmp_path / "real"
    real.mkdir()
    (home / "logs").symlink_to(real, target_is_directory=True)
    with pytest.raises(PermissionError, match="symlinked log directory"):
        gw._prepare_openbsd_logs(None, str(home))
    assert not (real / "gateway.log").exists()


def test_install_openbsd_disabled_does_not_prepare_logs(monkeypatch, tmp_path):
    import hermes_cli.gateway as gw

    home = str(tmp_path / ".hermes")
    monkeypatch.setattr(gw, "_openbsd_scope", lambda system, run_as_user: (None, home, "default"))
    monkeypatch.setattr(gw, "_prepare_openbsd_logs", lambda *args: pytest.fail("must not create logs"))
    monkeypatch.setattr(gw, "_openbsd_gateway_command_for",
                        lambda target: pytest.fail("must not resolve a command"))
    monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_installed", lambda *args, **kwargs: False)
    gw._install_openbsd_from_cli(system=False, start_now=False, start_on_login=False)
    assert not (tmp_path / ".hermes" / "logs").exists()


def test_system_install_owns_the_log_dir_and_file(monkeypatch, tmp_path):
    import pwd
    import types
    import hermes_cli.gateway as gw

    home = tmp_path / ".hermes"
    home.mkdir()
    chowned = []
    monkeypatch.setattr(gw.os, "geteuid", lambda: 0)
    monkeypatch.setattr(gw, "_openbsd_scope", lambda system, run_as_user: (_USER, str(home), "default"))
    monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_installed", lambda *args, **kwargs: False)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.install_boot_line", lambda *args, **kwargs: None)
    monkeypatch.setattr(gw.os, "chown", lambda path, uid, gid, **kwargs: chowned.append((Path(path).name, uid, gid)))
    monkeypatch.setattr(gw.os, "fchown", lambda fd, uid, gid: chowned.append(("gateway.log", uid, gid)))
    monkeypatch.setattr(pwd, "getpwnam", lambda name: types.SimpleNamespace(pw_uid=1001, pw_gid=1001))
    gw._install_openbsd_from_cli(system=True, run_as_user=_USER, start_now=False, start_on_login=True)
    assert ("logs", 1001, 1001) in chowned
    assert ("gateway.log", 1001, 1001) in chowned
    assert (home / "logs" / "gateway.log").exists()


def test_install_openbsd_respects_start_on_login_false(monkeypatch, tmp_path):
    import hermes_cli.gateway as gw

    home = str(tmp_path / ".hermes")
    calls = []
    monkeypatch.setattr(gw, "_openbsd_scope", lambda system, run_as_user: (None, home, "default"))
    monkeypatch.setattr(gw, "_openbsd_gateway_command_for", lambda target: [_BINARY, "gateway", "run"])
    monkeypatch.setattr(gw, "_openbsd_start_gateway", lambda **kwargs: calls.append(("start", kwargs)))
    monkeypatch.setattr("hermes_cli.gateway_openbsd.install_boot_line",
                        lambda *args, **kwargs: calls.append(("install", args)))
    monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_installed", lambda *args, **kwargs: True)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.uninstall_boot_line",
                        lambda *args, **kwargs: calls.append(("uninstall", args)))
    gw._install_openbsd_from_cli(system=False, start_now=False, start_on_login=False)
    assert calls == [("uninstall", (home, "default"))]


def test_install_openbsd_installs_and_starts_by_default(monkeypatch, tmp_path, capsys):
    import hermes_cli.gateway as gw

    home = str(tmp_path / ".hermes")
    calls = []
    monkeypatch.setattr(gw, "_openbsd_scope", lambda system, run_as_user: (None, home, "default"))
    monkeypatch.setattr(gw, "_openbsd_gateway_command_for", lambda target: [_BINARY, "gateway", "run"])
    monkeypatch.setattr(gw, "_openbsd_start_gateway", lambda **kwargs: calls.append(("start", kwargs)))
    monkeypatch.setattr("hermes_cli.gateway_openbsd.install_boot_line",
                        lambda *args, **kwargs: calls.append(("install", args)))
    monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_installed", lambda *args, **kwargs: False)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.uninstall_boot_line",
                        lambda *args, **kwargs: calls.append(("uninstall", args)))
    gw._install_openbsd_from_cli(system=False, start_now=True)
    assert calls[0][0] == "install"
    assert calls[0][1] == ([_BINARY, "gateway", "run"], home, "default")
    assert calls[1] == ("start", {"system": False, "run_as_user": None})
    assert "Installed crontab boot entry" in capsys.readouterr().out


def test_openbsd_restart_stops_and_starts_in_background(monkeypatch, tmp_path):
    import hermes_cli.gateway as gw

    home = str(tmp_path / ".hermes")
    calls = []
    monkeypatch.setattr(gw, "_openbsd_scope", lambda system, run_as_user: (None, home, "default"))
    monkeypatch.setattr(gw, "stop_profile_gateway", lambda: calls.append("stop") or True)
    monkeypatch.setattr(gw, "_wait_for_gateway_exit", lambda **kwargs: calls.append("wait"))
    monkeypatch.setattr(gw, "_wait_for_api_server_port_free", lambda: calls.append("port"))
    monkeypatch.setattr(gw, "_forget_host_gateway_probe", lambda: calls.append("forget"))
    monkeypatch.setattr(gw, "_openbsd_start_gateway", lambda **kwargs: calls.append(("start", kwargs)))
    gw._openbsd_service_call("restart", False)
    assert calls == ["stop", "wait", "port", "forget", ("start", {"system": False, "run_as_user": None})]


def test_cmd_restart_uses_openbsd_backend_without_crontab(monkeypatch):
    import argparse
    import hermes_cli.gateway as gw

    args = argparse.Namespace(system=False, all=False, force=False, detach=False)
    calls = []
    monkeypatch.setattr(gw, "_refuse_from_inside_gateway", lambda *args: None)
    monkeypatch.setattr("hermes_cli.gateway_profile_lifecycle.profile_lifecycle", lambda *args: False)
    monkeypatch.setattr(gw, "_guard_named_profile_under_multiplexer", lambda **kwargs: None)
    monkeypatch.setattr("hermes_cli.gateway_lifecycle_guards.refuse_while_sessions_live", lambda *args: None)
    monkeypatch.setattr(gw, "_dispatch_all_via_service_manager_if_s6", lambda *args: False)
    monkeypatch.setattr(gw, "_dispatch_via_service_manager_if_s6", lambda *args: False)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr(gw, "_is_service_installed", lambda: False)
    monkeypatch.setattr(gw, "_service_call", lambda *args: calls.append(args))
    gw._cmd_restart(args)
    assert calls == [("openbsd", "restart", False)]


def test_cmd_restart_all_keeps_the_all_path_on_openbsd(monkeypatch):
    import argparse
    import hermes_cli.gateway as gw

    args = argparse.Namespace(system=False, all=True, force=False, detach=False)
    service_calls = []
    all_calls = []
    monkeypatch.setattr(gw, "_refuse_from_inside_gateway", lambda *args: None)
    monkeypatch.setattr("hermes_cli.gateway_profile_lifecycle.profile_lifecycle", lambda *args: False)
    monkeypatch.setattr(gw, "_guard_named_profile_under_multiplexer", lambda **kwargs: None)
    monkeypatch.setattr("hermes_cli.gateway_lifecycle_guards.refuse_while_sessions_live", lambda *args: None)
    monkeypatch.setattr(gw, "_dispatch_all_via_service_manager_if_s6", lambda *args: False)
    monkeypatch.setattr(gw, "_dispatch_via_service_manager_if_s6", lambda *args: False)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr(gw, "_service_call", lambda *args: service_calls.append(args))
    monkeypatch.setattr(gw, "_restart_all", lambda *args: all_calls.append(args))
    gw._cmd_restart(args)
    assert service_calls == []
    assert all_calls == [(False, False)]


def test_restart_all_as_host_starts_the_openbsd_gateway(monkeypatch):
    import hermes_cli.gateway as gw

    calls = []
    monkeypatch.setattr(gw, "_stop_installed_service", lambda system: False)
    monkeypatch.setattr(gw, "kill_gateway_processes", lambda **kwargs: 1)
    monkeypatch.setattr(gw, "_wait_for_gateway_exit", lambda **kwargs: None)
    monkeypatch.setattr(gw, "_wait_for_api_server_port_free", lambda: None)
    monkeypatch.setattr(gw, "_discard_dead_host_record", lambda: None)
    monkeypatch.setattr(gw, "_forget_host_gateway_probe", lambda: None)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr(gw, "_openbsd_start_gateway", lambda **kwargs: calls.append(kwargs))
    gw._restart_all_as_host(None, False, False, lambda: None)
    assert calls == [{"system": False}]


def test_openbsd_uninstall_removes_the_boot_line_and_stops_the_gateway(monkeypatch, capsys):
    import hermes_cli.gateway as gw

    calls = []
    monkeypatch.setattr(gw, "_openbsd_scope", lambda system, run_as_user: (None, _HOME, "default"))
    monkeypatch.setattr("hermes_cli.gateway_openbsd.uninstall_boot_line",
                        lambda *args: calls.append(("uninstall", args)) or True)
    monkeypatch.setattr(gw, "stop_profile_gateway", lambda: calls.append(("stop", None)) or True)
    gw._openbsd_service_call("uninstall", False)
    assert calls == [("uninstall", (_HOME, "default")), ("stop", None)]
    assert "Removed crontab boot entry" in capsys.readouterr().out


def test_openbsd_uninstall_absent_boot_line_does_not_claim_removal(monkeypatch, capsys):
    import hermes_cli.gateway as gw

    monkeypatch.setattr(gw, "_openbsd_scope", lambda system, run_as_user: (None, _HOME, "default"))
    monkeypatch.setattr("hermes_cli.gateway_openbsd.uninstall_boot_line", lambda *args: False)
    monkeypatch.setattr(gw, "stop_profile_gateway", lambda: False)
    gw._openbsd_service_call("uninstall", False)
    assert "Removed crontab boot entry" not in capsys.readouterr().out


def test_disable_login_service_on_openbsd_keeps_the_gateway_running(monkeypatch):
    import argparse
    import hermes_cli.gateway as gw
    from hermes_cli.gateway_setup_service import disable_login_service

    args = argparse.Namespace(system=False)
    calls = []
    monkeypatch.setattr(gw, "_refuse_from_inside_gateway", lambda *args: None)
    monkeypatch.setattr(gw, "_service_mgmt_blocked", lambda: False)
    monkeypatch.setattr(gw, "_service_backend", lambda: "openbsd")
    monkeypatch.setattr(gw, "_openbsd_disable_login_service",
                        lambda system: calls.append(("uninstall", system)))
    monkeypatch.setattr("hermes_cli.gateway_setup_service._probe_login_enabled",
                        lambda *args, **kwargs: calls.append(("probe", None)) or False)
    disable_login_service(args)
    assert calls == [("uninstall", False), ("probe", None)]


def test_openbsd_disable_login_service_uses_rcctl_when_rc_d_installed(monkeypatch):
    import hermes_cli.gateway as gw

    calls = []
    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_installed", lambda: True)
    monkeypatch.setattr(gw.os, "geteuid", lambda: 0)
    monkeypatch.setattr(gw.subprocess, "run",
                        lambda command, **kwargs: calls.append(command)
                        or subprocess.CompletedProcess(command, 0))
    gw._openbsd_disable_login_service(False)
    assert calls == [["rcctl", "disable", "hermes_gateway"]]


def test_system_restart_stops_the_target_home_gateway(monkeypatch):
    import hermes_constants
    import hermes_cli.gateway as gw

    calls = []
    monkeypatch.setattr(gw.os, "geteuid", lambda: 0)
    monkeypatch.setattr(gw, "_openbsd_scope", lambda system, run_as_user: (_USER, _HOME, "default"))
    monkeypatch.setattr(hermes_constants, "set_hermes_home_override",
                        lambda home: calls.append(("home", home)) or "token")
    monkeypatch.setattr(hermes_constants, "reset_hermes_home_override",
                        lambda token: calls.append(("reset", token)))
    monkeypatch.setattr(gw, "stop_profile_gateway", lambda: calls.append(("stop", None)) or True)
    monkeypatch.setattr(gw, "_wait_for_gateway_exit", lambda **kwargs: calls.append(("wait", None)))
    monkeypatch.setattr(gw, "_wait_for_api_server_port_free", lambda: calls.append(("port", None)))
    monkeypatch.setattr(gw, "_forget_host_gateway_probe", lambda: calls.append(("forget", None)))
    monkeypatch.setattr(gw, "_openbsd_start_gateway", lambda **kwargs: calls.append(("start", kwargs)))
    gw._openbsd_service_call("restart", True)
    assert calls == [
        ("home", _HOME), ("stop", None), ("wait", None), ("port", None), ("forget", None),
        ("reset", "token"), ("start", {"system": True, "run_as_user": None}),
    ]


def test_cmd_stop_system_routes_to_the_openbsd_backend(monkeypatch):
    import argparse
    import hermes_cli.gateway as gw

    args = argparse.Namespace(system=True, all=False)
    calls = []
    monkeypatch.setattr(gw, "_refuse_from_inside_gateway", lambda *args: None)
    monkeypatch.setattr("hermes_cli.gateway_profile_lifecycle.profile_lifecycle", lambda *args: False)
    monkeypatch.setattr(gw, "find_gateway_pids", lambda *args, **kwargs: [4321])
    monkeypatch.setattr("hermes_cli.gateway_lifecycle_guards.refuse_while_sessions_live", lambda *args: None)
    monkeypatch.setattr(gw, "_dispatch_all_via_service_manager_if_s6", lambda *args: False)
    monkeypatch.setattr(gw, "_dispatch_via_service_manager_if_s6", lambda *args: False)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr(gw, "_service_call", lambda *args: calls.append(args))
    gw._cmd_stop(args)
    assert calls == [("openbsd", "stop", True)]


def test_doctor_node_check_honors_hermes_node_override(monkeypatch):
    from hermes_cli import doctor_tools

    monkeypatch.setattr(doctor_tools, "_pm_tool_path", lambda name: None)
    monkeypatch.setattr(doctor_tools, "_is_termux", lambda: False)
    monkeypatch.setattr(doctor_tools, "_safe_which",
                        lambda cmd: "/usr/local/bin/node" if cmd == "/usr/local/bin/node" else None)
    monkeypatch.setenv("HERMES_NODE", "/usr/local/bin/node")
    assert doctor_tools._node_runtime_available() is True
    monkeypatch.delenv("HERMES_NODE")
    assert doctor_tools._node_runtime_available() is False


def test_doctor_accepts_an_openbsd_packaged_command(monkeypatch, tmp_path, capsys):
    from hermes_cli import doctor, doctor_platform

    project = tmp_path / "site-packages"
    (project / "hermes_cli").mkdir(parents=True)
    (project / "hermes_cli" / "doctor_platform.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(doctor_platform, "__file__", str(project / "hermes_cli" / "doctor_platform.py"))
    monkeypatch.setattr(doctor_platform.sys, "platform", "openbsd8")
    monkeypatch.setattr(doctor, "PROJECT_ROOT", project)
    monkeypatch.setattr("hermes_cli.config.detect_install_method", lambda root: "unknown")
    monkeypatch.setattr(doctor_platform.shutil, "which",
                        lambda name: "/usr/local/bin/hermes" if name == "hermes" else None)
    finding = doctor_platform._check_command_installation(False)
    out = capsys.readouterr().out
    assert "OpenBSD package" in out
    assert finding.issues == []
    assert finding.manual_issues == []

    monkeypatch.setattr(doctor_platform.shutil, "which", lambda name: None)
    finding = doctor_platform._check_command_installation(False)
    out = capsys.readouterr().out
    assert "Hermes command not on PATH" in out
    assert any("doas pkg_add" in issue for issue in finding.manual_issues)


def test_doctor_reports_openbsd_crontab_service_state(monkeypatch, capsys):
    from hermes_cli import doctor_platform
    import hermes_cli.gateway as gw

    monkeypatch.setattr(doctor_platform.sys, "platform", "openbsd8")
    monkeypatch.setattr("hermes_constants.is_container", lambda: False)
    monkeypatch.setattr(gw, "get_hermes_home", lambda: Path(_HOME))
    monkeypatch.setattr(gw, "find_gateway_pids",
                        lambda *args, **kwargs: pytest.fail("must use the scoped home identity"))
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda home: 111)
    monkeypatch.setattr(gw, "_is_service_installed", lambda: True)
    issues = []
    doctor_platform._check_openbsd_gateway_crontab(issues)
    out = capsys.readouterr().out
    assert "crontab boot entry installed" in out
    assert "Gateway running" in out
    assert issues == []

    monkeypatch.setattr(gw, "_is_service_installed", lambda: False)
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda home: None)
    doctor_platform._check_openbsd_gateway_crontab(issues)
    out = capsys.readouterr().out
    assert "crontab boot entry not installed" in out
    assert "Gateway not running" in out
    assert len(issues) == 2


def test_gateway_runtime_service_skips_openbsd_crontab_in_container(monkeypatch):
    from hermes_cli import gateway_runtime_service as service

    monkeypatch.setattr("hermes_constants.is_container", lambda: True)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_profile",
                        lambda *args, **kwargs: pytest.fail("container must not read crontab"))
    assert service._openbsd(Path(_HOME), 0.0) is None


def test_openbsd_headless_browser_open_refuses_without_display(monkeypatch):
    from hermes_cli import auth_device_flow as flow

    for var in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(flow.sys, "platform", "openbsd8")

    class _Browser:
        name = "google-chrome"

    monkeypatch.setattr(flow.webbrowser, "get", lambda *args, **kwargs: _Browser())
    assert flow._can_open_graphical_browser() is False


def test_service_enabled_openbsd_system_is_false_in_container(monkeypatch):
    import hermes_cli.gateway as gw
    from hermes_cli.gateway_setup_service import service_enabled

    monkeypatch.setattr("hermes_constants.is_container", lambda: True)
    monkeypatch.setattr(gw, "_openbsd_scope",
                        lambda *args, **kwargs: pytest.fail("container must not read crontab"))
    assert service_enabled("openbsd", system=True) is False


def test_dump_gateway_status_fallback_is_unknown_on_openbsd(monkeypatch):
    from hermes_cli import dump
    from hermes_cli import gateway as gw

    monkeypatch.setattr(dump.sys, "platform", "openbsd8")
    monkeypatch.setattr(gw, "get_gateway_runtime_snapshot",
                        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("boom")))
    assert dump._gateway_status() == "unknown"


def test_uninstall_removes_openbsd_crontab_boot_entry(monkeypatch):
    from hermes_cli import uninstall

    calls = []
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: Path(_HOME))
    monkeypatch.setattr("hermes_cli.gateway._openbsd_profile", lambda: "default")
    monkeypatch.setattr("hermes_cli.gateway_openbsd.uninstall_boot_line",
                        lambda home, profile: calls.append((home, profile)) or True)
    remover, _warning = uninstall._GATEWAY_SERVICE_REMOVERS["OpenBSD"]
    assert remover() is True
    assert calls == [(str(Path(_HOME).resolve()), "default")]


def test_deleting_a_profile_removes_openbsd_boot_entry(monkeypatch):
    from hermes_cli import profiles

    calls = []
    monkeypatch.setattr("platform.system", lambda: "OpenBSD")
    monkeypatch.setattr("hermes_cli.gateway._openbsd_profile", lambda: "work")
    monkeypatch.setattr("hermes_cli.gateway_openbsd.uninstall_boot_line",
                        lambda home, profile: calls.append((home, profile)) or True)
    profile_dir = Path(f"{_HOME}/profiles/work")
    assert profiles._cleanup_gateway_service("work", profile_dir) is True
    assert calls == [(str(profile_dir.resolve()), "work")]


def test_pid_alive_uses_ps_zombie_probe_on_openbsd(monkeypatch):
    from hermes_cli import kanban_db_dispatch as kb

    calls = []
    monkeypatch.setattr(kb.sys, "platform", "openbsd8")
    monkeypatch.setattr("gateway.status._pid_exists", lambda pid: True)

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="Z+\n", stderr="")

    monkeypatch.setattr(kb.subprocess, "run", fake_run)
    assert kb._pid_alive(12345) is False
    assert calls and calls[0][:3] == ["ps", "-o", "stat="]


def test_status_gateway_fallback_names_openbsd_crontab(monkeypatch, capsys):
    from hermes_cli import gateway as gw
    from hermes_cli import status

    monkeypatch.setattr(status.sys, "platform", "openbsd8")
    monkeypatch.setattr(gw, "get_gateway_runtime_snapshot",
                        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("boom")))
    status._render_gateway(None)
    out = capsys.readouterr().out
    assert "OpenBSD crontab" in out
    assert "not supported on this platform" not in out


def test_setup_restart_running_gateway_restarts_openbsd(monkeypatch):
    from hermes_cli import gateway as gw
    from hermes_cli import setup_platforms

    calls = []
    monkeypatch.setattr("platform.system", lambda: "OpenBSD")
    monkeypatch.setattr("hermes_cli.setup.prompt_yes_no", lambda *args, **kwargs: True)
    monkeypatch.setattr(gw, "_service_backend", lambda: "openbsd")
    monkeypatch.setattr(gw, "_openbsd_service_call", lambda verb, system: calls.append((verb, system)))
    setup_platforms._restart_running_gateway(True, False)
    assert calls == [("restart", False)]


def test_setup_restart_running_gateway_explains_rcctl_failure(monkeypatch, capsys):
    from hermes_cli import gateway as gw
    from hermes_cli import setup_platforms
    from hermes_cli.gateway_openbsd import RcctlError

    def fail(verb, system):
        raise RcctlError("doas rcctl restart hermes_gateway failed with exit status 1")

    monkeypatch.setattr("platform.system", lambda: "OpenBSD")
    monkeypatch.setattr("hermes_cli.setup.prompt_yes_no", lambda *args, **kwargs: True)
    monkeypatch.setattr(gw, "_service_backend", lambda: "openbsd")
    monkeypatch.setattr(gw, "_openbsd_service_call", fail)
    setup_platforms._restart_running_gateway(True, False)
    out = capsys.readouterr().out
    assert "Could not manage the OpenBSD hermes_gateway rc.d service" in out
    assert "doas rcctl check hermes_gateway" in out


def test_setup_service_action_explains_rcctl_failure(monkeypatch, capsys):
    from hermes_cli import gateway as gw
    from hermes_cli.gateway_openbsd import RcctlError

    def fail(backend, action, system):
        raise RcctlError("doas rcctl start hermes_gateway failed with exit status 1")

    monkeypatch.setattr(gw, "_service_backend", lambda **kwargs: "openbsd")
    monkeypatch.setattr(gw, "_service_call", fail)
    gw._setup_service_action("start", failed_label="Failed to start", windows=False)
    out = capsys.readouterr().out
    assert "Failed to start: Could not manage the OpenBSD hermes_gateway rc.d service" in out
    assert "doas rcctl check hermes_gateway" in out


def test_openbsd_shell_rc_targets_default_to_ksh(monkeypatch):
    from hermes_cli import doctor_platform

    monkeypatch.setattr(doctor_platform.sys, "platform", "openbsd8")
    monkeypatch.delenv("SHELL", raising=False)
    shell, candidates, advice, skipped = doctor_platform._shell_rc_targets()
    assert shell == "ksh"
    assert [path.name for path in candidates] == [".profile", ".kshrc"]
    assert advice == "~/.profile and ~/.kshrc"
    assert skipped == []


def test_doctor_skips_openbsd_crontab_in_a_container(monkeypatch, capsys):
    from hermes_cli import doctor_platform
    import hermes_cli.gateway as gw

    monkeypatch.setattr(doctor_platform.sys, "platform", "openbsd8")
    monkeypatch.setattr("hermes_constants.is_container", lambda: True)
    monkeypatch.setattr(gw, "_is_service_installed",
                        lambda: pytest.fail("container must not read crontab"))
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home",
                        lambda home: pytest.fail("container must not probe gateway pids"))
    issues = []
    doctor_platform._check_openbsd_gateway_crontab(issues)
    assert capsys.readouterr().out == ""
    assert issues == []


def test_service_backend_prefers_windows_and_skips_openbsd_in_containers(monkeypatch):
    import hermes_cli.gateway as gw

    monkeypatch.setattr(gw, "supports_systemd_services", lambda: False)
    monkeypatch.setattr(gw, "is_macos", lambda: False)
    monkeypatch.setattr(gw, "is_windows", lambda: True)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr(gw, "is_container", lambda: False)
    assert gw._service_backend() == "windows"

    monkeypatch.setattr(gw, "is_windows", lambda: False)
    assert gw._service_backend() == "openbsd"
    monkeypatch.setattr(gw, "is_container", lambda: True)
    assert gw._service_backend() is None


def test_ensure_gateway_service_prefers_windows_over_openbsd(monkeypatch):
    from hermes_cli.gateway_setup_service import ensure_gateway_service
    import hermes_cli.gateway as gw

    calls = []
    installed = iter([False, True])
    monkeypatch.setattr("hermes_constants.is_container", lambda: False)
    monkeypatch.setattr(gw, "supports_systemd_services", lambda: False)
    monkeypatch.setattr(gw, "is_macos", lambda: False)
    monkeypatch.setattr(gw, "is_windows", lambda: True)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr(gw, "is_container", lambda: False)
    monkeypatch.setattr(gw, "_is_service_running", lambda: False)
    monkeypatch.setattr(gw, "_served_profile_needs_no_service", lambda: False)
    monkeypatch.setattr(gw, "_is_service_installed", lambda: next(installed))
    monkeypatch.setattr("hermes_cli.gateway_setup_service.record_service_choice",
                        lambda *args, **kwargs: calls.append(("record", args[0])))
    monkeypatch.setattr(gw, "_install_openbsd_from_cli",
                        lambda **kwargs: pytest.fail("Windows host must not install OpenBSD crontab"))

    class Win:
        def install(self, **kwargs):
            calls.append(("install", kwargs))

        def start(self):
            calls.append(("start", None))

    monkeypatch.setattr(gw, "_gw_windows", lambda: Win())
    assert ensure_gateway_service(install=True) is True
    assert calls[0] == ("install", {"force": False, "start_now": True, "start_on_login": True,
                                    "offer_elevation": False})
    assert calls[-1] == ("start", None)


def test_ensure_gateway_service_installs_on_openbsd(monkeypatch):
    import hermes_cli.gateway as gw
    from hermes_cli.gateway_setup_service import ensure_gateway_service

    calls = []
    installed = False

    def fake_install(**kwargs):
        nonlocal installed
        installed = True
        calls.append(("install", kwargs))

    monkeypatch.setattr("hermes_constants.is_container", lambda: False)
    monkeypatch.setattr(gw, "supports_systemd_services", lambda: False)
    monkeypatch.setattr(gw, "is_macos", lambda: False)
    monkeypatch.setattr(gw, "is_windows", lambda: False)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr(gw, "_is_service_running", lambda: False)
    monkeypatch.setattr(gw, "_served_profile_needs_no_service", lambda: False)
    monkeypatch.setattr(gw, "_is_service_installed", lambda: installed)
    monkeypatch.setattr(gw, "_install_openbsd_from_cli", fake_install)
    monkeypatch.setattr(gw, "_service_call", lambda *args: calls.append(args))
    monkeypatch.setattr("hermes_cli.gateway_setup_service.record_service_choice",
                        lambda *args, **kwargs: calls.append(("record", args[0])))
    assert ensure_gateway_service(install=True) is True
    assert calls == [
        ("install", {"system": False, "start_now": False}),
        ("record", "install"),
        ("openbsd", "start", False),
    ]


def test_wizard_install_service_reports_a_crontab_read_error(monkeypatch, capsys):
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_setup_wizard as wizard
    from hermes_cli.gateway_openbsd import CrontabReadError

    def fail(**kwargs):
        raise CrontabReadError("crontab: permission denied")

    monkeypatch.setattr(wizard, "_gw", lambda: gw)
    monkeypatch.setattr(gw, "is_wsl", lambda: False)
    monkeypatch.setattr(gw, "prompt_yes_no", lambda *args: True)
    monkeypatch.setattr(gw, "_install_openbsd_from_cli", fail)
    wizard._wizard_install_service("openbsd")
    out = capsys.readouterr().out
    assert "crontab" in out.lower()
    assert "permission denied" in out
    assert "manually" in out.lower()


def test_wizard_install_service_handles_openbsd(monkeypatch):
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_setup_wizard as wizard

    calls = []
    prompts = []
    monkeypatch.setattr(wizard, "_gw", lambda: gw)
    monkeypatch.setattr(gw, "is_wsl", lambda: False)
    monkeypatch.setattr(gw, "prompt_yes_no", lambda question, *args: prompts.append(question) or True)
    monkeypatch.setattr(gw, "_install_openbsd_from_cli",
                        lambda **kwargs: calls.append(("install", kwargs)))
    monkeypatch.setattr(gw, "_setup_service_action",
                        lambda *args, **kwargs: calls.append(("start", args, kwargs)))
    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_installed", lambda: True)
    wizard._wizard_install_service("openbsd")
    assert "as an OpenBSD rc.d service?" in prompts[1]
    assert calls == [
        ("install", {"system": False, "start_now": False, "start_on_login": True}),
        ("start", ("start",), {"failed_label": "Start failed", "system": False}),
    ]


def test_cmd_stop_system_all_keeps_the_all_path_on_openbsd(monkeypatch, capsys):
    import argparse
    import contextlib
    import hermes_cli.gateway as gw

    args = argparse.Namespace(system=True, all=True)
    calls = []
    monkeypatch.setattr(gw, "_refuse_from_inside_gateway", lambda *args: None)
    monkeypatch.setattr("hermes_cli.gateway_profile_lifecycle.profile_lifecycle", lambda *args: False)
    monkeypatch.setattr("hermes_cli.gateway_lifecycle_guards.refuse_while_sessions_live", lambda *args: None)
    monkeypatch.setattr(gw, "_dispatch_all_via_service_manager_if_s6", lambda *args: False)
    monkeypatch.setattr(gw, "_dispatch_via_service_manager_if_s6", lambda *args: False)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr(gw, "_service_call", lambda *args: pytest.fail("must not stop one profile for --all"))
    monkeypatch.setattr("hermes_cli.gateway_profile_lifecycle.host_scope_for_all_verb",
                        lambda owner: contextlib.nullcontext())
    monkeypatch.setattr(gw, "_host_multiplexer_for_all_verb", lambda: None)
    monkeypatch.setattr(gw, "_stop_installed_service", lambda system: False)
    monkeypatch.setattr(gw, "kill_gateway_processes",
                        lambda **kwargs: calls.append(kwargs) or 2)
    gw._cmd_stop(args)
    assert calls == [{"all_profiles": True}]
    assert "Stopped 2 gateway process(es) across all profiles" in capsys.readouterr().out


def test_gateway_cli_help_describes_platform_neutral_system_scope():
    import argparse
    import contextlib
    import io
    from hermes_cli.subcommands.gateway import build_gateway_parser

    parser = argparse.ArgumentParser(prog="hermes")
    build_gateway_parser(parser.add_subparsers(), cmd_gateway=lambda args: None,
                         cmd_proxy=lambda args: None, cmd_gateway_enroll=lambda args: None)
    out = io.StringIO()
    with contextlib.redirect_stdout(out), pytest.raises(SystemExit):
        parser.parse_args(["gateway", "install", "--help"])
    text = out.getvalue()
    assert "Linux system-level" not in text
    assert "system-level service (starts at boot)" in text
    out = io.StringIO()
    with contextlib.redirect_stdout(out), pytest.raises(SystemExit):
        parser.parse_args(["gateway", "start", "--help"])
    assert "systemd/launchd" not in out.getvalue()


def test_openbsd_fstat_holder_parsing(monkeypatch):
    from types import SimpleNamespace
    from persistence.sqlite._state import holders

    output = (
        "USER     CMD          PID   FD MOUNT        INUM  MODE          R/W    SZ|DV NAME\n"
        "raw      python3.14 74515    3 /tmp         1641  -rw-------    rwe     8192 /tmp/state.db\n"
        "raw      python3.14 74515    4 /tmp         1642  -rw-------    rwe        0 /tmp/state.db-wal\n"
        "raw      hermes       999    5 /tmp         1643  -rw-------    rwe     8192 /tmp/state.db\n"
    )
    monkeypatch.setattr(holders.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=0, stdout=output, stderr=""))
    assert holders._openbsd_fstat_holder_pids("/tmp/state.db", 74515) == [999]


def test_openbsd_holder_count_sees_a_live_sqlite_connection(tmp_path):
    import sqlite3
    from persistence.sqlite._state.dbfile import count_db_holders

    path = tmp_path / "state.db"
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.commit()
        assert count_db_holders(path) >= 1
    finally:
        conn.close()


def test_openbsd_holder_count_uses_fstat(monkeypatch, tmp_path):
    import types
    from persistence.sqlite._state import dbfile, holders

    path = tmp_path / "state.db"
    path.write_bytes(b"SQLite format 3\x00")
    monkeypatch.setattr(holders.subprocess, "run",
                        lambda *a, **k: types.SimpleNamespace(
                            returncode=0,
                            stdout="USER CMD PID FD\nraw python 123 3\nraw python 456 4\n",
                            stderr=""))
    assert dbfile.count_db_holders(path) == 2


def test_openbsd_fstat_holder_parsing_fails_closed(monkeypatch):
    from types import SimpleNamespace
    from persistence.sqlite._state import holders

    monkeypatch.setattr(holders.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="permission denied"))
    with pytest.raises(OSError, match="permission denied"):
        holders._openbsd_fstat_holder_pids("/tmp/state.db", 1)


def test_status_host_kind_is_openbsd(monkeypatch):
    import hermes_cli.gateway as gw

    monkeypatch.setattr(gw, "is_termux", lambda: False)
    monkeypatch.setattr(gw, "is_wsl", lambda: False)
    monkeypatch.setattr(gw, "is_windows", lambda: False)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    assert gw._status_host_kind() == "openbsd"


def test_openbsd_boot_entry_scope_follows_the_snapshot():
    import hermes_cli.gateway as gw

    assert gw._openbsd_boot_entry_scope("system") == "system"
    assert gw._openbsd_boot_entry_scope("user") == "per-user"
    assert gw._openbsd_boot_entry_scope(None) == "per-user"


def test_stopped_hints_only_offer_install_when_no_boot_line_exists():
    import hermes_cli.gateway as gw

    installed = gw._status_stopped_hints("openbsd", True)
    missing = gw._status_stopped_hints("openbsd", False)
    assert any("gateway start" in line for line in installed)
    assert not any("gateway install" in line for line in installed)
    assert any("gateway install" in line for line in missing)


def test_stopped_hints_offer_rcctl_enable_when_rc_d_service_disabled(monkeypatch):
    from hermes_cli import gateway_openbsd
    import hermes_cli.gateway as gw

    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed", lambda *args, **kwargs: True)
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_enabled", lambda *args, **kwargs: False)
    hints = gw._status_stopped_hints("openbsd", True)
    assert any("rcctl enable hermes_gateway" in line for line in hints)
    assert any("rcctl start hermes_gateway" in line for line in hints)
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_enabled", lambda *args, **kwargs: True)
    hints = gw._status_stopped_hints("openbsd", True)
    assert not any("rcctl enable" in line for line in hints)
    assert any("rcctl start hermes_gateway" in line for line in hints)


def test_runtime_snapshot_reports_openbsd_crontab_service(monkeypatch):
    import hermes_cli.gateway as gw

    monkeypatch.setattr(gw, "is_termux", lambda: False)
    monkeypatch.setattr(gw, "is_linux", lambda: False)
    monkeypatch.setattr(gw, "is_macos", lambda: False)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr(gw, "_is_service_installed", lambda: True)
    monkeypatch.setattr(gw, "find_gateway_pids", lambda *args, **kwargs: [4321])
    snapshot = gw.get_gateway_runtime_snapshot()
    assert snapshot.manager == "OpenBSD crontab"
    assert snapshot.service_installed
    assert snapshot.service_running
    assert snapshot.gateway_pids == (4321,)


def test_snapshot_skips_openbsd_crontab_in_a_container(monkeypatch):
    import hermes_cli.gateway as gw

    monkeypatch.setattr(gw, "is_termux", lambda: False)
    monkeypatch.setattr(gw, "is_linux", lambda: False)
    monkeypatch.setattr(gw, "is_macos", lambda: False)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr("hermes_constants.is_container", lambda: True)
    monkeypatch.setattr(gw, "_is_service_installed",
                        lambda: pytest.fail("container must not read crontab"))
    monkeypatch.setattr(gw, "find_gateway_pids", lambda *args, **kwargs: [])
    snapshot = gw.get_gateway_runtime_snapshot()
    assert snapshot.manager == "manual process"


def test_system_runtime_snapshot_uses_the_target_home(monkeypatch):
    import hermes_constants
    import hermes_cli.gateway as gw

    calls = []
    monkeypatch.setattr(gw, "is_termux", lambda: False)
    monkeypatch.setattr(gw, "is_linux", lambda: False)
    monkeypatch.setattr(gw, "is_macos", lambda: False)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr(gw, "is_container", lambda: False)
    monkeypatch.setattr(gw.os, "geteuid", lambda: 0)
    monkeypatch.setattr(gw, "_openbsd_scope", lambda system, run_as_user: (_USER, _HOME, "work"))
    monkeypatch.setattr(hermes_constants, "set_hermes_home_override",
                        lambda home: calls.append(("set", home)) or "token")
    monkeypatch.setattr(hermes_constants, "reset_hermes_home_override",
                        lambda token: calls.append(("reset", token)))
    monkeypatch.setattr(gw, "find_gateway_pids", lambda *args, **kwargs: [4321])
    monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_installed",
                        lambda home, profile: calls.append(("installed", (home, profile))) or True)
    snapshot = gw.get_gateway_runtime_snapshot(system=True)
    assert snapshot.manager == "OpenBSD crontab"
    assert snapshot.service_scope == "system"
    assert snapshot.gateway_pids == (4321,)
    assert calls == [("set", _HOME), ("installed", (_HOME, "work")), ("reset", "token")]


def test_service_state_probes_treat_crontab_read_errors_as_not_installed(monkeypatch, tmp_path):
    from hermes_cli.gateway_openbsd import CrontabReadError
    import hermes_cli.gateway as gw

    for error in (CrontabReadError("crontab: permission denied"), FileNotFoundError("crontab")):
        def fail(*args, _error=error, **kwargs):
            raise _error

        monkeypatch.setattr(gw, "is_openbsd", lambda: True)
        monkeypatch.setattr(gw, "get_hermes_home", lambda: tmp_path)
        monkeypatch.setattr(gw, "_openbsd_profile", lambda: "default")
        monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_installed", fail)
        assert gw._is_service_installed() is False


def test_service_installed_skips_openbsd_crontab_in_a_container(monkeypatch):
    import hermes_cli.gateway as gw

    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr(gw, "is_container", lambda: True)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_installed",
                        lambda *args, **kwargs: pytest.fail("container must not read crontab"))
    assert gw._is_service_installed() is False


def test_service_enabled_openbsd_system_checks_the_target_home(monkeypatch):
    import hermes_cli.gateway as gw
    from hermes_cli.gateway_setup_service import service_enabled

    seen = []
    monkeypatch.setattr(gw, "_openbsd_scope", lambda system, run_as_user: (_USER, _HOME, "default"))
    monkeypatch.setattr(gw, "_is_service_installed", lambda: pytest.fail("must not check the invoking home"))
    monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_installed",
                        lambda home, profile: seen.append((home, profile)) or True)
    assert service_enabled("openbsd", system=True) is True
    assert seen == [(_HOME, "default")]


def test_record_installed_choice_uses_system_scope_for_openbsd(monkeypatch):
    from types import SimpleNamespace
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_setup_service as setup

    calls = []
    args = SimpleNamespace(start_on_login=True, system=True)
    monkeypatch.setattr(gw, "_openbsd_scope", lambda system, run_as_user: (_USER, _HOME, "default"))
    monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_installed", lambda home, profile: True)
    monkeypatch.setattr(setup, "_probe_login_enabled",
                        lambda *a, **kwargs: calls.append(kwargs.get("system")) or True)
    monkeypatch.setattr(setup, "record_service_choice",
                        lambda *a: calls.append(("record", a[0])))
    setup.record_installed_choice("openbsd", args)
    assert calls == [True, ("record", "install")]


def test_service_enabled_tracks_the_openbsd_boot_line(monkeypatch):
    import hermes_cli.gateway as gw
    from hermes_cli.gateway_setup_service import service_enabled

    monkeypatch.setattr(gw, "_is_service_installed", lambda: True)
    assert service_enabled("openbsd")
    monkeypatch.setattr(gw, "_is_service_installed", lambda: False)
    assert not service_enabled("openbsd")


def test_openbsd_dashboard_skips_browser_open_without_display(monkeypatch):
    from hermes_cli import web_server_lifecycle as lifecycle

    for var in ("DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(lifecycle.sys, "platform", "openbsd8")

    def fail(*args, **kwargs):
        raise AssertionError("must not open a browser on headless OpenBSD")

    monkeypatch.setattr(lifecycle.threading, "Thread", fail)
    lifecycle._maybe_open_browser("127.0.0.1", 9119, True, "")


def test_openbsd_desktop_build_skips_without_display(monkeypatch):
    from hermes_cli import source_build

    for var in ("DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(source_build.sys, "platform", "openbsd8")
    assert source_build._headless_display() is True
    monkeypatch.setenv("DISPLAY", ":0")
    assert source_build._headless_display() is False


def test_openbsd_portal_open_refuses_without_display(monkeypatch, capsys):
    from hermes_cli import portal_cli

    for var in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(portal_cli.sys, "platform", "openbsd8")
    monkeypatch.setattr(portal_cli.webbrowser, "open",
                        lambda *args, **kwargs: pytest.fail("must not launch a browser"))
    assert portal_cli._cmd_open(None) == 1
    out = capsys.readouterr().out
    assert "Could not launch a browser" in out
    assert portal_cli.SUBSCRIPTION_URL in out


def test_openbsd_connection_open_url_skips_without_display(monkeypatch):
    from types import SimpleNamespace
    from hermes_cli import cli_modal_mixin
    from hermes_cli.cli_modal_mixin import CLIModalMixin

    for var in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(cli_modal_mixin.sys, "platform", "openbsd8")
    monkeypatch.setattr(cli_modal_mixin.webbrowser, "open",
                        lambda *args, **kwargs: pytest.fail("must not launch a browser"))
    fake = SimpleNamespace(_connection_state={
        "phase": "url", "target": {"connect_url": "https://example.test"}})
    CLIModalMixin._connection_open_url(fake)


def test_openbsd_tcp_site_uses_exclusive_bind():
    from gateway.platforms.tcp_site import _exclusive_bind

    assert _exclusive_bind("openbsd8") is True
    assert _exclusive_bind("darwin") is True
    assert _exclusive_bind("linux") is False


def test_openbsd_remote_creation_time_marker_supported():
    from hermes_cli import gateway_connections_ssh_remote as remote

    assert remote._CREATION_TIME_RE.match("openbsd:Wed Dec 16 05:00:00 2026")
    assert "openbsd" in remote._CREATION_TIME_PY
    assert "lstart" in remote._CREATION_TIME_PY


def test_openbsd_remote_platform_is_supported():
    from types import SimpleNamespace
    from hermes_cli import gateway_connections_ssh_remote as remote

    ssh = SimpleNamespace(exec=lambda command: "OpenBSD\namd64\n")
    assert remote.probe_remote_platform(ssh) == ("OpenBSD", "amd64")


def test_openbsd_remote_is_probed_as_posix():
    from hermes_cli.gateway_connections_ssh_transport import (
        POSIX_REMOTE_OS, SshConnection, SshEndpoint, SshResult,
    )

    conn = SshConnection(SshEndpoint(host="box.example", user="me", port=22,
                                     control_path="/c/s.sock"), ssh_binary="ssh")
    conn._run = lambda args, timeout_s: SshResult(0, "OpenBSD\n", "")
    conn._probe_posix(5)
    assert "OpenBSD" in POSIX_REMOTE_OS
    assert conn._posix_remote is True


def test_openbsd_process_scans_request_unlimited_width(monkeypatch):
    from hermes_cli import dashboard_procs, main_dashboard

    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 1, "", "")

    monkeypatch.setattr(dashboard_procs.subprocess, "run", fake_run)
    assert dashboard_procs._iter_process_table() == []
    assert calls[-1][:2] == ["ps", "-Aww"]

    class ProbeResult:
        returncode = 1
        stdout = ""

    monkeypatch.setattr(main_dashboard.os.path, "exists", lambda path: False)
    monkeypatch.setattr(main_dashboard, "_run_probe", lambda args, **kwargs: (calls.append(args), ProbeResult())[1])
    assert main_dashboard._dashboard_cmdline_for_pid(999999) is None
    assert calls[-1][:2] == ["ps", "-ww"]


def test_openbsd_start_time_stdlib_uses_psutil(monkeypatch):
    import psutil
    from hermes_cli import _subprocess_compat as compat

    class FakeProc:
        def __init__(self, pid):
            self.pid = pid

    monkeypatch.setattr(compat.sys, "platform", "openbsd8")
    monkeypatch.setattr(psutil, "Process", FakeProc)
    monkeypatch.setattr("hermes_cli.process_identity.process_birth", lambda proc: 42.126)
    assert compat.process_start_time_stdlib(999999) == 4213


def test_openbsd_migration_pid_owner_uses_ps(monkeypatch):
    from hermes_cli import gateway_migrate_guards as guards

    monkeypatch.setattr(guards.os, "stat", lambda path: (_ for _ in ()).throw(FileNotFoundError(path)))
    calls = []

    class Result:
        returncode = 0
        stdout = "1000\n"

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return Result()

    monkeypatch.setattr(guards.subprocess, "run", fake_run)
    assert guards._pid_uid(123) == 1000
    assert calls[0][:3] == ["ps", "-o", "uid="]


def test_openbsd_sqlite_lock_start_time_uses_psutil(monkeypatch):
    import psutil
    from persistence.sqlite._state import common

    class FakeProc:
        def __init__(self, pid):
            self.pid = pid

    monkeypatch.setattr(psutil, "Process", FakeProc)
    monkeypatch.setattr("hermes_cli.process_identity.process_birth", lambda proc: 42.126)
    assert common._proc_start_ticks(999999) == 4213


def test_openbsd_memory_setup_uses_resolved_bash(monkeypatch):
    import subprocess
    from hermes_cli import web_server_memory as memory

    calls = []

    def fake_run(command, **kwargs):
        calls.append(kwargs)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("pm.shell.bash", lambda: "/usr/local/bin/bash")
    monkeypatch.setattr(memory.subprocess, "run", fake_run)
    memory._run_setup_command("echo hi", display="echo hi", shell=True)
    assert calls[0]["executable"] == "/usr/local/bin/bash"


def test_openbsd_has_no_systemd_service_globs(monkeypatch):
    from hermes_platform.resolver import known_dirs

    monkeypatch.setattr(known_dirs.sys, "platform", "openbsd8")
    assert known_dirs.gateway_service_definition_globs() == ()
    assert known_dirs.system_gateway_service_definition_globs() == ()
    monkeypatch.setattr(known_dirs.sys, "platform", "linux")
    assert known_dirs.gateway_service_definition_globs()
    assert known_dirs.system_gateway_service_definition_globs()


def test_openbsd_remote_marker_reads_ps_state(monkeypatch):
    from hermes_cli import gateway_connections_ssh_programs as programs

    ns = {}
    exec(programs.REMOTE_MARKER_JUDGE_PY, ns)
    monkeypatch.setattr(ns["sys"], "platform", "openbsd8")
    monkeypatch.setattr(ns["os"], "kill", lambda pid, sig: None)
    calls = []

    def fake_check_output(argv, **kwargs):
        calls.append(argv)
        return "Z+\n"

    monkeypatch.setattr(ns["subprocess"], "check_output", fake_check_output)
    assert ns["marker_stat"](123) == ["Z+"]
    assert ns["marker_alive"](123) is False
    assert calls and calls[0][:3] == ["ps", "-o", "stat="]


def test_openbsd_package_update_admission_refuses_with_pkg_add(monkeypatch, tmp_path):
    from hermes_cli import update_contract

    root = tmp_path / "site-packages"
    (root / "hermes_cli").mkdir(parents=True)
    monkeypatch.setattr(update_contract.sys, "platform", "openbsd8")
    monkeypatch.setattr("hermes_cli.config.detect_install_method", lambda project_root=None: "unknown")
    refusal = update_contract.evaluate_update_admission(root)
    assert refusal is not None
    assert refusal.code == "openbsd-package"
    assert refusal.update_command == "doas pkg_add -u hermes"
    assert "doas pkg_add -u hermes" in refusal.message


def test_openbsd_package_stamp_is_a_steward_and_skips_pm_drift(monkeypatch, tmp_path):
    import json
    from hermes_cli import steward
    from pm import install, paths

    root = tmp_path / "site-packages"
    (root / "hermes_cli").mkdir(parents=True)
    stamp = root / "install-stamp.json"
    stamp.write_text(json.dumps({"distribution": "openbsd", "updateMechanism": "external"}))
    assert steward.sealed_steward(root) == "openbsd"
    assert "doas pkg_add -u hermes" in steward.steward_update_message("openbsd")
    monkeypatch.setattr(paths, "repo_root", lambda: root)
    monkeypatch.setattr(paths, "install_stamp_path", lambda project_root: stamp)
    monkeypatch.setattr(install, "_lockfile", lambda: (_ for _ in ()).throw(AssertionError("should skip drift")))
    assert install.drift() == {}


def test_openbsd_browser_harness_uses_bsd_socket_budget():
    from tools import browser_harness_dirs

    budget = browser_harness_dirs.socket_dir_budget("openbsd8")
    assert budget == browser_harness_dirs.socket_dir_budget("darwin")
    assert budget is not None


def test_openbsd_package_install_method_and_update_command(monkeypatch, tmp_path):
    from hermes_cli import config

    root = tmp_path / "site-packages"
    (root / "hermes_cli").mkdir(parents=True)
    monkeypatch.setattr(config.sys, "platform", "openbsd8")
    monkeypatch.setattr(config, "get_hermes_home", lambda: tmp_path / "home")
    monkeypatch.setattr(config, "get_managed_system", lambda: None)
    assert config.detect_install_method(root) == "openbsd"
    assert config.recommended_update_command_for_method("openbsd") == "doas pkg_add -u hermes"


def test_openbsd_source_checkout_without_git_is_not_package_managed(monkeypatch, tmp_path):
    from hermes_cli import update_contract

    root = tmp_path / "hermes-agent"
    (root / "hermes_cli").mkdir(parents=True)
    monkeypatch.setattr(update_contract.sys, "platform", "openbsd8")
    monkeypatch.setattr("hermes_cli.config.detect_install_method", lambda project_root=None: "unknown")
    refusal = update_contract.evaluate_update_admission(root)
    assert refusal is None or refusal.code != "openbsd-package"


def test_openbsd_rc_d_service_helpers(tmp_path):
    from hermes_cli import gateway_openbsd

    script = tmp_path / "hermes_gateway"
    script.write_text("")
    assert _real_rc_d_service_installed(script) is True
    assert _real_rc_d_service_installed(tmp_path / "missing") is False

    calls = []

    class Result:
        returncode = 0
        stdout = "sshd\nhermes_gateway\n"

    def run(args, **kwargs):
        calls.append(args)
        return Result()

    assert gateway_openbsd.rc_d_service_enabled(run=run) is True
    assert gateway_openbsd.rc_d_service_running(run=run) is True
    assert calls == [["rcctl", "ls", "on"],
                     ["rcctl", "check", "hermes_gateway"]]
    assert gateway_openbsd.rcctl_service_command("start", root=True) == [
        "rcctl", "start", "hermes_gateway"]
    assert gateway_openbsd.rcctl_service_command("stop") == [
        "doas", "rcctl", "stop", "hermes_gateway"]


def test_openbsd_rc_d_service_call_uses_rcctl(monkeypatch, capsys):
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_openbsd

    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed", lambda *args, **kwargs: True)
    calls = []
    kwargs_seen = []

    class Result:
        returncode = 0

    def run(args, **kwargs):
        calls.append(args)
        kwargs_seen.append(kwargs)
        return Result()

    monkeypatch.setattr(gw.subprocess, "run", run)
    monkeypatch.setattr(gw.os, "geteuid", lambda: 0)
    gw._openbsd_service_call("restart", False)
    assert calls == [["rcctl", "restart", "hermes_gateway"]]
    assert "✓ Restarted hermes_gateway service" in capsys.readouterr().out

    gw._openbsd_service_call("start", False)
    assert calls[-1] == ["rcctl", "start", "hermes_gateway"]
    assert "✓ Started hermes_gateway service" in capsys.readouterr().out

    gw._openbsd_service_call("start", False, announce=False)
    assert capsys.readouterr().out == ""
    assert kwargs_seen[-1].get("capture_output") is True

    monkeypatch.setattr(gw.os, "geteuid", lambda: 1000)
    gw._openbsd_service_call("stop", False)
    assert calls[-1] == ["doas", "rcctl", "stop", "hermes_gateway"]

    calls.clear()
    monkeypatch.setattr(gw, "_installed_service_kind", lambda: None)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr("hermes_constants.is_container", lambda: False)
    assert gw._stop_installed_service(False) is True
    assert calls == [["doas", "rcctl", "stop", "hermes_gateway"]]

    monkeypatch.setattr(gw.subprocess, "run",
                        lambda *args, **kwargs: pytest.fail("uninstall must not call rcctl"))
    assert gw._openbsd_service_call("uninstall", False) is False


def test_openbsd_rcctl_captured_failure_includes_stderr(monkeypatch):
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_openbsd
    from types import SimpleNamespace

    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed", lambda *args, **kwargs: True)
    monkeypatch.setattr(gw.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        gw.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1, stderr="doas: Operation not permitted\n"))
    with pytest.raises(gateway_openbsd.RcctlError) as exc_info:
        gw._openbsd_service_call("start", False, announce=False)
    assert "doas: Operation not permitted" in str(exc_info.value)


def test_openbsd_install_skips_crontab_prompt_when_rc_d_installed(monkeypatch):
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_openbsd
    from types import SimpleNamespace

    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed", lambda *args, **kwargs: True)
    monkeypatch.setattr(gw, "is_managed", lambda: False)
    monkeypatch.setattr(gw, "_guard_named_profile_under_multiplexer", lambda **kwargs: None)
    monkeypatch.setattr(gw, "_service_mgmt_blocked", lambda: False)
    monkeypatch.setattr(gw, "_service_backend", lambda: "openbsd")
    monkeypatch.setattr(gw.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    prompts = []
    monkeypatch.setattr(gw, "prompt_yes_no", lambda question, default=True: prompts.append(question) or True)
    installed = []
    monkeypatch.setattr(gw, "_install_openbsd_from_cli", lambda **kwargs: installed.append(kwargs))
    monkeypatch.setattr("hermes_cli.gateway_setup_service.record_installed_choice",
                        lambda *args, **kwargs: None)
    args = SimpleNamespace(gateway_command="install", if_missing=False, force=False,
                           system=False, run_as_user=None, start_now=None,
                           start_on_login=None, decline=False)
    gw._cmd_install(args)
    assert prompts == ["Start the gateway now after installing the service?"]
    assert installed == [{"system": False, "run_as_user": None,
                          "start_now": True, "start_on_login": True}]


def test_openbsd_restart_all_delegates_to_rc_d_service(monkeypatch):
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_openbsd

    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed", lambda *args, **kwargs: True)
    calls = []
    monkeypatch.setattr(gw, "_service_call",
                        lambda backend, verb, system: calls.append([backend, verb, system]))
    monkeypatch.setattr(gw, "_openbsd_start_gateway",
                        lambda **kwargs: pytest.fail("restart --all must not launch an unsupervised gateway"))
    gw._restart_all_as_host(None, False)
    assert calls == [["openbsd", "restart", False]]


def test_openbsd_rcctl_failure_is_explained(monkeypatch):
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_openbsd
    from hermes_cli.gateway_command_errors import explain_service_failure
    from types import SimpleNamespace

    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed", lambda *args, **kwargs: True)
    monkeypatch.setattr(gw.os, "geteuid", lambda: 0)
    monkeypatch.setattr(gw.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=1))
    with pytest.raises(gateway_openbsd.RcctlError) as exc_info:
        gw._openbsd_service_call("start", False)
    lines = explain_service_failure(exc_info.value)
    assert lines is not None
    assert "rc.d service" in lines[0]
    assert "rcctl start hermes_gateway failed" in lines[1]


def test_openbsd_install_skips_crontab_when_rc_d_installed(monkeypatch, capsys):
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_openbsd

    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed", lambda *args, **kwargs: True)
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_enabled", lambda *args, **kwargs: True)
    monkeypatch.setattr(gw, "_openbsd_scope",
                        lambda *args, **kwargs: pytest.fail("must not write a crontab boot line"))
    gw._install_openbsd_from_cli(system=False, start_now=False)
    assert "OpenBSD rc.d service already installed" in capsys.readouterr().out


def test_openbsd_install_enables_disabled_rc_d_service(monkeypatch, capsys):
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_openbsd
    from types import SimpleNamespace

    calls = []
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed", lambda *args, **kwargs: True)
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_enabled", lambda *args, **kwargs: False)
    monkeypatch.setattr(gateway_openbsd, "rcctl_service_command",
                        lambda verb, root=False: ["rcctl", verb, "hermes_gateway"])
    monkeypatch.setattr(gw.os, "geteuid", lambda: 0)
    monkeypatch.setattr(gw.subprocess, "run",
                        lambda args, **kwargs: calls.append(args) or SimpleNamespace(returncode=0))
    gw._install_openbsd_from_cli(system=False, start_now=False, start_on_login=True)
    assert calls == [["rcctl", "enable", "hermes_gateway"]]
    assert "Enabled OpenBSD rc.d service" in capsys.readouterr().out


def test_openbsd_install_disables_enabled_rc_d_service(monkeypatch):
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_openbsd

    calls = []
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed", lambda *args, **kwargs: True)
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_enabled", lambda *args, **kwargs: True)
    monkeypatch.setattr(gw, "_openbsd_disable_login_service",
                        lambda system: calls.append(("disable", system)))
    gw._install_openbsd_from_cli(system=False, start_now=False, start_on_login=False)
    assert calls == [("disable", False)]


def test_openbsd_install_if_missing_no_start_on_login_disables_enabled_rc_d(monkeypatch):
    from types import SimpleNamespace
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_setup_service

    monkeypatch.setattr(gateway_setup_service, "_recorded_choice", lambda: None)
    monkeypatch.setattr(gw, "_is_service_installed", lambda: True)
    monkeypatch.setattr(gw, "_service_backend", lambda: "openbsd")
    monkeypatch.setattr(gateway_setup_service, "service_enabled",
                        lambda backend, system=None: True)
    args = SimpleNamespace(start_on_login=False)
    assert gateway_setup_service.install_after_setup(args) is True


def test_openbsd_install_if_missing_no_start_on_login_keeps_disabled_rc_d(monkeypatch, capsys):
    from types import SimpleNamespace
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_setup_service

    monkeypatch.setattr(gateway_setup_service, "_recorded_choice", lambda: None)
    monkeypatch.setattr(gw, "_is_service_installed", lambda: True)
    monkeypatch.setattr(gw, "_service_backend", lambda: "openbsd")
    monkeypatch.setattr(gateway_setup_service, "service_enabled",
                        lambda backend, system=None: False)
    args = SimpleNamespace(start_on_login=False)
    assert gateway_setup_service.install_after_setup(args) is False
    assert "Gateway service already installed" in capsys.readouterr().out


def test_openbsd_rc_d_service_recognized_by_status_doctor_and_setup(monkeypatch, capsys, tmp_path):
    import hermes_cli.gateway as gw
    from hermes_cli import doctor_platform, gateway_openbsd, gateway_setup_service

    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed", lambda *args, **kwargs: True)
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_enabled", lambda *args, **kwargs: True)
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_running", lambda *args, **kwargs: True)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr(gw, "is_termux", lambda: False)
    monkeypatch.setattr(gw, "is_linux", lambda: False)
    monkeypatch.setattr(gw, "is_macos", lambda: False)
    monkeypatch.setattr("hermes_constants.is_container", lambda: False)
    monkeypatch.setattr(gw, "find_gateway_pids", lambda *args, **kwargs: [4321])

    snapshot = gw.get_gateway_runtime_snapshot()
    assert snapshot.manager == "OpenBSD rc.d"
    assert snapshot.service_installed is True
    assert snapshot.service_running is True
    assert gw._is_service_installed() is True
    assert gw._is_service_running() is True
    assert gateway_setup_service.service_enabled("openbsd") is True
    assert "rcctl" in gw._status_stopped_hints("openbsd", True)[0]

    monkeypatch.setattr(doctor_platform.sys, "platform", "openbsd8")
    monkeypatch.setattr(gw, "get_hermes_home", lambda: tmp_path / ".hermes")
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda home: 4321)
    issues = []
    doctor_platform._check_openbsd_gateway_crontab(issues)
    out = capsys.readouterr().out
    assert "OpenBSD rc.d service enabled" in out
    assert "Gateway running" in out
    assert issues == []


def test_openbsd_wizard_names_rc_d_when_installed(monkeypatch):
    from hermes_cli import gateway_openbsd, gateway_setup_wizard

    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed", lambda *args, **kwargs: True)
    assert gateway_setup_wizard._wizard_backend_label("openbsd") == "OpenBSD rc.d"
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed", lambda *args, **kwargs: False)
    assert gateway_setup_wizard._wizard_backend_label("openbsd") == "per-user crontab"


def test_openbsd_rcd_supervised_gateway_skips_conflict_guard(monkeypatch):
    import hermes_cli.gateway as gw

    monkeypatch.setenv("HERMES_SUPERVISED_CHILD", "1")
    monkeypatch.setattr(gw, "_is_service_installed",
                        lambda: pytest.fail("supervised gateway must not probe its own service"))
    gw._guard_supervised_gateway_conflict()


def test_openbsd_rc_d_status_skips_caller_runtime_health(monkeypatch, capsys):
    import hermes_cli.gateway as gw
    from types import SimpleNamespace

    snapshot = SimpleNamespace(
        manager="OpenBSD rc.d", service_installed=True, service_running=True,
        gateway_pids=[], running=True, service_scope="system",
    )
    monkeypatch.setattr(gw, "get_gateway_runtime_snapshot", lambda **kwargs: snapshot)
    monkeypatch.setattr("hermes_cli.gateway_profile_lifecycle.print_parked_status", lambda: False)
    monkeypatch.setattr("hermes_cli.profiles.get_active_profile_name", lambda: "default")
    monkeypatch.setattr(gw, "named_profile_served_by_running_multiplexer", lambda: False)
    monkeypatch.setattr(gw, "_installed_service_kind_for", lambda fn: None)
    monkeypatch.setattr(gw, "_print_multiplex_standalone_reason", lambda: None)
    monkeypatch.setattr(gw, "_print_served_ingress_urls", lambda *args, **kwargs: None)
    monkeypatch.setattr(gw, "_print_duplicate_credential_warnings", lambda: None)
    monkeypatch.setattr(gw, "_print_other_profiles_gateway_status", lambda: None)
    monkeypatch.setattr("hermes_cli.gateway_status_notes.print_standalone_by_config", lambda: None)
    monkeypatch.setattr("hermes_cli.gateway_service_owner.adopted_foreign_service_account", lambda: None)
    monkeypatch.setattr(gw, "_runtime_health_lines",
                        lambda: pytest.fail("rc.d service status must not read the caller's state"))
    gw._cmd_status(SimpleNamespace(deep=False, full=False, system=False))
    out = capsys.readouterr().out
    assert "Gateway is running (supervised by OpenBSD rc.d)" in out
    assert "Recent gateway health" not in out


def test_rc_d_service_home_defaults_to_packaged_home_and_rc_conf_override(tmp_path, monkeypatch):
    from hermes_cli import gateway_openbsd

    rc_conf = tmp_path / "rc.conf"
    rc_conf_local = tmp_path / "rc.conf.local"
    monkeypatch.setattr(gateway_openbsd, "_RC_CONF_PATHS", (rc_conf, rc_conf_local))
    assert gateway_openbsd.rc_d_service_home() == gateway_openbsd.RCD_DEFAULT_HOME
    rc_conf.write_text('hermes_gateway_execdir="/first"\n')
    rc_conf_local.write_text("hermes_gateway_execdir = '/second'  # override\n")
    assert gateway_openbsd.rc_d_service_home() == Path("/second")
    rc_conf_local.write_text("hermes_gateway_execdir=\n")
    assert gateway_openbsd.rc_d_service_home() == gateway_openbsd.RCD_DEFAULT_HOME


def test_rc_d_service_user_defaults_and_rc_conf_override(tmp_path, monkeypatch):
    from hermes_cli import gateway_openbsd

    rc_conf = tmp_path / "rc.conf"
    rc_conf_local = tmp_path / "rc.conf.local"
    monkeypatch.setattr(gateway_openbsd, "_RC_CONF_PATHS", (rc_conf, rc_conf_local))
    assert gateway_openbsd.rc_d_service_user() == gateway_openbsd.RCD_DEFAULT_USER
    rc_conf.write_text('hermes_gateway_user="first"\n')
    rc_conf_local.write_text("hermes_gateway_user = 'second'  # override\n")
    assert gateway_openbsd.rc_d_service_user() == "second"
    rc_conf_local.write_text("hermes_gateway_user=\n")
    assert gateway_openbsd.rc_d_service_user() == gateway_openbsd.RCD_DEFAULT_USER


def test_openbsd_rc_d_stopped_status_skips_caller_runtime_health(monkeypatch, capsys):
    import hermes_cli.gateway as gw
    from types import SimpleNamespace

    snapshot = SimpleNamespace(
        manager="OpenBSD rc.d", service_installed=True, service_running=False,
        gateway_pids=[], running=False, service_scope="system",
    )
    monkeypatch.setattr(gw, "get_gateway_runtime_snapshot", lambda **kwargs: snapshot)
    monkeypatch.setattr("hermes_cli.gateway_profile_lifecycle.print_parked_status", lambda: False)
    monkeypatch.setattr("hermes_cli.profiles.get_active_profile_name", lambda: "default")
    monkeypatch.setattr(gw, "named_profile_served_by_running_multiplexer", lambda: False)
    monkeypatch.setattr(gw, "_installed_service_kind_for", lambda fn: None)
    monkeypatch.setattr(gw, "_print_duplicate_credential_warnings", lambda: None)
    monkeypatch.setattr(gw, "_print_other_profiles_gateway_status", lambda: None)
    monkeypatch.setattr("hermes_cli.gateway_status_notes.print_standalone_by_config", lambda: None)
    monkeypatch.setattr("hermes_cli.gateway_service_owner.adopted_foreign_service_account", lambda: None)
    monkeypatch.setattr(gw, "_runtime_health_lines",
                        lambda: pytest.fail("stopped rc.d status must not read the caller's state"))
    gw._cmd_status(SimpleNamespace(deep=False, full=False, system=False))
    out = capsys.readouterr().out
    assert "Gateway is not running" in out
    assert "Recent gateway health" not in out


def test_openbsd_rc_d_status_reports_supervision_even_with_service_pid(monkeypatch, capsys):
    import hermes_cli.gateway as gw
    from types import SimpleNamespace

    snapshot = SimpleNamespace(
        manager="OpenBSD rc.d", service_installed=True, service_running=True,
        gateway_pids=[4321], running=True, service_scope="system",
    )
    monkeypatch.setattr(gw, "get_gateway_runtime_snapshot", lambda **kwargs: snapshot)
    monkeypatch.setattr("hermes_cli.gateway_profile_lifecycle.print_parked_status", lambda: False)
    monkeypatch.setattr("hermes_cli.profiles.get_active_profile_name", lambda: "default")
    monkeypatch.setattr(gw, "named_profile_served_by_running_multiplexer", lambda: False)
    monkeypatch.setattr(gw, "_installed_service_kind_for", lambda fn: None)
    monkeypatch.setattr(gw, "_print_multiplex_standalone_reason", lambda: None)
    monkeypatch.setattr(gw, "_print_served_ingress_urls", lambda *args, **kwargs: None)
    monkeypatch.setattr(gw, "_print_duplicate_credential_warnings", lambda: None)
    monkeypatch.setattr(gw, "_print_other_profiles_gateway_status", lambda: None)
    monkeypatch.setattr("hermes_cli.gateway_status_notes.print_standalone_by_config", lambda: None)
    monkeypatch.setattr("hermes_cli.gateway_service_owner.adopted_foreign_service_account", lambda: None)
    monkeypatch.setattr(gw, "_runtime_health_lines",
                        lambda: pytest.fail("rc.d service status must not read the caller's state"))
    gw._cmd_status(SimpleNamespace(deep=False, full=False, system=False))
    out = capsys.readouterr().out
    assert "Gateway is running (supervised by OpenBSD rc.d)" in out
    assert "PID:" not in out


def test_openbsd_rc_d_status_warns_when_manual_gateway_runs_while_service_stopped(monkeypatch, capsys):
    import hermes_cli.gateway as gw
    from types import SimpleNamespace

    snapshot = SimpleNamespace(
        manager="OpenBSD rc.d", service_installed=True, service_running=False,
        gateway_pids=[4321], running=True, service_scope="system",
    )
    monkeypatch.setattr(gw, "get_gateway_runtime_snapshot", lambda **kwargs: snapshot)
    monkeypatch.setattr("hermes_cli.gateway_profile_lifecycle.print_parked_status", lambda: False)
    monkeypatch.setattr("hermes_cli.profiles.get_active_profile_name", lambda: "default")
    monkeypatch.setattr(gw, "named_profile_served_by_running_multiplexer", lambda: False)
    monkeypatch.setattr(gw, "_installed_service_kind_for", lambda fn: None)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_enabled", lambda: False)
    monkeypatch.setattr(gw, "_print_multiplex_standalone_reason", lambda: None)
    monkeypatch.setattr(gw, "_print_served_ingress_urls", lambda *args, **kwargs: None)
    monkeypatch.setattr(gw, "_print_duplicate_credential_warnings", lambda: None)
    monkeypatch.setattr(gw, "_print_other_profiles_gateway_status", lambda: None)
    monkeypatch.setattr("hermes_cli.gateway_status_notes.print_standalone_by_config", lambda: None)
    monkeypatch.setattr("hermes_cli.gateway_service_owner.adopted_foreign_service_account", lambda: None)
    monkeypatch.setattr(gw, "_runtime_health_lines", lambda: [])
    gw._cmd_status(SimpleNamespace(deep=False, full=False, system=False))
    out = capsys.readouterr().out
    assert "not supervising this gateway" in out
    assert "OpenBSD rc.d service is stopped" in out
    assert "doas rcctl start hermes_gateway" in out
    assert "doas rcctl enable hermes_gateway" in out


def test_openbsd_doctor_reports_rc_d_service_running(monkeypatch, capsys, tmp_path):
    from hermes_cli import doctor_platform, gateway_openbsd

    monkeypatch.setattr(doctor_platform.sys, "platform", "openbsd8")
    monkeypatch.setattr("hermes_constants.is_container", lambda: False)
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed", lambda *args, **kwargs: True)
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_enabled", lambda *args, **kwargs: True)
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_running", lambda *args, **kwargs: True)
    monkeypatch.setattr("hermes_cli.gateway.get_hermes_home", lambda: tmp_path / ".hermes")
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda home: None)
    issues = []
    doctor_platform._check_openbsd_gateway_crontab(issues)
    out = capsys.readouterr().out
    assert "OpenBSD rc.d service enabled" in out
    assert "Gateway running" in out
    assert issues == []


def test_doctor_reports_rc_d_service_disabled_at_boot(monkeypatch, capsys, tmp_path):
    from hermes_cli import doctor_platform, gateway_openbsd

    monkeypatch.setattr(doctor_platform.sys, "platform", "openbsd8")
    monkeypatch.setattr("hermes_constants.is_container", lambda: False)
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed", lambda *args, **kwargs: True)
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_enabled", lambda *args, **kwargs: False)
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_running", lambda *args, **kwargs: True)
    monkeypatch.setattr("hermes_cli.gateway.get_hermes_home", lambda: tmp_path / ".hermes")
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda home: None)
    issues = []
    doctor_platform._check_openbsd_gateway_crontab(issues)
    out = capsys.readouterr().out
    assert "OpenBSD rc.d service not enabled at boot" in out
    assert "Gateway running" in out
    assert issues == ["Enable the gateway service at boot: doas rcctl enable hermes_gateway"]


def test_runtime_discovery_uses_rc_d_service(monkeypatch, tmp_path):
    import time
    from hermes_cli import gateway_runtime_service as service

    home = (tmp_path / ".hermes").resolve()
    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_installed", lambda: True)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_home", lambda: home)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_running", lambda: True)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.boot_line_profile",
                        lambda *args, **kwargs: pytest.fail("rc.d service must not read crontab"))
    found = service._openbsd(home, deadline=time.monotonic() + 10)
    assert found is not None
    assert found.backend == "openbsd"
    assert found.running is True
    assert found.home == home


def test_runtime_start_uses_rc_d_service(monkeypatch, tmp_path):
    from hermes_cli import gateway as gw
    from hermes_cli import gateway_runtime_service as service

    home = (tmp_path / ".hermes").resolve()
    calls = []
    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_installed", lambda: True)
    monkeypatch.setattr(gw, "_openbsd_service_call",
                        lambda verb, system, announce=True: calls.append((verb, system, announce)))
    existing = service.ExistingService("openbsd", (), False, home=home)
    service.start_existing_gateway_service(existing, deadline=0.0)
    assert calls == [("start", None, False)]


def test_rc_d_service_enabled_requires_service_in_enabled_list():
    from hermes_cli import gateway_openbsd

    class Result:
        returncode = 0
        stdout = "sshd\n"

    assert gateway_openbsd.rc_d_service_enabled(run=lambda args, **kwargs: Result()) is False

def test_openbsd_rcctl_stop_failure_is_not_swallowed(monkeypatch):
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_openbsd
    from types import SimpleNamespace

    monkeypatch.setattr(gw, "_installed_service_kind", lambda: None)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr("hermes_constants.is_container", lambda: False)
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed", lambda *args, **kwargs: True)
    monkeypatch.setattr(gw.os, "geteuid", lambda: 0)
    monkeypatch.setattr(gw.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=1))
    with pytest.raises(gateway_openbsd.RcctlError):
        gw._stop_installed_service(False)

def test_openbsd_stop_does_not_swallow_root_error(monkeypatch):
    import hermes_cli.gateway as gw

    def fail(*args, **kwargs):
        raise gw.SystemScopeRequiresRootError("System gateway stop requires root. Re-run with doas.", "stop")

    monkeypatch.setattr(gw, "_installed_service_kind", lambda: "openbsd")
    monkeypatch.setattr(gw, "_service_call", fail)
    with pytest.raises(gw.SystemScopeRequiresRootError):
        gw._stop_installed_service(True)

def test_gateway_list_shows_rc_d_supervision(monkeypatch, capsys, tmp_path):
    from types import SimpleNamespace
    import hermes_cli.gateway as gw
    from hermes_cli import profiles

    fake = SimpleNamespace(name="default", path=tmp_path, gateway_running=True)
    monkeypatch.setattr(profiles, "list_profiles", lambda: [fake])
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "default")
    monkeypatch.setattr(profiles, "_openbsd_rc_d_gateway_running", lambda: True)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_enabled", lambda *a, **k: True)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda *args, **kwargs: None)
    gw._gateway_list()
    assert "supervised by OpenBSD rc.d" in capsys.readouterr().out


@pytest.mark.parametrize("pid,enabled", [(None, True), (4321, True), (None, False)])
def test_gateway_list_reports_rc_d_boot_state(monkeypatch, capsys, tmp_path, pid, enabled):
    from types import SimpleNamespace
    import hermes_cli.gateway as gw
    from hermes_cli import profiles

    fake = SimpleNamespace(name="default", path=tmp_path, gateway_running=True)
    monkeypatch.setattr(profiles, "list_profiles", lambda: [fake])
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "default")
    monkeypatch.setattr(profiles, "_openbsd_rc_d_gateway_running", lambda: True)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_enabled", lambda *a, **k: enabled)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda *args, **kwargs: pid)
    gw._gateway_list()
    out = capsys.readouterr().out
    assert "supervised by OpenBSD rc.d" in out
    assert ("PID 4321" in out) is (pid is not None)
    assert ("disabled at boot" in out) is (not enabled)


def test_openbsd_rc_d_gateway_marks_default_profile_running(monkeypatch, tmp_path):
    from hermes_cli import profiles, gateway_openbsd

    monkeypatch.setattr(profiles, "_check_gateway_running", lambda path: False)
    monkeypatch.setattr(profiles, "_read_config_model", lambda path: (None, None))
    monkeypatch.setattr(profiles, "_read_distribution_meta", lambda path: (None, None, None))
    monkeypatch.setattr(profiles, "read_profile_meta", lambda path: {})
    monkeypatch.setattr(profiles, "_find_our_wrapper", lambda alias: None)
    monkeypatch.setattr(profiles, "_count_skills", lambda path: 0)
    monkeypatch.setattr("hermes_cli.gateway.is_openbsd", lambda: True)
    monkeypatch.setattr("hermes_constants.is_container", lambda: False)
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed", lambda *args, **kwargs: True)
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_running", lambda *args, **kwargs: True)
    assert profiles._profile_info("default", tmp_path, is_default=True).gateway_running is True

def test_openbsd_rc_d_stop_reports_service_name(monkeypatch, capsys):
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_openbsd
    from types import SimpleNamespace

    monkeypatch.setattr(gw, "_refuse_from_inside_gateway", lambda *args, **kwargs: None)
    monkeypatch.setattr("hermes_cli.gateway_profile_lifecycle.profile_lifecycle",
                        lambda *args, **kwargs: False)
    monkeypatch.setattr(gw, "find_gateway_pids", lambda: [123])
    monkeypatch.setattr(gw, "_served_by_another_host_gateway", lambda: None)
    monkeypatch.setattr(gw, "named_profile_served_by_running_multiplexer", lambda: False)
    monkeypatch.setattr("hermes_cli.gateway_lifecycle_guards.refuse_while_sessions_live",
                        lambda *args, **kwargs: None)
    monkeypatch.setattr(gw, "_dispatch_via_service_manager_if_s6", lambda *args, **kwargs: False)
    monkeypatch.setattr(gw, "_stop_installed_service", lambda system: True)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed", lambda *args, **kwargs: True)
    gw._cmd_stop(SimpleNamespace(all=False, system=False))
    assert "✓ Stopped hermes_gateway service" in capsys.readouterr().out
    gw._cmd_stop(SimpleNamespace(all=False, system=True))
    assert "✓ Stopped hermes_gateway service" in capsys.readouterr().out


@pytest.mark.parametrize("enabled", [True, False])
def test_openbsd_rc_d_running_status_hints_disabled_boot(monkeypatch, capsys, enabled):
    import hermes_cli.gateway as gw
    from types import SimpleNamespace

    snapshot = SimpleNamespace(
        manager="OpenBSD rc.d", service_installed=True, service_running=True,
        gateway_pids=[], running=True, service_scope="system",
    )
    monkeypatch.setattr(gw, "get_gateway_runtime_snapshot", lambda **kwargs: snapshot)
    monkeypatch.setattr(gw, "is_openbsd", lambda: True)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_enabled", lambda *a, **k: enabled)
    monkeypatch.setattr("hermes_cli.gateway_profile_lifecycle.print_parked_status", lambda: False)
    monkeypatch.setattr("hermes_cli.profiles.get_active_profile_name", lambda: "default")
    monkeypatch.setattr(gw, "named_profile_served_by_running_multiplexer", lambda: False)
    monkeypatch.setattr(gw, "_installed_service_kind_for", lambda fn: None)
    monkeypatch.setattr(gw, "_print_multiplex_standalone_reason", lambda: None)
    monkeypatch.setattr(gw, "_print_served_ingress_urls", lambda *args, **kwargs: None)
    monkeypatch.setattr(gw, "_print_duplicate_credential_warnings", lambda: None)
    monkeypatch.setattr(gw, "_print_other_profiles_gateway_status", lambda: None)
    monkeypatch.setattr("hermes_cli.gateway_status_notes.print_standalone_by_config", lambda: None)
    monkeypatch.setattr("hermes_cli.gateway_service_owner.adopted_foreign_service_account", lambda: None)
    monkeypatch.setattr(gw, "_print_service_runtime_health", lambda *args, **kwargs: None)
    gw._cmd_status(SimpleNamespace(deep=False, full=False, system=False))
    out = capsys.readouterr().out
    assert ("not enabled at boot" in out) is (not enabled)
    assert ("doas rcctl enable hermes_gateway" in out) is (not enabled)


@pytest.mark.parametrize("enabled", [True, False])
def test_wizard_service_status_hints_disabled_rc_d_boot(monkeypatch, capsys, enabled):
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_setup_wizard as wizard

    offered = []
    monkeypatch.setattr(wizard, "_gw", lambda: gw)
    monkeypatch.setattr(gw, "_is_service_installed", lambda: True)
    monkeypatch.setattr(gw, "_is_service_running", lambda: False)
    monkeypatch.setattr(gw, "_service_backend", lambda: "openbsd")
    monkeypatch.setattr(gw, "supports_systemd_services", lambda: False)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_installed", lambda: True)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_enabled", lambda: enabled)
    monkeypatch.setattr(wizard, "_wizard_offer_service_action",
                        lambda *args, **kwargs: offered.append((args, kwargs)))
    wizard._wizard_service_status_block()
    out = capsys.readouterr().out
    assert ("not enabled at boot" in out) is (not enabled)
    assert ("doas rcctl enable hermes_gateway" in out) is (not enabled)
    assert len(offered) == 1


def test_openbsd_disable_login_service_reports_rcctl_stderr(monkeypatch):
    import hermes_cli.gateway as gw
    from hermes_cli.gateway_openbsd import RcctlError

    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_installed", lambda: True)
    monkeypatch.setattr(gw.os, "geteuid", lambda: 0)
    monkeypatch.setattr(gw.subprocess, "run",
                        lambda command, **kwargs: subprocess.CompletedProcess(
                            command, 1, stderr="doas: Operation not permitted"))
    with pytest.raises(RcctlError, match="Operation not permitted"):
        gw._openbsd_disable_login_service(False)


def test_openbsd_install_enable_failure_reports_rcctl_stderr(monkeypatch):
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_openbsd
    from hermes_cli.gateway_openbsd import RcctlError

    monkeypatch.setattr(gateway_openbsd, "rc_d_service_installed", lambda *args, **kwargs: True)
    monkeypatch.setattr(gateway_openbsd, "rc_d_service_enabled", lambda *args, **kwargs: False)
    monkeypatch.setattr(gateway_openbsd, "rcctl_service_command",
                        lambda verb, root=False: ["rcctl", verb, "hermes_gateway"])
    monkeypatch.setattr(gw.os, "geteuid", lambda: 0)
    monkeypatch.setattr(gw.subprocess, "run",
                        lambda command, **kwargs: subprocess.CompletedProcess(
                            command, 1, stderr="doas: Operation not permitted"))
    with pytest.raises(RcctlError, match="Operation not permitted"):
        gw._install_openbsd_from_cli(system=False, start_now=False, start_on_login=True)


@pytest.mark.parametrize("enabled", [True, False])
def test_wizard_service_status_hints_disabled_rc_d_boot_when_running(monkeypatch, capsys, enabled):
    import hermes_cli.gateway as gw
    from hermes_cli import gateway_setup_wizard as wizard

    monkeypatch.setattr(wizard, "_gw", lambda: gw)
    monkeypatch.setattr(gw, "_is_service_installed", lambda: True)
    monkeypatch.setattr(gw, "_is_service_running", lambda: True)
    monkeypatch.setattr(gw, "_service_backend", lambda: "openbsd")
    monkeypatch.setattr(gw, "supports_systemd_services", lambda: False)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_installed", lambda: True)
    monkeypatch.setattr("hermes_cli.gateway_openbsd.rc_d_service_enabled", lambda: enabled)
    monkeypatch.setattr(wizard, "_wizard_offer_service_action",
                        lambda *args, **kwargs: pytest.fail("running service must not offer start"))
    wizard._wizard_service_status_block()
    out = capsys.readouterr().out
    assert "Gateway service is installed and running." in out
    assert ("not enabled at boot" in out) is (not enabled)
    assert ("doas rcctl enable hermes_gateway" in out) is (not enabled)
