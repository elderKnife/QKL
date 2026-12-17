"""Rehash GRID originals once, then locate batches against an authenticated manifest."""
import time

from .protocol import BATCH_SCHEMA, descriptor, group_root, records_root


def rebuild_batches(store, items):
    """One database snapshot and at most one record-tree rebuild per batch."""
    rows = store.get_many('batch', [item['batchId'] for item in items])
    results, rebuilt = [], []
    record_count, checked_batches = 0, 0
    for item in items:
        result = {'batchId': item['batchId'], 'sequence': item['sequence'],
                  'vppId': item['vppId'], 'sessionId': item['sessionId'],
                  'recordCount': item['recordCount'], 'expectedRootHash': item['rootHash'],
                  'computedRootHash': None, 'actualRecordCount': 0, 'canView': False,
                  'metadataMatches': False, 'dataError': None}
        row = rows.get(item['batchId'])
        if row is None:
            result['dataStatus'] = 'MISSING_DATA'
            result['dataError'] = 'GRID is missing this batch of originals'
        elif row.get('readError'):
            result['dataStatus'] = 'UNREADABLE_DATA'
            result['dataError'] = row['readError']
        else:
            checked_batches += 1
            try:
                batch = row['payload']['batch']
                raw = batch['records']
                if not isinstance(raw, list):
                    raise ValueError('batch records must be a list')
                result['actualRecordCount'] = len(raw)
                record_count += len(raw)
                # Never substitute the saved batch root for hashing the originals.
                result['computedRootHash'] = records_root(raw)
                result['canView'] = True
                result['metadataMatches'] = batch.get('schemaVersion') == BATCH_SCHEMA and all(
                    batch.get(key) == item[key] for key in ('batchId', 'vppId', 'sessionId', 'sequence', 'recordCount'))
                fresh = {**descriptor(batch), 'rootHash': result['computedRootHash'], 'recordCount': len(raw)}
                rebuilt.append(fresh)
                result['dataStatus'] = 'REBUILT'
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                result['canView'] = False
                result['dataStatus'] = 'INVALID_DATA'
                result['dataError'] = str(exc)
        results.append(result)
    try:
        root, error = group_root(rebuilt), None
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        root, error = None, str(exc)
    return {'batches': results, 'computedRootHash': root, 'rebuildError': error,
            'recordCount': record_count, 'batchCount': checked_batches}


def locate_batches(rebuilt):
    """Only local checks on already computed roots; no hashing or chain queries."""
    started = time.perf_counter_ns()
    checks, failures = [], []
    for result in rebuilt:
        issues = []
        if result['dataStatus'] != 'REBUILT':
            issues.append(result['dataStatus'])
        else:
            if result['actualRecordCount'] != result['recordCount']:
                issues.append('COUNT_MISMATCH')
            if not result['metadataMatches']:
                issues.append('METADATA_MISMATCH')
            if result['computedRootHash'] != result['expectedRootHash']:
                issues.append('ROOT_MISMATCH')
        status = issues[0] if issues else 'PASS'
        reason = result['dataError'] or ('recomputed batch differs from authenticated manifest' if issues else None)
        check = {**{k: v for k, v in result.items() if k not in ('dataStatus', 'dataError', 'metadataMatches')},
                 'status': status, 'issues': issues, 'matches': not issues, 'reason': reason}
        checks.append(check)
        if issues:
            failures.append({**check, 'reason': reason})
    elapsed_ms = (time.perf_counter_ns() - started) / 1e6
    return checks, failures, elapsed_ms
