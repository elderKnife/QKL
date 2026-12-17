"""Root-only FISCO anchoring with signer binding and receipt event checks."""
import copy
from datetime import datetime, timezone, timedelta
import time

from ..chain.factory import build_registry
from ..chain.client import ChainClient, DatatypeParser
from ..common.models import ProtocolError, utc_now_ms
from .protocol import require

_BJ_TZ = timezone(timedelta(hours=8))


def _format_wall_ns(ns):
    if not isinstance(ns, int):
        return {'epochNs': None, 'epochMs': None, 'iso': None, 'beijingTime': None}
    sec, rem_ns = divmod(ns, 1_000_000_000)
    us = rem_ns // 1000
    dt_utc = datetime.fromtimestamp(sec, tz=timezone.utc).replace(microsecond=us)
    dt_bj = dt_utc.astimezone(_BJ_TZ)
    return {
        'epochNs': ns,
        'epochMs': round(ns / 1_000_000, 3),
        'iso': dt_utc.strftime('%Y-%m-%dT%H:%M:%S.') + f'{us:06d}Z',
        'beijingTime': dt_bj.strftime('%Y-%m-%d %H:%M:%S.') + f'{us // 1000:03d}.{us % 1000:03d}',
    }


def _build_stage_timeline(raw_ns, block_timestamp_ms=None):
    specs = [
        ('t0', 'submit_enter', 't0 · 上链请求进入（幂等预检前）', raw_ns.get('t0_submit_enter_ns')),
        ('t1', 'tx_prepare', 't1 · 预检完成 / 开始组装交易', raw_ns.get('t1_tx_prepare_ns')),
        ('t2', 'abi_encoded', 't2 · ABI 编码与 BlockLimit 就绪（签名前）', raw_ns.get('t2_abi_encoded_ns')),
        ('t3', 'tx_signed', 't3 · 本地私钥签名完成（RPC 广播前）', raw_ns.get('t3_tx_signed_ns')),
        ('t4', 'rpc_ack', 't4 · RPC 节点接收并返回 txHash（入池完成）', raw_ns.get('t4_rpc_ack_ns')),
        ('t5', 'poll_start', 't5 · 首次查询合约已提交状态开始', raw_ns.get('t5_poll_start_ns')),
        ('t6', 'state_visible', 't6 · 合约状态可读（PBFT 共识落块可见）', raw_ns.get('t6_state_visible_ns')),
        ('t7', 'publisher_verified', 't7 · 发布者身份核验完成（上链确认终点）', raw_ns.get('t7_publisher_verified_ns')),
        ('t8', 'receipt_verified', 't8 · 交易回执及事件拉取核验完成', raw_ns.get('t8_receipt_verified_ns')),
    ]
    timeline = []
    by_key = {}
    base_ns = next((ns for _, _, _, ns in specs if isinstance(ns, int)), None)
    prev_ns = None
    for key, code, label, ns in specs:
        if not isinstance(ns, int):
            continue
        formatted = _format_wall_ns(ns)
        node = {
            'key': key,
            'code': code,
            'label': label,
            **formatted,
            'offsetFromT0Ms': round((ns - base_ns) / 1_000_000, 3) if base_ns is not None else 0.0,
            'stepDeltaMs': round((ns - prev_ns) / 1_000_000, 3) if prev_ns is not None else 0.0,
            'precision': 'ns',
        }
        timeline.append(node)
        by_key[key] = node
        prev_ns = ns

    if isinstance(block_timestamp_ms, int) and block_timestamp_ms > 0:
        block_ns = block_timestamp_ms * 1_000_000
        dt_utc = datetime.fromtimestamp(block_timestamp_ms / 1000, tz=timezone.utc)
        dt_bj = dt_utc.astimezone(_BJ_TZ)
        ms_part = block_timestamp_ms % 1000
        block_node = {
            'key': 't_block',
            'code': 'chain_block_timestamp',
            'label': 't_block · 链内区块头共识时间戳（block.timestamp，毫秒精度）',
            'epochNs': block_ns,
            'epochMs': float(block_timestamp_ms),
            'iso': dt_utc.strftime('%Y-%m-%dT%H:%M:%S.') + f'{ms_part:03d}Z',
            'beijingTime': dt_bj.strftime('%Y-%m-%d %H:%M:%S.') + f'{ms_part:03d}',
            'offsetFromT0Ms': round((block_ns - base_ns) / 1_000_000, 3) if base_ns is not None else None,
            'stepDeltaMs': None,
            'precision': 'ms',
        }
        timeline.append(block_node)
        by_key['t_block'] = block_node

    def delta(end_k, start_k):
        a, b = by_key.get(end_k), by_key.get(start_k)
        if not a or not b or a['epochNs'] is None or b['epochNs'] is None:
            return None
        return round((a['epochNs'] - b['epochNs']) / 1_000_000, 3)

    candidates = {
        't4_minus_t3_rpcSendMs': delta('t4', 't3'),
        't3_minus_t2_localSignMs': delta('t3', 't2'),
        't4_minus_t1_txBuildSignRpcMs': delta('t4', 't1'),
        't6_minus_t4_rpcToStateVisibleMs': delta('t6', 't4'),
        't6_minus_t1_txToStateVisibleMs': delta('t6', 't1'),
        't7_minus_t1_txToConfirmedMs': delta('t7', 't1'),
        't8_minus_t0_fullSubmitToReceiptMs': delta('t8', 't0'),
    }
    if 't_block' in by_key:
        candidates['tBlock_minus_t3_signToBlockHeaderMs'] = delta('t_block', 't3')
        candidates['tBlock_minus_t4_rpcAckToBlockHeaderMs'] = delta('t_block', 't4')
    return timeline, by_key, candidates


