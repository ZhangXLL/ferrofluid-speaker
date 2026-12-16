"""I2 model-visible business schemas. No credentials or device transport imports."""
import copy

CAPABILITIES = 'ferrofluid_capabilities'
REQUEST = 'ferrofluid_device_request'

_SCHEMAS = [
    {'type': 'function', 'function': {'name': CAPABILITIES,
        'description': 'Read this trusted turn\'s current ACTIVE project capabilities. Physical state is unknown; user reports are not telemetry.',
        'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False}}},
    {'type': 'function', 'function': {'name': REQUEST,
            'description': 'Propose one project device action after ferrofluid_capabilities. Copy its exact target identifier (for example ir_16), never its display name. The bridge independently checks the actual user input, current owner, policy and confirmation. Never retry an unknown result.',
        'parameters': {'type': 'object', 'properties': {
            'target': {'type': 'string', 'maxLength': 32, 'pattern': '^[A-Za-z0-9_.-]+$',
                'description': 'Exact target field from the current ferrofluid_capabilities result, such as ir_16 or speaker. Do not put a device name, alias or HA entity here.'},
            'action': {'type': 'string', 'enum': ['toggle', 'play', 'pause', 'next', 'previous', 'stop']},
            'desired_state': {'type': 'string', 'enum': ['unknown', 'on', 'off']}},
            'additionalProperties': False}}},
]


def tool_definitions():
    return copy.deepcopy(_SCHEMAS)
