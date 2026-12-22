<!--
  智能预测（真实公开数据集驱动）
  ==============================
  两项基于真实历史数据的时序预测模型：

  1. 路段短时车流量预测（Caltrans PeMS08 真实高速 5 分钟流量/车速）
     - GRU + 历史均值（HA）残差预测未来 15 / 30 / 60 分钟饱和度与拥堵等级
  2. 路段历史事故数量预测（NYPD 2015–2025 真实路段月度事故统计）
     - GRU + 季节/近期先验残差预测未来 1 / 3 / 6 个月事故数量与风险等级
-->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

import { mlApi } from '@/api'
import { describeError } from '@/api/client'
import { CONGESTION_COLOR, CONGESTION_LABEL } from '@/types/api'
import { formatServerTime, parseServerTime } from '@/utils/time'
import type {
  AccidentForecastResponse,
  AccidentMetricsResponse,
  AccidentRiskLevel,
  FlowForecastResponse,
  FlowMetricsResponse,
  MlStatusResponse,
  RoadAccidentForecast,
  RoadFlowForecast,
} from '@/types/api'

const tab = ref<'flow' | 'accident'>('flow')

const status = ref<MlStatusResponse | null>(null)
const forecastData = ref<FlowForecastResponse | null>(null)
const flowMetrics = ref<FlowMetricsResponse | null>(null)
const accidentForecastData = ref<AccidentForecastResponse | null>(null)
const accidentMetrics = ref<AccidentMetricsResponse | null>(null)

const loading = ref(true)
const error = ref('')
const trainError = ref('')
const selectedFlowRoadId = ref('')
const selectedAccRoadId = ref('')
const showBaselines = ref(true)

let pollTimer: ReturnType<typeof setInterval> | null = null
let unmounted = false

function formatTrainedTime(value?: string | null): string {
  return value ? formatServerTime(value) : '—'
}

function formatClock(value?: string | null): string {
  const parsed = parseServerTime(value)
  if (!parsed) return value?.slice(11, 16) ?? ''
  return parsed.toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit' })
}

const flowRoads = computed(() => forecastData.value?.items ?? [])
const selectedFlowRoad = computed<RoadFlowForecast | null>(() => {
  if (!flowRoads.value.length) return null
  return flowRoads.value.find((r) => r.roadId === selectedFlowRoadId.value) ?? flowRoads.value[0] ?? null
})

const accRoads = computed(() => accidentForecastData.value?.items ?? [])
const selectedAccRoad = computed<RoadAccidentForecast | null>(() => {
  if (!accRoads.value.length) return null
  return accRoads.value.find((r) => r.roadId === selectedAccRoadId.value) ?? accRoads.value[0] ?? null
})

const training = computed(() => status.value?.training ?? null)
const isTraining = computed(() => !!training.value?.running)

const RISK_COLOR: Record<AccidentRiskLevel, string> = {
  low: 'var(--ok)',
  medium: 'var(--warn)',
  high: 'var(--orange)',
  critical: 'var(--danger)',
}

const TREND_LABEL: Record<string, string> = {
  rising: '↑ 上升',
  falling: '↓ 下降',
  stable: '→ 平稳',
}

// ------------------------------------------------------------------ 公共 SVG 尺寸

const CHART_W = 720
const CHART_H = 260
const PAD = { top: 20, right: 20, bottom: 34, left: 48 }
const PLOT_W = CHART_W - PAD.left - PAD.right
const PLOT_H = CHART_H - PAD.top - PAD.bottom

function toPolyline(pts: [number, number][]): string {
  return pts.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(' ')
}

// ------------------------------------------------------------------ 图 1：车流量预测

