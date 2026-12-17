"""GRID stores its own originals and independently checks FISCO commitments."""
import json
import threading
import time

from ..common.config import data_path
from ..common.models import ProtocolError, utc_iso, new_id, validate_record
from .anchors import Anchors
from .protocol import (BATCH_SCHEMA, GROUP_SCHEMA, require, identifier, positive,
                       records_root, verify_signature, descriptor, group_root,
                       vpp_batch_id, group_id)
from .store import Store
from .command_runtime import GridCommands
from .group_verification import rebuild_batches, locate_batches


def compare_roots(computed, on_chain):
    """Time one equality operation only; tree construction and I/O are outside."""
    if computed is None or on_chain is None:
        return {'rootsEqual':None,'comparisonNs':None,'comparisonMs':None}
    started = time.perf_counter_ns()
    equal = computed == on_chain
    elapsed = time.perf_counter_ns()-started
    return {'rootsEqual':equal,'comparisonNs':elapsed,'comparisonMs':elapsed/1e6}


class GridRuntime(GridCommands):
    def __init__(self, config, anchors=None):
        self.config = config
        self.spec = config['grid']
        self.vpps = {v['vppId']: v for v in config['vpps']}
        self.anchors = anchors or Anchors(config, 'grid')
        self.store = Store(data_path(config, 'grid', 'pipeline.db'))
        self.lock = threading.RLock()

    def identity(self, payload, signature, schema):
        require(isinstance(payload, dict) and payload.get('schemaVersion') == schema, 'unsupported protocol')
        for field in ('vppId', 'sessionId'):
            identifier(payload.get(field))
        require(payload['vppId'] in self.vpps, 'unknown VPP', 'IDENTITY_NOT_ALLOWED')
        verify_signature(payload, signature, self.spec['trustedVpps'][payload['vppId']])

    def receive_batch(self, body):
        started = time.perf_counter_ns()
        require(isinstance(body, dict), 'body must be an object')
        batch = body.get('batch')
        self.identity(batch, body.get('signature'), BATCH_SCHEMA)
        bid = identifier(batch.get('batchId'))
        seq = positive(batch.get('sequence'))
        require(bid == vpp_batch_id(batch['vppId'], batch['sessionId'], seq), 'batch ID does not match round')
        records = batch.get('records')
        require(isinstance(records, list) and len(records) == 300 and batch.get('recordCount') == 300,
                'a VPP batch must contain exactly 300 records')
        allowed = {d['deviceId']: d['deviceType'] for e in self.config['edges']
                   if e['vppId'] == batch['vppId'] for d in e['devices']}
        for record in records:
            validate_record(record)
        require({r['deviceId'] for r in records} == set(allowed), 'VPP device roster mismatch', 'TARGET_MISMATCH')
        require(all(allowed[r['deviceId']] == r['deviceType'] for r in records), 'device type mismatch')
        hash_started = time.perf_counter_ns()
        root = records_root(records)
        hash_ms = (time.perf_counter_ns()-hash_started)/1e6
        require(root == batch.get('rootHash'), 'received originals do not match VPP root', 'ROOT_MISMATCH', bid)
        chain_started = time.perf_counter_ns()
        chain, receipt = self.anchors.confirm(body.get('chainAnchor'), bid, root, 300, batch['vppId'], BATCH_SCHEMA)
        chain_ms = (time.perf_counter_ns()-chain_started)/1e6
        report = {'status': 'VERIFIED', 'batchId': bid, 'vppId': batch['vppId'], 'recordCount': 300,
                  'computedRootHash': root, 'chainRootHash': chain['rootHash'], 'chainReceipt': receipt,
                  'hashComputeMs': hash_ms, 'chainQueryMs': chain_ms,
                  'verificationMs': (time.perf_counter_ns()-started)/1e6, 'verifiedAt': utc_iso()}
        with self.lock:
            self.store.insert('batch', bid, {'batch': batch, 'signature': body['signature']},
                              {'status': 'VERIFIED', 'chainAnchor': body['chainAnchor'], 'verification': report})
        return self.batch(bid, False)['verification']

    def receive_group(self, body):
        require(isinstance(body, dict), 'body must be an object')
        group = body.get('group')
        self.identity(group, body.get('signature'), GROUP_SCHEMA)
        gid = identifier(group.get('groupId'))
        start = positive(group.get('startSequence'))
        require(gid == group_id(group['vppId'], group['sessionId'], start), 'group ID mismatch')
        require(group.get('batchCount') == 40 and group.get('recordCount') == 12000
                and group.get('endSequence') == start+39, 'group count or range mismatch')
        items = group.get('batches')
        root = group_root(items)
        require(items[0]['sequence'] == start and items[0]['vppId'] == group['vppId']
                and items[0]['sessionId'] == group['sessionId'], 'group manifest identity mismatch')
        require(root == group.get('rootHash'), 'group manifest root mismatch', 'ROOT_MISMATCH', gid)
        for item in items:
            stored = self.store.get('batch', item['batchId'])
            require(stored is not None, 'GRID is missing a batch in this group', 'NOT_FOUND', item['batchId'])
            require(descriptor(stored['payload']['batch']) == descriptor(item), 'stored batch differs from manifest', 'ROOT_MISMATCH', item['batchId'])
        chain, receipt = self.anchors.confirm(body.get('chainAnchor'), gid, root, 12000, group['vppId'], GROUP_SCHEMA)
        # Receipt/manifest checks do not stand in for a full 12000-record rehash.
        self.store.insert('group', gid, {'group': group, 'signature': body['signature']},
                          {'status': 'READY', 'chainAnchor': body['chainAnchor'], 'chainReceipt': receipt,
                           'chainRootHash': chain['rootHash'], 'verification': None})
        return self.group(gid)

    def verify_group(self, gid):
        started = time.perf_counter_ns()
        row = self.store.get('group', gid)
        require(row is not None, 'group not found', 'NOT_FOUND', gid)
        group = row['payload']['group']
        items = group.get('batches')
        manifest_started = time.perf_counter_ns()
        manifest_root, manifest_error = None, None
        try:
            # Reauthenticate the stored reference on every check, before using it
            # to accuse any batch. Saved flags or saved roots alone are insufficient.
            start = positive(group.get('startSequence'))
            require(group.get('schemaVersion') == GROUP_SCHEMA and group.get('groupId') == gid
                    and group.get('vppId') in self.vpps, 'invalid group identity')
            require(gid == group_id(group['vppId'], group['sessionId'], start)
                    and group.get('batchCount') == 40 and group.get('recordCount') == 12000
                    and group.get('endSequence') == start + 39, 'invalid group range or counts')
            manifest_root = group_root(items)
            require(items[0]['sequence'] == start and items[0]['vppId'] == group['vppId']
                    and items[0]['sessionId'] == group['sessionId'], 'manifest identity differs from group')
            require(all(item['batchId'] == vpp_batch_id(item['vppId'], item['sessionId'], item['sequence'])
                        for item in items), 'manifest batch ID differs from round')
            require(manifest_root == group.get('rootHash'), 'manifest differs from declared group root')
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            manifest_error = str(exc)
        chain_started = time.perf_counter_ns()
        chain_root, chain_error = None, None
        try:
            # One group commitment read (root + publisher), never 40 per-batch reads.
            chain = self.anchors.read(gid, count=12000, subject=group['vppId'], schema=GROUP_SCHEMA)
            chain_root = chain['rootHash']
        except Exception as exc:
            chain_error = str(exc)
        chain_ms = (time.perf_counter_ns()-chain_started)/1e6
        authenticated = chain_error is None and manifest_error is None and manifest_root == chain_root
        manifest_status = 'CHAIN_ERROR' if chain_error else 'INVALID' if manifest_error else 'VERIFIED' if authenticated else 'MISMATCH'
        manifest_ms = (time.perf_counter_ns()-manifest_started)/1e6
        computed_root, rebuild_error, localization_ms = None, None, None
        hash_ms, record_count, checked_batches = 0, 0, 0
        failures, batch_checks, failed_batches = [], [], []
        if authenticated:
            hash_started = time.perf_counter_ns()
            rebuilt = rebuild_batches(self.store, items)
            computed_root, rebuild_error = rebuilt['computedRootHash'], rebuilt['rebuildError']
            record_count, checked_batches = rebuilt['recordCount'], rebuilt['batchCount']
            hash_ms = (time.perf_counter_ns()-hash_started)/1e6
            batch_checks, failed_batches, localization_ms = locate_batches(rebuilt['batches'])
            failures.extend(failed_batches)
        else:
            failures.append({'batchId': gid, 'scope': 'GROUP', 'reason': chain_error or manifest_error
                             or 'manifest differs from independently queried chain root'})
            # Preserve IDs for display only; no individual verdict from an untrusted reference.
            for item in items if isinstance(items, list) else []:
                if isinstance(item, dict):
                    batch_checks.append({'batchId': item.get('batchId'), 'sequence': item.get('sequence'),
                                         'computedRootHash': None, 'expectedRootHash': item.get('rootHash'),
                                         'status': 'UNVERIFIED', 'matches': None, 'canView': False,
                                         'reason': 'manifest is not authenticated against the chain'})
        comparison = compare_roots(computed_root, chain_root)
        if authenticated and (comparison['rootsEqual'] is not True or rebuild_error):
            failures.append({'batchId': gid, 'scope': 'GROUP', 'reason': rebuild_error
                             or 'group root differs from independently queried chain root'})
        total_ms = (time.perf_counter_ns()-started)/1e6
        traceability = {
            'mechanism': 'TWO-STAGE-ANCHOR-BATCH-TRACE-V2',
            'granularity': 'BATCH_LEVEL_300_RECORDS',
            'totalRecords': 12000,
            'totalBatches': 40,
            'groupRootMatched': comparison['rootsEqual'],
            'manifestAuthenticated': authenticated,
            'triggered': bool(authenticated and failed_batches),
            'tracedFailedBatchCount': len(failed_batches) if authenticated else None,
            'tracedFailedSequences': [b['sequence'] for b in failed_batches] if authenticated else [],
            'tracedFailedBatchIds': [b['batchId'] for b in failed_batches] if authenticated else [],
            'steps': [
                {'step': 1, 'name': '保留两次上链存证', 'detail': '边缘数据包首次上链（EDGE-ROOT-V2）+ VPP 业务批次/聚合根二次上链（VPP-ROOT-V2 / VPP-GROUP-ROOT-V2）'},
                {'step': 2, 'name': '万条聚合根总比对', 'detail': '从本地 12,000 条原始记录重算两级根 R′，与独立读链取得的聚合根 R 进行一次相等性比对'},
                {'step': 3, 'name': '出错批次追溯定位', 'detail': '当总根不一致时，基于链上认证的 40 批清单逐批比对根哈希，无需逐条排查万条记录即可直接定位出错批次'},
            ],
        }
        report = {'verificationId': new_id('CHECK2'), 'groupId': gid, 'vppId': group.get('vppId'),
                  'status': 'ERROR' if chain_error else ('FAIL' if failures else 'PASS'),
                  'batchCount': checked_batches, 'recordCount': record_count,
                  'sessionId': group.get('sessionId'), 'expectedBatchCount': 40, 'expectedRecordCount': 12000,
                  'computedRootHash': computed_root, 'chainRootHash': chain_root,
                  'hashComputeMs': hash_ms, 'chainQueryMs': chain_ms,
                  'verificationMs':comparison['comparisonMs'],'totalVerificationMs':total_ms,
                  **comparison,'timingVersion':'ROOT-COMPARE-V1',
                  'primaryTimingScope':'ROOT_EQUALITY_ONLY','verifiedAt': utc_iso(),
                  'manifestRootHash': manifest_root, 'manifestAuthenticated': authenticated,
                  'manifestStatus': manifest_status, 'manifestError': manifest_error,
                  'manifestAuthenticationMs': manifest_ms, 'chainReadCount': 1, 'chainReadScope': 'GROUP_ONLY',
                  'localizationVersion': 'AUTHENTICATED-MANIFEST-V1',
                  'localizationStatus': 'COMPLETE' if authenticated else 'UNAVAILABLE',
                  'localizationMs': localization_ms, 'failedBatches': failed_batches,
                  'failedBatchCount': len(failed_batches) if authenticated else None,
                  'matchedBatchCount': 40-len(failed_batches) if authenticated else None,
                  'batchChecks':batch_checks,'failures': failures, 'chainError': chain_error,
                  'traceability': traceability,
                  'simulatedTamper': self.store.setting('group-tampered:' + gid) or []}
        self.store.insert('verification', report['verificationId'], report)
        self.store.update('group', gid, status=report['status'], verification=report)
        return report

    def simulate_group_tamper(self, gid, body=None):
        """Reversibly perturb selected 300-record batch(es) on GRID to demonstrate batch traceability."""
        body = body or {}
        row = self.store.get('group', identifier(gid))
        require(row is not None, 'group not found', 'NOT_FOUND', gid)
        group = row['payload']['group']
        items = group.get('batches') or []
        require(len(items) == 40, 'group manifest incomplete')
        requested = body.get('sequences')
        if requested is None:
            # Default to the 17th batch within this 40-batch group
            targets = [items[16]]
        else:
            require(isinstance(requested, list) and 1 <= len(requested) <= 10, 'select 1..10 batches to simulate anomaly')
            by_seq = {item['sequence']: item for item in items}
            by_offset = {idx + 1: item for idx, item in enumerate(items)}
            targets = []
            seen = set()
            for seq in requested:
                require(type(seq) is int, 'batch sequence must be integer')
                item = by_seq.get(seq) or by_offset.get(seq)
                require(item is not None, f'batch sequence {seq} not in group', 'NOT_FOUND')
                if item['batchId'] not in seen:
                    seen.add(item['batchId'])
                    targets.append(item)
        with self.lock:
            active = {entry['batchId']: entry for entry in (self.store.setting('group-tampered:' + gid) or [])}
            for item in targets:
                bid = item['batchId']
                backup_key = 'tamper-backup:' + bid
                with self.store.connect() as conn:
                    raw_row = conn.execute('SELECT input FROM objects WHERE kind=? AND id=?', ('batch', bid)).fetchone()
                    require(raw_row is not None, 'batch originals missing on GRID', 'NOT_FOUND', bid)
                    raw_input = raw_row[0]
                if self.store.setting(backup_key) is None:
                    self.store.set_setting(backup_key, raw_input)
                payload = json.loads(self.store.setting(backup_key))
                orig_val = payload['batch']['records'][0]['value']
                tampered_val = round(float(orig_val) + 88.888, 3)
                payload['batch']['records'][0]['value'] = tampered_val
                with self.store.connect() as conn:
                    conn.execute('UPDATE objects SET input=? WHERE kind=? AND id=?',
                                 (json.dumps(payload, ensure_ascii=False), 'batch', bid))
                active[bid] = {
                    'batchId': bid,
                    'sequence': item['sequence'],
                    'tamperedAt': utc_iso(),
                    'note': f'模拟批次数据篡改（首条功率 {orig_val} → {tampered_val} kW）',
                }
            tampered_list = sorted(active.values(), key=lambda x: x['sequence'])
            self.store.set_setting('group-tampered:' + gid, tampered_list)
        return self.verify_group(gid)

    def restore_group_originals(self, gid):
        """Restore pristine backed-up 300-record batches on GRID and re-verify."""
        row = self.store.get('group', identifier(gid))
        require(row is not None, 'group not found', 'NOT_FOUND', gid)
        items = row['payload']['group'].get('batches') or []
        with self.lock:
            for item in items:
                bid = item['batchId']
                backup_key = 'tamper-backup:' + bid
                original_input = self.store.setting(backup_key)
                if original_input is not None:
                    with self.store.connect() as conn:
                        conn.execute('UPDATE objects SET input=? WHERE kind=? AND id=?',
                                     (original_input, 'batch', bid))
                        conn.execute('DELETE FROM settings WHERE key=?', (backup_key,))
            with self.store.connect() as conn:
                conn.execute('DELETE FROM settings WHERE key=?', ('group-tampered:' + gid,))
        return self.verify_group(gid)

    def batch(self, bid, include_records=True):
        row = self.store.get('batch', bid)
        require(row is not None, 'batch not found', 'NOT_FOUND', bid)
        batch = row['payload']['batch']
        return {**{k: v for k, v in batch.items() if include_records or k not in ('records', 'edgePackets')},
                **({'signature':row['payload']['signature'],
                    'deviceOrigins':{d['deviceId']:e['edgeId'] for e in self.config['edges']
                                     if e['vppId']==batch['vppId'] for d in e['devices']}} if include_records else {}),
                **row['state'], 'createdAt': row['createdAt']}

    def group(self, gid):
        row = self.store.get('group', gid)
        require(row is not None, 'group not found', 'NOT_FOUND', gid)
        return {**row['payload']['group'], 'signature':row['payload']['signature'],
                **row['state'], 'simulatedTamper': self.store.setting('group-tampered:' + gid) or [],
                'createdAt': row['createdAt']}

    def state(self, vpp_id=None):
        batches = [r for r in self.store.all('batch', ('batch.records', 'batch.edgePackets'))
                   if vpp_id is None or r['payload']['batch']['vppId'] == vpp_id]
        groups = [r for r in self.store.all('group') if vpp_id is None or r['payload']['group']['vppId'] == vpp_id]
        return {'vppId': vpp_id, 'batchCount': len(batches), 'recordCount': sum(r['payload']['batch']['recordCount'] for r in batches),
                'groupCount': len(groups), 'verifiedGroupCount': sum(r['state']['status'] == 'PASS' for r in groups),
                'registryAddress': self.anchors.address, 'rpcUrl': self.anchors.client.rpc_url}
