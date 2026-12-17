"""GRID -> VPP -> Edge command delivery with GRID signed digest verification at Edges."""
from concurrent.futures import ThreadPoolExecutor
import math
import time

import requests

from ..common.crypto import Signer
from ..common.config import resolve_path
from ..common.models import ProtocolError, new_id, utc_iso
from .command_protocol import (
    COMMAND_BATCH_SCHEMA, COMMAND_RECEIPT_SCHEMA, COMMAND_ROOT_RULE,
    EDGE_COMMAND_RECEIPT_SCHEMA, VPP_EDGE_TASK_SCHEMA,
    build_edge_instruction, build_signed_digest_payload, command_root,
    compute_instruction_digest, now_seconds, simulate_command, valid_time,
    validate_envelope, validate_targets,
)
from .protocol import digest, identifier, require, sign, verify_signature


def _group_by_edge(commands):
    grouped = {}
    for cmd in commands:
        grouped.setdefault(cmd['edgeId'], []).append(cmd)
    return {edge_id: sorted(items, key=lambda c: c['commandId']) for edge_id, items in sorted(grouped.items())}


def verify_edge_receipt(result, *, expected_task, trusted_edge, trusted_grid_key_id):
    require(isinstance(result, dict) and isinstance(result.get('receipt'), dict), 'edge verification receipt missing')
    receipt = result['receipt']
    verify_signature(receipt, result.get('signature'), trusted_edge)
    expected = {
        'schemaVersion': EDGE_COMMAND_RECEIPT_SCHEMA,
        'taskId': expected_task['taskId'],
        'dispatchId': expected_task['dispatchId'],
        'releaseId': expected_task['releaseId'],
        'gridId': expected_task['gridId'],
        'vppId': expected_task['vppId'],
        'edgeId': expected_task['edgeId'],
        'commandCount': expected_task['commandCount'],
        'commandDigest': expected_task['gridCommandDigest'],
        'digestMatched': True,
        'gridKeyId': trusted_grid_key_id,
        'gridSignatureVerified': True,
        'vppSignatureVerified': True,
        'status': 'VERIFIED',
    }
    require(all(receipt.get(k) == v for k, v in expected.items()),
            'edge receipt does not match dispatched task or GRID digest', 'ROOT_MISMATCH')
    valid_time(receipt.get('verifiedAt'))
    dur = receipt.get('verifyDurationMs')
    require(type(dur) in (int, float) and math.isfinite(dur) and dur >= 0, 'invalid edge verification timing')
    return receipt


