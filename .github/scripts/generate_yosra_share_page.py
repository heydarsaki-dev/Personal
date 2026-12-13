#!/usr/bin/env python3
"""Regenerate the Yosra VPN share page from the currently published page.

The page's VMess URI is decoded and updated with the live tunnel values, then
re-encoded. V2RAY_PORT is the local v2ray origin; clients connect to the
public HTTPS/WebSocket port (V2RAY_CLIENT_PORT, default 443).
"""
import base64
import json
import os
import re
from pathlib import Path
from urllib.request import Request, urlopen

DOMAIN = os.environ.get("V2RAY_DOMAIN", "").strip()
UUID = os.environ.get("V2RAY_UUID", "").strip().lower()
WS_PATH = os.environ.get("V2RAY_WS_PATH", "/v2ray").strip()
LOCAL_PORT = os.environ.get("V2RAY_PORT", "8080").strip()
CLIENT_PORT = os.environ.get("V2RAY_CLIENT_PORT", "443").strip()
SOURCE_URL = os.environ.get("SOURCE_URL", "https://vpn.heydarsaki.bond/").strip()
DIST = Path(os.environ.get("DIST_DIR", "dist"))

if not DOMAIN or not UUID or not WS_PATH:
    raise SystemExit("V2RAY_DOMAIN, V2RAY_UUID, and V2RAY_WS_PATH must not be empty")

DIST.mkdir(parents=True, exist_ok=True)
request = Request(SOURCE_URL, headers={"User-Agent": "Mozilla/5.0 Yosra-page-generator/1.0"})
html = urlopen(request, timeout=30).read().decode("utf-8")
match = re.search(r'uri:\s*"(vmess://[^"]+)"', html)
if not match:
    raise SystemExit("vmess URI not found in current share page")

encoded = match.group(1)[len("vmess://"):]
encoded += "=" * (-len(encoded) % 4)
try:
    payload = json.loads(base64.b64decode(encoded))
except (ValueError, json.JSONDecodeError) as exc:
    raise SystemExit(f"could not decode current VMess URI: {exc}")

payload.update(
    {
        "ps": "Yosra",
        "add": DOMAIN,
        "host": DOMAIN,
        "sni": DOMAIN,
        "port": CLIENT_PORT,
        "id": UUID,
        "net": "ws",
        "path": WS_PATH,
        "tls": "tls",
    }
)
new_uri = "vmess://" + base64.b64encode(json.dumps(payload, indent=2).encode()).decode()
html = html.replace(match.group(1), new_uri)
html = re.sub(r"<title>[^<]*</title>", "<title>Yosra VPN | VMess Configuration</title>", html)
html = re.sub(r'class="brand-title">[^<]*</div>', 'class="brand-title">Yosra VPN</div>', html)
html = re.sub(r"<h1>[^<]*</h1>", "<h1>Yosra VPN</h1>", html)
html = re.sub(r'host:\s*"[^"]*"', f'host: "{DOMAIN}"', html)
html = re.sub(r'id="specHost">[^<]*</div>', f'id="specHost">{DOMAIN}</div>', html)
html = re.sub(
    r'id="specUuid"[^>]*>[^<]*</div>',
    f'id="specUuid" style="font-size: 0.82rem;">{UUID}</div>',
    html,
)
output = DIST / "index.html"
output.write_text(html, encoding="utf-8")
print(
    f"generated {output} for {DOMAIN} "
    f"(ws {WS_PATH}, local port {LOCAL_PORT}, client port {CLIENT_PORT})"
)
