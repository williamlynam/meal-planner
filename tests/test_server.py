"""Running on a home server: the password, the HEB window in the page, export, Linux browsers."""
import socket
import threading

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from mealagent import db, server, web

HOST = "http://planner.lan:8765"
PASSWORD = "correct horse"


@pytest.fixture
def client(monkeypatch, tmp_path):
    real = db.connect
    monkeypatch.setattr(db, "connect", lambda *a, **k: real(tmp_path / "t.db"))
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    return TestClient(web.create_app(8765, PASSWORD, network=True), base_url=HOST)


def test_nothing_opens_without_the_password(client):
    page = client.get("/")
    assert 'type="password"' in page.text and "This week" not in page.text
    for path in ("/api/recipes", "/api/plans/latest", "/screen", "/api/heb"):
        r = client.get(path)
        assert r.status_code == 403 and r.json()["password"] is True
    assert client.post("/api/plans", json={"k": 2}).status_code == 403
    assert client.post("/api/signin", json={"password": "wrong"}).status_code == 403
    assert client.get("/api/recipes").status_code == 403
    client.cookies.set(server.COOKIE, "forged")
    assert client.get("/api/recipes").status_code == 403
    assert client.get("/api/version").status_code == 200        # the container's health check


def test_password_opens_it_and_other_sites_stay_out(client):
    r = client.post("/api/signin", json={"password": PASSWORD})
    assert r.status_code == 200 and "httponly" in r.headers["set-cookie"].lower()
    assert client.get("/api/recipes").json() == []
    assert 'type="password" id="pw"' not in client.get("/").text
    own = {"Origin": HOST}
    assert client.post("/api/staples", json={"item": "salt", "staple": True}, headers=own).status_code == 200
    assert client.post("/api/staples", json={"item": "salt"},
                       headers={"Origin": "https://evil.example"}).status_code == 403
    # a reverse proxy that renames the host but says what it was
    assert client.post("/api/staples", json={"item": "salt", "staple": True}, headers={
        "Origin": "https://meals.example", "X-Forwarded-Host": "meals.example"}).status_code == 200
    assert client.post("/api/open", json={"url": "https://x.com"}, headers=own).status_code == 400


def test_changing_the_password_signs_devices_out():
    assert server.signed_in(server.token("one password"), "one password")
    assert not server.signed_in(server.token("one password"), "another one")
    assert not server.signed_in(None, "one password")


@pytest.fixture
def screen(monkeypatch):
    """A stand-in for the VNC port: greets like one, then echoes."""
    sock = socket.create_server(("127.0.0.1", 0))

    def run():
        while True:
            try:
                conn, _ = sock.accept()
            except OSError:
                return
            conn.sendall(b"RFB 003.008\n")
            while data := conn.recv(1024):
                conn.sendall(data)

    threading.Thread(target=run, daemon=True).start()
    monkeypatch.setattr(server, "VNC_PORT", sock.getsockname()[1])
    yield
    sock.close()


def test_heb_window_shows_only_to_you_and_only_while_open(client, screen, monkeypatch):
    own = {"Origin": HOST}

    def refused(headers):
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("ws://planner.lan:8765/screen/ws", headers=headers) as ws:
                ws.receive_bytes()

    monkeypatch.setitem(web.WINDOW, "state", "waiting")
    refused(own)                                                # no password yet
    client.post("/api/signin", json={"password": PASSWORD})
    refused({"Origin": "https://evil.example"})
    refused({})
    with client.websocket_connect("ws://planner.lan:8765/screen/ws", headers=own) as ws:
        assert ws.receive_bytes() == b"RFB 003.008\n"
        ws.send_bytes(b"hello")
        assert ws.receive_bytes() == b"hello"
        web.WINDOW["state"] = "idle"                            # you pressed Done
        with pytest.raises(WebSocketDisconnect):
            ws.receive_bytes()
    refused(own)


@pytest.fixture
def open_client(client):                                       # reuses its test database
    return TestClient(web.create_app(8765, network=True), base_url=HOST)


