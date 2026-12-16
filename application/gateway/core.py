"""Provider-independent policy, persistent turn ledger and result correlation."""
from __future__ import annotations
import hashlib
import json
import math
import re
import sqlite3
import time
import uuid
from pathlib import Path

ID = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")
MUSIC = ("play", "pause", "next", "previous", "stop")
TERMINAL = ("acknowledged", "rejected", "error", "timeout")
ON_OFF = re.compile(r"打开|关闭|关掉|开启|关上|关了|开灯|关灯|(?:开|关)(?:一下|下)?(?:台灯|灯)|(?:把|将).{0,32}(?:开|关)|\b(?:turn|switch)\b.{0,64}\b(?:on|off)\b", re.IGNORECASE)

class Rejected(ValueError):
    pass

def strict_json(raw, limit=16384):
    if not isinstance(raw, bytes) or not 0 < len(raw) <= limit:
        raise Rejected("payload_size")
    text = raw.decode("utf-8", errors="strict")
    depth = 0; quoted = False; escaped = False
    for c in text:
        if quoted:
            if escaped: escaped = False
            elif c == chr(92): escaped = True
            elif c == '"': quoted = False
        elif c == '"': quoted = True
        elif c in "[{":
            depth += 1
            if depth > 8: raise Rejected("json_depth")
        elif c in "}]": depth -= 1
    def pairs(items):
        obj = {}
        for k, v in items:
            if k in obj or "\0" in k: raise Rejected("duplicate_or_nul_key")
            obj[k] = v
        return obj
    def constant(_): raise Rejected("nonfinite_json")
    obj = json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    def check(v):
        if isinstance(v, float) and not math.isfinite(v): raise Rejected("nonfinite_json")
        if isinstance(v, str) and "\0" in v: raise Rejected("nul_string")
        if isinstance(v, dict):
            for x in v.values(): check(x)
        if isinstance(v, list):
            for x in v: check(x)
    check(obj)
    if not isinstance(obj, dict): raise Rejected("object_required")
    return obj

def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

class Policy:
    def __init__(self, devices):
        if not isinstance(devices, list) or not 1 <= len(devices) <= 24:
            raise Rejected("device_limit")
        self.devices = {}
        aliases = set()
        for d in devices:
            if not isinstance(d, dict) or set(d) - {"target", "name", "aliases", "actions", "ir_revision", "ir_crc"}:
                raise Rejected("device_fields")
            target, name = d.get("target"), d.get("name")
            if not isinstance(target, str) or not ID.fullmatch(target) or len(target) > 32 or target in self.devices:
                raise Rejected("device_id")
            if not isinstance(name, str) or not 1 <= len(name.encode()) <= 64:
                raise Rejected("device_name")
            words = d.get("aliases", [])
            if not isinstance(words, list) or not 1 <= len(words) <= 8: raise Rejected("aliases")
            for word in words:
                if not isinstance(word, str) or not 1 <= len(word.encode()) <= 64 or word in aliases:
                    raise Rejected("ambiguous_alias")
                aliases.add(word)
            actions = d.get("actions")
            if not isinstance(actions, list) or not actions or any(not isinstance(a,str) for a in actions) or len(set(actions)) != len(actions): raise Rejected("actions")
            dynamic = bool(re.fullmatch(r"ir_(?:[1-9][0-9]{1,2})", target))
            if target == "speaker":
                if any(a not in MUSIC for a in actions): raise Rejected("music_capability")
            elif target == "desk_lamp" or dynamic:
                if actions != ["toggle"]: raise Rejected("toggle_only")
                if dynamic and not 16 <= int(target[3:]) <= 254: raise Rejected("dynamic_id")
            else: raise Rejected("unsupported_target")
            if dynamic:
                if type(d.get("ir_revision")) is not int or not 1 <= d["ir_revision"] <= 0xffffffff:
                    raise Rejected("ir_revision")
                if type(d.get("ir_crc")) is not int or not 0 <= d["ir_crc"] <= 0xffffffff: raise Rejected("ir_crc")
            elif "ir_revision" in d or "ir_crc" in d: raise Rejected("unexpected_ir_binding")
            self.devices[target] = dict(d)
        self.revision = hashlib.sha256(canonical(devices).encode()).hexdigest()

    def validate(self, proposal):
        if not isinstance(proposal, dict) or set(proposal) != {"tool", "arguments"}: raise Rejected("proposal_fields")
        tool, args = proposal["tool"], proposal["arguments"]
        if tool not in ("device_execute", "music_control") or not isinstance(args, dict) or set(args) != {"target", "action"}:
            raise Rejected("tool_or_arguments")
        target, action = args["target"], args["action"]
        if not isinstance(target, str) or not isinstance(action, str): raise Rejected("argument_type")
        d = self.devices.get(target)
        if not d or action not in d["actions"]: raise Rejected("unauthorized_capability")
        if (target == "speaker") != (tool == "music_control"): raise Rejected("tool_target")
        return {"target": target, "action": action, "args": {"ir_revision": d["ir_revision"], "ir_crc": d["ir_crc"]} if target.startswith("ir_") else {}}

    def tools(self):
        result = []
        for name, music in (("device_execute", False), ("music_control", True)):
            targets = [k for k in self.devices if (k == "speaker") == music]
            if not targets: continue
            actions = sorted({a for k in targets for a in self.devices[k]["actions"]})
            result.append({"type": "function", "function": {"name": name, "description": "Propose one allowed action; executor verifies capabilities. Toggle does not confirm physical state.", "parameters": {"type": "object", "properties": {"target": {"type": "string", "enum": targets}, "action": {"type": "string", "enum": actions}}, "required": ["target", "action"], "additionalProperties": False}}})
        return result