const flowChart = computed(() => {
  const road = selectedFlowRoad.value
  if (!road) return null
  const hist = road.history
  const fore = road.forecast
  const total = hist.length + fore.length
  if (total < 2) return null

  const allVals = [
    ...hist.map((p) => p.vc),
    ...fore.map((p) => p.vc),
    ...fore.map((p) => p.historicalAverage ?? 0),
    ...fore.map((p) => p.persistence ?? 0),
    1.2,
  ]
  const yMax = Math.max(1.25, Math.ceil(Math.max(...allVals) * 5) / 5)
  const xOf = (idx: number) => PAD.left + (idx / (total - 1)) * PLOT_W
  const yOf = (vc: number) => PAD.top + (1 - Math.min(Math.max(vc, 0), yMax) / yMax) * PLOT_H

  const splitIdx = hist.length - 1
  const lastHist = hist[splitIdx]
  if (!lastHist) return null

  const histPts: [number, number][] = hist.map((p, i) => [xOf(i), yOf(p.vc)])
  const forePts: [number, number][] = [
    [xOf(splitIdx), yOf(lastHist.vc)],
    ...fore.map((p, i) => [xOf(hist.length + i), yOf(p.vc)] as [number, number]),
  ]
  const haPts: [number, number][] = [
    [xOf(splitIdx), yOf(lastHist.vc)],
    ...fore.map((p, i) => [xOf(hist.length + i), yOf(p.historicalAverage ?? p.vc)] as [number, number]),
  ]
  const persistPts: [number, number][] = [
    [xOf(splitIdx), yOf(lastHist.vc)],
    ...fore.map((p, i) => [xOf(hist.length + i), yOf(p.persistence ?? lastHist.vc)] as [number, number]),
  ]

  const allTimes = [...hist.map((p) => p.time), ...fore.map((p) => p.time)]
  const xTicks: { x: number; label: string }[] = []
  for (let i = 0; i < total; i += 6) {
    xTicks.push({ x: xOf(i), label: (allTimes[i] ?? '').slice(-5) })
  }
  if ((total - 1) % 6 !== 0) {
    xTicks.push({ x: xOf(total - 1), label: (allTimes[total - 1] ?? '').slice(-5) })
  }
  const yTicks = [0, 0.4, 0.6, 0.8, 1.0, 1.2].filter((v) => v <= yMax + 0.01)

  return {
    splitX: xOf(splitIdx),
    histPath: toPolyline(histPts),
    forePath: toPolyline(forePts),
    haPath: toPolyline(haPts),
    persistPath: toPolyline(persistPts),
    foreDots: fore.map((p, i) => ({
      x: xOf(hist.length + i),
      y: yOf(p.vc),
      vc: p.vc,
      time: p.time.slice(-5),
      color: CONGESTION_COLOR[p.level],
    })),
    xTicks,
    yTicks: yTicks.map((v) => ({ v, y: yOf(v) })),
    bands: [
      { y: yOf(0.6), color: CONGESTION_COLOR.light },
      { y: yOf(0.8), color: CONGESTION_COLOR.moderate },
      { y: yOf(1.0), color: CONGESTION_COLOR.heavy },
    ],
  }
})

// ------------------------------------------------------------------ 图 2：事故数量预测

const accChart = computed(() => {
  const road = selectedAccRoad.value
  if (!road) return null
  const hist = road.history
  const fore = road.forecast
  const total = hist.length + fore.length
  if (total < 2) return null

  const allVals = [
    ...hist.map((p) => p.crashes),
    ...fore.map((p) => p.predicted),
    ...fore.map((p) => p.seasonalNaive),
    ...fore.map((p) => p.movingAverage),
    10,
  ]
  const rawMax = Math.max(...allVals)
  const step = rawMax > 150 ? 50 : rawMax > 60 ? 20 : 10
  const yMax = Math.ceil((rawMax * 1.15) / step) * step

  const xOf = (idx: number) => PAD.left + (idx / (total - 1)) * PLOT_W
  const yOf = (val: number) => PAD.top + (1 - Math.min(Math.max(val, 0), yMax) / yMax) * PLOT_H

  const splitIdx = hist.length - 1
  const lastHist = hist[splitIdx]
  if (!lastHist) return null

  const histPts: [number, number][] = hist.map((p, i) => [xOf(i), yOf(p.crashes)])
  const forePts: [number, number][] = [
    [xOf(splitIdx), yOf(lastHist.crashes)],
    ...fore.map((p, i) => [xOf(hist.length + i), yOf(p.predicted)] as [number, number]),
  ]
  const snPts: [number, number][] = [
    [xOf(splitIdx), yOf(lastHist.crashes)],
    ...fore.map((p, i) => [xOf(hist.length + i), yOf(p.seasonalNaive)] as [number, number]),
  ]
  const maPts: [number, number][] = [
    [xOf(splitIdx), yOf(lastHist.crashes)],
    ...fore.map((p, i) => [xOf(hist.length + i), yOf(p.movingAverage)] as [number, number]),
  ]

  const allMonths = [...hist.map((p) => p.month), ...fore.map((p) => p.month)]
  const xTicks: { x: number; label: string }[] = []
  for (let i = 0; i < total; i += 5) {
    xTicks.push({ x: xOf(i), label: (allMonths[i] ?? '').slice(2) })
  }
  if ((total - 1) % 5 !== 0) {
    xTicks.push({ x: xOf(total - 1), label: (allMonths[total - 1] ?? '').slice(2) })
  }
  const yTicks: { v: number; y: number }[] = []
  for (let v = 0; v <= yMax; v += step) {
    yTicks.push({ v, y: yOf(v) })
  }

  return {
    splitX: xOf(splitIdx),
    histPath: toPolyline(histPts),
    forePath: toPolyline(forePts),
    snPath: toPolyline(snPts),
    maPath: toPolyline(maPts),
    foreDots: fore.map((p, i) => ({
      x: xOf(hist.length + i),
      y: yOf(p.predicted),
      month: p.month,
      predicted: p.predicted,
    })),
    xTicks,
    yTicks,
  }
})

