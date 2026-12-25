"""Stand-in for an OpenAI-compatible Provider, run inside the stack by `check.py server`. Standard library only."""

import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

PORT = 9000
MODEL_ID = "server-check-vision"
# Long enough for the check to open the progress stream while the Item is still being processed.
DELAY_SECONDS = 3.0
METADATA = {
    "content_type": "Photos",
    "category": "Business",
    "title": "Server check team reviewing a launch plan in a bright office",
    "keywords": "server check, teamwork, planning, office",
}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path != "/v1/models":
            self._reply(404, {"error": {"message": "Unknown path."}})
        elif self._authorized():
            self._reply(200, {"data": [{"id": MODEL_ID, "capabilities": {"vision": True}}]})

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("content-length", "0")))
        if self.path != "/v1/chat/completions":
            self._reply(404, {"error": {"message": "Unknown path."}})
        elif not self._authorized():
            return
        elif not _has_image(json.loads(body)):
            self._reply(400, {"error": {"message": "The request carries no image."}})
        else:
            time.sleep(DELAY_SECONDS)
            self._reply(200, {"choices": [{"message": {"content": json.dumps(METADATA)}}]})

    def _authorized(self) -> bool:
        if self.headers.get("authorization") == f"Bearer {os.environ['FAKE_PROVIDER_KEY']}":
            return True
        self._reply(401, {"error": {"message": "Wrong API key."}})
        return False

    def _reply(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _has_image(request: dict[str, Any]) -> bool:
    return any(
        part.get("type") == "image_url" and part["image_url"]["url"].startswith("data:image/")
        for message in request["messages"]
        if isinstance(message["content"], list)
        for part in message["content"]
    )


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
