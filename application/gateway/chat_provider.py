"""Single-turn assistant text over the existing compatible HTTP transport.

No tools, SDK, retries, streaming, device calls or conversation history.
"""
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

from .core import Rejected, canonical, strict_json
from .providers import CompatibleProvider, direct_opener

MAX_RESPONSE_BYTES = 16384
MAX_SPEAK_BYTES = 192  # dialog_session.c text[193], not TTS_TEXT_MAX=512


class ChatFailure(Rejected):
    """Only fixed local codes may reach user-facing logs."""
    def __init__(self, reason, *, http_status=None, response_kind=None, provider_error=None):
        super().__init__(reason)
        self.details = {}
        if type(http_status) is int and 100 <= http_status <= 599:
            self.details["http_status"] = http_status
        if response_kind in ("json", "html", "other"):
            self.details["response_kind"] = response_kind
        if provider_error in ("invalid_api_key", "authentication_error", "permission_denied",
                "model_access_denied", "quota_exceeded", "ip_not_allowed", "unclassified"):
            self.details["provider_error"] = provider_error


def http_failure(status, response):
    """Bounded optional error evidence; never expose message/body/headers/URLs.

    Only exact allowlisted upstream code/type values are mapped. Do not infer
    authentication cause from arbitrary service-generated prose.
    """
    kind = "other"
    category = "unclassified"
    try:
        content_type = response.headers.get_content_type()
        if content_type == "application/json" or content_type.endswith("+json"):
            kind = "json"
        elif content_type == "text/html":
            kind = "html"
        if kind == "json":
            # One bounded read of an HTTP error, never retry/drain the stream.
            reader = getattr(response, "read1", None) or response.read
            payload = strict_json(reader(4097), 4096)
            error = payload.get("error")
            if isinstance(error, dict):
                aliases = {
                    "invalid_api_key": "invalid_api_key", "invalid_token": "invalid_api_key",
                    "authentication_error": "authentication_error", "unauthorized": "authentication_error",
                    "permission_denied": "permission_denied", "insufficient_permissions": "permission_denied",
                    "model_access_denied": "model_access_denied", "model_not_allowed": "model_access_denied",
                    "insufficient_quota": "quota_exceeded", "quota_exceeded": "quota_exceeded",
                    "ip_not_allowed": "ip_not_allowed", "ip_forbidden": "ip_not_allowed",
                }
                for field in ("code", "type"):
                    value = error.get(field)
                    if isinstance(value, str) and value in aliases:
                        category = aliases[value]
                        break
    except Exception:
        pass  # Missing/malformed diagnostic evidence must retain HTTP status.
    return ChatFailure("llm_auth_failed" if status in (401, 403) else "llm_http_error",
        http_status=status, response_kind=kind, provider_error=category)


def valid_text(text, maximum, reason):
    if not isinstance(text, str) or not text.strip():
        raise ChatFailure(reason)
    try:
        size = len(text.encode("utf-8", "strict"))
    except UnicodeError:
        raise ChatFailure(reason) from None
    if size > maximum or any(ord(c) < 32 and c not in "\n\r\t" or ord(c) == 127 for c in text):
        raise ChatFailure(reason)
    return text.strip()


def bound_reply(text, max_bytes, max_chars):
    # Normalize whitespace, then slice UTF-8 only at complete code points.
    text = " ".join(valid_text(text, MAX_RESPONSE_BYTES, "llm_reply_invalid").split())
    selected = text[:max_chars].encode("utf-8")[:max_bytes].decode("utf-8", "ignore").rstrip()
    if not selected:
        raise ChatFailure("llm_reply_empty")
    return selected, selected != text


def load_chat_config(path):
    try:
        with Path(path).open("rb") as source:
            raw = source.read(8193)
        if not 0 < len(raw) <= 8192:
            raise ValueError()
        config = strict_json(raw.removeprefix(b"\xef\xbb\xbf"), 8192)
    except (OSError, ValueError, UnicodeError):
        raise ChatFailure("chat_config_invalid") from None
    if set(config) != {"schema", "provider"} or type(config["schema"]) is not int or config["schema"] != 1:
        raise ChatFailure("chat_config_schema")
    return config["provider"]


