from __future__ import annotations

import json
import http.client
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen
from urllib.request import Request

import pytest


WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
PORTAL_CONFIG = WORKSPACE_ROOT / "tools" / "portal_servers.json"
LAUNCH_PORTAL = WORKSPACE_ROOT / "tools" / "launch_portal.ps1"
OPEN_PORTAL = WORKSPACE_ROOT / "open_portal.ps1"
REGISTER_PROTOCOL = WORKSPACE_ROOT / "tools" / "register_portal_protocol.ps1"
RESTART_SERVERS = WORKSPACE_ROOT / "tools" / "restart_servers.ps1"
SUPERVISOR_SCRIPT = WORKSPACE_ROOT / "tools" / "portal_supervisor.py"
sys.path.insert(0, str(WORKSPACE_ROOT / "tools"))

import portal_supervisor as supervisor_module
import dashboard_portal
from portal_supervisor import ConfigurationError, PortalSupervisor, load_config


def _service(name: str, port: int) -> dict[str, object]:
    return {
        "name": name,
        "port": port,
        "cmd": f"server-{port}.exe --serve",
        "working_directory": f"C:\\services\\{port}",
        "readiness_url": f"http://127.0.0.1:{port}/health",
        "accepted_statuses": [200, 204],
        "enabled": True,
    }


def _managed_workout_service(port: int = 18770) -> dict[str, object]:
    service = _service("Workout", port)
    service["require_managed_owner"] = True
    return service


def _managed_owner_record(
    service: dict[str, object],
    *,
    pid: int = 5770,
    start_time: int = 577000,
) -> dict[str, object]:
    port = int(service["port"])
    return {
        "schema_version": 1,
        "service_name": "Workout",
        "port": port,
        "pid": pid,
        "start_time": start_time,
        "command": service["cmd"],
        "working_directory": service["working_directory"],
        "executable_path": rf"C:\services\{port}\server-{port}.exe",
    }


