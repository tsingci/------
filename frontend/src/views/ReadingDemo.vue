<script setup>
import { onMounted, ref } from 'vue'
import AppIcon from '../components/AppIcon.vue'

const payload = ref(null)
const error = ref('')
const loading = ref(true)

async function load() {
  loading.value = true
  error.value = ''
  try {
    const res = await fetch('/api/reading-demo', { headers: { Accept: 'application/json' } })
    const body = await res.json()
    if (!res.ok) throw new Error(body.error || '接口请求失败')
    payload.value = body
  } catch (e) {
    error.value = e.message || '无法读取演示数据'
  } finally {
    loading.value = false
  }
}

function fmt(n, digits = 4) {
  if (n === null || n === undefined || Number.isNaN(Number(n))) return '—'
  return Number(n).toFixed(digits)
}

onMounted(load)
</script>

<template>
  <div class="demo-page">
    <div class="demo-head">
      <button class="back" @click="$emit('exit')">
        <AppIcon name="chevron" :size="14" /> 返回首页
      </button>
      <div>
        <h1>单图读数准确率 · 已标注目标演示</h1>
        <p>锁定样例 s0338 · 仅测一个标注目标 · 图 / 问题 / 读数 / 源表证据同屏对照</p>
      </div>
    </div>

    <div v-if="loading" class="state">正在读取演示数据…</div>
    <div v-else-if="error" class="state err">{{ error }}</div>

    <template v-else-if="payload">
      <div class="banner">
        <AppIcon name="scan" :size="14" />
        <span>{{ payload.disclaimer }}</span>
      </div>

      <div class="grid">
        <section class="card image-card">
          <div class="card-title">
            <h2>实际图片</h2>
            <span class="mono dim">{{ payload.figure_file }}</span>
          </div>
          <div class="image-wrap">
            <img :src="payload.image_url" alt="数据集原始图表" />
            <div class="roi-tag">人工限定目标窗口：面板 H 右下（Alpha 红柱 + 纵轴刻度）</div>
          </div>
        </section>

        <div class="right-col">
          <section class="card">
            <div class="card-title"><h2>问题</h2><span class="tag">中文</span></div>
            <p class="question">{{ payload.question }}</p>
            <p class="dim mono small">{{ payload.question_original }}</p>
            <div v-if="payload.prediction.selection_note" class="method-note">{{ payload.prediction.selection_note }}</div>
          </section>

          <section v-if="payload.prediction.status === 'read'" class="card">
            <div class="card-title"><h2>读数（程序实测）</h2><span class="tag">{{ payload.prediction.method }}</span></div>
            <div class="big-value">{{ fmt(payload.prediction.value, 2) }} <small>Shared DEGs</small></div>
            <div class="kv">
              <span>读数区间</span>
              <b class="mono">{{ fmt(payload.prediction.interval[0], 2) }} – {{ fmt(payload.prediction.interval[1], 2) }}</b>
            </div>
            <div class="kv">
              <span>柱顶 / 基线（像素 y）</span>
              <b class="mono">{{ payload.prediction.bar.top_y }} / {{ payload.prediction.bar.baseline_y }}</b>
            </div>
            <div class="kv">
              <span>红柱列（像素 x）</span>
              <b class="mono">{{ payload.prediction.bar.x0 }}–{{ payload.prediction.bar.x1 }}</b>
            </div>
            <div class="ticks">
              <span v-for="t in payload.prediction.ticks" :key="t.label" class="tick">
                {{ t.label }} @ y={{ t.y }}
              </span>
            </div>
          </section>

          <section v-else class="card">
            <h2>未读出数值</h2>
            <p>{{ payload.prediction.reason }}</p>
          </section>

          <section class="card">
            <div class="card-title"><h2>源表证据</h2><span class="tag pass">原表复算</span></div>
            <div class="kv"><span>文件</span><b class="mono">{{ payload.reference.source_evidence.file }}</b></div>
            <div class="kv"><span>工作表 / 范围</span><b class="mono">{{ payload.reference.source_evidence.sheet }}!{{ payload.reference.source_evidence.range }}</b></div>
            <div class="kv"><span>规则</span><b>{{ payload.reference.source_evidence.rule }}</b></div>
            <p class="dim small">{{ payload.reference.source_evidence.header }}</p>
            <p class="dim small mono">样例单元格：{{ payload.reference.source_evidence.sample_names.join(' · ') }}</p>
            <div class="kv"><span>标注交叉核对</span><b>{{ payload.reference.annotation_cross_check }}</b></div>
          </section>
        </div>
      </div>

      <section class="card verdict" :class="payload.reference.within_5_percent ? 'hit' : 'miss'">
        <div class="verdict-left">
          <div class="metric-label">{{ payload.reference.metric.name }}</div>
          <div class="metric-value">{{ payload.reference.metric.display }}</div>
          <div class="dim small">{{ payload.reference.metric.note }}</div>
          <div class="dim small">样本数 {{ payload.reference.metric.sample_count }} · 只测单个标注目标</div>
        </div>
        <div class="verdict-right">
          <div class="kv"><span>标准值（源表复算）</span><b>{{ fmt(payload.reference.source_value, 0) }} {{ payload.reference.source_unit }}</b></div>
          <div class="kv"><span>绝对误差</span><b class="mono">{{ fmt(payload.reference.absolute_error) }}</b></div>
          <div class="kv"><span>相对误差</span><b class="mono">{{ payload.reference.relative_error === null ? '—' : (payload.reference.relative_error * 100).toFixed(2) + '%' }}</b></div>
          <div class="kv"><span>±5% 判定</span><b>{{ payload.reference.within_5_percent ? '达标' : '未达标' }}</b></div>
        </div>
      </section>
    </template>
  </div>
