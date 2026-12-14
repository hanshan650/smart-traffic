<!--
  智能预测与机器学习
  ==================
  两项学习型能力的交互工作台与离线评估面板：

  1. 路段短时交通流预测（GRU 编码器 + 历史均值残差）
     - 选择任意上海路段，查看过去 2 小时实测/孪生曲线 + 未来 1 小时预测曲线
     - 同图叠加持续性（Persistence）与历史均值（HA）两条基线
     - 展示测试集 +15 / +30 / +60 分钟 MAE / RMSE / MAPE 与等级准确率

  2. 事故候选判别器（16 维可解释特征 MLP，替代 L2 线性加权）
     - 展示规则 / 逻辑回归 / MLP 帧级指标对比与 ROC 曲线
     - 置换特征重要性条形图（AUC 下降量）
     - 11 类随机化场景的完整 L2+L3 场景级检出率与误报率对比
-->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

import { mlApi } from '@/api'
import { describeError } from '@/api/client'
import { CONGESTION_COLOR, CONGESTION_LABEL } from '@/types/api'
import type {
  AccidentMetricsResponse,
  FlowForecastResponse,
  FlowMetricsResponse,
  MlStatusResponse,
  RoadFlowForecast,
} from '@/types/api'

const tab = ref<'flow' | 'accident'>('flow')

const status = ref<MlStatusResponse | null>(null)
const forecastData = ref<FlowForecastResponse | null>(null)
const flowMetrics = ref<FlowMetricsResponse | null>(null)
const accidentMetrics = ref<AccidentMetricsResponse | null>(null)

const loading = ref(true)
const error = ref('')
const trainError = ref('')
const selectedRoadId = ref('')
const showBaselines = ref(true)

let pollTimer: ReturnType<typeof setInterval> | null = null

const roads = computed(() => forecastData.value?.items ?? [])

const selectedRoad = computed<RoadFlowForecast | null>(() => {
  if (!roads.value.length) return null
  return roads.value.find((r) => r.roadId === selectedRoadId.value) ?? roads.value[0] ?? null
})

const training = computed(() => status.value?.training ?? null)
const isTraining = computed(() => !!training.value?.running)

// ------------------------------------------------------------------ 流量预测 SVG 折线图

const CHART_W = 720
const CHART_H = 260
const PAD = { top: 20, right: 20, bottom: 34, left: 46 }
const PLOT_W = CHART_W - PAD.left - PAD.right
const PLOT_H = CHART_H - PAD.top - PAD.bottom

const flowChart = computed(() => {
  const road = selectedRoad.value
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

  const polyline = (pts: [number, number][]) =>
    pts.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(' ')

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
    ...fore.map(
      (p, i) => [xOf(hist.length + i), yOf(p.historicalAverage ?? p.vc)] as [number, number],
    ),
  ]
  const persistPts: [number, number][] = [
    [xOf(splitIdx), yOf(lastHist.vc)],
    ...fore.map(
      (p, i) => [xOf(hist.length + i), yOf(p.persistence ?? lastHist.vc)] as [number, number],
    ),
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
    yMax,
    splitX: xOf(splitIdx),
    histPath: polyline(histPts),
    forePath: polyline(forePts),
    haPath: polyline(haPts),
    persistPath: polyline(persistPts),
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
      { y: yOf(0.6), label: '轻度 0.6', color: CONGESTION_COLOR.light },
      { y: yOf(0.8), label: '中度 0.8', color: CONGESTION_COLOR.moderate },
      { y: yOf(1.0), label: '严重 1.0', color: CONGESTION_COLOR.heavy },
    ],
  }
})

// ------------------------------------------------------------------ ROC 曲线 SVG

const ROC_SIZE = 280
const ROC_PAD = { top: 16, right: 16, bottom: 34, left: 40 }
const ROC_PLOT = ROC_SIZE - ROC_PAD.left - ROC_PAD.right

function rocPath(points: { fpr: number; tpr: number }[] | undefined): string {
  if (!points?.length) return ''
  return points
    .map((p) => {
      const x = ROC_PAD.left + p.fpr * ROC_PLOT
      const y = ROC_PAD.top + (1 - p.tpr) * ROC_PLOT
      return `${x.toFixed(1)},${y.toFixed(1)}`
    })
    .join(' ')
}

const topFeatures = computed(() => {
  const list = accidentMetrics.value?.featureImportance ?? []
  const max = Math.max(0.0001, ...list.map((f) => Math.max(0, f.auc_drop)))
  return list.slice(0, 10).map((f) => ({
    ...f,
    ratio: Math.max(0, f.auc_drop) / max,
  }))
})