class VppCommands:
    def _dispatch_to_edges(self, envelope, edge_packages):
        grouped = _group_by_edge(envelope['commands'])
        require(isinstance(edge_packages, dict) and set(edge_packages) == set(grouped),
                'GRID signed digest packages must match target edges', 'INVALID_SCHEMA')
        tasks_to_send = []
        for edge_id, edge_cmds in grouped.items():
            require(edge_id in self.edges, 'edge does not belong to this VPP', 'TARGET_MISMATCH')
            pkg = edge_packages[edge_id]
            require(isinstance(pkg, dict), 'invalid edge digest package')
            signed_digest = pkg.get('signedDigest')
            digest_sig = pkg.get('digestSignature')
            expected_inst = build_edge_instruction(
                release_id=envelope['releaseId'], dispatch_id=envelope['dispatchId'],
                grid_id=envelope['gridId'], vpp_id=self.vpp_id, edge_id=edge_id,
                issued_at=envelope['issuedAt'], commands=edge_cmds,
            )
            cmd_digest = compute_instruction_digest(expected_inst)
            require(isinstance(signed_digest, dict) and signed_digest.get('commandDigest') == cmd_digest,
                    'GRID signed digest does not match commands for edge', 'ROOT_MISMATCH')
            verify_signature(signed_digest, digest_sig, self.spec['trustedGrid'])
            vpp_task = {
                'schemaVersion': VPP_EDGE_TASK_SCHEMA,
                'taskId': identifier(f"TASK2-{envelope['dispatchId']}-{edge_id}"),
                'releaseId': envelope['releaseId'],
                'dispatchId': envelope['dispatchId'],
                'gridId': envelope['gridId'],
                'vppId': self.vpp_id,
                'edgeId': edge_id,
                'taskAction': 'execute_grid_power_regulation',
                'dispatchedAt': utc_iso(),
                'issuedAt': envelope['issuedAt'],
                'commandCount': len(edge_cmds),
                'commands': edge_cmds,
                'gridCommandDigest': cmd_digest,
            }
            vpp_sig = sign(self.signer, vpp_task)
            tasks_to_send.append((self.edges[edge_id], vpp_task, vpp_sig, signed_digest, digest_sig))

        def send_one(item):
            edge_spec, vpp_task, vpp_sig, signed_digest, digest_sig = item
            t0 = time.time_ns()
            url = f"http://127.0.0.1:{edge_spec['port']}/api/v2/commands"
            payload = {
                'vppTask': vpp_task,
                'vppSignature': vpp_sig,
                'gridSignedDigest': signed_digest,
                'gridDigestSignature': digest_sig,
            }
            resp = requests.post(url, json=payload, timeout=60)
            elapsed_ms = (time.time_ns() - t0) / 1_000_000
            require(200 <= resp.status_code < 300,
                    f"edge {edge_spec['edgeId']} HTTP {resp.status_code}", 'SIGNATURE_INVALID')
            result = resp.json()
            edge_receipt = verify_edge_receipt(
                result,
                expected_task=vpp_task,
                trusted_edge=self.spec['trustedEdges'][edge_spec['edgeId']],
                trusted_grid_key_id=self.spec['trustedGrid']['keyId'],
            )
            return {
                'edgeId': edge_spec['edgeId'],
                'taskId': vpp_task['taskId'],
                'taskAction': vpp_task['taskAction'],
                'dispatchedAt': vpp_task['dispatchedAt'],
                'commandCount': vpp_task['commandCount'],
                'commandDigest': vpp_task['gridCommandDigest'],
                'gridDigestSignature': digest_sig,
                'vppTaskSignature': vpp_sig,
                'deliveryMs': round(elapsed_ms, 3),
                'receipt': edge_receipt,
                'signature': result['signature'],
            }

        forward_start_ns = time.time_ns()
        if len(tasks_to_send) == 1:
            verifications = [send_one(tasks_to_send[0])]
        else:
            with ThreadPoolExecutor(max_workers=min(10, len(tasks_to_send))) as pool:
                verifications = list(pool.map(send_one, tasks_to_send))
        forward_ms = round((time.time_ns() - forward_start_ns) / 1_000_000, 3)
        return sorted(verifications, key=lambda x: x['edgeId']), forward_ms

    def receive_commands(self, body):
        started = time.perf_counter_ns()
        require(isinstance(body, dict), 'command body must be an object')
        envelope = body.get('envelope')
        validate_envelope(self.config, envelope, self.vpp_id)
        verify_signature(envelope, body.get('signature'), self.spec['trustedGrid'])
        hash_started = time.perf_counter_ns()
        root = command_root(envelope['commands'])
        hash_ms = (time.perf_counter_ns() - hash_started) / 1e6
        require(root == envelope['rootHash'], 'command content differs from declared root', 'ROOT_MISMATCH')
        anchor = body.get('chainAnchor')
        require(isinstance(anchor, dict) and anchor.get('registryAddress') == self.anchors.address,
                'unexpected registry address', 'ROOT_MISMATCH')
        chain_started = time.perf_counter_ns()
        chain = self.anchors.read(envelope['dispatchId'], count=len(envelope['commands']),
                                  subject=envelope['gridId'], schema=COMMAND_BATCH_SCHEMA)
        chain_ms = (time.perf_counter_ns() - chain_started) / 1e6
        chain_root = chain['rootHash']
        compare_started = time.perf_counter_ns()
        equal = root == chain_root
        comparison_ns = time.perf_counter_ns() - compare_started
        require(equal, 'command root differs from independently queried chain root', 'ROOT_MISMATCH')
        verification_ms = (time.perf_counter_ns() - started) / 1e6

        edge_verifications, edge_forward_ms = self._dispatch_to_edges(envelope, body.get('edgePackages'))

        receipt = {'schemaVersion': COMMAND_RECEIPT_SCHEMA, 'dispatchId': envelope['dispatchId'],
                   'releaseId': envelope['releaseId'], 'gridId': envelope['gridId'], 'vppId': self.vpp_id,
                   'commandCount': len(envelope['commands']), 'rootHash': root, 'chainRootHash': chain_root,
                   'targetEdgeCount': len(edge_verifications), 'verifiedEdgeCount': len(edge_verifications),
                   'edgeVerificationMs': edge_forward_ms,
                   'status': 'VERIFIED', 'verifiedAt': utc_iso(), 'verificationMs': comparison_ns / 1e6,
                   'totalVerificationMs': verification_ms, 'timingVersion': 'ROOT-COMPARE-V1',
                   'primaryTimingScope': 'ROOT_EQUALITY_ONLY', 'rootsEqual': equal,
                   'hashComputeMs': hash_ms, 'chainQueryMs': chain_ms,
                   'comparisonNs': comparison_ns, 'comparisonMs': comparison_ns / 1e6}
        signature = sign(self.signer, receipt)
        self.store.insert('command', envelope['dispatchId'],
                          {'envelope': envelope, 'signature': body['signature'],
                           'edgePackages': body.get('edgePackages')},
                          {'status': 'VERIFIED', 'chainAnchor': anchor, 'receipt': receipt,
                           'receiptSignature': signature, 'edgeVerifications': edge_verifications})
        return {'receipt': receipt, 'signature': signature, 'edgeVerifications': edge_verifications}