// ------------------------------------------------------------------ 数据加载与训练

async function loadAll(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    status.value = await mlApi.status()
    const jobs: Promise<void>[] = []

    if (status.value.models.flow.ready) {
      jobs.push(
        mlApi.flowForecast().then((res) => {
          forecastData.value = res
          if (!selectedFlowRoadId.value && res.items.length) {
            selectedFlowRoadId.value = res.items[0]!.roadId
          }
        }),
      )
      jobs.push(
        mlApi.flowMetrics().then((res) => {
          flowMetrics.value = res
        }).catch(() => {
          flowMetrics.value = null
        }),
      )
    }

    if (status.value.models.accident.ready) {
      jobs.push(
        mlApi.accidentForecast().then((res) => {
          accidentForecastData.value = res
          if (!selectedAccRoadId.value && res.items.length) {
            selectedAccRoadId.value = res.items[0]!.roadId
          }
        }),
      )
      jobs.push(
        mlApi.accidentMetrics().then((res) => {
          accidentMetrics.value = res
        }).catch(() => {
          accidentMetrics.value = null
        }),
      )
    }

    await Promise.all(jobs)
    if (status.value.training.running) {
      startPolling()
    }
  } catch (err) {
    error.value = describeError(err).message
  } finally {
    loading.value = false
  }
}

async function triggerTrain(target: 'all' | 'flow' | 'accident'): Promise<void> {
  trainError.value = ''
  try {
    const res = await mlApi.train(target)
    if (status.value) {
      status.value = { ...status.value, training: res.training }
    }
    startPolling()
  } catch (err) {
    const info = describeError(err)
    trainError.value = info.hint ? `${info.message} — ${info.hint}` : info.message
  }
}

function startPolling(): void {
  if (pollTimer || unmounted) return
  pollTimer = setInterval(async () => {
    if (unmounted) {
      stopPolling()
      return
    }
    try {
      const res = await mlApi.trainStatus()
      if (unmounted) return
      if (status.value) {
        status.value = { ...status.value, training: res.training }
      }
      if (!res.training.running) {
        stopPolling()
        await loadAll()
      }
    } catch {
      stopPolling()
    }
  }, 1500)
}

