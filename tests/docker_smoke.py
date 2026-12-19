"""Run inside the built container (see .github/workflows/tests.yml): checks that Chrome
runs on the virtual screen and can be read, and that the HEB window can be shown.
Uses a local page, not heb.com."""
import http.server
import socket
import threading
import urllib.request
from pathlib import Path

from mealagent import server
from mealagent.sources import heb_session, web_recipe

PAGE = b"""<script type="application/ld+json">{"@type": "Recipe", "name": "Test soup",
"recipeIngredient": ["1 leek"]}</script>"""


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(PAGE)


web = http.server.HTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=web.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{web.server_port}/"

# As after a rebuilt container: the profile still says another computer has it open.
heb_session.WEB_PROFILE.mkdir(parents=True, exist_ok=True)
(heb_session.WEB_PROFILE / "SingletonLock").symlink_to("old-container-123")
for attempt in (1, 2):
    recipe = web_recipe.find_recipe(heb_session.page_html(url))
    assert recipe and recipe["name"] == "Test soup", f"Chrome didn't load the page (attempt {attempt})"
print("ok: Chrome opens pages on the virtual screen")

with socket.create_connection(("127.0.0.1", server.VNC_PORT), timeout=5) as s:
    assert s.recv(12).startswith(b"RFB")
assert (server.NOVNC / "core" / "rfb.js").is_file()
print("ok: the virtual screen and its viewer are there")
assert Path.home() == Path("/data") and Path("/data/.mealagent/web-browser").is_dir()
urllib.request.urlopen("http://127.0.0.1:8765/api/version").read()
print("ok: the planner is serving")
