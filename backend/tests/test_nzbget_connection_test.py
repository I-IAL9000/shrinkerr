"""NZBGet → Settings → Shrinkerr → Test Connection (v0.9.163).

The extension's manifest put a Test Connection button in NZBGet's settings,
but the script never handled it: NZBGet runs the script with NZBCP_COMMAND
and no download, and it failed with "Not running as NZBGet post-processing
script". It now checks the Shrinkerr URL and API key, and the Sonarr /
Radarr that Shrinkerr's settings name, as the script itself reaches them.
The script downloaded from Shrinkerr is a single file, which NZBGet reads
from its header (no manifest.json), so the button is declared there too.
"""
import http.server
import importlib.util
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "nzbget-extension" / "Shrinkerr" / "Shrinkerr.py"
MANIFEST = REPO / "nzbget-extension" / "Shrinkerr" / "manifest.json"
KEY = "K-good-1234"


@pytest.fixture
def servers():
    """A stand-in Shrinkerr (key-only nzbget-config) and Sonarr on one port."""
    state = {"sonarr_up": True}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            port = self.server.server_address[1]
            if self.path == "/api/settings/nzbget-config":
                if self.headers.get("X-Api-Key") != KEY:
                    return self._send(401, {"detail": "Authentication required"})
                return self._send(200, {"sonarr_url": f"http://127.0.0.1:{port}/sonarr", "sonarr_api_key": "s",
                                        "check_sonarr_tags": True, "radarr_url": "", "radarr_api_key": "",
                                        "check_radarr_tags": True, "tags": ["convert"], "categories": []})
            if self.path == "/sonarr/api/v3/system/status" and state["sonarr_up"]:
                if self.headers.get("X-Api-Key") != "s":
                    return self._send(401, {"error": "Unauthorized"})
                return self._send(200, {"appName": "Sonarr", "version": "4.0.1.929"})
            self._send(404, {})

        def _send(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", state
    server.shutdown()


def press_test_connection(script, url, key):
    """Run the script the way NZBGet's button does: NZBCP_COMMAND, the
    extension's options, and no download (no NZBPP_* variables)."""
    env = {"PATH": os.environ.get("PATH", ""), "NZBCP_COMMAND": "ConnectionTest",
           "NZBPO_SHRINKERRURL": url, "NZBPO_SHRINKERRAPIKEY": key}
    r = subprocess.run([sys.executable, "-I", str(script)], env=env, capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout + r.stderr


def test_it_passes_with_the_right_url_and_key(servers):
    url, _ = servers
    code, out = press_test_connection(SCRIPT, url, KEY)
    assert code == 93, out
    assert "Shrinkerr: connected, API key accepted" in out
    assert "Sonarr: connected (version 4.0.1.929)" in out
    assert "Radarr: not set up in Shrinkerr" in out
    assert "Not running as NZBGet post-processing script" not in out
    assert KEY not in out  # only its last four characters


def test_it_says_when_shrinkerr_turns_the_key_away(servers):
    url, _ = servers
    code, out = press_test_connection(SCRIPT, url, "K-wrong-9999")
    assert code == 94, out
    assert "Shrinkerr turned the API key away (HTTP 401)" in out
    assert "(ends 9999)" in out


def test_it_says_when_shrinkerr_cant_be_reached():
    code, out = press_test_connection(SCRIPT, "http://127.0.0.1:9", KEY)
    assert code == 94, out
    assert "Can't reach Shrinkerr at http://127.0.0.1:9" in out


def test_it_says_when_sonarr_cant_be_reached(servers):
    url, state = servers
    state["sonarr_up"] = False
    code, out = press_test_connection(SCRIPT, url, KEY)
    assert code == 94, out
    assert "Shrinkerr: connected, API key accepted" in out
    assert f"Sonarr: can't reach {url}/sonarr from NZBGet" in out


def test_it_says_when_no_url_is_set():
    """The script from the repository, installed without setting a URL."""
    code, out = press_test_connection(SCRIPT, "", "")
    assert code == 94, out
    assert "No Shrinkerr URL" in out


def test_another_command_fails_clearly(servers):
    url, _ = servers
    env = {"PATH": os.environ.get("PATH", ""), "NZBCP_COMMAND": "Something", "NZBPO_SHRINKERRURL": url}
    r = subprocess.run([sys.executable, "-I", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 94 and "Unknown command: Something" in r.stdout


def _legacy_header(text):
    """The options and commands NZBGet reads from a script without a
    manifest.json (daemon/extension/ExtensionLoader.cpp, V1): the lines
    after '### OPTIONS' up to the next line with ' SCRIPT'; '#Name=value' is
    an option, '#Name@Label' (no '=') a command button."""
    lines = text.splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith("### OPTIONS"))
    options, commands = {}, {}
    for line in lines[start + 1:]:
        if " SCRIPT" in line:
            break
        if not line or line.startswith("# ") or not line.startswith("#"):
            continue
        if "@" in line and "=" not in line:
            name, label = line[1:].split("@", 1)
            commands[name] = label.strip()
        elif "=" in line:
            name, value = line[1:].split("=", 1)
            options[name] = value.strip()
    return options, commands


@pytest.mark.asyncio
async def test_the_downloaded_script_has_the_button_and_shrinkerrs_url_and_key(test_db, monkeypatch, tmp_path):
    """Download NZBGet Script gives one file; NZBGet shows its header's
    options (pre-filled with Shrinkerr's URL and key) and buttons."""
    import aiosqlite
    from starlette.requests import Request
    import backend.routes.settings as route
    monkeypatch.setattr(route, "DB_PATH", test_db, raising=False)
    async with aiosqlite.connect(test_db) as db:
        await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('api_key', 'c0ffee1234')")
        await db.commit()
    request = Request({"type": "http", "scheme": "http", "server": ("nas", 6680), "path": "/", "root_path": "",
                       "headers": [], "query_string": b""})
    text = (await route.download_nzbget_script(request)).body.decode()
    options, commands = _legacy_header(text)
    assert options == {"ShrinkerrUrl": "http://nas:6680", "ShrinkerrApiKey": "c0ffee1234"}
    assert commands == {"ConnectionTest": "Test Connection"}
    # The manifest (for a copy of the repository's folder) has the same button.
    manifest = json.loads(MANIFEST.read_text())
    assert [c["name"] for c in manifest["commands"]] == ["ConnectionTest"]

    # An empty URL set in NZBGet uses the one built in, as an empty key does.
    copy = tmp_path / "Shrinkerr.py"
    copy.write_text(text)
    monkeypatch.setenv("NZBPO_SHRINKERRURL", "")
    monkeypatch.setenv("NZBPO_SHRINKERRAPIKEY", "")
    spec = importlib.util.spec_from_file_location("downloaded_url_fallback", copy)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.SHRINKERR_URL == "http://nas:6680"
    assert mod.shrinkerr_headers() == {"X-Api-Key": "c0ffee1234"}


def test_the_placeholders_saved_in_nzbget_count_as_unset(monkeypatch):
    """The repository's script installed on its own: NZBGet saves its
    header's defaults — the placeholders — as the option values."""
    monkeypatch.setenv("NZBPO_SHRINKERRURL", "__SHRINKERR_URL__")
    monkeypatch.setenv("NZBPO_SHRINKERRAPIKEY", "__SHRINKERR_API_KEY__")
    spec = importlib.util.spec_from_file_location("repo_placeholders", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.SHRINKERR_URL == "" and mod.shrinkerr_headers() == {}