function stopPolling(): void {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

onMounted(loadAll)
onBeforeUnmount(() => {
  unmounted = true
  stopPolling()
})
</script>

<template>
  <div class="page">
    <!-- ---------------------------------------------------------- 模型总览 -->
    <section class="panel">
      <div class="panel-title">
        <span>✦ 智能预测模型总览（真实数据集驱动）</span>
        <div class="title-actions">
          <button class="btn btn-sm" :disabled="isTraining" @click="loadAll">↻ 刷新</button>
          <button
            class="btn btn-primary btn-sm"
            :disabled="isTraining || !status?.torchAvailable"
            @click="triggerTrain('all')"
          >
            {{ isTraining ? '训练中…' : '▶ 重新训练全部模型' }}
          </button>
        </div>
      </div>

      <div v-if="isTraining && training" class="train-bar">
        <div class="train-head">
          <span>{{ training.stage || '正在训练…' }}</span>
          <span class="mono">{{ Math.round(training.progress * 100) }}%</span>
        </div>
        <div class="progress-track">
          <div class="progress-fill" :style="{ width: `${Math.round(training.progress * 100)}%` }" />
        </div>
      </div>

      <p v-if="trainError || training?.error" class="err-box">
        ⚠ {{ trainError || training?.error }}
      </p>

      <div class="model-cards">
        <div class="mcard">
          <div class="mcard-head">
            <strong>① 路段短时车流量预测</strong>
            <span class="badge" :class="status?.models.flow.ready ? 'badge-ok' : 'badge-warn'">
              {{ status?.models.flow.ready ? '● 已就绪 · PeMS08' : '○ 未训练' }}
            </span>
          </div>
          <p class="text-dim small">{{ status?.models.flow.architecture ?? 'GRU + HA 残差' }}</p>
          <div class="mcard-meta mono text-faint">
            <span>参数量：{{ status?.models.flow.parameters?.toLocaleString() ?? '—' }}</span>
            <span>训练于：{{ formatTrainedTime(status?.models.flow.trainedAt) }}</span>
          </div>
        </div>

        <div class="mcard">
          <div class="mcard-head">
            <strong>② 纽约路段事故数量预测</strong>
            <span class="badge" :class="status?.models.accident.ready ? 'badge-ok' : 'badge-warn'">
              {{ status?.models.accident.ready ? '● 已就绪 · NYPD 2015–2025' : '○ 未训练' }}
            </span>
          </div>
          <p class="text-dim small">
            {{ status?.models.accident.architecture ?? 'GRU + 季节先验残差' }}
          </p>
          <div class="mcard-meta mono text-faint">
            <span>参数量：{{ status?.models.accident.parameters?.toLocaleString() ?? '—' }}</span>
            <span>训练于：{{ formatTrainedTime(status?.models.accident.trainedAt) }}</span>
          </div>
        </div>
      </div>
    </section>

    <div v-if="loading" class="panel empty"><div class="spinner" /></div>
    <div v-else-if="error" class="panel empty">
      <span style="color: var(--danger)">⚠ {{ error }}</span>
    </div>

    <template v-else>
      <div class="tabs">
        <button :class="{ active: tab === 'flow' }" @click="tab = 'flow'">
          短时车流量预测（PeMS08）
        </button>
        <button :class="{ active: tab === 'accident' }" @click="tab = 'accident'">
          纽约路段事故预测（NYPD 2015–2025）
        </button>
      </div>

      <!-- ====================================================== Tab 1: 车流量预测 -->
      <template v-if="tab === 'flow'">
        <div v-if="!status?.models.flow.ready" class="panel empty">
          <p>车流量预测模型尚未训练。</p>
          <button class="btn btn-primary" :disabled="isTraining" @click="triggerTrain('flow')">
            立即训练车流量模型
          </button>
        </div>

        <template v-else>
          <div class="two-col">
            <section class="panel">
              <div class="panel-title">
                <span>⇄ 路段未来车流饱和度预测（+15 / +30 / +60 分钟）</span>
                <span class="text-faint small mono">{{ formatClock(forecastData?.generatedAt) }}</span>
              </div>
              <div class="table-wrap scroll-y">
                <table class="table clickable">
                  <thead>
                    <tr>
                      <th>路段</th>
                      <th>当前 V/C</th>
                      <th>+15m</th>
                      <th>+30m</th>
                      <th>+60m</th>
                      <th>趋势</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr
                      v-for="road in flowRoads"
                      :key="road.roadId"
                      :class="{ selected: road.roadId === selectedFlowRoad?.roadId }"
                      @click="selectedFlowRoadId = road.roadId"
                    >
                      <td>
                        <span class="mono text-faint">{{ road.roadId }}</span>
                        {{ road.roadName }}
                      </td>
                      <td class="mono" :style="{ color: CONGESTION_COLOR[road.current.level] }">
                        {{ road.current.vc.toFixed(2) }}
                      </td>
                      <td
                        v-for="h in road.horizons"
                        :key="h.minutes"
                        class="mono"
                        :style="{ color: CONGESTION_COLOR[h.level] }"
                      >
                        {{ h.vc.toFixed(2) }}
                      </td>
                      <td class="small">{{ TREND_LABEL[road.trend] }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </section>

            <section v-if="selectedFlowRoad && flowChart" class="panel">
              <div class="panel-title">
                <span>
                  📈 {{ selectedFlowRoad.roadName }}
                  <span v-if="selectedFlowRoad.sensorId != null" class="text-faint small mono">
                    · PeMS08 #{{ selectedFlowRoad.sensorId }}
                  </span>
                </span>
                <label class="toggle small text-dim">
                  <input v-model="showBaselines" type="checkbox" />
                  显示基线
                </label>
              </div>

              <div class="horizon-pills">
                <div class="hpill">
                  <span class="text-faint">当前</span>
                  <strong class="mono" :style="{ color: CONGESTION_COLOR[selectedFlowRoad.current.level] }">
                    {{ selectedFlowRoad.current.vc.toFixed(2) }} ·
                    {{ CONGESTION_LABEL[selectedFlowRoad.current.level] }}
                  </strong>
                  <span class="mono text-dim">{{ selectedFlowRoad.current.speedKmh }} km/h</span>
                </div>
                <div v-for="h in selectedFlowRoad.horizons" :key="h.minutes" class="hpill">
                  <span class="text-faint">+{{ h.minutes }} 分钟</span>
                  <strong class="mono" :style="{ color: CONGESTION_COLOR[h.level] }">
                    {{ h.vc.toFixed(2) }} · {{ CONGESTION_LABEL[h.level] }}
                  </strong>
                  <span class="mono text-dim">{{ h.speedKmh }} km/h</span>
                </div>
              </div>

              <div class="chart-wrap">
                <svg :viewBox="`0 0 ${CHART_W} ${CHART_H}`" class="svg-chart">
                  <g v-for="tick in flowChart.yTicks" :key="tick.v">
                    <line :x1="PAD.left" :x2="CHART_W - PAD.right" :y1="tick.y" :y2="tick.y" class="grid-line" />
                    <text :x="PAD.left - 8" :y="tick.y + 4" text-anchor="end" class="axis-text">
                      {{ tick.v.toFixed(1) }}
                    </text>
                  </g>
                  <g v-for="(b, idx) in flowChart.bands" :key="idx">
                    <line
                      :x1="PAD.left"
                      :x2="CHART_W - PAD.right"
                      :y1="b.y"
                      :y2="b.y"
                      :stroke="b.color"
                      stroke-dasharray="3 4"
                      stroke-opacity="0.45"
                    />
                  </g>
                  <line
                    :x1="flowChart.splitX"
                    :x2="flowChart.splitX"
                    :y1="PAD.top"
                    :y2="CHART_H - PAD.bottom"
                    stroke="var(--accent)"
                    stroke-dasharray="4 3"
                    stroke-opacity="0.7"
                  />
                  <text :x="flowChart.splitX + 4" :y="PAD.top + 11" class="axis-text" fill="var(--accent)">
                    预测起点 →
                  </text>
                  <polyline
                    v-if="showBaselines"
                    :points="flowChart.haPath"
                    fill="none"
                    stroke="var(--warn)"
                    stroke-width="1.5"
                    stroke-dasharray="5 4"
                  />
                  <polyline
                    v-if="showBaselines"
                    :points="flowChart.persistPath"
                    fill="none"
                    stroke="var(--text-faint)"
                    stroke-width="1.5"
                    stroke-dasharray="2 3"
                  />
                  <polyline :points="flowChart.histPath" fill="none" stroke="var(--text-dim)" stroke-width="2" />
                  <polyline :points="flowChart.forePath" fill="none" stroke="var(--accent)" stroke-width="2.5" />
                  <circle v-for="(d, idx) in flowChart.foreDots" :key="idx" :cx="d.x" :cy="d.y" r="3.2" :fill="d.color">
                    <title>{{ d.time }}  V/C={{ d.vc.toFixed(3) }}</title>
                  </circle>
                  <text
                    v-for="tick in flowChart.xTicks"
                    :key="tick.x"
                    :x="tick.x"
                    :y="CHART_H - 10"
                    text-anchor="middle"
                    class="axis-text"
                  >
                    {{ tick.label }}
                  </text>
                </svg>

                <div class="legend small text-dim">
                  <span><i class="dot" style="background: var(--text-dim)" /> 过去 2h 真实观测</span>
                  <span><i class="dot" style="background: var(--accent)" /> GRU 预测（未来 1h）</span>
                  <span v-if="showBaselines"><i class="dot" style="background: var(--warn)" /> 历史均值（HA）</span>
                  <span v-if="showBaselines"><i class="dot" style="background: var(--text-faint)" /> 持续性基线</span>
                </div>
              </div>
            </section>
          </div>

          <section v-if="flowMetrics" class="panel">
            <div class="panel-title">
              <span>📊 PeMS08 真实测试集评估（基线对比）</span>
              <span class="badge badge-ok">
                MAE 较持续性 {{ flowMetrics.improvement.vsPersistence > 0 ? '-' : '+'
                }}{{ Math.abs(flowMetrics.improvement.vsPersistence).toFixed(1) }}% · 较历史均值
                {{ flowMetrics.improvement.vsHistoricalAverage > 0 ? '-' : '+'
                }}{{ Math.abs(flowMetrics.improvement.vsHistoricalAverage).toFixed(1) }}%
              </span>
            </div>
            <div class="table-wrap">
              <table class="table">
                <thead>
                  <tr>
                    <th>预测步长</th>
                    <th>GRU MAE</th>
                    <th>GRU RMSE</th>
                    <th>GRU 拥堵等级准确率</th>
                    <th>持续性基线 MAE</th>
                    <th>历史均值基线 MAE</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in flowMetrics.horizons" :key="row.minutes">
                    <td class="mono">+{{ row.minutes }} 分钟</td>
                    <td class="mono" style="color: var(--accent); font-weight: 600">{{ row.gru?.mae.toFixed(4) }}</td>
                    <td class="mono">{{ row.gru?.rmse.toFixed(4) }}</td>
                    <td class="mono">{{ ((row.gru?.levelAccuracy ?? 0) * 100).toFixed(1) }}%</td>
                    <td class="mono text-dim">{{ row.persistence?.mae.toFixed(4) }}</td>
                    <td class="mono text-dim">{{ row.historicalAverage?.mae.toFixed(4) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p class="footnote text-faint">
              数据说明：{{ flowMetrics.data.description }}（按时间切分 {{ flowMetrics.data.split.train }} /
              {{ flowMetrics.data.split.val }} / {{ flowMetrics.data.split.test }} 天，测试样本
              {{ flowMetrics.data.samples.test.toLocaleString() }} 条）。
            </p>
          </section>
        </template>
      </template>

      <!-- ==================================================== Tab 2: 事故数量预测 -->
      <template v-else>
        <div v-if="!status?.models.accident.ready" class="panel empty">
          <p>路段历史事故数量预测模型尚未训练。</p>
          <button class="btn btn-primary" :disabled="isTraining" @click="triggerTrain('accident')">
            立即训练事故数量预测模型
          </button>
        </div>

        <template v-else>
          <div class="two-col">
            <section class="panel">
              <div class="panel-title">
                <span>⚠ 纽约高发路段事故数量预测（未来 1 / 3 / 6 个月）</span>
                <span class="text-faint small">Top 20 · 单位：起</span>
              </div>
              <div class="table-wrap scroll-y">
                <table class="table clickable">
                  <thead>
                    <tr>
                      <th>纽约路段</th>
                      <th>近1年月均</th>
                      <th>下月预测</th>
                      <th>未来3月</th>
                      <th>未来6月</th>
                      <th>风险</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr
                      v-for="road in accRoads"
                      :key="road.roadId"
                      :class="{ selected: road.roadId === selectedAccRoad?.roadId }"
                      @click="selectedAccRoadId = road.roadId"
                    >
                      <td>
                        <span class="mono text-faint">{{ road.roadId }}</span>
                        {{ road.roadName }}
                      </td>
                      <td class="mono text-dim">{{ road.lastYearMonthlyAvg.toFixed(1) }}</td>
                      <td class="mono" style="color: var(--accent); font-weight: 600">
                        {{ road.next1m.toFixed(1) }}
                      </td>
                      <td class="mono">{{ road.next3mTotal.toFixed(0) }}</td>
                      <td class="mono">{{ road.next6mTotal.toFixed(0) }}</td>
                      <td>
                        <span class="badge" :style="{ color: RISK_COLOR[road.riskLevel] }">
                          ● {{ road.riskLabel }}
                        </span>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </section>

            <section v-if="selectedAccRoad && accChart" class="panel">
              <div class="panel-title">
                <span>
                  📉 {{ selectedAccRoad.roadName }}
                  <span class="text-faint small mono">· NYPD 真实月度记录</span>
                </span>
                <label class="toggle small text-dim">
                  <input v-model="showBaselines" type="checkbox" />
                  显示基线
                </label>
              </div>

              <div class="horizon-pills">
                <div class="hpill">
                  <span class="text-faint">上月实测 ({{ selectedAccRoad.lastMonth }})</span>
                  <strong class="mono">{{ selectedAccRoad.lastMonthCrashes }} 起</strong>
                  <span class="text-dim">近1年月均 {{ selectedAccRoad.lastYearMonthlyAvg }}</span>
                </div>
                <div class="hpill">
                  <span class="text-faint">未来 1 个月</span>
                  <strong class="mono" style="color: var(--accent)">{{ selectedAccRoad.next1m }} 起</strong>
                  <span class="text-dim">{{ TREND_LABEL[selectedAccRoad.trend] }}</span>
                </div>
                <div class="hpill">
                  <span class="text-faint">未来 3 个月合计</span>
                  <strong class="mono">{{ selectedAccRoad.next3mTotal.toFixed(0) }} 起</strong>
                  <span class="text-dim">月均 {{ (selectedAccRoad.next3mTotal / 3).toFixed(1) }}</span>
                </div>
                <div class="hpill">
                  <span class="text-faint">未来 6 个月合计</span>
                  <strong class="mono" :style="{ color: RISK_COLOR[selectedAccRoad.riskLevel] }">
                    {{ selectedAccRoad.next6mTotal.toFixed(0) }} 起
                  </strong>
                  <span :style="{ color: RISK_COLOR[selectedAccRoad.riskLevel] }">
                    {{ selectedAccRoad.riskLabel }}
                  </span>
                </div>
              </div>

              <div class="chart-wrap">
                <svg :viewBox="`0 0 ${CHART_W} ${CHART_H}`" class="svg-chart">
                  <g v-for="tick in accChart.yTicks" :key="tick.v">
                    <line :x1="PAD.left" :x2="CHART_W - PAD.right" :y1="tick.y" :y2="tick.y" class="grid-line" />
                    <text :x="PAD.left - 8" :y="tick.y + 4" text-anchor="end" class="axis-text">
                      {{ tick.v }}
                    </text>
                  </g>
                  <line
                    :x1="accChart.splitX"
                    :x2="accChart.splitX"
                    :y1="PAD.top"
                    :y2="CHART_H - PAD.bottom"
                    stroke="var(--accent)"
                    stroke-dasharray="4 3"
                    stroke-opacity="0.7"
                  />
                  <text :x="accChart.splitX + 4" :y="PAD.top + 11" class="axis-text" fill="var(--accent)">
                    未来 6 月预测 →
                  </text>
                  <polyline
                    v-if="showBaselines"
                    :points="accChart.snPath"
                    fill="none"
                    stroke="var(--warn)"
                    stroke-width="1.5"
                    stroke-dasharray="5 4"
                  />
                  <polyline
                    v-if="showBaselines"
                    :points="accChart.maPath"
                    fill="none"
                    stroke="var(--text-faint)"
                    stroke-width="1.5"
                    stroke-dasharray="2 3"
                  />
                  <polyline :points="accChart.histPath" fill="none" stroke="var(--text-dim)" stroke-width="2" />
                  <polyline :points="accChart.forePath" fill="none" stroke="var(--accent)" stroke-width="2.5" />
                  <circle
                    v-for="(d, idx) in accChart.foreDots"
                    :key="idx"
                    :cx="d.x"
                    :cy="d.y"
                    r="3.5"
                    fill="var(--accent)"
                  >
                    <title>{{ d.month }}  预测 {{ d.predicted }} 起</title>
                  </circle>
                  <text
                    v-for="tick in accChart.xTicks"
                    :key="tick.x"
                    :x="tick.x"
                    :y="CHART_H - 10"
                    text-anchor="middle"
                    class="axis-text"
                  >
                    {{ tick.label }}
                  </text>
                </svg>

                <div class="legend small text-dim">
                  <span><i class="dot" style="background: var(--text-dim)" /> 过去 24 个月真实事故数</span>
                  <span><i class="dot" style="background: var(--accent)" /> GRU 预测（未来 6 个月）</span>
                  <span v-if="showBaselines"><i class="dot" style="background: var(--warn)" /> 去年同期基线</span>
                  <span v-if="showBaselines"><i class="dot" style="background: var(--text-faint)" /> 近 3 月均值基线</span>
                </div>
              </div>
            </section>
          </div>

          <section v-if="accidentMetrics" class="panel">
            <div class="panel-title">
              <span>📊 NYPD 2024–2025 真实测试集评估（基线对比）</span>
              <span class="badge badge-ok">
                MAE 较近3月均值 {{ accidentMetrics.improvement.vsMovingAverage > 0 ? '-' : '+'
                }}{{ Math.abs(accidentMetrics.improvement.vsMovingAverage).toFixed(1) }}% · 较去年同期
                {{ accidentMetrics.improvement.vsSeasonalNaive > 0 ? '-' : '+'
                }}{{ Math.abs(accidentMetrics.improvement.vsSeasonalNaive).toFixed(1) }}%
              </span>
            </div>
            <div class="table-wrap">
              <table class="table">
                <thead>
                  <tr>
                    <th>预测步长</th>
                    <th>GRU MAE（起/月）</th>
                    <th>GRU RMSE</th>
                    <th>近 3 月均值 MAE</th>
                    <th>去年同期 MAE</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in accidentMetrics.horizons" :key="row.months">
                    <td class="mono">+{{ row.months }} 个月</td>
                    <td class="mono" style="color: var(--accent); font-weight: 600">
                      {{ row.gru?.mae.toFixed(2) }}
                    </td>
                    <td class="mono">{{ row.gru?.rmse.toFixed(2) }}</td>
                    <td class="mono text-dim">{{ row.movingAverage?.mae.toFixed(2) }}</td>
                    <td class="mono text-dim">{{ row.seasonalNaive?.mae.toFixed(2) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p class="footnote text-faint">
              数据说明：{{ accidentMetrics.data.description }}（训练 {{ accidentMetrics.data.split.train }} / 验证
              {{ accidentMetrics.data.split.val }} / 测试 {{ accidentMetrics.data.split.test }}，测试样本
              {{ accidentMetrics.data.samples.test.toLocaleString() }} 条）。
            </p>
          </section>
        </template>
      </template>
    </template>
  </div>
</template>

<style scoped>
.page {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.title-actions {
  margin-left: auto;
  display: flex;
  gap: 8px;
}
.btn-sm {
  padding: 4px 10px;
  font-size: 12px;
}

.train-bar {
  padding: 10px 14px;
  border-bottom: 1px solid var(--border);
}
.train-head {
  display: flex;
  justify-content: space-between;
  font-size: 12px;
  margin-bottom: 6px;
}
.progress-track {
  height: 6px;
  background: var(--bg-hover);
  border-radius: 3px;
  overflow: hidden;
}
.progress-fill {
  height: 100%;
  background: var(--accent);
  transition: width 0.25s ease;
}

.err-box {
  margin: 10px 14px;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  background: rgba(239, 68, 68, 0.12);
  color: var(--danger);
  font-size: 12px;
}

.model-cards {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
  gap: 12px;
  padding: 12px 14px;
}
.mcard {
  padding: 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--bg-base);
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.mcard-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
.mcard-meta {
  display: flex;
  justify-content: space-between;
  font-size: 11px;
  gap: 8px;
}

.tabs {
  display: flex;
  gap: 8px;
}
.tabs button {
  padding: 8px 16px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--bg-panel);
  color: var(--text-dim);
  cursor: pointer;
  font-size: 13px;
}
.tabs button.active {
  border-color: var(--accent);
  color: var(--accent);
  background: var(--accent-soft);
  font-weight: 600;
}

.two-col {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(420px, 1fr));
  gap: 14px;
  align-items: start;
}

.table-wrap {
  max-height: 420px;
}
.clickable tbody tr {
  cursor: pointer;
}
.clickable tbody tr.selected {
  background: var(--accent-soft);
}

.toggle {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 5px;
  cursor: pointer;
}

.horizon-pills {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
  padding: 10px 14px 4px;
}
.hpill {
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--bg-base);
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: 12px;
}

.chart-wrap {
  padding: 8px 14px 14px;
}
.svg-chart {
  width: 100%;
  height: auto;
  display: block;
}
.grid-line {
  stroke: var(--border);
  stroke-width: 1;
}
.axis-text {
  fill: var(--text-faint);
  font-size: 10px;
  font-family: var(--font-mono);
}

.legend {
  display: flex;
  flex-wrap: wrap;
  gap: 14px;
  margin-top: 8px;
}
.dot {
  display: inline-block;
  width: 9px;
  height: 9px;
  border-radius: 50%;
  margin-right: 4px;
  vertical-align: middle;
}

.footnote {
  padding: 8px 14px 12px;
  font-size: 12px;
  margin: 0;
  border-top: 1px solid var(--border);
}

.small {
  font-size: 12px;
}
</style>