def test_no_password_opens_straight_away_on_the_home_network(open_client, monkeypatch):
    c = open_client
    assert 'id="pw"' not in c.get("/").text and c.get("/api/recipes").json() == []
    for host in ("192.168.1.20:8765", "homelab:8765", "homelab.local", "[fd00::5]:8765", "localhost:8765"):
        assert c.get("/api/recipes", headers={"Host": host}).status_code == 200, host
        assert c.post("/api/staples", json={"item": "salt", "staple": True}, headers={
            "Host": host, "Origin": f"http://{host}"}).status_code == 200, host
    # a website that points its own name here, whatever else it claims
    for host in ("evil.example:8765", "192.168.1.20.evil.example", "lan.evil.example", ""):
        assert c.get("/api/recipes", headers={
            "Host": host, "X-Forwarded-Host": "homelab"}).status_code == 403, host
    # another website's page sending here by address
    assert c.post("/api/staples", json={"item": "salt"},
                  headers={"Origin": "https://evil.example"}).status_code == 403
    assert "frame-ancestors" in c.get("/").headers["content-security-policy"]
    monkeypatch.setenv("MEALAGENT_HOSTS", "meals.example.com, other.example")
    assert c.get("/api/recipes", headers={"Host": "meals.example.com"}).status_code == 200


def test_no_password_still_shows_the_heb_window(open_client, screen, monkeypatch):
    monkeypatch.setitem(web.WINDOW, "state", "waiting")
    url = "ws://planner.lan:8765/screen/ws"
    with open_client.websocket_connect(url, headers={"Origin": HOST}) as ws:
        assert ws.receive_bytes() == b"RFB 003.008\n"
        web.WINDOW["state"] = "idle"       # end it from the server: the test client can't hang up cleanly
        with pytest.raises(WebSocketDisconnect):
            ws.receive_bytes()
    web.WINDOW["state"] = "waiting"
    with pytest.raises(WebSocketDisconnect):
        with open_client.websocket_connect(url, headers={"Origin": "https://evil.example"}) as ws:
            ws.receive_bytes()


def test_serve_password_is_optional_but_not_short(monkeypatch):
    from typer.testing import CliRunner

    from mealagent.cli import app
    monkeypatch.setenv("MEALAGENT_PASSWORD", "short")
    r = CliRunner().invoke(app, ["serve"])
    assert r.exit_code == 1 and "too short" in r.output
    import uvicorn
    ran = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: ran.append(kw))
    monkeypatch.setenv("MEALAGENT_PASSWORD", "")
    r = CliRunner().invoke(app, ["serve"])
    assert r.exit_code == 0 and ran and "No password set" in r.output


def test_export_copies_your_data(monkeypatch, tmp_path):
    from pathlib import Path

    from typer.testing import CliRunner

    from mealagent.cli import app
    from mealagent.sources import heb_session
    home, real = tmp_path / "home", db.connect
    creds = home / ".config" / "nyt-cooking-mcp" / "credentials.json"
    creds.parent.mkdir(parents=True)
    creds.write_text("{}")
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(heb_session, "QUERIES_PATH", home / "none.json")
    monkeypatch.setattr(db, "connect", lambda *a, **k: real(tmp_path / "pc.db"))
    conn = db.connect()
    db.upsert_recipe(conn, {"id": "1", "title": "Tacos"}, saved=True)
    conn.commit()
    r = CliRunner().invoke(app, ["export", str(tmp_path / "out")])
    assert r.exit_code == 0, r.output
    copied = real(tmp_path / "out" / ".mealagent" / "mealagent.db")
    assert copied.execute("SELECT title FROM recipe").fetchone()[0] == "Tacos"
    assert (tmp_path / "out" / ".config" / "nyt-cooking-mcp" / "credentials.json").exists()
    assert CliRunner().invoke(app, ["export", str(tmp_path / "out")]).exit_code == 1   # never overwrites


def test_finds_only_this_profiles_browsers(monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    from mealagent.sources import heb_session as hs
    prof = Path("/data/heb")
    listing = f"""  10 chrome --window-position=-32000,-32000 --user-data-dir={prof} https://www.heb.com
  11 chrome --type=renderer --user-data-dir={prof} x
  12 chrome --user-data-dir={prof} https://www.heb.com/login
  13 chrome --user-data-dir={prof}2 x
"""
    monkeypatch.setattr(hs.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=listing))
    assert [p for p, _ in hs._running_on(prof)] == [10, 12]
    assert [p for p, _ in hs._running_on(prof, "-32000")] == [10]