</template>

<style scoped>
.demo-page { max-width: 1180px; width: 100%; margin: 0 auto; padding: 24px 24px 40px; overflow-y: auto; }
.demo-head { display: flex; align-items: center; gap: 16px; margin-bottom: 16px; }
.demo-head h1 { font-size: 20px; font-weight: 700; margin: 0 0 4px; }
.demo-head p { font-size: 12px; color: var(--muted); margin: 0; }
.back { display: inline-flex; align-items: center; gap: 4px; border: 1px solid var(--border); background: var(--surface); border-radius: 7px; padding: 6px 10px; font-size: 12px; cursor: pointer; color: var(--text-2); transform: rotate(180deg); white-space: nowrap; }
.back:hover { color: var(--primary); border-color: var(--primary-line); }
.state { padding: 40px; text-align: center; color: var(--muted); }
.state.err { color: var(--fail); }
.banner { display: flex; gap: 8px; align-items: flex-start; background: var(--primary-soft); border: 1px solid var(--primary-line); color: var(--primary); border-radius: 8px; padding: 9px 12px; font-size: 12px; line-height: 1.6; margin-bottom: 14px; }
.grid { display: grid; grid-template-columns: minmax(0, 1.05fr) minmax(360px, .95fr); gap: 14px; align-items: start; }
.right-col { display: flex; flex-direction: column; gap: 14px; }
.card { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius-lg); box-shadow: var(--shadow-sm); padding: 14px 16px; }
.card-title { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; margin-bottom: 10px; }
.card-title h2 { font-size: 14px; font-weight: 680; margin: 0; }
.tag { font-size: 10px; color: var(--muted); background: var(--surface-3); border-radius: 999px; padding: 2px 8px; }
.tag.pass { color: var(--pass); background: var(--pass-soft); }
.image-wrap { position: relative; background: var(--surface-2); border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }
.image-wrap img { display: block; width: 100%; height: auto; max-height: 640px; object-fit: contain; }
.roi-tag { position: absolute; left: 8px; bottom: 8px; background: rgba(22, 61, 128, .88); color: #fff; font-size: 10.5px; padding: 4px 8px; border-radius: 5px; }
.question { font-size: 14px; font-weight: 600; line-height: 1.6; margin: 0 0 6px; }
.small { font-size: 11px; }
.dim { color: var(--muted); }
.mono { font-family: var(--mono); }
.method-note { margin-top: 8px; font-size: 11px; color: var(--text-2); background: var(--surface-2); border: 1px dashed var(--border); border-radius: 6px; padding: 7px 9px; line-height: 1.6; }
.big-value { font-size: 30px; font-weight: 750; color: var(--primary); margin: 4px 0 10px; }
.big-value small { font-size: 12px; font-weight: 500; color: var(--muted); }
.kv { display: flex; justify-content: space-between; gap: 10px; font-size: 12px; padding: 5px 0; border-bottom: 1px dashed var(--border); }
.kv span { color: var(--muted); flex: none; }
.kv b { font-weight: 600; text-align: right; }
.ticks { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 9px; }
.tick { font-family: var(--mono); font-size: 10px; color: var(--ocr); background: var(--ocr-soft); border-radius: 4px; padding: 2px 6px; }
.verdict { margin-top: 14px; display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, .9fr); gap: 20px; border-left: 4px solid var(--border-strong); }
.verdict.hit { border-left-color: var(--pass); background: linear-gradient(90deg, var(--pass-soft), var(--surface) 38%); }
.verdict.miss { border-left-color: var(--fail); background: linear-gradient(90deg, var(--fail-soft), var(--surface) 38%); }
.metric-label { font-size: 12px; color: var(--muted); }
.metric-value { font-size: 28px; font-weight: 780; color: var(--pass); margin: 3px 0 6px; }
.miss .metric-value { color: var(--fail); }
@media (max-width: 980px) { .grid, .verdict { grid-template-columns: 1fr; } }
</style>
