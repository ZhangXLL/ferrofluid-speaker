"""Public I6 project preferences; no credential or personal-profile lookup."""
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re

from .agent_adapter import AgentError, Budget
from .agent_service import ServiceBudget
from .agents.hermes import strict_json
from .speech_queue import SpeechBudget


@dataclass(frozen=True)
class Permissions:
    read_only_tools: bool = True
    device_actions: bool = False


@dataclass(frozen=True)
class IntegrationConfig:
    schema: int = 1
    revision: int = 1
    agent: str = 'hermes'
    profile: str = 'ferrofluid-i6'
    location: str = ''
    timezone: str = 'Asia/Shanghai'
    memory: str = 'public_only'
    permissions: Permissions = Permissions()
    agent_budget: Budget = Budget()
    service_budget: ServiceBudget = ServiceBudget()
    speech_budget: SpeechBudget = SpeechBudget()
    network_profile_ref: str = ''
    asr_credentials_ref: str = ''


def default_config():
    return IntegrationConfig()


def load_config(path):
    try:
        raw = Path(path).read_bytes()
        if len(raw) > 8192:
            raise ValueError()
        return parse_config(strict_json(raw.decode('utf-8-sig')))
    except (OSError, ValueError, UnicodeError):
        raise AgentError('integration_configuration_invalid', 'config') from None


def parse_config(document):
    try:
        _validate_document(document)
        permissions = Permissions(**document['permissions'])
        agent = _budget(Budget, document['agent_budget'])
        service = _budget(ServiceBudget, document['service_budget'])
        speech = _budget(SpeechBudget, document['speech_budget'])
        if any(getattr(agent, name) > limit for name, limit in asdict(Budget()).items()):
            raise ValueError()
        if speech.wall_seconds > 240:
            raise ValueError()
        return IntegrationConfig(**{**document, 'permissions': permissions,
            'agent_budget': agent, 'service_budget': service, 'speech_budget': speech})
    except (ValueError, TypeError, KeyError, AgentError):
        raise AgentError('integration_configuration_invalid', 'config') from None


def to_document(config):
    return asdict(config)


def save_config(path, config):
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(to_document(config), ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    except OSError:
        raise AgentError('integration_configuration_write_failed', 'config') from None


def export_config(config):
    document = to_document(config)
    document['network_profile_ref'] = ''
    document['asr_credentials_ref'] = ''
    return document


def migrate_document(document):
    """Schema 0 is the public candidate with default_location and no revision."""
    if isinstance(document, dict) and type(document.get('schema')) is int and document['schema'] == 0:
        fields = set(IntegrationConfig.__dataclass_fields__) - {'revision', 'location'} | {'default_location'}
        if set(document) != fields:
            raise AgentError('integration_configuration_invalid', 'config')
        migrated = dict(document)
        migrated['schema'] = 1
        migrated['revision'] = 1
        migrated['location'] = migrated.pop('default_location')
        return parse_config(migrated)
    return parse_config(document)


def _validate_document(document):
    if not isinstance(document, dict) or set(document) != set(IntegrationConfig.__dataclass_fields__):
        raise ValueError()
    if type(document['schema']) is not int or document['schema'] != 1:
        raise ValueError()
    if type(document['revision']) is not int or document['revision'] < 1:
        raise ValueError()
    if document['agent'] not in ('hermes', 'openclaw') or document['memory'] not in ('public_only', 'disabled'):
        raise ValueError()
    if not isinstance(document['profile'], str) or not re.fullmatch(r'ferrofluid-[a-z0-9-]{1,52}', document['profile']):
        raise ValueError()
    if not _text(document['location'], 128) or not _text(document['timezone'], 64, empty=False):
        raise ValueError()
    if not re.fullmatch(r'[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*', document['timezone']):
        raise ValueError()
    permissions = document['permissions']
    if (not isinstance(permissions, dict) or set(permissions) != {'read_only_tools', 'device_actions'}
            or type(permissions['read_only_tools']) is not bool or permissions['device_actions'] is not False):
        raise ValueError()
    reference = document['network_profile_ref']
    if not isinstance(reference, str) or reference and not re.fullmatch(r'[A-Za-z0-9_.-]{1,96}', reference):
        raise ValueError()
    if document['asr_credentials_ref'] not in ('', 'local_settings'):
        raise ValueError()


def _text(value, limit, empty=True):
    return isinstance(value, str) and len(value) <= limit and (empty or bool(value)) and all(ord(c) >= 32 for c in value)


def _budget(kind, value):
    if not isinstance(value, dict) or set(value) != set(kind.__dataclass_fields__):
        raise ValueError()
    return kind(**value)
