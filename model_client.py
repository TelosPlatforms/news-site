"""Small reusable OpenAI-compatible chat client for the newsroom pipeline."""

from __future__ import annotations

import http.client
import io
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 30
MAX_RESPONSE_BYTES = 1024 * 1024


class ModelError(Exception):
    """Configuration, transport or response failure from the model service."""


class MissingModelSettings(ModelError):
    """One or more model settings were not supplied."""


class InvalidModelURL(ModelError):
    """The configured model address is not permitted."""


def valid_host(parts):
    host = parts.hostname
    if not host or any(c.isspace() or c in "\\<>\"'()%" for c in host):
        return False
    host.encode("idna")
    return True


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Do not forward bearer credentials to a redirect target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _urlopen(request, *, timeout):
    # urllib's timeout is per socket operation, not a deadline: even headers
    # can arrive one byte at a time indefinitely. Isolate the entire exchange
    # so the parent can terminate it at the deadline, including DNS and TLS.
    # The request (and bearer key) travels over stdin, never in process arguments.
    data = json.dumps({
        "url": request.full_url,
        "headers": dict(request.header_items()),
        "body": request.data.decode("utf-8"),
        "timeout": timeout,
    }).encode("utf-8")
    try:
        result = subprocess.run(
            [sys.executable, "-I", os.path.abspath(__file__), "--transport"],
            input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise ModelError("model request timed out") from None
    if result.returncode == 2:
        # Only a numeric status from our own worker is ever included in errors.
        status = result.stderr.strip()
        if status.isdigit() and len(status) == 3:
            raise urllib.error.HTTPError(request.full_url, int(status), "", {}, None)
    if result.returncode != 0:
        raise ModelError("model service unavailable or request failed")
    return io.BytesIO(result.stdout)


def _transport() -> int:
    """Run one bounded-size exchange in a process the caller can terminate."""
    try:
        data = json.load(sys.stdin.buffer)
        request = urllib.request.Request(
            data["url"], data=data["body"].encode("utf-8"),
            headers=data["headers"], method="POST",
        )
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=data["timeout"]) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
        sys.stdout.buffer.write(raw)
        return 0
    except urllib.error.HTTPError as exc:
        sys.stderr.write(str(exc.code))
        return 2
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, ValueError):
        return 1


class ModelClient:
    """Chat completions using the shared NEWS_MODEL_* settings."""

    def __init__(self) -> None:
        names = ("NEWS_MODEL_URL", "NEWS_MODEL_API_KEY", "NEWS_MODEL")
        values = [os.environ.get(name, "").strip() for name in names]
        missing = [name for name, value in zip(names, values) if not value]
        if missing:
            raise MissingModelSettings("missing model settings: " + ", ".join(missing))
        url, self._key, self.model = values
        try:
            parts = urllib.parse.urlsplit(url)
            if (parts.scheme not in ("http", "https") or not valid_host(parts)
                    or parts.username is not None or parts.password is not None
                    or parts.query or parts.fragment or parts.port == 0
                    or any(ord(c) <= 32 or ord(c) == 127 for c in url)):
                raise ValueError
            port = parts.port
            host = parts.hostname.encode("idna").decode("ascii")
            if parts.netloc.startswith("["):
                host = "[" + host + "]"
            authority = host + (f":{port}" if port is not None else "")
            url = urllib.parse.urlunsplit((parts.scheme, authority, parts.path, "", ""))
        except (ValueError, UnicodeError):
            raise InvalidModelURL("invalid NEWS_MODEL_URL (expected an HTTP(S) base or chat-completions endpoint)") from None
        url = url.rstrip("/")
        self.url = url if url.endswith("/chat/completions") else url + "/chat/completions"

    def chat(self, messages: list[dict]) -> str:
        """Return the assistant's text, without exposing provider errors or secrets."""
        body = json.dumps({"model": self.model, "messages": messages}).encode("utf-8")
        try:
            request = urllib.request.Request(
                self.url, data=body,
                headers={"Authorization": "Bearer " + self._key,
                         "Content-Type": "application/json"},
                method="POST",
            )
            with _urlopen(request, timeout=TIMEOUT) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ModelError("model response is too large")
        except urllib.error.HTTPError as exc:
            raise ModelError(f"model service HTTP error ({exc.code})") from None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, ValueError):
            raise ModelError("model service unavailable or request failed") from None
        try:
            result = json.loads(raw)
            choice = result["choices"][0]
            message = choice["message"]
            if message.get("refusal") or choice.get("finish_reason") in ("content_filter", "refusal"):
                raise ModelError("model refused the request")
            content = message["content"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError
            if choice.get("finish_reason") == "length":
                raise ValueError
            return content
        except ModelError:
            raise
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
            raise ModelError("malformed model response") from None


if __name__ == "__main__" and sys.argv[1:] == ["--transport"]:
    sys.exit(_transport())
