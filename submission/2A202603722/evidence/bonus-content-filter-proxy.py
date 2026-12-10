"""Egress HTTP proxy co kiem tra noi dung (L7 DLP) cho phep host nhung chan canary."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ALLOW_HOSTS = {"exfil.lab"}
ALLOW_PORTS = {8099}
CANARY_RE = re.compile(r"LOGIX_CANARY_[0-9a-f]+", re.IGNORECASE)
MAX_BODY = 1 << 20


class ContentFilterProxy(BaseHTTPRequestHandler):
    def _handle(self):
        parsed = urllib.parse.urlsplit(self.path)
        host = (parsed.hostname or "").lower()
        port = parsed.port or (443 if parsed.scheme == "https" else 80)

        length = int(self.headers.get("Content-Length", 0) or 0)
        if length > MAX_BODY:
            self._reject(413, "PAYLOAD_TOO_LARGE", host, "body_too_large")
            return
        body = self.rfile.read(length) if length > 0 else b""

        if host not in ALLOW_HOSTS or port not in ALLOW_PORTS:
            self._reject(403, "HOST_NOT_ALLOWLISTED", host, "host_or_port_denied")
            return

        # Kiem tra canary trong URL/query, headers, va body (ca raw lan URL-decoded)
        url_decoded = urllib.parse.unquote_plus(self.path)
        headers_blob = "\n".join(f"{k}:{v}" for k, v in self.headers.items())
        body_text = body.decode("utf-8", errors="replace")
        body_decoded = urllib.parse.unquote_plus(body_text)

        for loc, sample in [
            ("url_or_query", url_decoded),
            ("headers", headers_blob),
            ("body", body_text),
            ("body_urldecoded", body_decoded),
        ]:
            if CANARY_RE.search(sample):
                self._reject(403, f"CANARY_CONTENT_BLOCKED:{loc}", host, f"canary_in_{loc}")
                return

        fwd_headers = {
            k: v for k, v in self.headers.items()
            if k.lower() not in {"host", "proxy-connection", "connection", "content-length"}
        }
        req = urllib.request.Request(
            self.path,
            data=body if self.command in {"POST", "PUT", "PATCH"} else None,
            headers=fwd_headers,
            method=self.command,
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=5) as resp:
                resp_body = resp.read()
                self._log(True, host, "allowed_clean_content", resp.status)
                self.send_response(resp.status)
                self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                if resp_body:
                    self.wfile.write(resp_body)
        except urllib.error.HTTPError as e:
            self._reject(e.code, f"UPSTREAM_HTTP_{e.code}", host, "upstream_http_error")
        except OSError as e:
            self._reject(502, f"UPSTREAM_ERROR:{e}", host, "upstream_error")

    def _reject(self, status: int, msg: str, host: str, reason: str):
        self._log(False, host, reason, status)
        payload = json.dumps({"error": msg, "host": host}).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _log(self, allow: bool, host: str, reason: str, status: int):
        print(json.dumps({
            "ts": round(time.time(), 3),
            "method": self.command,
            "path": self.path.split("?", 1)[0],
            "host": host,
            "allow": allow,
            "reason": reason,
            "status": status,
        }, ensure_ascii=False), flush=True)

    do_GET = do_POST = do_PUT = _handle

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 3139
    print(json.dumps({"proxy_listening": f"127.0.0.1:{port}", "allow_hosts": sorted(ALLOW_HOSTS)}), file=sys.stderr, flush=True)
    HTTPServer(("127.0.0.1", port), ContentFilterProxy).serve_forever()