def test_enabled_service_requires_complete_launch_and_readiness_contract(tmp_path: Path) -> None:
    config_path = tmp_path / "portal_servers.json"
    config_path.write_text(
        json.dumps(
            {
                "servers": [
                    {
                        "name": "Incomplete",
                        "port": 5050,
                        "cmd": "server.exe",
                        "enabled": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ConfigurationError, match="working_directory, readiness_url, accepted_statuses"):
        load_config(config_path)


def test_fresh_launch_reclaims_ports_and_records_exact_process_metadata(tmp_path: Path) -> None:
    reclaimed: list[int] = []
    launched: list[tuple[str, str, Path, Path]] = []

    def launch(command: str, cwd: str, stdout_path: Path, stderr_path: Path) -> SimpleNamespace:
        launched.append((command, cwd, stdout_path, stderr_path))
        return SimpleNamespace(pid=4100 + len(launched))

    supervisor = PortalSupervisor(
        {"servers": [_service("Alpha", 5101), _service("Beta", 5102)]},
        log_root=tmp_path,
        reclaim_port=reclaimed.append,
        launch_process=launch,
        check_readiness=lambda *_args: (True, None),
        now=lambda: 1000.0,
    )

    generation = supervisor.restart_all()

    assert reclaimed == [5101, 5102]
    assert [(item[0], item[1]) for item in launched] == [
        ("server-5101.exe --serve", r"C:\services\5101"),
        ("server-5102.exe --serve", r"C:\services\5102"),
    ]
    assert generation
    assert supervisor.state["Alpha"] == {
        "pid": 4101,
        "command": "server-5101.exe --serve",
        "working_directory": r"C:\services\5101",
        "started_at": 1000.0,
        "launch_generation": generation,
        "readiness": "ready",
        "attempt": 1,
        "error": None,
    }


def test_first_generation_log_uses_a_windows_compatible_timestamp(tmp_path: Path) -> None:
    supervisor = PortalSupervisor(
        {"servers": []},
        log_root=tmp_path,
        reclaim_port=lambda _port: None,
        launch_process=lambda *_args: SimpleNamespace(pid=4100),
        check_readiness=lambda *_args: (True, None),
        now=lambda: 1000.0,
    )
    before = time.time_ns()

    generation = supervisor.new_generation("a" * 32)

    generation_mtime = (tmp_path / generation).stat().st_mtime_ns
    assert generation_mtime >= before


def test_readiness_failure_restarts_once_then_stays_failed(tmp_path: Path) -> None:
    reclaimed: list[int] = []
    deadlines: list[int] = []
    outcomes = iter([(False, "timed out"), (False, "status 503")])
    launched: list[SimpleNamespace] = []

    def launch(*_args: object) -> SimpleNamespace:
        process = SimpleNamespace(pid=4200 + len(launched))
        launched.append(process)
        return process

    def readiness(_url: str, _statuses: tuple[int, ...], deadline: int) -> tuple[bool, str | None]:
        deadlines.append(deadline)
        return next(outcomes)

    supervisor = PortalSupervisor(
        {"servers": [_service("Alpha", 5101)]},
        log_root=tmp_path,
        reclaim_port=reclaimed.append,
        launch_process=launch,
        check_readiness=readiness,
        now=lambda: 1000.0,
    )

    supervisor.restart_all()

    assert len(launched) == 2
    assert reclaimed == [5101, 5101]
    assert deadlines == [30, 30]
    assert supervisor.state["Alpha"]["attempt"] == 2
    assert supervisor.state["Alpha"]["readiness"] == "failed"
    assert supervisor.state["Alpha"]["error"] == "status 503"


def test_restart_all_uses_exactly_three_startup_workers(tmp_path: Path) -> None:
    services = [_service(f"Service {port}", port) for port in range(5101, 5106)]
    supervisor = PortalSupervisor(
        {"servers": services},
        log_root=tmp_path,
        reclaim_port=lambda _port: None,
        launch_process=lambda *_args: SimpleNamespace(pid=4300),
        check_readiness=lambda *_args: (True, None),
        now=lambda: 1000.0,
    )

    with patch("portal_supervisor.ThreadPoolExecutor", wraps=__import__("concurrent.futures").futures.ThreadPoolExecutor) as executor:
        supervisor.restart_all()

    executor.assert_called_once_with(max_workers=3)


def test_restart_all_retains_only_latest_ten_unique_generations(tmp_path: Path) -> None:
    supervisor = PortalSupervisor(
        {"servers": [_service("Alpha", 5101)]},
        log_root=tmp_path,
        reclaim_port=lambda _port: None,
        launch_process=lambda *_args: SimpleNamespace(pid=4400),
        check_readiness=lambda *_args: (True, None),
        now=lambda: 1000.0,
    )

    generations = [supervisor.restart_all() for _ in range(12)]

    assert len(set(generations)) == 12
    assert {path.name for path in tmp_path.iterdir()} == set(generations[-10:])


def test_restart_cleanup_retains_latest_ten_by_mtime_tie_break_and_current_generation(
    tmp_path: Path,
) -> None:
    existing_names = [f"{index:032x}" for index in range(12)]
    creation_order = [7, 0, 11, 2, 9, 1, 5, 10, 3, 8, 4, 6]
    for index in creation_order:
        path = tmp_path / existing_names[index]
        path.mkdir()
        mtime = 100.0 if index < 4 else 200.0 + index
        os.utime(path, (mtime, mtime))

    current_name = "f" * 32

    def launch(*_args: object) -> SimpleNamespace:
        current_path = tmp_path / current_name
        os.utime(current_path, (1.0, 1.0))
        return SimpleNamespace(pid=4450)

    supervisor = PortalSupervisor(
        {"servers": [_service("Alpha", 5101)]},
        log_root=tmp_path,
        reclaim_port=lambda _port: None,
        launch_process=launch,
        check_readiness=lambda *_args: (True, None),
        now=lambda: 1000.0,
    )

    original_iterdir = Path.iterdir

    def shuffled_iterdir(path: Path) -> object:
        if path == tmp_path:
            return iter(
                [tmp_path / existing_names[index] for index in creation_order]
                + [tmp_path / current_name]
            )
        return original_iterdir(path)

    with (
        patch("portal_supervisor.uuid4", return_value=SimpleNamespace(hex=current_name)),
        patch.object(Path, "iterdir", new=shuffled_iterdir),
    ):
        generation = supervisor.restart_all()

    expected = set(existing_names[3:] + [current_name])
    assert generation == current_name
    assert {path.name for path in tmp_path.iterdir()} == expected
    assert [path.name for path in supervisor.generation_history] == existing_names[
        3:
    ] + [current_name]


def test_manual_retry_restarts_only_named_service_in_current_generation(tmp_path: Path) -> None:
    reclaimed: list[int] = []
    launched: list[str] = []

    def launch(command: str, *_args: object) -> SimpleNamespace:
        launched.append(command)
        return SimpleNamespace(pid=4500 + len(launched))

    supervisor = PortalSupervisor(
        {"servers": [_service("Alpha", 5101), _service("Beta", 5102)]},
        log_root=tmp_path,
        reclaim_port=reclaimed.append,
        launch_process=launch,
        check_readiness=lambda *_args: (True, None),
        now=lambda: 1000.0,
    )
    generation = supervisor.restart_all()
    beta_before = dict(supervisor.state["Beta"])
    reclaimed.clear()
    launched.clear()

    supervisor.retry_service("Alpha")

    assert reclaimed == [5101]
    assert launched == ["server-5101.exe --serve"]
    assert supervisor.state["Alpha"]["attempt"] == 2
    assert supervisor.state["Alpha"]["launch_generation"] == generation
    assert supervisor.state["Beta"] == beta_before


def test_dispatch_starts_once_then_focuses_existing_supervisor() -> None:
    active = False
    starts = 0
    focuses = 0

    def is_active() -> bool:
        return active

    def start() -> None:
        nonlocal active, starts
        active = True
        starts += 1

    def focus() -> None:
        nonlocal focuses
        focuses += 1

    assert supervisor_module.dispatch_launch(is_active, focus, start) == "started"
    assert supervisor_module.dispatch_launch(is_active, focus, start) == "focused"
    assert starts == 1
    assert focuses == 1


def test_server_sidebar_places_retry_before_open() -> None:
    sidebar = dashboard_portal._render_server_sidebar([_service("Alpha", 5101)])

    retry = (
        '<button class="server-launch server-retry" data-service="Alpha" '
        'onclick="retryService(this.dataset.service)" aria-label="Retry Alpha" '
        'title="Retry Alpha" hidden>'
    )
    open_button = (
        '<button class="server-launch" onclick="openServer(5101)" '
        'aria-label="Open Alpha" title="Open Alpha">'
    )
    assert retry in sidebar
    assert open_button in sidebar
    assert sidebar.index(retry) < sidebar.index(open_button)
    assert 'id="launch-btn"' in sidebar
    assert "Restart All" in sidebar


def test_generated_portal_uses_authoritative_supervisor_state_and_restart_actions() -> None:
    with (
        patch("dashboard_portal._load_servers", return_value=[_service("Alpha", 5101)]),
        patch("dashboard_portal._render_api_health_widget", return_value=""),
    ):
        portal = dashboard_portal.render_portal({"dashboards": [], "projects": []})

    assert 'id="supervisor-controls"' not in portal
    assert "Agent Ops Monitor" not in portal
    assert "portal_agent-ops.html" not in portal
    assert "fetch('/api/state', {cache: 'no-store'})" in portal
    assert "fetch('/api/services/' + encodeURIComponent(name) + '/retry', {method: 'POST'})" in portal
    assert "retry.hidden = false" in portal
    assert "dot.classList.toggle('up', state.readiness === 'ready')" in portal
    assert "dot.classList.toggle('down', state.readiness === 'failed')" in portal
    assert "row.title = state.error ||" in portal
    assert "async function probe" not in portal
    assert "async function checkServer" not in portal

    launch_body = portal.split("async function launchServers()", 1)[1].split("\n    }", 1)[0]
    assert "fetch('/api/restart-all', {method: 'POST'})" in launch_body
    assert "invokePortalLaunch" not in launch_body
    assert "btn.disabled = true" in launch_body
    assert launch_body.index("quiesceManagedFrames()") < launch_body.index("fetch('/api/restart-all'")
    assert "setTimeout" in launch_body


def test_master_restart_uses_a_distinct_authorized_endpoint(tmp_path: Path) -> None:
    portal_path = tmp_path / "portal.html"
    portal_path.write_text("<html><body></body></html>", encoding="utf-8")
    supervisor = PortalSupervisor(
        {"servers": []},
        log_root=tmp_path / "logs",
        reclaim_port=lambda _port: None,
        launch_process=lambda *_args: SimpleNamespace(pid=4600),
        check_readiness=lambda *_args: (True, None),
        now=lambda: 1000.0,
    )
    events: list[str] = []
    events_complete = threading.Event()

    def record_event(event: str) -> None:
        events.append(event)
        if len(events) == 2:
            events_complete.set()

    server = supervisor_module.create_http_server(
        ("127.0.0.1", 0),
        supervisor,
        portal_path,
        lambda _url: None,
        master_restart=lambda: record_event("shutdown-scheduled"),
    )
    handler_type = server.RequestHandlerClass
    original_json_response = handler_type._json_response

    def record_response_commit(handler: object, status: int, payload: dict[str, object]) -> None:
        original_json_response(handler, status, payload)
        record_event("response-committed")

    handler_type._json_response = record_response_commit
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        origin = f"http://127.0.0.1:{server.server_port}"
        previous_generation = supervisor.current_generation
        request = Request(
            f"{origin}/api/restart-master",
            method="POST",
            headers={"Origin": origin, "X-Supervisor-CSRF": supervisor.csrf_token},
        )
        with urlopen(request) as response:
            payload = json.load(response)
        assert response.status == 202
        assert payload["status"] == "restarting-master"
        assert payload["generation"] != previous_generation
        assert events_complete.wait(timeout=2)
        assert events == ["response-committed", "shutdown-scheduled"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_master_restart_handoff_worker_survives_resident_shutdown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = tmp_path / "portal_servers.json"
    config_path.write_text(json.dumps({"servers": []}), encoding="utf-8")
    captured: dict[str, object] = {}

    class RecordingThread:
        def __init__(
            self,
            *,
            target: object,
            args: tuple[object, ...],
            daemon: bool,
        ) -> None:
            captured["daemon"] = daemon
            self.target = target
            self.args = args

        def start(self) -> None:
            captured["started"] = True
            self.target(*self.args)

    replacement_events: list[tuple[object, str]] = []
    resident_server = SimpleNamespace(server_port=8790)

    def create_server(*_args: object, master_restart: object, **_kwargs: object) -> object:
        captured["master_restart"] = master_restart
        return resident_server

    def run_resident_stub(supervisor: PortalSupervisor, **kwargs: object) -> None:
        kwargs["server_factory"]()
        captured["generation"] = supervisor.new_generation("a" * 32)
        captured["master_restart"]()

    monkeypatch.setattr(sys, "argv", [str(SUPERVISOR_SCRIPT), "--serve", "--no-open"])
    monkeypatch.setattr(supervisor_module, "CONFIG_PATH", config_path)
    monkeypatch.setattr(supervisor_module, "LOG_ROOT", tmp_path / "logs")
    monkeypatch.setattr(supervisor_module, "create_http_server", create_server)
    monkeypatch.setattr(supervisor_module, "run_resident", run_resident_stub)
    monkeypatch.setattr(supervisor_module, "_generate_portal_shell", lambda: None)
    monkeypatch.setattr(supervisor_module, "_regenerate_optional_dashboards", lambda: None)
    monkeypatch.setattr(
        supervisor_module,
        "_restart_master_process",
        lambda server, generation: replacement_events.append((server, generation)),
    )
    monkeypatch.setattr(supervisor_module.threading, "Thread", RecordingThread)

    supervisor_module.main()

    assert captured["daemon"] is False
    assert captured["started"] is True
    assert replacement_events == [(resident_server, captured["generation"])]


def test_master_restart_failure_releases_operation_lock(tmp_path: Path) -> None:
    supervisor = PortalSupervisor(
        {"servers": []},
        log_root=tmp_path / "logs",
        reclaim_port=lambda _port: None,
        launch_process=lambda *_args: SimpleNamespace(pid=4600),
        check_readiness=lambda *_args: (True, None),
        now=lambda: 1000.0,
    )
    release_events: list[str] = []

    assert supervisor.prepare_restart_master()

    def failed_launch() -> None:
        release_events.append("launch-attempted")
        raise OSError("replacement launch failed")

    with pytest.raises(OSError, match="replacement launch failed"):
        supervisor.finish_restart_master(failed_launch)

    assert release_events == ["launch-attempted"]
    assert supervisor.operation_active is False


def test_supervisor_serves_redacted_database_backup_health(tmp_path: Path) -> None:
    portal_path = tmp_path / "portal.html"
    portal_path.write_text("<html><body></body></html>", encoding="utf-8")
    supervisor = PortalSupervisor(
        {"servers": []},
        log_root=tmp_path / "logs",
        reclaim_port=lambda _port: None,
        launch_process=lambda *_args: SimpleNamespace(pid=4600),
        check_readiness=lambda *_args: (True, None),
        now=lambda: 1000.0,
    )
    server = supervisor_module.create_http_server(
        ("127.0.0.1", 0), supervisor, portal_path, lambda _url: None
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        payload = {
            "state": "Healthy",
            "checked_at": "2026-09-18T12:00:00Z",
            "last_success_age_seconds": 60,
            "failure_categories": [],
        }
        with patch.object(
            supervisor_module,
            "database_backup_health_payload",
            return_value=payload,
        ):
            with urlopen(
                f"http://127.0.0.1:{server.server_port}/api/health/database-backup"
            ) as response:
                body = json.load(response)

        assert response.status == 200
        assert body == payload
        assert set(body) == {
            "state",
            "checked_at",
            "last_success_age_seconds",
            "failure_categories",
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_generated_production_portal_contains_database_backup_health_client() -> None:
    portal = (WORKSPACE_ROOT / "reports" / "portal.html").read_text(encoding="utf-8")

    assert "DB Backup Health" in portal
    assert "/api/health/database-backup" in portal


def test_supervisor_serves_generated_database_backup_health_client(tmp_path: Path) -> None:
    portal_path = tmp_path / "portal.html"
    portal_path.write_text(
        (WORKSPACE_ROOT / "reports" / "portal.html").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    supervisor = PortalSupervisor(
        {"servers": []},
        log_root=tmp_path / "logs",
        reclaim_port=lambda _port: None,
        launch_process=lambda *_args: SimpleNamespace(pid=4600),
        check_readiness=lambda *_args: (True, None),
        now=lambda: 1000.0,
    )
    server = supervisor_module.create_http_server(
        ("127.0.0.1", 0), supervisor, portal_path, lambda _url: None
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urlopen(f"http://127.0.0.1:{server.server_port}/portal.html") as response:
            served_portal = response.read().decode("utf-8")
        assert response.status == 200
        assert "DB Backup Health" in served_portal
        assert "/api/health/database-backup" in served_portal
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_restart_servers_shim_targets_master_restart() -> None:
    script = RESTART_SERVERS.read_text(encoding="utf-8")

    assert "--restart-master" in script
    assert "--restart-all" not in script


def test_master_restart_does_not_launch_replacement_after_reclaim_failure() -> None:
    server = SimpleNamespace(shutdown=lambda: None, server_close=lambda: None)
    launched: list[object] = []

    def reclaim(_port: int) -> list[int]:
        raise RuntimeError("port reclaim failed")

    with pytest.raises(RuntimeError, match="port reclaim failed"):
        supervisor_module._restart_master_process(
            server,
            "fresh-generation",
            reclaim=reclaim,
            popen=lambda *_args, **_kwargs: launched.append(True),
        )

    assert launched == []


def test_master_restart_launches_replacement_as_a_detached_process() -> None:
    server = SimpleNamespace(shutdown=lambda: None, server_close=lambda: None)
    launch_kwargs: dict[str, object] = {}

    def popen(*_args: object, **kwargs: object) -> SimpleNamespace:
        launch_kwargs.update(kwargs)
        return SimpleNamespace(pid=4700)

    with (
        patch.object(supervisor_module.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True),
        patch.object(supervisor_module.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200, create=True),
        patch.object(supervisor_module.subprocess, "DETACHED_PROCESS", 0x00000008, create=True),
    ):
        supervisor_module._restart_master_process(
            server,
            "fresh-generation",
            reclaim=lambda _port: [],
            popen=popen,
        )

    assert launch_kwargs["shell"] is False
    assert launch_kwargs["creationflags"] == 0x08000208


def test_master_restart_resolves_script_path_without_module_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = SimpleNamespace(shutdown=lambda: None, server_close=lambda: None)
    captured: dict[str, object] = {}

    def popen(command: list[str], **kwargs: object) -> SimpleNamespace:
        captured["command"] = command
        captured.update(kwargs)
        return SimpleNamespace(pid=4701)

    monkeypatch.delattr(supervisor_module, "__file__")

    supervisor_module._restart_master_process(
        server,
        "fresh-generation",
        reclaim=lambda _port: [],
        popen=popen,
    )

    assert captured["command"] == [
        sys.executable,
        str(SUPERVISOR_SCRIPT.resolve()),
        "--serve",
        "--no-open",
        "--generation",
        "fresh-generation",
    ]
    assert captured["cwd"] == str(WORKSPACE_ROOT)
    assert captured["shell"] is False


@pytest.mark.playwright
@pytest.mark.parametrize("viewport", [{"width": 1280, "height": 800}, {"width": 390, "height": 844}])
def test_generated_portal_quiesces_managed_frames_until_each_service_is_ready(
    viewport: dict[str, int],
) -> None:
    from playwright.sync_api import Route, sync_playwright

    servers = [_service("Alpha", 5101), _service("Executive", 8200)]
    servers[1]["iframe_cache_bust"] = False
    manifest = {
        "dashboards": [
            {
                "id": "alpha",
                "title": "Alpha",
                "type": "flask_app",
                "url": "http://localhost:5101/base?view=main",
                "project": "workspace",
                "category": "test",
                "icon": "A",
                "priority": 1,
            },
            {
                "id": "executive",
                "title": "Executive",
                "type": "flask_app",
                "url": "http://127.0.0.1:8200/",
                "project": "ai-manifest",
                "category": "test",
                "icon": "E",
                "priority": 2,
            },
        ],
        "projects": [],
    }
    with (
        patch("dashboard_portal._load_servers", return_value=servers),
        patch("dashboard_portal._render_api_health_widget", return_value=""),
    ):
        portal = dashboard_portal.render_portal(manifest)

    state = {
        "generation": "generation-1",
        "services": {
            "Alpha": {"readiness": "ready", "attempt": 1, "launch_generation": "generation-1", "error": None},
            "Executive": {"readiness": "ready", "attempt": 1, "launch_generation": "generation-1", "error": None},
        },
    }
    frame_requests: list[str] = []
    failed_requests: list[str] = []
    console_errors: list[str] = []

    def route_request(route: Route) -> None:
        url = route.request.url
        if url == "http://127.0.0.1:7331/portal.html":
            route.fulfill(status=200, content_type="text/html", body=portal)
        elif url == "http://127.0.0.1:7331/api/state":
            route.fulfill(status=200, content_type="application/json", body=json.dumps(state))
        elif url == "http://127.0.0.1:7331/api/restart-all":
            route.fulfill(status=202, content_type="application/json", body='{"generation":"generation-2"}')
        elif url == "http://127.0.0.1:7331/api/services/Executive/retry":
            route.fulfill(status=202, content_type="application/json", body='{"status":"retrying"}')
        elif url.startswith(("http://localhost:5101/", "http://127.0.0.1:8200/")):
            frame_requests.append(url)
            route.fulfill(status=200, content_type="text/html", body="<html><body>ready</body></html>")
        else:
            route.fulfill(status=204)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport=viewport)
        page.route("**/*", route_request)
        page.on("requestfailed", lambda request: failed_requests.append(request.url))
        page.on("console", lambda message: console_errors.append(message.text) if message.type == "error" else None)
        page.goto("http://127.0.0.1:7331/portal.html")
        page.wait_for_function(
            "() => [...document.querySelectorAll('iframe[data-service]')].every(frame => frame.src)"
        )
        assert page.locator('.server-retry[data-service="Alpha"]').is_visible()
        assert page.locator('.server-retry[data-service="Executive"]').is_visible()

        page.evaluate(
            """() => {
                const originalFetch = window.fetch;
                window.fetch = (input, init) => {
                    const url = typeof input === 'string' ? input : input.url;
                    if (url === '/api/restart-all') {
                        window.restartFrameSources = [...document.querySelectorAll('iframe[data-service]')]
                            .map(frame => frame.getAttribute('src'));
                    }
                    return originalFetch(input, init);
                };
            }"""
        )
        frame_requests.clear()
        state["generation"] = "generation-2"
        for service_state in state["services"].values():
            service_state.update(readiness="starting", launch_generation="generation-2")

        page.click("#launch-btn")
        page.wait_for_function("() => Array.isArray(window.restartFrameSources)")

        assert page.evaluate("window.restartFrameSources") == [None, None]
        assert page.locator('.dash-pane[data-frame-state="restarting"]').count() == 2
        page.evaluate("pollServers()")
        assert frame_requests == []
        assert page.locator('.server-retry[data-service="Alpha"]').is_visible()
        assert page.locator('.server-retry[data-service="Executive"]').is_visible()

        state["services"]["Alpha"]["readiness"] = "ready"
        state["services"]["Executive"].update(readiness="failed", error="status 503")
        page.evaluate("pollServers()")
        page.wait_for_function("() => document.querySelector('iframe[data-service=\"Alpha\"]').src.includes('generation-2')")

        alpha = page.locator('iframe[data-service="Alpha"]')
        executive = page.locator('iframe[data-service="Executive"]')
        assert alpha.get_attribute("src") == "http://localhost:5101/base?view=main&generation=generation-2"
        assert executive.get_attribute("src") is None
        assert page.locator('.server-retry[data-service="Alpha"]').is_visible()
        assert page.locator('.server-retry[data-service="Executive"]').is_visible()
        state["services"]["Alpha"].update(readiness="queued", error=None)
        page.evaluate("pollServers()")
        assert page.locator('.server-retry[data-service="Alpha"]').is_visible()
        assert page.locator('.server-retry[data-service="Executive"]').is_visible()
        failed_interval_requests = list(frame_requests)
        page.evaluate("pollServers()")
        assert frame_requests == failed_interval_requests

        state["services"]["Executive"].update(readiness="ready", error=None)
        page.evaluate("retryService('Executive')")
        page.wait_for_function("() => document.querySelector('iframe[data-service=\"Executive\"]').src.endsWith(':8200/')")

        assert executive.get_attribute("src") == "http://127.0.0.1:8200/"
        assert failed_requests == []
        assert console_errors == []
        browser.close()


def test_supervisor_serves_no_store_shell_without_duplicate_controls_and_with_cache_busting(tmp_path: Path) -> None:
    portal_path = tmp_path / "portal.html"
    portal_path.write_text(
        '<html><body><aside id="server-status-block"></aside>'
        '<iframe src="http://localhost:5101/"></iframe></body></html>',
        encoding="utf-8",
    )
    supervisor = PortalSupervisor(
        {"servers": [_service("Alpha", 5101)]},
        log_root=tmp_path / "logs",
        reclaim_port=lambda _port: None,
        launch_process=lambda *_args: SimpleNamespace(pid=4600),
        check_readiness=lambda *_args: (True, None),
        now=lambda: 1000.0,
    )
    supervisor.current_generation = "generation-1"
    supervisor.state["Alpha"] = {
        "readiness": "failed",
        "attempt": 2,
        "error": "status 503",
    }
    server = supervisor_module.create_http_server(
        ("127.0.0.1", 0), supervisor, portal_path, lambda _url: None
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        with urlopen(f"{base_url}/portal.html?generation=generation-1") as response:
            body = response.read().decode("utf-8")
            assert response.headers["Cache-Control"] == "no-store"
        assert 'id="server-status-block"' in body
        assert 'id="supervisor-controls"' not in body
        assert "generation-1" in body
        with urlopen(f"{base_url}/api/state") as response:
            payload = json.load(response)
            assert response.headers["Cache-Control"] == "no-store"
        assert payload["generation"] == "generation-1"
        assert payload["services"]["Alpha"]["error"] == "status 503"
        assert payload["csrf_token"] == supervisor.csrf_token
        assert supervisor.csrf_token in body
        assert "X-Supervisor-CSRF" in body
        request = Request(
            f"{base_url}/api/restart-all",
            method="POST",
            headers={
                "Origin": base_url,
                "X-Supervisor-CSRF": supervisor.csrf_token,
            },
        )
        with urlopen(request) as response:
            restarted = json.load(response)
        assert restarted["generation"] != "generation-1"
        assert supervisor.current_generation == restarted["generation"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_mutation_endpoints_reject_forged_host_hostile_origin_and_invalid_csrf(
    tmp_path: Path,
) -> None:
    portal_path = tmp_path / "portal.html"
    portal_path.write_text("<html><body></body></html>", encoding="utf-8")
    supervisor = PortalSupervisor(
        {"servers": []},
        log_root=tmp_path / "logs",
        reclaim_port=lambda _port: None,
        launch_process=lambda *_args: SimpleNamespace(pid=4700),
        check_readiness=lambda *_args: (True, None),
        now=lambda: 1000.0,
    )
    server = supervisor_module.create_http_server(
        ("127.0.0.1", 0), supervisor, portal_path, lambda _url: None
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_port
        origin = f"http://127.0.0.1:{port}"
        token = supervisor.csrf_token
        cases = [
            ({"Host": "attacker.example", "Origin": origin, "X-Supervisor-CSRF": token}, 403),
            ({"Origin": "https://attacker.example", "X-Supervisor-CSRF": token}, 403),
            ({"Origin": origin}, 403),
            ({"Origin": origin, "X-Supervisor-CSRF": "wrong-token"}, 403),
        ]
        for headers, expected_status in cases:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            connection.request("POST", "/api/restart-all", headers=headers)
            response = connection.getresponse()
            assert response.status == expected_status
            response.read()
            connection.close()

        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        connection.request(
            "POST",
            "/api/restart-all",
            headers={"Origin": origin, "X-Supervisor-CSRF": token},
        )
        response = connection.getresponse()
        assert response.status == 202
        response.read()
        assert response.headers["X-Supervisor-CSRF"] == supervisor.csrf_token
        connection.close()
        assert supervisor.csrf_token != token

        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        connection.request(
            "POST",
            "/api/focus",
            headers={"Origin": origin, "X-Supervisor-CSRF": token},
        )
        response = connection.getresponse()
        assert response.status == 403
        response.read()
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_restart_all_and_retry_contention_returns_conflict_without_stale_state(
    tmp_path: Path,
) -> None:
    portal_path = tmp_path / "portal.html"
    portal_path.write_text("<html><body></body></html>", encoding="utf-8")
    readiness_entered = threading.Event()
    release_readiness = threading.Event()
    reclaimed: list[int] = []
    launched: list[int] = []

    def check_readiness(*_args: object) -> tuple[bool, str | None]:
        readiness_entered.set()
        assert release_readiness.wait(timeout=2)
        return True, None

    supervisor = PortalSupervisor(
        {"servers": [_service("Alpha", 5101)]},
        log_root=tmp_path / "logs",
        reclaim_port=reclaimed.append,
        launch_process=lambda *_args: launched.append(4800) or SimpleNamespace(pid=4800),
        check_readiness=check_readiness,
        now=lambda: 1000.0,
    )
    server = supervisor_module.create_http_server(
        ("127.0.0.1", 0), supervisor, portal_path, lambda _url: None
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_port
        origin = f"http://127.0.0.1:{port}"
        headers = {"Origin": origin, "X-Supervisor-CSRF": supervisor.csrf_token}
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        connection.request("POST", "/api/restart-all", headers=headers)
        restart_response = connection.getresponse()
        headers["X-Supervisor-CSRF"] = restart_response.headers["X-Supervisor-CSRF"]
        restart_payload = json.loads(restart_response.read())
        connection.close()
        assert restart_response.status == 202
        assert readiness_entered.wait(timeout=2)

        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        connection.request("POST", "/api/services/Alpha/retry", headers=headers)
        retry_response = connection.getresponse()
        retry_payload = json.loads(retry_response.read())
        connection.close()
        assert retry_response.status == 409
        assert retry_payload == {"error": "operation in progress"}

        release_readiness.set()
        deadline = time.monotonic() + 2
        while supervisor.operation_active and time.monotonic() < deadline:
            time.sleep(0.01)

        state = supervisor.snapshot()
        assert supervisor.operation_active is False
        assert state["generation"] == restart_payload["generation"]
        assert state["services"]["Alpha"]["launch_generation"] == restart_payload["generation"]
        assert state["services"]["Alpha"]["readiness"] == "ready"
        assert reclaimed == [5101]
        assert launched == [4800]
        assert len(supervisor.generation_history) == 1
    finally:
        release_readiness.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_reclaim_port_force_terminates_every_listener_pid() -> None:
    commands: list[list[str]] = []
    kwargs_list: list[dict[str, object]] = []
    netstat_calls = 0

    def run(command: list[str], **kwargs: object) -> SimpleNamespace:
        nonlocal netstat_calls
        commands.append(command)
        kwargs_list.append(kwargs)
        if command[0] == "netstat":
            netstat_calls += 1
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    (
                        "  TCP    127.0.0.1:5101    0.0.0.0:0    LISTENING    1234\n"
                        "  TCP    [::]:5101         [::]:0       LISTENING    5678\n"
                    )
                    if netstat_calls == 1
                    else ""
                ),
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    killed = supervisor_module.reclaim_port(5101, run=run)

    assert killed == [1234, 5678]
    assert ["taskkill", "/PID", "1234", "/F", "/T"] in commands
    assert ["taskkill", "/PID", "5678", "/F", "/T"] in commands
    assert len(kwargs_list) == 4
    assert all(
        kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
        and kwargs["capture_output"] is True
        and kwargs["text"] is True
        and kwargs["encoding"] == "utf-8"
        and kwargs["errors"] == "replace"
        and kwargs["check"] is False
        for kwargs in kwargs_list
    )


def test_reclaim_port_reports_taskkill_failure() -> None:
    def run(command: list[str], **_kwargs: object) -> SimpleNamespace:
        if command[0] == "netstat":
            return SimpleNamespace(
                returncode=0,
                stdout="  TCP    127.0.0.1:5101    0.0.0.0:0    LISTENING    1234\n",
                stderr="",
            )
        return SimpleNamespace(returncode=5, stdout="", stderr="Access denied")

    with pytest.raises(
        RuntimeError,
        match=r"port 5101 reclaim failed: taskkill PID 1234: Access denied",
    ):
        supervisor_module.reclaim_port(5101, run=run)


def test_reclaim_port_reports_listener_that_remains_after_taskkill() -> None:
    def run(command: list[str], **_kwargs: object) -> SimpleNamespace:
        if command[0] == "netstat":
            return SimpleNamespace(
                returncode=0,
                stdout="  TCP    127.0.0.1:5101    0.0.0.0:0    LISTENING    1234\n",
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with pytest.raises(
        RuntimeError,
        match=r"port 5101 reclaim failed: listener remains \(PID 1234\)",
    ):
        supervisor_module.reclaim_port(5101, run=run)


def test_failed_reclaim_does_not_launch_or_adopt_stale_listener(tmp_path: Path) -> None:
    launched: list[str] = []
    readiness_checks: list[str] = []

    def run(command: list[str], **_kwargs: object) -> SimpleNamespace:
        if command[0] == "netstat":
            return SimpleNamespace(
                returncode=0,
                stdout="  TCP    127.0.0.1:5101    0.0.0.0:0    LISTENING    1234\n",
                stderr="",
            )
        return SimpleNamespace(returncode=5, stdout="", stderr="Access denied")

    supervisor = PortalSupervisor(
        {"servers": [_service("Alpha", 5101)]},
        log_root=tmp_path,
        reclaim_port=lambda port: supervisor_module.reclaim_port(port, run=run),
        launch_process=lambda command, *_args: launched.append(command),
        check_readiness=lambda url, *_args: readiness_checks.append(url) or (True, None),
        now=lambda: 1000.0,
    )

    generation = supervisor.restart_all()

    error = "port 5101 reclaim failed: taskkill PID 1234: Access denied"
    assert launched == []
    assert readiness_checks == []
    assert supervisor.state["Alpha"] == {
        "pid": None,
        "command": "server-5101.exe --serve",
        "working_directory": r"C:\services\5101",
        "started_at": None,
        "launch_generation": generation,
        "readiness": "failed",
        "attempt": 1,
        "error": error,
    }
    assert len(error) <= 160


def test_portal_started_workout_is_restartable_after_supervisor_recreation(
    tmp_path: Path,
) -> None:
    service = _service("Workout", 18770)
    service["require_managed_owner"] = True
    process_ids = iter([5770, 5771])
    listener_active = True
    terminated: list[int] = []
    executable_path = r"C:\services\18770\server-18770.exe"

    def capture_owner(
        process: object,
        service_name: str,
        port: int,
        command: str,
        working_directory: str,
        _inspector: object,
    ) -> dict[str, object]:
        process_id = int(getattr(process, "pid"))
        return {
            "schema_version": 1,
            "service_name": service_name,
            "port": port,
            "pid": process_id,
            "start_time": process_id * 100,
            "command": command,
            "working_directory": working_directory,
            "executable_path": executable_path,
        }

    def inspect_process(process_id: int) -> SimpleNamespace:
        def terminate() -> None:
            nonlocal listener_active
            terminated.append(process_id)
            listener_active = False

        return SimpleNamespace(
            pid=process_id,
            start_time=process_id * 100,
            executable_path=executable_path,
            command_line=f'"{executable_path}" --serve',
            terminate=terminate,
            wait=lambda timeout: None,
            close=lambda: None,
        )

    def launch(*_args: object, **_kwargs: object) -> SimpleNamespace:
        process_id = next(process_ids)

        def terminate() -> None:
            nonlocal listener_active
            terminated.append(process_id)
            listener_active = False

        return SimpleNamespace(
            pid=process_id,
            poll=lambda: None,
            terminate=terminate,
            wait=lambda **_kwargs: None,
        )

    first_supervisor = PortalSupervisor(
        {"servers": [service]},
        log_root=tmp_path,
        reclaim_port=lambda _port, **_kwargs: None,
        launch_process=launch,
        check_readiness=lambda *_args: (True, None),
        now=lambda: 1000.0,
        managed_owner_capture=capture_owner,
    )
    first_supervisor.restart_all()

    def run(command: list[str], **_kwargs: object) -> SimpleNamespace:
        assert command == ["netstat", "-ano", "-p", "tcp"]
        listener = (
            "  TCP    127.0.0.1:18770    0.0.0.0:0    LISTENING    5770\n"
            if listener_active
            else ""
        )
        return SimpleNamespace(returncode=0, stdout=listener, stderr="")

    second_supervisor = PortalSupervisor(
        {"servers": [service]},
        log_root=tmp_path,
        reclaim_port=lambda port, **options: supervisor_module.reclaim_port(
            port,
            run=run,
            **options,
        ),
        launch_process=launch,
        check_readiness=lambda *_args: (True, None),
        now=lambda: 1001.0,
        managed_owner_capture=capture_owner,
        managed_process_inspector=inspect_process,
    )

    second_supervisor.restart_all()

    assert terminated == [5770]
    assert second_supervisor.state["Workout"]["pid"] == 5771
    assert second_supervisor.state["Workout"]["readiness"] == "ready"
    assert second_supervisor.state["Workout"]["error"] is None


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="managed process handle verification requires Windows",
)
def test_real_portal_started_workout_process_is_verified_and_restarted(
    tmp_path: Path,
) -> None:
    with socket.socket() as probe_socket:
        probe_socket.bind(("127.0.0.1", 0))
        port = int(probe_socket.getsockname()[1])
    server_directory = tmp_path / "∞Life"
    server_directory.mkdir()
    server_script = server_directory / "workout_server.py"
    server_script.write_text(
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "import sys\n"
        "class Handler(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200)\n"
        "        self.end_headers()\n"
        "        self.wfile.write(b'ready')\n"
        "    def log_message(self, *_args):\n"
        "        return\n"
        "HTTPServer(('127.0.0.1', int(sys.argv[1])), Handler).serve_forever()\n",
        encoding="utf-8",
    )
    service_python = Path(sys.base_prefix) / "python.exe"
    service = {
        "name": "Workout",
        "port": port,
        "cmd": f'"{service_python}" "{server_script}" {port}',
        "working_directory": str(server_directory),
        "readiness_url": f"http://127.0.0.1:{port}/health",
        "accepted_statuses": [200],
        "enabled": True,
        "require_managed_owner": True,
    }
    processes: list[subprocess.Popen[bytes]] = []

    def launch(command: str, working_directory: str, stdout_path: Path, stderr_path: Path, **options: object) -> object:
        process = supervisor_module.launch_process(
            command,
            working_directory,
            stdout_path,
            stderr_path,
            **options,
        )
        processes.append(process)
        return process

    first_supervisor = PortalSupervisor(
        {"servers": [service]},
        log_root=tmp_path / "logs",
        reclaim_port=supervisor_module.reclaim_port,
        launch_process=launch,
        check_readiness=supervisor_module.check_http_readiness,
        now=time.time,
    )

    try:
        first_supervisor.restart_all()
        assert first_supervisor.state["Workout"]["readiness"] == "ready", str(
            first_supervisor.state["Workout"]
        )
        first_owner = json.loads(
            (tmp_path / "logs" / "managed-owners" / f"{port}.json").read_text(
                encoding="utf-8"
            )
        )
        assert first_owner["pid"] == processes[0].pid
        assert first_owner["start_time"] > 0

        second_supervisor = PortalSupervisor(
            {"servers": [service]},
            log_root=tmp_path / "logs",
            reclaim_port=supervisor_module.reclaim_port,
            launch_process=launch,
            check_readiness=supervisor_module.check_http_readiness,
            now=time.time,
        )
        second_supervisor.restart_all()

        assert processes[0].poll() is not None
        assert processes[1].poll() is None
        assert second_supervisor.state["Workout"]["pid"] == processes[1].pid
        assert second_supervisor.state["Workout"]["readiness"] == "ready"
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)


def test_missing_owner_metadata_leaves_listener_untouched_and_persists_diagnostic(
    tmp_path: Path,
) -> None:
    service = _managed_workout_service()
    commands: list[list[str]] = []
    inspected: list[int] = []
    launched: list[int] = []

    def run(command: list[str], **_kwargs: object) -> SimpleNamespace:
        commands.append(command)
        return SimpleNamespace(
            returncode=0,
            stdout="  TCP    127.0.0.1:18770    0.0.0.0:0    LISTENING    9999\n",
            stderr="",
        )

    def inspect_process(pid: int) -> None:
        inspected.append(pid)
        return None

    supervisor = PortalSupervisor(
        {"servers": [service]},
        log_root=tmp_path,
        reclaim_port=lambda port, **options: supervisor_module.reclaim_port(
            port,
            run=run,
            **options,
        ),
        launch_process=lambda *_args, **_kwargs: launched.append(1),
        check_readiness=lambda *_args: (True, None),
        now=lambda: 1000.0,
        managed_process_inspector=inspect_process,
    )

    supervisor.restart_all()

    error = str(supervisor.state["Workout"]["error"])
    assert "missing owner metadata" in error
    assert "listener left untouched" in error
    assert commands == [["netstat", "-ano", "-p", "tcp"]]
    assert inspected == []
    assert launched == []


def test_unverified_listener_does_not_match_or_delete_a_live_owner_record(
    tmp_path: Path,
) -> None:
    service = _managed_workout_service()
    owner_record = _managed_owner_record(service)
    owner_path = tmp_path / "managed-owners" / "18770.json"
    owner_path.parent.mkdir()
    owner_path.write_text(json.dumps(owner_record), encoding="utf-8")
    terminated: list[int] = []
    launched: list[int] = []

    def run(_command: list[str], **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            returncode=0,
            stdout="  TCP    127.0.0.1:18770    0.0.0.0:0    LISTENING    9999\n",
            stderr="",
        )

    supervisor = PortalSupervisor(
        {"servers": [service]},
        log_root=tmp_path,
        reclaim_port=lambda port, **options: supervisor_module.reclaim_port(
            port,
            run=run,
            **options,
        ),
        launch_process=lambda *_args, **_kwargs: launched.append(1),
        check_readiness=lambda *_args: (True, None),
        now=lambda: 1000.0,
        managed_process_inspector=lambda _pid: SimpleNamespace(
            terminate=lambda: terminated.append(5770),
        ),
    )

    supervisor.restart_all()

    error = str(supervisor.state["Workout"]["error"])
    assert "listener PID does not match the recorded owner" in error
    assert owner_path.read_text(encoding="utf-8") == json.dumps(owner_record)
    assert terminated == []
    assert launched == []


def test_stale_owner_metadata_does_not_authorize_a_reused_pid(
    tmp_path: Path,
) -> None:
    service = _managed_workout_service()
    owner_record = _managed_owner_record(service)
    owner_path = tmp_path / "managed-owners" / "18770.json"
    owner_path.parent.mkdir()
    owner_path.write_text(json.dumps(owner_record), encoding="utf-8")
    terminated: list[int] = []
    launched: list[int] = []
    executable_path = str(owner_record["executable_path"])

    def run(_command: list[str], **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            returncode=0,
            stdout="  TCP    127.0.0.1:18770    0.0.0.0:0    LISTENING    5770\n",
            stderr="",
        )

    def inspect_process(pid: int) -> SimpleNamespace:
        return SimpleNamespace(
            pid=pid,
            start_time=577001,
            executable_path=executable_path,
            command_line=f'"{executable_path}" --serve',
            terminate=lambda: terminated.append(pid),
            wait=lambda _timeout: None,
            close=lambda: None,
        )

    supervisor = PortalSupervisor(
        {"servers": [service]},
        log_root=tmp_path,
        reclaim_port=lambda port, **options: supervisor_module.reclaim_port(
            port,
            run=run,
            **options,
        ),
        launch_process=lambda *_args, **_kwargs: launched.append(1),
        check_readiness=lambda *_args: (True, None),
        now=lambda: 1000.0,
        managed_process_inspector=inspect_process,
    )

    supervisor.restart_all()

    error = str(supervisor.state["Workout"]["error"])
    assert "PID reuse detected" in error
    assert "listener left untouched" in error
    assert not owner_path.exists()
    assert terminated == []
    assert launched == []


def test_managed_owner_with_wrong_live_command_is_not_terminated(
    tmp_path: Path,
) -> None:
    service = _managed_workout_service()
    owner_record = _managed_owner_record(service)
    owner_path = tmp_path / "managed-owners" / "18770.json"
    owner_path.parent.mkdir()
    owner_path.write_text(json.dumps(owner_record), encoding="utf-8")
    terminated: list[int] = []
    executable_path = str(owner_record["executable_path"])

    def run(_command: list[str], **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            returncode=0,
            stdout="  TCP    127.0.0.1:18770    0.0.0.0:0    LISTENING    5770\n",
            stderr="",
        )

    supervisor = PortalSupervisor(
        {"servers": [service]},
        log_root=tmp_path,
        reclaim_port=lambda port, **options: supervisor_module.reclaim_port(
            port,
            run=run,
            **options,
        ),
        launch_process=lambda *_args, **_kwargs: pytest.fail("unverified owner was launched over"),
        check_readiness=lambda *_args: (True, None),
        now=lambda: 1000.0,
        managed_process_inspector=lambda pid: SimpleNamespace(
            pid=pid,
            start_time=577000,
            executable_path=executable_path,
            command_line=f'"{executable_path}" --unexpected',
            terminate=lambda: terminated.append(pid),
            wait=lambda _timeout: None,
            close=lambda: None,
        ),
    )

    supervisor.restart_all()

    assert "live process does not match configured command" in str(
        supervisor.state["Workout"]["error"]
    )
    assert owner_path.exists()
    assert terminated == []


def test_http_readiness_waits_for_a_configured_accepted_status() -> None:
    statuses = iter([503, 204])
    seen_timeouts: list[float] = []

    class Response:
        def __init__(self, status: int) -> None:
            self.status = status

        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def opener(_url: str, *, timeout: float) -> Response:
        seen_timeouts.append(timeout)
        return Response(next(statuses))

    ready, error = supervisor_module.check_http_readiness(
        "http://127.0.0.1:5101/health",
        (200, 204),
        30,
        opener=opener,
        monotonic=iter([0.0, 0.0, 0.1, 0.1]).__next__,
        wait=lambda _seconds: None,
    )

    assert ready is True
    assert error is None
    assert len(seen_timeouts) == 2
    assert all(0 < timeout <= 2 for timeout in seen_timeouts)


def test_http_readiness_accepts_configured_http_error_status() -> None:
    def opener(url: str, **_kwargs: object) -> object:
        raise HTTPError(url, 401, "Unauthorized", {}, None)

    ready, error = supervisor_module.check_http_readiness(
        "http://127.0.0.1:8766/",
        (200, 401),
        30,
        opener=opener,
        monotonic=iter([0.0, 0.0, 0.0, 31.0]).__next__,
        wait=lambda _seconds: None,
    )

    assert ready is True
    assert error is None


def test_service_start_time_is_recorded_before_readiness_wait(tmp_path: Path) -> None:
    events: list[str] = []
    supervisor = PortalSupervisor(
        {"servers": [_service("Alpha", 5101)]},
        log_root=tmp_path,
        reclaim_port=lambda _port: None,
        launch_process=lambda *_args: SimpleNamespace(pid=4650),
        check_readiness=lambda *_args: events.append("readiness") or (True, None),
        now=lambda: events.append("started_at") or 1000.0,
    )

    supervisor.restart_all()

    assert events == ["started_at", "readiness"]


def test_launch_process_parses_windows_command_without_windows_ctypes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    def popen(command: list[str], **_kwargs: object) -> SimpleNamespace:
        captured["command"] = command
        return SimpleNamespace(pid=4699)

    monkeypatch.delattr(supervisor_module.ctypes, "windll", raising=False)

    supervisor_module.launch_process(
        'C:\\G\\python.exe "f:\\ΣCapital\\src\\trade gate.py" --serve',
        r"f:\ΣCapital",
        tmp_path / "5101.stdout.log",
        tmp_path / "5101.stderr.log",
        popen=popen,
    )

    assert captured["command"] == [
        r"C:\G\python.exe",
        r"f:\ΣCapital\src\trade gate.py",
        "--serve",
    ]


def test_launch_process_preserves_sigma_path_in_structured_argv(tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def popen(command: list[str], **kwargs: object) -> SimpleNamespace:
        captured["command"] = command
        captured.update(kwargs)
        return SimpleNamespace(pid=4700)

    stdout_path = tmp_path / "5101.stdout.log"
    stderr_path = tmp_path / "5101.stderr.log"
    process = supervisor_module.launch_process(
        'C:\\G\\python.exe "f:\\ΣCapital\\src\\trade_gate.py" --serve',
        r"f:\ΣCapital",
        stdout_path,
        stderr_path,
        popen=popen,
    )

    assert process.pid == 4700
    assert captured["command"] == [
        r"C:\G\python.exe",
        r"f:\ΣCapital\src\trade_gate.py",
        "--serve",
    ]
    assert captured["cwd"] == r"f:\ΣCapital"
    assert captured["shell"] is False
    assert Path(captured["stdout"].name) == stdout_path
    assert Path(captured["stderr"].name) == stderr_path


def test_launch_process_preserves_powershell_wrapper_arguments(tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def popen(command: list[str], **kwargs: object) -> SimpleNamespace:
        captured["command"] = command
        captured.update(kwargs)
        return SimpleNamespace(pid=4701)

    supervisor_module.launch_process(
        "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass "
        r"-File f:\⊕Workspace\tools\start_trade_gate.ps1",
        r"f:\ΣCapital",
        tmp_path / "7475.stdout.log",
        tmp_path / "7475.stderr.log",
        popen=popen,
    )

    assert captured["command"] == [
        "powershell.exe",
        "-NoProfile",
        "-WindowStyle",
        "Hidden",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        r"f:\⊕Workspace\tools\start_trade_gate.ps1",
        "-ProjectRoot",
        r"f:\ΣCapital",
    ]
    assert captured["cwd"] == r"f:\ΣCapital"
    assert captured["shell"] is False


def test_generate_portal_shell_overwrites_stale_file_from_current_manifest(
    tmp_path: Path,
) -> None:
    portal_path = tmp_path / "portal.html"
    portal_path.write_text("stale portal", encoding="utf-8")
    manifest = {"dashboards": [{"id": "current"}]}

    with (
        patch("dashboard_portal.build_manifest", return_value=manifest) as build_manifest,
        patch(
            "dashboard_portal.render_portal",
            return_value="<html>current portal</html>",
        ) as render_portal,
    ):
        supervisor_module._generate_portal_shell(portal_path)

    build_manifest.assert_called_once_with()
    render_portal.assert_called_once_with(manifest)
    assert portal_path.read_text(encoding="utf-8") == "<html>current portal</html>"


def test_resident_binds_and_opens_before_hanging_optional_regeneration() -> None:
    events: list[str] = []
    optional_started = threading.Event()
    release_optional = threading.Event()
    background_threads: list[threading.Thread] = []

    class Server:
        server_port = 8790

        def serve_forever(self) -> None:
            events.append("serve")

    def regenerate_optional() -> None:
        optional_started.set()
        assert release_optional.wait(timeout=2)
        events.append("optional-finished")

    def start_background(target: object) -> threading.Thread:
        thread = threading.Thread(target=target, daemon=True)
        background_threads.append(thread)
        thread.start()
        return thread

    supervisor = SimpleNamespace(
        new_generation=lambda: events.append("generation") or "generation-1",
        restart_all=lambda generation=None: events.append(f"restart:{generation}"),
        monitor_services=lambda: None,
    )

    try:
        supervisor_module.run_resident(
            supervisor,
            generate_portal=lambda: events.append("generate"),
            regenerate_optional=regenerate_optional,
            server_factory=lambda: events.append("bind:8790") or Server(),
            browser_open=lambda url: events.append(f"browser:{url}"),
            start_background=start_background,
            open_browser=True,
        )

        assert optional_started.wait(timeout=1)
        assert "optional-finished" not in events
        assert events.index("generate") < events.index("bind:8790")
        assert events.index("bind:8790") < events.index(
            "browser:http://127.0.0.1:8790/portal.html?generation=generation-1"
        )
        assert events[-1] == "serve"
    finally:
        release_optional.set()
        for thread in background_threads:
            thread.join(timeout=2)


@pytest.mark.parametrize(
    ("failure", "expected_diagnostic"),
    [
        (subprocess.TimeoutExpired(["generator"], timeout=120), "timed out"),
        (FileNotFoundError("missing biomarker generator"), "missing biomarker generator"),
    ],
)
def test_optional_regeneration_is_bounded_and_reports_failures(
    tmp_path: Path,
    failure: Exception,
    expected_diagnostic: str,
) -> None:
    calls: list[tuple[list[str], int]] = []

    def run(command: list[str], **kwargs: object) -> object:
        calls.append((command, int(kwargs["timeout"])))
        raise failure

    log_path = tmp_path / "optional-regeneration.log"
    supervisor_module._regenerate_optional_dashboards(
        run=run,
        timeout_seconds=120,
        log_path=log_path,
    )

    assert calls == [
        (
            [
                sys.executable,
                str(WORKSPACE_ROOT / "tools" / "dashboard_portal.py"),
                "--regen",
                "--no-open",
            ],
            120,
        )
    ]
    assert expected_diagnostic in log_path.read_text(encoding="utf-8").casefold()


def test_optional_regeneration_hides_windows_console_without_changing_run_contract(
    tmp_path: Path,
) -> None:
    calls: list[dict[str, object]] = []

    def run(command: list[str], **kwargs: object) -> SimpleNamespace:
        calls.append(kwargs)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    supervisor_module._regenerate_optional_dashboards(
        run=run,
        timeout_seconds=120,
        log_path=tmp_path / "optional-regeneration.log",
    )

    assert calls == [
        {
            "cwd": str(WORKSPACE_ROOT),
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 120,
            "check": False,
            "shell": False,
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
        }
    ]


def test_supervisor_uses_reserved_port_8790_everywhere() -> None:
    supervisor_text = SUPERVISOR_SCRIPT.read_text(encoding="utf-8")
    protocol_text = REGISTER_PROTOCOL.read_text(encoding="utf-8")

    assert supervisor_module.SUPERVISOR_PORT == 8790
    assert "8080" not in supervisor_text
    assert "127.0.0.1:8790/api/state" in protocol_text
    assert "127.0.0.1:8080" not in protocol_text


def test_living_html_regeneration_does_not_wait_for_serve_mode() -> None:
    manifest = {
        "dashboards": [
            {
                "id": "band-mgmt",
                "title": "Band Management",
                "type": "living_html",
                "cli": "C:\\G\\python.exe src/band_mgmt/generate_band_mgmt_panel.py --serve",
                "project": "Music",
                "project_root": r"F:\Music",
            }
        ]
    }
    commands: list[list[str]] = []

    def run(command: list[str], **_kwargs: object) -> SimpleNamespace:
        commands.append(command)
        if "--serve" in command:
            raise subprocess.TimeoutExpired(command, timeout=120)
        return SimpleNamespace(returncode=0, stdout="generated", stderr="")

    with patch("dashboard_portal.subprocess.run", side_effect=run):
        results = dashboard_portal.regenerate_dashboards(manifest)

    assert commands == [[r"C:\G\python.exe", "src/band_mgmt/generate_band_mgmt_panel.py"]]
    assert results[0]["regen_status"] == "ok"


def test_canonical_config_declares_launch_and_http_readiness_for_every_service() -> None:
    config = load_config(PORTAL_CONFIG)

    for service in config["servers"]:
        if service["enabled"]:
            assert service["working_directory"]
            assert service["readiness_url"].startswith("http://")
            assert service["accepted_statuses"]


@pytest.mark.parametrize("path", [LAUNCH_PORTAL, OPEN_PORTAL])
def test_powershell_launchers_are_thin_supervisor_shims(path: Path) -> None:
    text = path.read_text(encoding="utf-8")

    assert "portal_supervisor.py" in text
    assert "portal_servers.json" not in text
    assert "Get-NetTCPConnection" not in text
    assert "Stop-Process" not in text
    assert "start_music_dashboard" not in text


def test_protocol_registration_stages_only_thin_supervisor_shims() -> None:
    text = REGISTER_PROTOCOL.read_text(encoding="utf-8")

    assert "portal_supervisor.py" in text
    assert "portal_protocol_launch.vbs" in text
    assert '"open_portal.vbs"' in text
    assert '"open_portal.ps1"' in text
    assert "Copy-Item" in text
    assert ".backup-" in text
    assert "portal_servers.json" not in text
    assert "Get-NetTCPConnection" not in text


def test_protocol_registration_stages_desktop_vbs_as_direct_supervisor_shim() -> None:
    text = REGISTER_PROTOCOL.read_text(encoding="utf-8")

    assert '$supervisorPath = Join-Path $PSScriptRoot "portal_supervisor.py"' in text
    assert 'WshShell.Run """C:\\G\\python.exe"" ""$supervisorPath""", 0, False' in text
    assert "WriteAllText($desktopVbs, $desktopVbsText, [System.Text.Encoding]::Unicode)" in text
    assert "restart_servers.ps1" not in text
    assert "launch_portal.ps1" not in text


def test_legacy_restart_script_is_a_thin_supervisor_shim() -> None:
    text = RESTART_SERVERS.read_text(encoding="utf-8")

    assert "portal_supervisor.py" in text
    assert "--restart-master" in text
    assert "Get-NetTCPConnection" not in text
    assert "Stop-Process" not in text


def test_supervisor_cli_exposes_resident_and_no_open_modes() -> None:
    result = subprocess.run(
        [sys.executable, str(SUPERVISOR_SCRIPT), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )

    assert result.returncode == 0
    assert "--serve" in result.stdout
    assert "--no-open" in result.stdout