class Anchors:
    def __init__(self, config, role, rpc_node=None):
        self.config = config
        self.client, self.registry = build_registry(config,role,rpc_node)
        self.parser = DatatypeParser()
        self.parser.set_abi(self.registry.abi)

    @property
    def address(self):
        return self.registry.address

    def read(self, batch_id, root=None, count=None, subject=None, schema=None, *, observed_batch=None):
        batch = observed_batch if observed_batch is not None else self.registry.get_batch(batch_id)
        require(batch is not None,'batch is not on chain','ROOT_MISMATCH',batch_id)
        info = batch.to_dict()
        publisher = self.client.call(self.address,self.registry.abi,'getPublisher',[batch_id])[0]
        info['publisher'] = str(publisher)
        checks = (('rootHash',root),('recordCount',count),('vppId',subject),('schemaVersion',schema))
        for field, expected in checks:
            if expected is not None:
                require(info[field]==expected,f'on-chain {field} mismatch','ROOT_MISMATCH',batch_id)
        expected_address = self.config['subjects'].get(subject or info['vppId'])
        require(expected_address and str(publisher).lower()==expected_address.lower(),'on-chain publisher mismatch','IDENTITY_NOT_ALLOWED',batch_id)
        return info

    def receipt(self, anchor, batch_id, root, count, subject, schema, *, raw_receipt=None):
        tx_hash = anchor.get('txHash')
        if not tx_hash:
            require(anchor.get('recovered') is True,'missing transaction hash','TX_OUTCOME_UNKNOWN',batch_id)
            return {'status':'RECOVERED','txHash':None,'blockNumber':None}
        require(isinstance(tx_hash,str) and len(tx_hash)==66 and tx_hash.startswith('0x'), 'invalid transaction hash')
        try:
            raw = raw_receipt if raw_receipt is not None else self.client.get_receipt(tx_hash)
        except ProtocolError:
            if anchor.get('confirmationMethod')=='CHAIN_STATE':
                return {'status':'NOT_AVAILABLE','txHash':tx_hash,'blockNumber':None,
                        'note':'committed root independently verified; transaction receipt unavailable'}
            raise
        if raw is None and anchor.get('confirmationMethod')=='CHAIN_STATE':
            return {'status':'NOT_AVAILABLE','txHash':tx_hash,'blockNumber':None,
                    'note':'committed root independently verified; transaction receipt not yet returned'}
        require(isinstance(raw,dict) and raw.get('transactionHash','').lower()==tx_hash.lower(),'receipt not found','TX_OUTCOME_UNKNOWN',batch_id)
        status = raw.get('status')
        try:
            status_code = int(status,16) if isinstance(status,str) else int(status) if type(status) is int else -1
        except ValueError:
            status_code = -1
        require(status_code==0,'transaction execution failed','ROOT_MISMATCH',batch_id)
        require(str(raw.get('to','')).lower()==self.address.lower(),'receipt targets another contract','ROOT_MISMATCH',batch_id)
        require(str(raw.get('from','')).lower()==self.config['subjects'][subject].lower(),'receipt sender mismatch','IDENTITY_NOT_ALLOWED',batch_id)
        events = self.parser.parse_event_logs(copy.deepcopy(raw.get('logs',[])))
        matched = False
        for event in events:
            if event.get('eventname')!='BatchRegistered':
                continue
            args = event['eventdata']
            event_root = args[1].hex() if isinstance(args[1],bytes) else str(args[1]).removeprefix('0x')
            if args[0]==batch_id and event_root==root and int(args[2])==count and args[4]==subject and args[5]==schema and str(args[6]).lower()==self.config['subjects'][subject].lower():
                matched = True
        require(matched,'receipt event does not match this batch','ROOT_MISMATCH',batch_id)
        block = raw.get('blockNumber')
        block = int(block,16) if isinstance(block,str) else block
        require(type(block) is int,'missing transaction block','TX_OUTCOME_UNKNOWN',batch_id)
        return {'status':'PASS','txHash':tx_hash,'blockNumber':block,'receiptStatus':status,'from':raw.get('from'),'to':raw.get('to')}

    def confirm(self, anchor, batch_id, root, count, subject, schema):
        require(isinstance(anchor,dict) and anchor.get('registryAddress')==self.address,'unexpected registry address','ROOT_MISMATCH',batch_id)
        chain = self.read(batch_id,root,count,subject,schema)
        receipt = self.receipt(anchor,batch_id,root,count,subject,schema)
        return chain,receipt

    def submit(self, batch_id, root, count, subject, schema):
        t0_submit_enter_ns = time.time_ns()
        recovered = {'status':'CONFIRMED','txHash':None,'blockNumber':None,
                     'registryAddress':self.address,'receiptLatencyMs':None,
                     'commitLatencyMs':None,'broadcastLatencyMs':None,'recovered':True,
                     'confirmationMethod':'RECOVERED_CHAIN_STATE','timingVersion':'CHAIN-STATE-V1'}
        existing = self.registry.get_batch(batch_id)
        if existing:
            self.read(batch_id,root,count,subject,schema)
            return recovered
        t1_pre_broadcast_ns = time.time_ns()
        try:
            submitted = self.registry.broadcast_batch(batch_id,root,count,utc_now_ms(),subject,schema)
        except ProtocolError:
            existing = self.registry.get_batch(batch_id)
            if existing:
                self.read(batch_id,root,count,subject,schema)
                return recovered
            raise ProtocolError('TX_OUTCOME_UNKNOWN','submission outcome unknown; retry with the same batchId',object_id=batch_id,retryable=True)
        t4_post_broadcast_ns = time.time_ns()

        # FISCO eth_call reads committed state. A returned tx hash or a tx-pool
        # entry alone never satisfies this check. Polling granularity is real
        # measurement overhead and is explicitly included in commitLatencyMs.
        options = self.config.get('chain',{}).get('confirmation',{})
        interval = max(.005, float(options.get('pollIntervalMs',20))/1000)
        timeout = max(.1, float(options.get('timeoutSeconds',15)))
        deadline = time.monotonic()+timeout
        polls = 0
        t5_poll_start_ns = time.time_ns()
        t6_state_visible_ns = None
        while True:
            batch = self.registry.get_batch(batch_id)
            polls += 1
            if batch is not None:
                t6_state_visible_ns = time.time_ns()
                self.read(batch_id,root,count,subject,schema,observed_batch=batch)
                confirmed_ns = time.perf_counter_ns()
                t7_publisher_verified_ns = time.time_ns()
                break
            remaining = deadline-time.monotonic()
            if remaining<=0:
                raise ProtocolError('TX_OUTCOME_UNKNOWN',
                                    f'no matching committed root before timeout; txHash={submitted.tx_hash}; retry with the same batchId',
                                    object_id=batch_id,retryable=True)
            time.sleep(min(interval,remaining))

        anchor = {'status':'CONFIRMED','txHash':submitted.tx_hash,'blockNumber':None,
                  'registryAddress':self.address,'receiptLatencyMs':None,'recovered':False,
                  'commitLatencyMs':(confirmed_ns-submitted.started_ns)/1e6,
                  'broadcastLatencyMs':submitted.broadcast_latency_ms,
                  'confirmationMethod':'CHAIN_STATE','timingVersion':'CHAIN-STATE-V1',
                  'confirmationPollIntervalMs':interval*1000,'confirmationPollCount':polls}
        # Additional receipt evidence is acquired after stopping the on-chain
        # confirmation clock. Missing receipts do not downgrade committed state.
        try:
            raw = self.client.get_receipt(submitted.tx_hash)
        except ProtocolError:
            raw = None
        t8_receipt_verified_ns = None
        block_timestamp_ms = None
        if raw is not None:
            anchor['receiptLatencyMs']=(time.perf_counter_ns()-submitted.started_ns)/1e6
            proof = self.receipt(anchor,batch_id,root,count,subject,schema,raw_receipt=raw)
            anchor['blockNumber']=proof['blockNumber']
            anchor['receiptStatus']=proof['status']
            t8_receipt_verified_ns = time.time_ns()
            if isinstance(self.client, ChainClient) and type(anchor['blockNumber']) is int:
                block_timestamp_ms = self.client.get_block_timestamp(anchor['blockNumber'])
        else:
            anchor['receiptStatus']='NOT_AVAILABLE'

        sdk_stages = getattr(submitted, 'stage_timestamps', None) or {}
        raw_stage_ns = {
            't0_submit_enter_ns': t0_submit_enter_ns,
            't1_tx_prepare_ns': sdk_stages.get('t1_tx_prepare_ns', t1_pre_broadcast_ns),
            't2_abi_encoded_ns': sdk_stages.get('t2_abi_encoded_ns', t1_pre_broadcast_ns),
            't3_tx_signed_ns': sdk_stages.get('t3_tx_signed_ns', t1_pre_broadcast_ns),
            't4_rpc_ack_ns': sdk_stages.get('t4_rpc_ack_ns', t4_post_broadcast_ns),
            't5_poll_start_ns': t5_poll_start_ns,
            't6_state_visible_ns': t6_state_visible_ns,
            't7_publisher_verified_ns': t7_publisher_verified_ns,
            't8_receipt_verified_ns': t8_receipt_verified_ns,
        }
        timeline, by_key, candidates = _build_stage_timeline(raw_stage_ns, block_timestamp_ms)
        anchor['chainBlockTimestampMs'] = block_timestamp_ms
        anchor['stageTimeline'] = timeline
        anchor['stageTimestamps'] = by_key
        anchor['candidateLatenciesMs'] = candidates
        return anchor