class CompatibleChatProvider:
    def __init__(self, config, *, opener=None, clock=time.monotonic):
        required = {"kind", "endpoint", "model", "api_key_env", "system_prompt",
                    "timeout_seconds", "max_tokens", "max_reply_bytes", "max_reply_chars"}
        if (not isinstance(config, dict) or not required <= set(config)
                or set(config) - required - {"user_agent", "thinking"} or config["kind"] != "compatible_chat"):
            raise ChatFailure("chat_provider_config")
        # Reuse endpoint/key-name validation without changing the tool adapter.
        try:
            CompatibleProvider({k: config[k] for k in ("kind", "endpoint", "model", "api_key_env")})
            valid_text(config["model"], 128, "chat_model_invalid")
            valid_text(config["system_prompt"], 2048, "chat_prompt_invalid")
        except Rejected:
            raise ChatFailure("chat_provider_config") from None
        if "REPLACE_WITH" in config["model"] or "REPLACE_WITH" in config["endpoint"]:
            raise ChatFailure("chat_configuration_required")
        for key, lower, upper in (("timeout_seconds", 2, 15), ("max_tokens", 16, 256),
                                  ("max_reply_bytes", 16, MAX_SPEAK_BYTES), ("max_reply_chars", 1, 48)):
            if type(config[key]) is not int or not lower <= config[key] <= upper:
                raise ChatFailure("chat_limits_invalid")
        if "user_agent" in config:
            value = config["user_agent"]
            if (not isinstance(value, str) or not 1 <= len(value) <= 256
                    or not value.strip() or any(ord(c) < 32 or ord(c) > 126 for c in value)):
                raise ChatFailure("chat_user_agent_invalid")
        # Explicit opt-out only: a short, single-turn voice answer must not
        # spend its small output budget on a provider's default reasoning.
        # Omission retains the existing provider contract without extra fields.
        if "thinking" in config and config["thinking"] != "disabled":
            raise ChatFailure("chat_thinking_invalid")
        self.config = dict(config)
        self.opener = opener or direct_opener()
        self.clock = clock

    def credentials(self):
        from .local_settings import credential
        key = credential(self.config["api_key_env"], self.config['endpoint'])
        if not key or len(key) > 4096 or any(ord(c) < 33 or ord(c) > 126 for c in key):
            raise ChatFailure("llm_key_missing_or_invalid")
        return key

    def decode(self, raw):
        try:
            result = strict_json(raw, MAX_RESPONSE_BYTES)
        except (ValueError, UnicodeError):
            raise ChatFailure("llm_response_invalid") from None
        choices = result.get("choices")
        if "error" in result or not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise ChatFailure("llm_response_invalid")
        choice = choices[0]
        message = choice.get("message")
        if choice.get("finish_reason") not in ("stop", "length") or not isinstance(message, dict) or message.get("role") != "assistant":
            raise ChatFailure("llm_response_invalid")
        if message.get("tool_calls") or message.get("function_call") or message.get("refusal"):
            raise ChatFailure("llm_tools_or_refusal_not_supported")
        content = message.get("content")
        if not isinstance(content, str):
            raise ChatFailure("llm_response_invalid")
        if not content.strip():
            raise ChatFailure("llm_reply_empty")
        text, clipped = bound_reply(content, self.config["max_reply_bytes"], self.config["max_reply_chars"])
        return {"text": text, "truncated": clipped or choice["finish_reason"] == "length"}

    def reply(self, text):
        text = valid_text(text, 512, "chat_input_invalid")
        # Always exactly one system and one user message; no history or tools.
        prompt = self.config["system_prompt"] + (
            "\n只输出简短可朗读正文，最多%d字、%d个UTF-8字节。不要输出工具调用。" %
            (self.config["max_reply_chars"], self.config["max_reply_bytes"]))
        payload = dict(model=self.config["model"], messages=[dict(role="system", content=prompt),
            dict(role="user", content=text)], stream=False, max_tokens=self.config["max_tokens"])
        if "thinking" in self.config:
            payload["thinking"] = {"type": "disabled"}
        return self.decode(self.request(payload))

    def request(self, payload, *, timeout=None):
        """Shared bounded HTTP transaction; one request, no retries."""
        key = self.credentials()
        seconds = self.config["timeout_seconds"] if timeout is None else min(timeout, self.config["timeout_seconds"])
        if seconds <= 0:
            raise ChatFailure("llm_timeout")
        body = canonical(payload).encode()
        headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json", "Accept": "application/json"}
        if "user_agent" in self.config:
            headers["User-Agent"] = self.config["user_agent"]
        request = urllib.request.Request(self.config["endpoint"], body, headers)
        end = self.clock() + seconds
        try:
            with self.opener.open(request, timeout=seconds) as response:
                if response.status != 200:
                    raise http_failure(response.status, response)
                raw = bytearray()
                while True:
                    # read1 avoids hiding indefinitely trickled partial bodies.
                    chunk = response.read1(min(4096, MAX_RESPONSE_BYTES + 1 - len(raw)))
                    if self.clock() >= end:
                        raise ChatFailure("llm_timeout")
                    if not chunk:
                        break
                    raw.extend(chunk)
                    if len(raw) > MAX_RESPONSE_BYTES:
                        raise ChatFailure("llm_response_too_large")
            return bytes(raw)
        except urllib.error.HTTPError as error:
            try:
                failure = http_failure(error.code, error)
            finally:
                error.close()
            raise failure from None
        except urllib.error.URLError as error:
            raise ChatFailure("llm_timeout" if isinstance(error.reason, TimeoutError) else "llm_transport_failure") from None
        except TimeoutError:
            raise ChatFailure("llm_timeout") from None
        except ChatFailure:
            raise
        except Exception:
            raise ChatFailure("llm_transport_failure") from None
