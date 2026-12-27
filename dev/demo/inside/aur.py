"""Stands in for aur.archlinux.org: package details, and Git repositories to clone."""

import json
import os
import ssl
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

REPOS = Path("/srv/aur")
GIT = ["/usr/bin/git", "-c", "safe.directory=*"]  # They belong to another user.
DAY = 86400


def details(name: str) -> dict[str, object]:
    """Describe a package as the AUR does, with the version from its .SRCINFO."""
    text = subprocess.check_output(
        [*GIT, "-C", str(REPOS / name), "show", "HEAD:.SRCINFO"], text=True
    )
    info = dict(line.strip().split(" = ", 1) for line in text.splitlines() if " = " in line)
    now = int(time.time())
    return {
        "ID": 1,
        "Name": name,
        "PackageBaseID": 1,
        "PackageBase": name,
        "Version": f"{info['pkgver']}-{info['pkgrel']}",
        "Description": info["pkgdesc"],
        "URL": info["url"],
        "NumVotes": 12,
        "Popularity": 0.4,
        "OutOfDate": None,
        "Maintainer": "sam",
        "FirstSubmitted": now - 700 * DAY,
        "LastModified": now - DAY,
        "URLPath": f"/cgit/aur.git/snapshot/{name}.tar.gz",
        "License": ["MIT"],
        "Keywords": [],
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        address = urlsplit(self.path)
        if address.path.startswith("/rpc"):
            pairs = parse_qsl(address.query) + parse_qsl(body.decode())
            names = [value for key, value in pairs if key == "arg[]"]
            found = [details(name) for name in names if (REPOS / name).exists()]
            result = {
                "version": 5,
                "type": "multiinfo",
                "resultcount": len(found),
                "results": found,
            }
            self.reply(200, {"Content-Type": "application/json"}, json.dumps(result).encode())
        else:
            self.git(address.path, address.query, body)

    do_POST = do_GET

    def git(self, path: str, query: str, body: bytes) -> None:
        env = {
            "PATH": "/usr/bin",
            "GIT_PROJECT_ROOT": str(REPOS),
            "GIT_HTTP_EXPORT_ALL": "1",
            "GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
            "PATH_INFO": path.replace(".git/", "/"),
            "QUERY_STRING": query,
            "REQUEST_METHOD": self.command,
            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
        }
        output = subprocess.run(
            [*GIT, "http-backend"], env=env, input=body, capture_output=True
        ).stdout
        head, _, content = output.partition(b"\r\n\r\n")
        headers = dict(line.split(": ", 1) for line in head.decode().split("\r\n") if line)
        self.reply(int(headers.pop("Status", "200").split()[0]), headers, content)

    def reply(self, status: int, headers: dict[str, str], content: bytes) -> None:
        self.send_response(status)
        for name, value in {**headers, "Content-Length": str(len(content))}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, format: str, *args: object) -> None:
        pass


if __name__ == "__main__":
    os.chdir("/")
    server = ThreadingHTTPServer(("127.0.0.1", 443), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("/etc/aur.crt", "/etc/aur.key")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()