class GridCommands:
    def command_targets(self):
        return {'vpps': [{'vppId': v['vppId'], 'edges': [
            {'edgeId': e['edgeId'], 'devices': e['devices']} for e in self.config['edges'] if e['vppId'] == v['vppId']
        ]} for v in self.config['vpps']]}

    def release_commands(self, body):
        require(isinstance(body, dict), 'release body must be an object')
        mode = body.get('mode', 'SINGLE')
        targets = validate_targets(self.config, body.get('targets'), mode)
        started = time.perf_counter_ns()
        release_id = new_id('REL2')
        issued_at = now_seconds()
        grid_id = self.spec['gridId']
        signer = Signer.from_file(resolve_path(self.spec['signingKey']), self.spec['keyId'])
        vpp_id = targets[0]['vppId']
        dispatch_id = new_id('CMD2')
        commands = [simulate_command(t, command_id=new_id('INS2'), dispatch_id=dispatch_id,
                                     release_id=release_id, grid_id=grid_id, issued_at=issued_at)
                    for t in targets]
        envelope = {'schemaVersion': COMMAND_BATCH_SCHEMA, 'rootRule': COMMAND_ROOT_RULE,
                    'dispatchId': dispatch_id, 'releaseId': release_id, 'gridId': grid_id,
                    'vppId': vpp_id, 'mode': mode, 'recordCount': len(commands),
                    'rootHash': command_root(commands), 'issuedAt': issued_at, 'commands': commands}
        signature = sign(signer, envelope)

        edge_packages = {}
        for edge_id, edge_cmds in _group_by_edge(commands).items():
            edge_inst = build_edge_instruction(
                release_id=release_id, dispatch_id=dispatch_id, grid_id=grid_id,
                vpp_id=vpp_id, edge_id=edge_id, issued_at=issued_at, commands=edge_cmds,
            )
            cmd_digest = compute_instruction_digest(edge_inst)
            signed_digest = build_signed_digest_payload(
                release_id=release_id, dispatch_id=dispatch_id, grid_id=grid_id,
                vpp_id=vpp_id, edge_id=edge_id, issued_at=issued_at,
                command_count=len(edge_cmds), command_digest=cmd_digest,
            )
            edge_packages[edge_id] = {
                'edgeId': edge_id,
                'commandCount': len(edge_cmds),
                'commandDigest': cmd_digest,
                'signedDigest': signed_digest,
                'digestSignature': sign(signer, signed_digest),
            }

        self.store.insert('command', dispatch_id,
                          {'envelope': envelope, 'signature': signature, 'edgePackages': edge_packages},
                          {'status': 'BUILT'})
        self.store.insert('command-release', release_id,
                          {'releaseId': release_id, 'mode': mode, 'issuedAt': issued_at,
                           'commandCount': len(targets), 'vppId': vpp_id, 'vppCount': 1,
                           'targetEdgeCount': len(edge_packages),
                           'dispatchIds': [dispatch_id]}, {'status': 'PUBLISHING'})
        result = self.deliver_commands(dispatch_id, publication_started=started)
        elapsed_ms = (time.perf_counter_ns() - started) / 1e6
        passed = result['status'] == 'VERIFIED'
        received = result.get('receivedAt') if passed else None
        receipt = result.get('receipt', {})
        self.store.update('command-release', release_id, status='VERIFIED' if passed else 'ERROR', verifiedVppCount=int(passed),
                          verifiedEdgeCount=receipt.get('verifiedEdgeCount', 0) if passed else 0,
                          edgeVerificationMs=receipt.get('edgeVerificationMs'),
                          receivedAt=received, allVerifiedAt=received,
                          publicationTotalMs=elapsed_ms, publishToReceiptMs=result.get('publishToReceiptMs'),
                          comparisonNs=receipt.get('comparisonNs'), comparisonMs=receipt.get('comparisonMs'),
                          verificationMs=receipt.get('verificationMs'), timingVersion=receipt.get('timingVersion'),
                          primaryTimingScope=receipt.get('primaryTimingScope'))
        return self.command_release(release_id)

    def verify_command_receipt(self, result, envelope, edge_packages=None):
        require(isinstance(result, dict) and isinstance(result.get('receipt'), dict), 'VPP verification receipt missing')
        receipt = result['receipt']
        vpp_spec = self.vpps[envelope['vppId']]
        verify_signature(receipt, result.get('signature'), self.spec['trustedVpps'][envelope['vppId']])
        expected = {'schemaVersion': COMMAND_RECEIPT_SCHEMA, 'dispatchId': envelope['dispatchId'],
                    'releaseId': envelope['releaseId'], 'gridId': envelope['gridId'], 'vppId': envelope['vppId'],
                    'commandCount': envelope['recordCount'], 'rootHash': envelope['rootHash'],
                    'chainRootHash': envelope['rootHash'], 'status': 'VERIFIED'}
        require(all(receipt.get(k) == value for k, value in expected.items()),
                'VPP receipt does not match command batch', 'ROOT_MISMATCH')
        valid_time(receipt.get('verifiedAt'))
        for key in ('verificationMs', 'totalVerificationMs', 'hashComputeMs', 'chainQueryMs', 'comparisonNs', 'comparisonMs'):
            value = receipt.get(key)
            require(type(value) in (int, float) and math.isfinite(value) and value >= 0, 'invalid VPP timing')
        require(type(receipt['comparisonNs']) is int and receipt['comparisonMs'] == receipt['comparisonNs'] / 1e6,
                'invalid root comparison timing')
        require(receipt.get('timingVersion') == 'ROOT-COMPARE-V1'
                and receipt.get('primaryTimingScope') == 'ROOT_EQUALITY_ONLY'
                and receipt.get('rootsEqual') is True
                and receipt['verificationMs'] == receipt['comparisonMs'], 'invalid verification timing scope')

        grouped = _group_by_edge(envelope['commands'])
        edge_verifications = result.get('edgeVerifications')
        require(isinstance(edge_verifications, list) and len(edge_verifications) == len(grouped),
                'missing edge public-key verification receipts', 'SIGNATURE_INVALID')
        require(receipt.get('targetEdgeCount') == len(grouped) and receipt.get('verifiedEdgeCount') == len(grouped),
                'not all target edge nodes verified GRID signed digest', 'SIGNATURE_INVALID')
        by_edge = {item.get('edgeId'): item for item in edge_verifications if isinstance(item, dict)}
        require(set(by_edge) == set(grouped), 'edge verification roster mismatch', 'TARGET_MISMATCH')
        for edge_id, edge_cmds in grouped.items():
            ev = by_edge[edge_id]
            expected_digest = (edge_packages or {}).get(edge_id, {}).get('commandDigest')
            if not expected_digest:
                expected_digest = compute_instruction_digest(build_edge_instruction(
                    release_id=envelope['releaseId'], dispatch_id=envelope['dispatchId'],
                    grid_id=envelope['gridId'], vpp_id=envelope['vppId'], edge_id=edge_id,
                    issued_at=envelope['issuedAt'], commands=edge_cmds,
                ))
            expected_task = {
                'taskId': identifier(ev.get('taskId')),
                'dispatchId': envelope['dispatchId'],
                'releaseId': envelope['releaseId'],
                'gridId': envelope['gridId'],
                'vppId': envelope['vppId'],
                'edgeId': edge_id,
                'commandCount': len(edge_cmds),
                'gridCommandDigest': digest(expected_digest),
            }
            verify_edge_receipt(
                {'receipt': ev.get('receipt'), 'signature': ev.get('signature')},
                expected_task=expected_task,
                trusted_edge=vpp_spec['trustedEdges'][edge_id],
                trusted_grid_key_id=self.spec['keyId'],
            )
        return receipt, edge_verifications

    def deliver_commands(self, dispatch_id, publication_started=None):
        row = self.store.get('command', dispatch_id)
        require(row is not None, 'command batch not found', 'NOT_FOUND', dispatch_id)
        if row['state'].get('status') == 'VERIFIED':
            return self.command_dispatch(dispatch_id)
        envelope = row['payload']['envelope']
        edge_packages = row['payload'].get('edgePackages') or {}
        started = time.perf_counter_ns()
        try:
            anchor = row['state'].get('chainAnchor') or self.anchors.submit(
                dispatch_id, envelope['rootHash'], envelope['recordCount'], self.spec['gridId'], COMMAND_BATCH_SCHEMA)
            self.store.update('command', dispatch_id, status='ANCHORED', chainAnchor=anchor)
            spec = self.vpps[envelope['vppId']]
            sent_at = utc_iso()
            delivery_started = time.perf_counter_ns()
            response = requests.post(f"http://127.0.0.1:{spec['port']}/api/v2/commands",
                                     json={**row['payload'], 'chainAnchor': anchor}, timeout=120)
            response_at = utc_iso()
            response_ns = time.perf_counter_ns()
            require(200 <= response.status_code < 300, f'VPP HTTP {response.status_code}', 'TARGET_MISMATCH')
            result = response.json()
            receipt, edge_verifications = self.verify_command_receipt(result, envelope, edge_packages)
            self.store.update('command', dispatch_id, status='VERIFIED', receipt=receipt,
                              receiptSignature=result['signature'], edgeVerifications=edge_verifications,
                              sentAt=sent_at, receivedAt=response_at,
                              deliveryMs=(response_ns - delivery_started) / 1e6,
                              publishToReceiptMs=(response_ns - (started if publication_started is None else publication_started)) / 1e6,
                              httpStatus=response.status_code, lastError=None)
        except (requests.RequestException, ProtocolError, ValueError) as exc:
            self.store.update('command', dispatch_id, status='ERROR', lastError=str(exc), failedAt=utc_iso())
        return self.command_dispatch(dispatch_id)

    def command_dispatch(self, dispatch_id, include_commands=True):
        row = self.store.get('command', identifier(dispatch_id))
        require(row is not None, 'command batch not found', 'NOT_FOUND', dispatch_id)
        return {**{k: v for k, v in row['payload']['envelope'].items() if include_commands or k != 'commands'},
                **({'signature': row['payload']['signature'],
                    'edgePackages': row['payload'].get('edgePackages', {})} if include_commands else {}),
                **row['state'], 'createdAt': row['createdAt']}

    def command_release(self, release_id):
        row = self.store.get('command-release', identifier(release_id))
        require(row is not None, 'command release not found', 'NOT_FOUND', release_id)
        return {**row['payload'], **row['state'], 'createdAt': row['createdAt'],
                'dispatches': [self.command_dispatch(key) for key in row['payload']['dispatchIds']]}

    def command_releases(self):
        return [{**row['payload'], **row['state'], 'createdAt': row['createdAt']}
                for row in self.store.all('command-release')]
