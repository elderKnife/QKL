<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { Row } from './api'

const props = defineProps<{
  anchor: Row | null | undefined
  title?: string
  compact?: boolean
}>()

const timeline = computed<Row[]>(() => Array.isArray(props.anchor?.stageTimeline) ? props.anchor!.stageTimeline : [])
const startKey = ref('t3')
const endKey = ref('t4')

function syncDefaults(nodes: Row[]) {
  if (!nodes.length) return
  const keys = new Set(nodes.map(n => String(n.key)))
  if (!keys.has(startKey.value)) {
    startKey.value = keys.has('t3') ? 't3' : keys.has('t1') ? 't1' : String(nodes[0]!.key)
  }
  if (!keys.has(endKey.value)) {
    endKey.value = keys.has('t4') ? 't4' : keys.has('t7') ? 't7' : String(nodes[nodes.length - 1]!.key)
  }
}

watch(timeline, nodes => syncDefaults(nodes), { immediate: true })

const byKey = computed(() => new Map<string, Row>(timeline.value.map(n => [String(n.key), n])))

const selectedDeltaMs = computed<number | null>(() => {
  const s = byKey.value.get(startKey.value)
  const e = byKey.value.get(endKey.value)
  if (!s || !e || typeof s.epochNs !== 'number' || typeof e.epochNs !== 'number') return null
  return (e.epochNs - s.epochNs) / 1_000_000
})

const presets = computed(() => {
  const keys = new Set(timeline.value.map(n => String(n.key)))
  const list: Array<{ label: string; s: string; e: string }> = []
  if (keys.has('t3') && keys.has('t4')) list.push({ label: 't4 − t3（签名后纯 RPC 提交入池）', s: 't3', e: 't4' })
  if (keys.has('t1') && keys.has('t4')) list.push({ label: 't4 − t1（组装 + 签名 + RPC 入池）', s: 't1', e: 't4' })
  if (keys.has('t3') && keys.has('t_block')) list.push({ label: 't_block − t3（签名至区块头打包时间）', s: 't3', e: 't_block' })
  if (keys.has('t4') && keys.has('t6')) list.push({ label: 't6 − t4（RPC 入池至合约状态可读）', s: 't4', e: 't6' })
  if (keys.has('t1') && keys.has('t7')) list.push({ label: 't7 − t1（交易准备至合约与发布者确认）', s: 't1', e: 't7' })
  if (keys.has('t0') && keys.has('t8')) list.push({ label: 't8 − t0（全流程含回执事件拉取）', s: 't0', e: 't8' })
  return list
})

function pickPreset(s: string, e: string) {
  startKey.value = s
  endKey.value = e
}

const fmtMs = (v: unknown, digits = 3) => typeof v === 'number' && Number.isFinite(v) ? v.toFixed(digits) + ' ms' : '—'
const fmtEpochMs = (v: unknown) => typeof v === 'number' && Number.isFinite(v) ? v.toFixed(3) : '—'
</script>

<template>
  <section class="ts-inspector" :class="{ compact }">
    <div class="ts-header">
      <div>
        <h4>{{ title || '单次上链各阶段时间节点时间戳' }}</h4>
        <p>完整拉出单次上链各阶段原始时间戳（高精度毫秒值），可自由选择任意两段 t 计算差值 Δt 以核对 ≤ 100 ms 指标。</p>
      </div>
      <span v-if="timeline.length && selectedDeltaMs !== null" class="badge" :class="selectedDeltaMs >= 0 && selectedDeltaMs <= 100 ? 'pass' : 'pending'">
        当前所选 Δt：{{ fmtMs(selectedDeltaMs) }} {{ selectedDeltaMs >= 0 && selectedDeltaMs <= 100 ? '（≤ 100 ms）' : '（> 100 ms）' }}
      </span>
    </div>

    <template v-if="timeline.length">
      <div class="ts-calc-box">
        <div class="ts-selectors">
          <label>
            <span>起点 t<sub>start</sub></span>
            <select v-model="startKey">
              <option v-for="node in timeline" :key="'s-' + node.key" :value="node.key">{{ node.label }}</option>
            </select>
          </label>
          <label>
            <span>终点 t<sub>end</sub></span>
            <select v-model="endKey">
              <option v-for="node in timeline" :key="'e-' + node.key" :value="node.key">{{ node.label }}</option>
            </select>
          </label>
          <div class="ts-result-card">
            <span>两段时间戳差值（{{ endKey }} − {{ startKey }}）</span>
            <strong :class="selectedDeltaMs !== null && selectedDeltaMs >= 0 && selectedDeltaMs <= 100 ? 'ts-ok' : 'ts-warn'">
              {{ fmtMs(selectedDeltaMs) }}
            </strong>
            <small v-if="byKey.get(startKey) && byKey.get(endKey)">
              {{ fmtEpochMs(byKey.get(endKey)?.epochMs) }} − {{ fmtEpochMs(byKey.get(startKey)?.epochMs) }} ms
            </small>
          </div>
        </div>
        <div v-if="presets.length" class="ts-presets">
          <span class="ts-preset-title">常用区间速选：</span>
          <span
            v-for="p in presets"
            :key="p.s + '-' + p.e"
            class="ts-preset-chip"
            :class="{ active: startKey === p.s && endKey === p.e }"
            tabindex="0"
            @click="pickPreset(p.s, p.e)"
            @keydown.enter.prevent="pickPreset(p.s, p.e)"
          >{{ p.label }}</span>
        </div>
      </div>

      <div class="table-wrap">
        <table class="ts-table">
          <thead>
            <tr>
              <th>节点</th>
              <th>阶段说明</th>
              <th>北京时间（精确到 0.001 ms）</th>
              <th>Unix 毫秒时间戳（epochMs）</th>
              <th>距 t0 偏移</th>
              <th>相邻阶段差值</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="node in timeline"
              :key="node.key"
              :class="{
                'ts-row-start': node.key === startKey,
                'ts-row-end': node.key === endKey
              }"
            >
              <td><code>{{ node.key }}</code></td>
              <td>{{ String(node.label).replace(/^t[a-z0-9_]+\s*·\s*/i, '') }}</td>
              <td class="timing">{{ node.beijingTime }}</td>
              <td class="timing"><code>{{ fmtEpochMs(node.epochMs) }}</code></td>
              <td class="timing">{{ typeof node.offsetFromT0Ms === 'number' ? '+' + node.offsetFromT0Ms.toFixed(3) + ' ms' : '—' }}</td>
              <td class="timing">{{ typeof node.stepDeltaMs === 'number' ? fmtMs(node.stepDeltaMs) : '区块头时间' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
    <div v-else class="ts-legacy-note">
      该记录为本次升级前生成的历史存证，未记录分段 t0～t8 原始时间戳；点击“单轮采样”或发布一条新指令后，即可在此查看最新上链交易的各个时间节点时间戳与 Δt 差值。
    </div>
  </section>
</template>
