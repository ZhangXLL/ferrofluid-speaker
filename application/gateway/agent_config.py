"""Public integration config. Does not load DPAPI, .env, or personal profiles."""
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
import json
import re
from .agent_adapter import AgentError, Budget


@dataclass(frozen=True)
class AgentConfig:
    adapter: str
    endpoint: str
    key_env: str
    profile: str
    budget: Budget


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate")
        value[key] = item
    return value


def load_config(path):
    try:
        with Path(path).open("rb") as f:
            raw = f.read(8193)
        if len(raw) > 8192:
            raise ValueError("size")
        obj = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
        if set(obj) != {"schema", "adapter", "endpoint", "key_env", "profile", "budget"}:
            raise ValueError("fields")
        if type(obj["schema"]) is not int or obj["schema"] != 1:
            raise ValueError("schema")
        if obj["adapter"] != "hermes_supervised_v1":
            raise ValueError("adapter")
        endpoint = obj["endpoint"]
        u = urlsplit(endpoint)
        # I1 uses numeric loopback only: no DNS, LAN, proxy, credentials, path.
        if (u.scheme != "http" or u.hostname != "127.0.0.1" or not u.port
                or u.username or u.password or u.path or u.query or u.fragment
                or endpoint != f"http://127.0.0.1:{u.port}"):
            raise ValueError("endpoint")
        if not re.fullmatch(r"FERRO_AGENT_[A-Z0-9_]{1,48}", obj["key_env"]):
            raise ValueError("key_ref")
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", obj["profile"]):
            raise ValueError("profile")
        budget = obj["budget"]
        if set(budget) != set(Budget.__dataclass_fields__):
            raise ValueError("budget")
        return AgentConfig(obj["adapter"], endpoint, obj["key_env"],
                           obj["profile"], Budget(**budget))
    except (ValueError, TypeError, OSError, KeyError, AttributeError):
        raise AgentError("configuration_invalid", "config") from None