class MockProvider:
    """Exact deterministic fixtures only. This is not an LLM or free ASR."""
    MUSIC_WORDS = {"播放音乐": "play", "暂停音乐": "pause", "下一首": "next", "上一首": "previous", "停止音乐": "stop"}
    def propose(self, text, policy):
        if text in self.MUSIC_WORDS:
            return {"tool": "music_control", "arguments": {"target": "speaker", "action": self.MUSIC_WORDS[text]}}
        hits = []
        for d in policy.devices.values():
            if d["target"] == "speaker": continue
            for word in d["aliases"]:
                if text in (f"切换{word}", f"帮我切换{word}", f"切换一下{word}", f"帮我切换一下{word}"):
                    hits.append(d["target"])
        if len(set(hits)) != 1: raise Rejected("clarify_or_unsupported_text")
        return {"tool": "device_execute", "arguments": {"target": hits[0], "action": "toggle"}}

class Ledger:
    def __init__(self, path, maximum=2048):
        self.maximum = maximum
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=1)
        try:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("CREATE TABLE IF NOT EXISTS turns (id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, state TEXT NOT NULL, result TEXT NOT NULL)")
            self.db.commit()
        except Exception:
            self.db.close()
            raise
    def close(self): self.db.close()
    def claim(self, key, fingerprint):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT fingerprint,state,result FROM turns WHERE id=?", (key,)).fetchone()
            if row:
                if row[0] != fingerprint: raise Rejected("turn_id_conflict")
                return {"status": row[1], **json.loads(row[2]), "duplicate": True}
            if self.db.execute("SELECT COUNT(*) FROM turns").fetchone()[0] >= self.maximum: raise Rejected("ledger_full")
            self.db.execute("INSERT INTO turns VALUES (?,?,?,?)", (key, fingerprint, "pending", '{}'))
        return None
    def save(self, key, result):
        body = canonical(result)
        if len(body.encode()) > 4096: raise Rejected("result_size")
        with self.db:
            self.db.execute("UPDATE turns SET state=?,result=? WHERE id=?", (result["status"], body, key))