// ------------------------------------------------------------------ 数据加载与训练

const TREND_LABEL: Record<string, string> = {
  rising: '↑ 趋于拥堵',
  falling: '↓ 趋于缓解',
  stable: '→ 基本平稳',
}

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
          if (!selectedRoadId.value && res.items.length) {
            selectedRoadId.value = res.items[0]!.roadId
          }
        }),
      )
      jobs.push(
        mlApi
          .flowMetrics()
          .then((res) => {
            flowMetrics.value = res
          })
          .catch(() => {
            flowMetrics.value = null
          }),
      )
    }
    if (status.value.models.accident.ready) {
      jobs.push(
        mlApi
          .accidentMetrics()
          .then((res) => {
            accidentMetrics.value = res
          })
          .catch(() => {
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
  if (pollTimer) return
  pollTimer = setInterval(async () => {
    try {
      const res = await mlApi.trainStatus()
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
onBeforeUnmount(stopPolling)
</script>

<template>
  <div class="page">
    <!-- ---------------------------------------------------------- 顶部模型总览 -->
    <section class="panel">
      <div class="panel-title">
        <span>✦ 机器学习模型总览</span>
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
            <strong>① 路段短时交通流预测</strong>
            <span class="badge" :class="status?.models.flow.ready ? 'badge-ok' : 'badge-warn'">
              {{ status?.models.flow.ready ? '● 已就绪' : '○ 未训练' }}
            </span>
          </div>
          <p class="text-dim small">{{ status?.models.flow.architecture ?? 'GRU + HA 残差' }}</p>
          <div class="mcard-meta mono text-faint">
            <span>参数量：{{ status?.models.flow.parameters?.toLocaleString() ?? '—' }}</span>
            <span>训练于：{{ status?.models.flow.trainedAt?.replace('T', ' ') ?? '—' }}</span>
          </div>
        </div>

        <div class="mcard">
          <div class="mcard-head">
            <strong>② 事故候选判别器（L2 融合）</strong>
            <span class="badge" :class="status?.models.accident.ready ? 'badge-ok' : 'badge-warn'">
              {{ status?.models.accident.ready ? '● 已就绪' : '○ 未训练' }}
            </span>
          </div>
          <p class="text-dim small">
            {{ status?.models.accident.architecture ?? 'MLP 16→32→16→1' }}
          </p>
          <div class="mcard-meta mono text-faint">
            <span>参数量：{{ status?.models.accident.parameters?.toLocaleString() ?? '—' }}</span>
            <span>训练于：{{ status?.models.accident.trainedAt?.replace('T', ' ') ?? '—' }}</span>
          </div>
        </div>
      </div>
    </section>

    <div v-if="loading" class="panel empty">
      <div class="spinner" />
    </div>
    <div v-else-if="error" class="panel empty">
      <span style="color: var(--danger)">⚠ {{ error }}</span>
    </div>

    <template v-else>
      <!-- ------------------------------------------------------------ 标签切换 -->
      <div class="tabs">
        <button :class="{ active: tab === 'flow' }" @click="tab = 'flow'">
          短时交通流预测（GRU）
        </button>
        <button :class="{ active: tab === 'accident' }" @click="tab = 'accident'">
          事故候选判别器（MLP）
        </button>
      </div>

      <!-- ====================================================== Tab 1: 流量预测 -->
      <template v-if="tab === 'flow'">
        <div v-if="!status?.models.flow.ready" class="panel empty">
          <p>流量预测模型尚未训练。</p>
          <button class="btn btn-primary" :disabled="isTraining" @click="triggerTrain('flow')">
            立即训练流量模型
          </button>
        </div>

        <template v-else>
          <div class="two-col">
            <!-- 路段清单 -->
            <section class="panel">
              <div class="panel-title">
                <span>⇄ 路段预测一览（+15 / +30 / +60 分钟）</span>
                <span class="text-faint small mono">{{ forecastData?.generatedAt?.slice(11, 16) }}</span>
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
                      v-for="road in roads"
                      :key="road.roadId"
                      :class="{ selected: road.roadId === selectedRoad?.roadId }"
                      @click="selectedRoadId = road.roadId"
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

            <!-- 单路段曲线 -->
            <section v-if="selectedRoad && flowChart" class="panel">
              <div class="panel-title">
                <span>
                  📈 {{ selectedRoad.roadName }}（{{ selectedRoad.lanes }} 车道 · 限速
                  {{ selectedRoad.speedLimit }} km/h）
                </span>
                <label class="toggle small text-dim">
                  <input v-model="showBaselines" type="checkbox" />
                  显示基线
                </label>
              </div>

              <div class="horizon-pills">
                <div class="hpill">
                  <span class="text-faint">当前</span>
                  <strong
                    class="mono"
                    :style="{ color: CONGESTION_COLOR[selectedRoad.current.level] }"
                  >
                    {{ selectedRoad.current.vc.toFixed(2) }} ·
                    {{ CONGESTION_LABEL[selectedRoad.current.level] }}
                  </strong>
                  <span class="mono text-dim">{{ selectedRoad.current.speedKmh }} km/h</span>
                </div>
                <div v-for="h in selectedRoad.horizons" :key="h.minutes" class="hpill">
                  <span class="text-faint">+{{ h.minutes }} 分钟</span>
                  <strong class="mono" :style="{ color: CONGESTION_COLOR[h.level] }">
                    {{ h.vc.toFixed(2) }} · {{ CONGESTION_LABEL[h.level] }}
                  </strong>
                  <span class="mono text-dim">{{ h.speedKmh }} km/h</span>
                </div>
              </div>

              <div class="chart-wrap">
                <svg :viewBox="`0 0 ${CHART_W} ${CHART_H}`" class="svg-chart">
                  <!-- 纵轴网格 -->
                  <g v-for="tick in flowChart.yTicks" :key="tick.v">
                    <line
                      :x1="PAD.left"
                      :x2="CHART_W - PAD.right"
                      :y1="tick.y"
                      :y2="tick.y"
                      class="grid-line"
                    />
                    <text :x="PAD.left - 8" :y="tick.y + 4" text-anchor="end" class="axis-text">
                      {{ tick.v.toFixed(1) }}
                    </text>
                  </g>

                  <!-- 拥堵阈值参考线 -->
                  <g v-for="b in flowChart.bands" :key="b.label">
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

                  <!-- 历史/预测分隔线 -->
                  <line
                    :x1="flowChart.splitX"
                    :x2="flowChart.splitX"
                    :y1="PAD.top"
                    :y2="CHART_H - PAD.bottom"
                    stroke="var(--accent)"
                    stroke-dasharray="4 3"
                    stroke-opacity="0.7"
                  />
                  <text
                    :x="flowChart.splitX + 4"
                    :y="PAD.top + 11"
                    class="axis-text"
                    fill="var(--accent)"
                  >
                    预测起点 →
                  </text>

                  <!-- 基线 -->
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

                  <!-- 历史与 GRU 预测曲线 -->
                  <polyline
                    :points="flowChart.histPath"
                    fill="none"
                    stroke="var(--text-dim)"
                    stroke-width="2"
                  />
                  <polyline
                    :points="flowChart.forePath"
                    fill="none"
                    stroke="var(--accent)"
                    stroke-width="2.5"
                  />
                  <circle
                    v-for="(d, idx) in flowChart.foreDots"
                    :key="idx"
                    :cx="d.x"
                    :cy="d.y"
                    r="3.2"
                    :fill="d.color"
                  >
                    <title>{{ d.time }}  V/C={{ d.vc.toFixed(3) }}</title>
                  </circle>

                  <!-- 横轴刻度 -->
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
                  <span><i class="dot" style="background: var(--text-dim)" /> 过去 2h 历史</span>
                  <span><i class="dot" style="background: var(--accent)" /> GRU 预测（未来 1h）</span>
                  <span v-if="showBaselines">
                    <i class="dot" style="background: var(--warn)" /> 历史均值（HA）
                  </span>
                  <span v-if="showBaselines">
                    <i class="dot" style="background: var(--text-faint)" /> 持续性基线
                  </span>
                </div>
              </div>
            </section>
          </div>

          <!-- 离线测试集评估 -->
          <section v-if="flowMetrics" class="panel">
            <div class="panel-title">
              <span>📊 离线测试集评估（基线对比）</span>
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
                    <td class="mono" style="color: var(--accent); font-weight: 600">
                      {{ row.gru?.mae.toFixed(4) }}
                    </td>
                    <td class="mono">{{ row.gru?.rmse.toFixed(4) }}</td>
                    <td class="mono">
                      {{ ((row.gru?.levelAccuracy ?? 0) * 100).toFixed(1) }}%
                    </td>
                    <td class="mono text-dim">{{ row.persistence?.mae.toFixed(4) }}</td>
                    <td class="mono text-dim">{{ row.historicalAverage?.mae.toFixed(4) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p class="footnote text-faint">
              数据说明：{{ flowMetrics.data.description }}（{{ flowMetrics.data.segments }} 条路段 ×
              {{ flowMetrics.data.days }} 天，按时间顺序切分 {{ flowMetrics.data.split.train }} /
              {{ flowMetrics.data.split.val }} / {{ flowMetrics.data.split.test }} 天，测试样本
              {{ flowMetrics.data.samples.test.toLocaleString() }} 条）。
            </p>
          </section>
        </template>
      </template>

      <!-- ==================================================== Tab 2: 事故判别器 -->
      <template v-else>
        <div v-if="!status?.models.accident.ready || !accidentMetrics" class="panel empty">
          <p>事故候选判别模型尚未训练。</p>
          <button class="btn btn-primary" :disabled="isTraining" @click="triggerTrain('accident')">
            立即训练事故模型
          </button>
        </div>

        <template v-else>
          <!-- 帧级指标对比 + ROC -->
          <div class="two-col">
            <section class="panel">
              <div class="panel-title">
                <span>⚡ 帧级判别性能对比（测试集）</span>
                <span class="mono text-faint small">
                  最优阈值 {{ accidentMetrics.threshold.toFixed(2) }}
                </span>
              </div>
              <div class="table-wrap">
                <table class="table">
                  <thead>
                    <tr>
                      <th>方法</th>
                      <th>Precision</th>
                      <th>Recall</th>
                      <th>F1</th>
                      <th>AUC</th>
                      <th>FPR</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="key in ['rule', 'logistic', 'mlp']" :key="key">
                      <td>
                        <strong v-if="key === 'mlp'" style="color: var(--accent)">
                          {{ accidentMetrics.methods[key] }}
                        </strong>
                        <span v-else>{{ accidentMetrics.methods[key] }}</span>
                      </td>
                      <td class="mono">{{ accidentMetrics.frameLevel[key]?.precision.toFixed(4) }}</td>
                      <td class="mono">{{ accidentMetrics.frameLevel[key]?.recall.toFixed(4) }}</td>
                      <td class="mono" :style="key === 'mlp' ? { color: 'var(--ok)', fontWeight: 700 } : {}">
                        {{ accidentMetrics.frameLevel[key]?.f1.toFixed(4) }}
                      </td>
                      <td class="mono">
                        {{ accidentMetrics.frameLevel[key]?.auc?.toFixed(4) ?? '—' }}
                      </td>
                      <td class="mono text-dim">
                        {{ accidentMetrics.frameLevel[key]?.falsePositiveRate.toFixed(4) }}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>

              <div class="sub-title">置换特征重要性（Top 10 · AUC 下降量）</div>
              <div class="feat-list">
                <div v-for="f in topFeatures" :key="f.key" class="feat-row">
                  <span class="feat-name">{{ f.label }}</span>
                  <div class="feat-track">
                    <div class="feat-fill" :style="{ width: `${Math.max(f.ratio * 100, 2)}%` }" />
                  </div>
                  <span class="mono feat-val">{{ f.auc_drop.toFixed(4) }}</span>
                </div>
              </div>
            </section>

            <!-- ROC 曲线 -->
            <section class="panel">
              <div class="panel-title">
                <span>📉 ROC 曲线对比</span>
                <span class="text-faint small">越贴近左上角越好</span>
              </div>
              <div class="roc-wrap">
                <svg :viewBox="`0 0 ${ROC_SIZE} ${ROC_SIZE}`" class="roc-svg">
                  <rect
                    :x="ROC_PAD.left"
                    :y="ROC_PAD.top"
                    :width="ROC_PLOT"
                    :height="ROC_PLOT"
                    fill="none"
                    stroke="var(--border-strong)"
                  />
                  <line
                    :x1="ROC_PAD.left"
                    :y1="ROC_PAD.top + ROC_PLOT"
                    :x2="ROC_PAD.left + ROC_PLOT"
                    :y2="ROC_PAD.top"
                    stroke="var(--text-faint)"
                    stroke-dasharray="3 4"
                    stroke-opacity="0.5"
                  />
                  <polyline
                    :points="rocPath(accidentMetrics.roc.rule)"
                    fill="none"
                    stroke="var(--text-faint)"
                    stroke-width="1.6"
                    stroke-dasharray="4 3"
                  />
                  <polyline
                    :points="rocPath(accidentMetrics.roc.logistic)"
                    fill="none"
                    stroke="var(--warn)"
                    stroke-width="1.8"
                  />
                  <polyline
                    :points="rocPath(accidentMetrics.roc.mlp)"
                    fill="none"
                    stroke="var(--accent)"
                    stroke-width="2.4"
                  />
                  <text
                    :x="ROC_PAD.left + ROC_PLOT / 2"
                    :y="ROC_SIZE - 8"
                    text-anchor="middle"
                    class="axis-text"
                  >
                    FPR（误报率）
                  </text>
                  <text
                    :x="12"
                    :y="ROC_PAD.top + ROC_PLOT / 2"
                    text-anchor="middle"
                    :transform="`rotate(-90 12 ${ROC_PAD.top + ROC_PLOT / 2})`"
                    class="axis-text"
                  >
                    TPR（检出率）
                  </text>
                </svg>

                <div class="legend small text-dim">
                  <span>
                    <i class="dot" style="background: var(--accent)" />
                    MLP (AUC {{ accidentMetrics.frameLevel.mlp?.auc?.toFixed(3) }})
                  </span>
                  <span>
                    <i class="dot" style="background: var(--warn)" />
                    逻辑回归 (AUC {{ accidentMetrics.frameLevel.logistic?.auc?.toFixed(3) }})
                  </span>
                  <span>
                    <i class="dot" style="background: var(--text-faint)" />
                    原规则 (AUC {{ accidentMetrics.frameLevel.rule?.auc?.toFixed(3) }})
                  </span>
                </div>
              </div>
            </section>
          </div>

          <!-- 场景级评估（完整 L2 + L3） -->
          <section class="panel">
            <div class="panel-title">
              <span>🛡 场景级端到端评估（完整 L2 + L3 链路 · {{ accidentMetrics.data.episodes.test }} 个测试场景）</span>
            </div>
            <div class="table-wrap">
              <table class="table">
                <thead>
                  <tr>
                    <th>L2 评分模式</th>
                    <th>事故检出率</th>
                    <th>误报率（FAR）</th>
                    <th>Precision</th>
                    <th>F1</th>
                    <th>平均检测延迟</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="mode in ['rule', 'ml', 'hybrid']" :key="mode">
                    <td>
                      <strong>{{ accidentMetrics.eventModes[mode] }}</strong>
                      <span class="mono text-faint small"> ({{ mode }})</span>
                    </td>
                    <td class="mono" style="color: var(--ok)">
                      {{ ((accidentMetrics.eventLevel[mode]?.detectionRate ?? 0) * 100).toFixed(1) }}%
                    </td>
                    <td class="mono">
                      {{ ((accidentMetrics.eventLevel[mode]?.falseAlarmRate ?? 0) * 100).toFixed(1) }}%
                    </td>
                    <td class="mono">
                      {{ ((accidentMetrics.eventLevel[mode]?.precision ?? 0) * 100).toFixed(1) }}%
                    </td>
                    <td class="mono" style="color: var(--accent); font-weight: 700">
                      {{ (accidentMetrics.eventLevel[mode]?.f1 ?? 0).toFixed(4) }}
                    </td>
                    <td class="mono text-dim">
                      {{
                        accidentMetrics.eventLevel[mode]?.meanDelayFrames != null
                          ? `${accidentMetrics.eventLevel[mode]?.meanDelayFrames?.toFixed(2)} 帧`
                          : '—'
                      }}
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p class="footnote text-faint">
              数据说明：{{ accidentMetrics.data.description }}（训练
              {{ accidentMetrics.data.episodes.train }} / 验证
              {{ accidentMetrics.data.episodes.val }} / 测试
              {{ accidentMetrics.data.episodes.test }} 场景）。可在「事故识别」页面切换
              <code>rule / ml / hybrid</code> 实时对比仿真证据链。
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

.sub-title {
  padding: 12px 14px 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-dim);
  border-top: 1px solid var(--border);
}
.feat-list {
  padding: 4px 14px 14px;
  display: flex;
  flex-direction: column;
  gap: 7px;
}
.feat-row {
  display: grid;
  grid-template-columns: 120px 1fr 58px;
  align-items: center;
  gap: 10px;
  font-size: 12px;
}
.feat-name {
  color: var(--text-dim);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.feat-track {
  height: 7px;
  background: var(--bg-hover);
  border-radius: 3px;
  overflow: hidden;
}
.feat-fill {
  height: 100%;
  background: var(--accent);
}
.feat-val {
  text-align: right;
  font-size: 11px;
  color: var(--text-dim);
}

.roc-wrap {
  padding: 14px;
  display: flex;
  flex-direction: column;
  align-items: center;
}
.roc-svg {
  width: 100%;
  max-width: 300px;
  height: auto;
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
