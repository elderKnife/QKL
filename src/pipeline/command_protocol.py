"""GRID to VPP command commitments, separate from telemetry and execution."""
import hashlib
import math
import re

from ..common.canonical import canonical_bytes
from ..common.merkle import node_hash
from ..common.models import parse_iso_ms, utc_iso, utc_now_ms
from .protocol import digest, identifier, require

COMMAND_SCHEMA = 'GRID-COMMAND-V2'
COMMAND_BATCH_SCHEMA = 'GRID-COMMAND-BATCH-V2'
COMMAND_RECEIPT_SCHEMA = 'VPP-COMMAND-VERIFIED-V2'
GRID_EDGE_COMMAND_SCHEMA = 'GRID-EDGE-COMMAND-V2'
GRID_SIGNED_DIGEST_SCHEMA = 'GRID-SIGNED-DIGEST-V2'
VPP_EDGE_TASK_SCHEMA = 'VPP-EDGE-TASK-V2'
EDGE_COMMAND_RECEIPT_SCHEMA = 'EDGE-COMMAND-VERIFIED-V2'
COMMAND_PREFIX = b'QKL-COMMAND-LEAF-V2:'
COMMAND_ROOT_RULE = 'COMMAND-MERKLE-V2/CANON-JSON-V1'
MAX_TARGETS = 300


