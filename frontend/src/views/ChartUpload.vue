<script setup>
import { ref } from 'vue'
import AppIcon from '../components/AppIcon.vue'

const image = ref(null)
const source = ref(null)
const result = ref(null)
const error = ref('')
const loading = ref(false)

const API = '/api/chart-upload'

function pick(e, key) {
  const f = e.target.files && e.target.files[0]
  if (f) { image.value = null; result.value = null; error.value = '' }
  if (f && key === 'image') image.value = f
  if (f && key === 'source') source.value = f
}

function pickSource(e) {
  const f = e.target.files && e.target.files[0]
  if (f) { source.value = f; result.value = null; error.value = '' }
}

async function run() {
  if (!image.value) {
    error.value = '请先选择一张柱图'
    return
  }
  loading.value = true; error.value = ''; result.value = null
  try {
    const form = new FormData()
    form.append('image', image.value)
    if (source.value) form.append('source', source.value)
    const res = await fetch(API + '/analyze', { method: 'POST', body: form })
    const body = await res.json()
    if (!res.ok) throw new Error(body.error || '分析失败')
    result.value = body
  } catch (e) {
    error.value = e.message || '分析失败'
  } finally {
    loading.value = false
  }
}

async function downloadCsv() {
  if (!result.value) return
  const res = await fetch(API + '/csv', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(result.value)
  })
  if (!res.ok) return
  const blob = await res.blob()
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url; a.download = 'chart_bars.csv'; a.click()
  URL.revokeObjectURL(url)
}

function fmt(v, d = 4) {
  return v === null || v === undefined || Number.isNaN(Number(v)) ? '—' : Number(v).toFixed(d)
}
</script>

<template>
  <div class="upload-page">
    <div class="head">
      <button class="back" @click="$emit('exit')"><AppIcon name="chevron" :size="14" /> 返回首页</button>
      <div>
        <h1>通用单图读数 · 上传核验</h1>
        <p>上传普通线性竖柱图即可读数并导出 CSV。附上对应 Excel 可自动匹配和核对。</p>
      </div>
    </div>

    <div class="notice">
      <strong>适用范围：</strong>{{ result ? result.scope_note : '仅支持单张柱图/已裁子图（PNG/JPEG）；复合图、堆叠柱、系列或口径不明一律待复核。映射只看工作表/表头/类别/系列文字证据，绝不用数值接近度挑源表项。' }}
    </div>

    <section class="card form">
      <label>柱图（单张 PNG/JPEG）<input type="file" accept="image/png,image/jpeg" @change="pick($event, 'image')" /></label>
      <label>Excel 源表（选填）<input type="file" accept=".xlsx,.xlsm" @change="pickSource" /></label>
      <button class="primary" :disabled="loading" @click="run">{{ loading ? '读取中…' : '开始读取与匹配' }}</button>
      <button v-if="result" class="ghost" @click="downloadCsv">下载 CSV</button>
      <span v-if="image" class="file">图：{{ image.name }}</span>
      <span v-if="source" class="file">表：{{ source.name }}</span>
    </section>

    <div v-if="error" class="err">{{ error }}</div>

    <template v-if="result">
      <section class="card metric">
        <div>
          <span class="m-label">{{ result.metric.name }}</span>
          <strong class="m-value">{{ result.metric.display }}</strong>
        </div>
        <p>{{ result.metric.note }}</p>
      </section>

      <section class="card">
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>#</th><th>类别</th><th>系列</th><th>图读值</th>
                <th>工作表 / 单元格</th><th>源值</th><th>绝对误差</th><th>相对误差</th><th>状态</th><th>原因</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="r in result.bars" :key="r.index" :class="r.status">
                <td>{{ r.index + 1 }}</td>
                <td>{{ r.category }}</td>
                <td>{{ r.series }}</td>
                <td class="mono">{{ fmt(r.chart_value) }}</td>
                <td class="mono">{{ r.source ? r.source.sheet + ' / ' + r.source.cell + ' / ' + r.source.range : '—' }}</td>
                <td class="mono">{{ r.source ? fmt(r.source.value) : '—' }}</td>
                <td class="mono">{{ fmt(r.absolute_error) }}</td>
                <td class="mono">{{ r.relative_error === null ? '—' : (r.relative_error * 100).toFixed(2) + '%' }}</td>
                <td><span class="pill" :class="r.status">{{ r.status === 'matched' ? '已匹配' : '待复核' }}</span></td>
                <td class="reason">{{ r.reason || (r.source ? '文本证据唯一：' + r.source.rule : '—') }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </template>
  </div>
</template>

<style scoped>
.upload-page { max-width: 1240px; width: 100%; margin: 0 auto; padding: 24px 24px 40px; overflow-y: auto; }
.head { display: flex; gap: 16px; align-items: center; margin-bottom: 14px; }
.head h1 { font-size: 20px; margin: 0 0 4px; }
.head p { font-size: 12px; color: var(--muted); margin: 0; }
.back { display: flex; align-items: center; gap: 4px; border: 1px solid var(--border); background: var(--surface); border-radius: 7px; padding: 6px 10px; font-size: 12px; cursor: pointer; color: var(--text-2); transform: rotate(180deg); white-space: nowrap; }
.notice { background: var(--nosrc-soft); border: 1px solid var(--nosrc-line); border-radius: 8px; padding: 9px 12px; font-size: 11.5px; color: var(--nosrc); line-height: 1.6; margin-bottom: 12px; }
.card { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius-lg); padding: 14px 16px; margin-bottom: 12px; box-shadow: var(--shadow-sm); }
.form { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.form label { font-size: 12px; display: flex; flex-direction: column; gap: 4px; color: var(--muted); }
.form input { font-size: 11px; }
button.primary { border: none; border-radius: 7px; background: var(--primary); color: #fff; padding: 8px 14px; font-size: 12px; cursor: pointer; }
button.primary:disabled { opacity: .6; cursor: wait; }
button.ghost { border: 1px solid var(--border); border-radius: 7px; background: var(--surface); color: var(--text-2); padding: 8px 14px; font-size: 12px; cursor: pointer; }
.file { font-size: 11px; color: var(--faint); }
.err { color: var(--fail); background: var(--fail-soft); border: 1px solid var(--fail-line); padding: 8px 12px; border-radius: 8px; font-size: 12px; margin-bottom: 12px; }
.metric { display: flex; justify-content: space-between; align-items: center; gap: 16px; }
.metric div { display: flex; flex-direction: column; }
.m-label { font-size: 12px; color: var(--muted); }
.m-value { font-size: 22px; color: var(--primary); }
.metric p { font-size: 11px; color: var(--muted); max-width: 640px; margin: 0; line-height: 1.5; }
.table-wrap { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-size: 11.5px; }
th, td { border-bottom: 1px solid var(--border); padding: 7px 8px; text-align: left; white-space: nowrap; }
th { color: var(--muted); font-weight: 600; background: var(--surface-2); }
tr.review { background: var(--nosrc-soft); }
.mono { font-family: var(--mono); }
.reason { white-space: normal; min-width: 260px; color: var(--muted); }
.pill { border-radius: 999px; padding: 1px 7px; font-size: 10px; }
.pill.matched { color: var(--pass); background: var(--pass-soft); }
.pill.review { color: var(--nosrc); background: var(--surface); }
</style>