class Gateway:
    def __init__(self, policy, provider, ledger, clock=None):
        self.policy, self.provider, self.ledger = policy, provider, ledger
        self.clock = clock or (lambda: int(time.time() * 1000))
    def run(self, text, turn_id, *, execute=False, transport=None):
        if not isinstance(text, str) or not 1 <= len(text.encode()) <= 512 or any(ord(c)<32 for c in text): raise Rejected("text_limit")
        if not isinstance(turn_id, str) or not ID.fullmatch(turn_id): raise Rejected("turn_id")
        fingerprint = hashlib.sha256(canonical({"text": text, "policy": self.policy.revision, "execute": execute}).encode()).hexdigest()
        old = self.ledger.claim(turn_id, fingerprint)
        if old:
            if old["status"] in ("pending", "dispatching"):
                old.update(status="unknown", reason="interrupted_no_replay")
            return old
        request_id = "ai-" + uuid.uuid4().hex
        result = {"status": "rejected", "turn_id": turn_id, "request_id": request_id}
        try:
            proposal = self.provider.propose(text, self.policy)
            plan = self.policy.validate(proposal)
            if plan["action"]=="toggle" and ON_OFF.search(text):
                raise Rejected("toggle_requires_clarification")
            result.update(plan=plan, tool_call_id="tc-" + request_id[3:])
            if not execute:
                result.update(status="dry_run", reason="no_device_connection")
            else:
                if transport is None: raise Rejected("transport_required")
                session = transport.prepare()
                validate_session(session, self.clock())
                body = {"schema": 1, "request_id": request_id, "session_id": session["session_id"], "expires_at_unix_ms": self.clock()+5000, **plan}
                # Crash after this commit is UNKNOWN forever; never resume a send.
                result.update(status="dispatching", device_id=session["device_id"], session_id=session["session_id"], generation=session["generation"])
                self.ledger.save(turn_id, result)
                response = transport.send_once(body, session)
                if not correlated(response, body, session): raise Rejected("uncorrelated_result")
                result.update(status=response["status"], reason=response.get("reason", "unknown"), error=response.get("error"), physical_state="unknown")
                if response["status"] == "acknowledged":
                    result["message"] = "已发送切换指令，实际设备状态未知" if plan["action"]=="toggle" else "命令已获执行端确认，实际播放状态需观察"
        except Exception as error:
            # Never print provider/transport exception text: it may contain secrets.
            result.update(status="unknown" if result["status"]=="dispatching" else "rejected", reason=str(error) if isinstance(error, Rejected) else "provider_or_transport_failure")
        self.ledger.save(turn_id, result)
        return result

def validate_session(s, now):
    if not isinstance(s, dict) or s.get("connected") is not True or s.get("clock_valid") is not True: raise Rejected("device_offline_or_clock")
    if not isinstance(s.get("device_id"), str) or not re.fullmatch(r"[0-9a-f]{12}", s["device_id"]): raise Rejected("device_identity")
    if not isinstance(s.get("session_id"), str) or not re.fullmatch(r"[0-9a-f]{32}", s["session_id"]): raise Rejected("device_session")
    if type(s.get("generation")) is not int or s["generation"] < 1: raise Rejected("device_generation")
    if type(s.get("now_unix_ms")) is not int or abs(s["now_unix_ms"]-now)>15000: raise Rejected("device_clock_skew")

def correlated(r, body, session):
    if not isinstance(r, dict) or type(r.get("schema")) is not int or r["schema"] != 1:
        return False
    expected = {"device_id": session["device_id"], "session_id": body["session_id"], "generation": session["generation"], "request_id": body["request_id"], "target": body["target"], "action": body["action"], "source": "mqtt"}
    if type(r.get("generation")) is not int or any(r.get(k) != v for k, v in expected.items()):
        return False
    if r.get("status") not in TERMINAL or type(r.get("error")) is not int or type(r.get("duplicate")) is not bool:
        return False
    reason = r.get("reason")
    if not isinstance(reason, str) or not ID.fullmatch(reason) or len(reason) > 32:
        return False
    if r["status"] == "acknowledged":
        normal = "acknowledged" if body["target"] == "speaker" else "ir_sent"
        # Existing dispatcher labels a cached terminal as duplicate; this is not a new send.
        return r["error"] == 0 and (reason == normal or (reason == "duplicate" and r["duplicate"] is True))
    return True