def now_seconds():
    return utc_iso(utc_now_ms() // 1000 * 1000).replace('.000Z', 'Z')


def valid_time(value):
    require(isinstance(value, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{3})?Z', value),
            'timestamp must be UTC at second or millisecond precision')
    parse_iso_ms(value if '.' in value else value[:-1] + '.000Z')
    return value


def validate_targets(config, targets, mode):
    require(mode in ('SINGLE', 'BULK'), 'command mode must be SINGLE or BULK')
    require(isinstance(targets, list) and 1 <= len(targets) <= MAX_TARGETS, 'select 1..300 devices from one VPP')
    require(mode != 'SINGLE' or len(targets) == 1, 'single release requires exactly one device')
    roster = {e['edgeId']: e for e in config['edges']}
    result, seen = [], set()
    for target in targets:
        require(isinstance(target, dict) and set(target) == {'vppId', 'edgeId', 'deviceId'}, 'invalid command target')
        vpp, edge_id, device_id = (identifier(target[k]) for k in ('vppId', 'edgeId', 'deviceId'))
        edge = roster.get(edge_id)
        require(edge is not None and edge['vppId'] == vpp, 'edge does not belong to this VPP', 'TARGET_MISMATCH')
        device = next((d for d in edge['devices'] if d['deviceId'] == device_id), None)
        require(device is not None, 'device does not belong to this edge', 'TARGET_MISMATCH')
        require((vpp, edge_id, device_id) not in seen, 'duplicate command target', 'DUPLICATE_ID')
        seen.add((vpp, edge_id, device_id))
        result.append({**target, 'deviceType': device['deviceType']})
    require(len({t['vppId'] for t in result}) == 1,
            'each command release must target exactly one VPP', 'TARGET_MISMATCH')
    return sorted(result, key=lambda t: (t['vppId'], t['edgeId'], t['deviceId']))


def simulate_command(target, *, command_id, dispatch_id, release_id, grid_id, issued_at):
    # Values are only signed simulation content. No device/edge state is changed.
    watts = {'pv': 10.0, 'storage': -5.0, 'charger': 7.0}[target['deviceType']]
    return {'schemaVersion': COMMAND_SCHEMA, 'commandId': command_id,
            'dispatchId': dispatch_id, 'releaseId': release_id, 'gridId': grid_id,
            'vppId': target['vppId'], 'edgeId': target['edgeId'], 'deviceId': target['deviceId'],
            'deviceType': target['deviceType'], 'action': 'set_active_power_kw',
            'params': {'activePowerKw': watts}, 'issuedAt': issued_at, 'simulation': True}


def command_root(commands):
    require(isinstance(commands, list) and 1 <= len(commands) <= 300, 'a VPP command batch requires 1..300 commands')
    fields = {'schemaVersion', 'commandId', 'dispatchId', 'releaseId', 'gridId', 'vppId',
              'edgeId', 'deviceId', 'deviceType', 'action', 'params', 'issuedAt', 'simulation'}
    ids, targets = set(), set()
    for command in commands:
        require(isinstance(command, dict) and set(command) == fields, 'invalid command fields')
        require(command['schemaVersion'] == COMMAND_SCHEMA and command['simulation'] is True, 'unsupported command schema')
        for key in ('commandId', 'dispatchId', 'releaseId', 'gridId', 'vppId', 'edgeId', 'deviceId'):
            identifier(command[key])
        valid_time(command['issuedAt'])
        require(command['deviceType'] in ('pv', 'storage', 'charger'), 'invalid device type')
        require(command['action'] == 'set_active_power_kw', 'unsupported simulated action')
        params = command['params']
        require(isinstance(params, dict) and set(params) == {'activePowerKw'}, 'invalid command parameters')
        value = params['activePowerKw']
        require(type(value) in (int, float) and math.isfinite(value) and -1000 <= value <= 1000, 'invalid active power')
        require(command['commandId'] not in ids and command['deviceId'] not in targets, 'duplicate command or device', 'DUPLICATE_ID')
        ids.add(command['commandId'])
        targets.add(command['deviceId'])
    nodes = [hashlib.sha256(COMMAND_PREFIX + canonical_bytes(c)).digest()
             for c in sorted(commands, key=lambda c: c['commandId'])]
    while len(nodes) > 1:
        nodes = [node_hash(nodes[i], nodes[i+1]) if i+1 < len(nodes) else nodes[i]
                 for i in range(0, len(nodes), 2)]
    return nodes[0].hex()


def validate_envelope(config, envelope, vpp_id):
    fields = {'schemaVersion', 'rootRule', 'dispatchId', 'releaseId', 'gridId', 'vppId',
              'mode', 'recordCount', 'rootHash', 'issuedAt', 'commands'}
    require(isinstance(envelope, dict) and set(envelope) == fields, 'invalid command batch fields')
    require(envelope['schemaVersion'] == COMMAND_BATCH_SCHEMA and envelope['rootRule'] == COMMAND_ROOT_RULE, 'unsupported command batch schema')
    require(envelope['gridId'] == config['grid']['gridId'], 'unknown command publisher', 'IDENTITY_NOT_ALLOWED')
    require(envelope['vppId'] == vpp_id, 'command batch targets another VPP', 'TARGET_MISMATCH')
    identifier(envelope['dispatchId'])
    identifier(envelope['releaseId'])
    valid_time(envelope['issuedAt'])
    digest(envelope['rootHash'])
    commands = envelope['commands']
    require(isinstance(commands, list) and type(envelope['recordCount']) is int and envelope['recordCount'] == len(commands), 'command count mismatch')
    require(all(isinstance(c, dict) for c in commands), 'invalid command')
    for command in commands:
        require(all(command.get(k) == envelope[k] for k in ('dispatchId', 'releaseId', 'gridId', 'vppId', 'issuedAt')), 'command identity differs from batch', 'TARGET_MISMATCH')
    targets = validate_targets(config, [{k: c.get(k) for k in ('vppId', 'edgeId', 'deviceId')} for c in commands], envelope['mode'])
    types = {t['deviceId']: t['deviceType'] for t in targets}
    require(all(c.get('deviceType') == types[c['deviceId']] for c in commands), 'command device type mismatch', 'TARGET_MISMATCH')


def build_edge_instruction(*, release_id, dispatch_id, grid_id, vpp_id, edge_id, issued_at, commands):
    ordered = sorted(commands, key=lambda c: c['commandId'])
    return {
        'schemaVersion': GRID_EDGE_COMMAND_SCHEMA,
        'releaseId': identifier(release_id),
        'dispatchId': identifier(dispatch_id),
        'gridId': identifier(grid_id),
        'vppId': identifier(vpp_id),
        'edgeId': identifier(edge_id),
        'issuedAt': valid_time(issued_at),
        'commandCount': len(ordered),
        'commands': ordered,
    }


def compute_instruction_digest(edge_instruction):
    return hashlib.sha256(canonical_bytes(edge_instruction)).hexdigest()


def build_signed_digest_payload(*, release_id, dispatch_id, grid_id, vpp_id, edge_id, issued_at, command_count, command_digest):
    return {
        'schemaVersion': GRID_SIGNED_DIGEST_SCHEMA,
        'releaseId': identifier(release_id),
        'dispatchId': identifier(dispatch_id),
        'gridId': identifier(grid_id),
        'vppId': identifier(vpp_id),
        'edgeId': identifier(edge_id),
        'issuedAt': valid_time(issued_at),
        'commandCount': int(command_count),
        'commandDigest': digest(command_digest),
    }


def validate_edge_task_bundle(config, body, edge_spec):
    require(isinstance(body, dict), 'edge command body must be an object')
    task = body.get('vppTask')
    signed_digest = body.get('gridSignedDigest')
    task_fields = {'schemaVersion', 'taskId', 'releaseId', 'dispatchId', 'gridId', 'vppId',
                   'edgeId', 'taskAction', 'dispatchedAt', 'issuedAt', 'commandCount',
                   'commands', 'gridCommandDigest'}
    digest_fields = {'schemaVersion', 'releaseId', 'dispatchId', 'gridId', 'vppId',
                     'edgeId', 'issuedAt', 'commandCount', 'commandDigest'}
    require(isinstance(task, dict) and set(task) == task_fields, 'invalid VPP task fields')
    require(task['schemaVersion'] == VPP_EDGE_TASK_SCHEMA, 'unsupported VPP task schema')
    require(isinstance(signed_digest, dict) and set(signed_digest) == digest_fields, 'invalid GRID signed digest fields')
    require(signed_digest['schemaVersion'] == GRID_SIGNED_DIGEST_SCHEMA, 'unsupported GRID signed digest schema')
    for key in ('taskId', 'releaseId', 'dispatchId', 'gridId', 'vppId', 'edgeId'):
        identifier(task[key])
    valid_time(task['dispatchedAt'])
    valid_time(task['issuedAt'])
    digest(task['gridCommandDigest'])
    digest(signed_digest['commandDigest'])
    require(task['vppId'] == edge_spec['vppId'] and task['edgeId'] == edge_spec['edgeId'],
            'task target does not match this edge node', 'TARGET_MISMATCH')
    require(task['gridId'] == config['grid']['gridId'], 'unknown GRID identity', 'IDENTITY_NOT_ALLOWED')
    for key in ('releaseId', 'dispatchId', 'gridId', 'vppId', 'edgeId', 'issuedAt', 'commandCount'):
        require(signed_digest.get(key) == task.get(key), f'signed digest {key} differs from VPP task', 'TARGET_MISMATCH')
    commands = task['commands']
    require(isinstance(commands, list) and 1 <= len(commands) <= len(edge_spec['devices'])
            and task['commandCount'] == len(commands), 'invalid edge task command count')
    allowed = {d['deviceId']: d['deviceType'] for d in edge_spec['devices']}
    seen_ids, seen_devices = set(), set()
    for cmd in commands:
        require(isinstance(cmd, dict) and cmd.get('schemaVersion') == COMMAND_SCHEMA, 'invalid command in edge task')
        require(cmd.get('edgeId') == edge_spec['edgeId'] and cmd.get('vppId') == edge_spec['vppId'],
                'command target mismatch for edge', 'TARGET_MISMATCH')
        require(cmd.get('deviceId') in allowed and cmd.get('deviceType') == allowed[cmd['deviceId']],
                'device does not belong to this edge', 'TARGET_MISMATCH')
        require(all(cmd.get(k) == task[k] for k in ('dispatchId', 'releaseId', 'gridId', 'vppId', 'issuedAt')),
                'command metadata differs from task', 'TARGET_MISMATCH')
        require(cmd.get('action') == 'set_active_power_kw' and isinstance(cmd.get('params'), dict), 'invalid command action')
        require(cmd['commandId'] not in seen_ids and cmd['deviceId'] not in seen_devices, 'duplicate command in edge task', 'DUPLICATE_ID')
        seen_ids.add(cmd['commandId'])
        seen_devices.add(cmd['deviceId'])
    reconstructed = build_edge_instruction(
        release_id=task['releaseId'], dispatch_id=task['dispatchId'], grid_id=task['gridId'],
        vpp_id=task['vppId'], edge_id=task['edgeId'], issued_at=task['issuedAt'], commands=commands,
    )
    recomputed_digest = compute_instruction_digest(reconstructed)
    require(recomputed_digest == signed_digest['commandDigest'] and recomputed_digest == task['gridCommandDigest'],
            'recomputed GRID instruction digest differs from signed digest', 'ROOT_MISMATCH')
    return task, signed_digest, recomputed_digest
