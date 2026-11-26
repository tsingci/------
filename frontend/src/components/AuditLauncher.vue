<script setup>
import { computed, ref } from 'vue'
import AppIcon from './AppIcon.vue'
import { api } from '../api'
import { defaultProviderId, loadProviders, providers, providersState, toast } from '../store'
import { fileSizeText } from '../utils/format'

const props = defineProps({
  compact: { type: Boolean, default: false },
  openSettings: { type: Function, default: null }
})
const emit = defineEmits(['started'])

const pdfFile = ref(null)
const sourceFile = ref(null)
const providerId = ref(defaultProviderId.value || '')
const mode = ref('auto')
const analysisPage = ref('')
const analysisFocus = ref('')
const bundleInput = ref(null)
const importing = ref(false)
const dragging = ref(false)
const starting = ref(false)
const demoStarting = ref(false)
const progress = ref(0)
const error = ref('')
const pdfInput = ref(null)
const sourceInput = ref(null)

const MAX_PDF = 120 * 1024 * 1024
const MAX_SOURCE = 50 * 1024 * 1024

const providerOptions = computed(() => {
  const list = providers.value.map((p) => ({ value: p.id, label: p.name + (p.model ? ' · ' + p.model : '') }))
  return [{ value: '', label: '不使用供应商（仅程序与 OCR）' }, ...list]
})

const currentProvider = computed(() => providers.value.find((p) => p.id === providerId.value) || null)

const canStart = computed(() => !!pdfFile.value && !starting.value && !demoStarting.value && !importing.value)

function isPdf(file) {
  return /.pdf$/i.test(file.name) || file.type === 'application/pdf'
}
function isSource(file) {
  return /\.(csv|xlsx|xls)$/i.test(file.name)
}

function setPdf(file) {
  error.value = ''
  if (!file) return
  if (!isPdf(file)) {
    error.value = '论文需要是 PDF 文件。'
    return
  }
  if (file.size > MAX_PDF) {
    error.value = 'PDF 超过 120 MB，请压缩或拆分后再上传。'
    return
  }
  pdfFile.value = file
}

function setSource(file) {
  error.value = ''
  if (!file) return
  if (!isSource(file)) {
    error.value = '源表需要是 CSV 或 XLSX 文件。'
    return
  }
  if (file.size > MAX_SOURCE) {
    error.value = '源表超过 50 MB，请精简后再上传。'
    return
  }
  sourceFile.value = file
}

function onDrop(e) {
  dragging.value = false
  const files = Array.from(e.dataTransfer?.files || [])
  if (!files.length) return
  const pdf = files.find(isPdf)
  const src = files.find(isSource)
  if (pdf) setPdf(pdf)
  if (src) setSource(src)
  if (!pdf && !src) error.value = '请拖入 PDF，或 CSV / XLSX 源表。'
}

function onPdfPick(e) {
  setPdf(e.target.files?.[0])
  e.target.value = ''
}
function onSourcePick(e) {
  setSource(e.target.files?.[0])
  e.target.value = ''
}

function clearAll() {
  pdfFile.value = null
  sourceFile.value = null
  error.value = ''
}

async function start() {
  error.value = ''
  if (!pdfFile.value) {
    error.value = '请先选择论文 PDF。'
    return
  }
  if (mode.value === 'ai_only' && analysisPage.value &&
      (!Number.isInteger(Number(analysisPage.value)) || Number(analysisPage.value) < 1)) {
    error.value = '请输入整数 PDF 页码。'
    return
  }
  starting.value = true
  progress.value = 0
  try {
    const result = await api.createAudit({
      pdf: pdfFile.value,
      source: sourceFile.value,
      providerId: providerId.value || '',
      mode: mode.value,
      analysisPage: analysisPage.value,
      analysisFocus: analysisFocus.value,
      onProgress: (p) => { progress.value = p }
    })
    if (!result?.id) throw new Error('后端未返回任务 id。')
    toast('已提交，后台开始核对', 'success')
    emit('started', { id: String(result.id), status: result.status || 'queued' })
    clearAll()
  } catch (err) {
    if (err?.status === 0) {
      error.value = '无法连接后端服务。请确认服务已启动，再重新提交。'
    } else {
      error.value = err?.message || '提交失败，请稍后重试。'
    }
  } finally {
    starting.value = false
    progress.value = 0
  }
}

async function importBundle(event) {
  const file = event.target.files?.[0]
  event.target.value = ''
  if (!file || importing.value) return
  importing.value = true
  error.value = ''
  try {
    const result = await api.importBundle(file)
    emit('started', { id: String(result.id), status: result.status })
    toast('已恢复报告和证据', 'success')
  } catch (err) {
    error.value = err?.message || '导入报告失败。'
  } finally {
    importing.value = false
  }
}

async function startDemo(demoCase) {
  error.value = ''
  demoStarting.value = true
  try {
    const result = await api.startDemo(demoCase)
    if (!result?.id) throw new Error('内置演示接口未返回任务 id。')
    toast('已载入内置样例', 'success')
    emit('started', { id: String(result.id), status: result.status || 'queued' })
  } catch (err) {
    const msg = err?.message || ''
    if (/404|接口不存在|not found/i.test(msg)) {
      error.value = '后台尚未挂载 /api/demo，请仍通过上传 PDF 创建任务。'
    } else if (/无法连接|网络|Failed to fetch|服务异常/i.test(msg) || err?.status === 0) {
      error.value = '无法连接后端服务，内置样例暂不可用。请确认后台已启动，或改用上传 PDF。'
    } else {
      error.value = '内置样例暂不可用：' + (msg || '未知原因') + '。可改用上传 PDF 创建任务。'
    }
  } finally {
    demoStarting.value = false
  }
}

function refreshProviders() {
  loadProviders()
}

function openSettings() {
  if (props.openSettings) props.openSettings()
}
</script>

<template>
  <div class="launcher" :class="{ compact }">
    <div
      class="dropzone"
      :class="{ dragging, filled: !!pdfFile }"
      @click="pdfInput?.click()"
      @dragover.prevent="dragging = true"
      @dragleave.prevent="dragging = false"
      @drop.prevent="onDrop"
    >
      <input ref="pdfInput" type="file" accept="application/pdf,.pdf" hidden @change="onPdfPick" />
      <template v-if="!pdfFile">
        <span class="drop-icon"><AppIcon name="pdf" :size="22" /></span>
        <div class="drop-text">
          <strong>上传论文 PDF</strong>
          <span>点击选择，或把 PDF / CSV / XLSX 拖到这里</span>
        </div>
      </template>
      <template v-else>
        <span class="drop-icon ok"><AppIcon name="pdf" :size="20" /></span>
        <div class="drop-text">
          <strong class="truncate">{{ pdfFile.name }}</strong>
          <span>{{ fileSizeText(pdfFile.size) }} · 点击可更换</span>
        </div>
        <button class="btn btn-ghost btn-sm remove" title="移除" @click.stop="pdfFile = null">
          <AppIcon name="close" :size="14" />
        </button>
      </template>
    </div>

    <div class="source-row">
      <input ref="sourceInput" type="file" accept=".csv,.xlsx,.xls" hidden @change="onSourcePick" />
      <button class="source-btn" :class="{ filled: !!sourceFile }" @click="sourceInput?.click()">
        <AppIcon :name="sourceFile ? 'table' : 'plus'" :size="16" />
        <span class="truncate">{{ sourceFile ? sourceFile.name : '附加源表（CSV / XLSX，可选）' }}</span>
        <span v-if="sourceFile" class="src-size">{{ fileSizeText(sourceFile.size) }}</span>
      </button>
      <button v-if="sourceFile" class="btn btn-ghost btn-sm" title="移除源表" @click="sourceFile = null">
        <AppIcon name="close" :size="14" />
      </button>
    </div>

    <details class="advanced-options">
      <summary>核验设置 <span>供应商与 AI 选项</span></summary>
      <div class="opts">
        <div class="field">
          <label class="label">供应商（可选）</label>
          <div class="select-wrap">
            <select v-model="providerId" class="select">
              <option v-for="o in providerOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
            <button class="btn btn-ghost btn-sm icon-btn" title="刷新供应商" @click="refreshProviders">
              <span v-if="providersState.loading" class="spin" />
              <AppIcon v-else name="refresh" :size="14" />
            </button>
          </div>
        </div>
        <div class="field">
          <label class="label" for="audit-mode">核验方式</label>
          <select id="audit-mode" v-model="mode" class="select">
            <option value="auto">自动让 AI 先判断</option>
            <option value="manual">先停下来问我</option>
            <option value="ai_only">纯 AI 判断 · 测试</option>
          </select>
        </div>
        <div v-if="mode === 'ai_only'" class="field">
          <label class="label" for="ai-page">PDF 页码（可选）</label>
          <input id="ai-page" v-model="analysisPage" type="number" min="1" step="1"
            class="select" placeholder="留空时核验识别到的图表页" />
        </div>
        <div v-if="mode === 'ai_only'" class="field">
          <label class="label" for="ai-focus">核验目标（可选）</label>
          <input id="ai-focus" v-model="analysisFocus" maxlength="100" class="select" placeholder="例如 Figure 2B" />
        </div>
      </div>
    </details>

    <p v-if="providersState.error && !providers.length" class="note warn">
      <AppIcon name="alert" :size="13" />
      <span>{{ providersState.error }}</span>
      <button class="link-btn" @click="openSettings">去设置</button>
    </p>
    <p v-else-if="!providersState.loading && providersState.loaded && !providers.length" class="note">
      <AppIcon name="bot" :size="13" />
      <span>未配置供应商时，仍可用程序规则与 OCR 完成核对。</span>
      <button class="link-btn" @click="openSettings">去设置</button>
    </p>
    <p v-else-if="currentProvider && !currentProvider.hasKey" class="note">
      <AppIcon name="alert" :size="13" />
      <span>该供应商尚未配置密钥，AI 步骤可能失败并转为待复核。</span>
    </p>

    <p v-if="error" class="note error">
      <AppIcon name="alert" :size="13" />
      <span>{{ error }}</span>
    </p>

    <div v-if="starting" class="progress">
      <div class="bar"><span :style="{ width: Math.max(6, progress) + '%' }" /></div>
      <span class="hint">{{ progress >= 100 ? '已上传，等待后台排队…' : '正在上传 ' + progress + '%' }}</span>
    </div>

    <div class="actions primary-actions">
      <input ref="bundleInput" type="file" accept="application/json,.json" hidden @change="importBundle" />
      <button class="btn btn-primary start" :disabled="!canStart" @click="start">
        <span v-if="starting" class="spin" />
        <AppIcon v-else name="play" :size="14" />
        {{ starting ? '提交中…' : '开始三方核验' }}
      </button>
      <button class="btn" :disabled="importing || starting || demoStarting" @click="bundleInput?.click()">
        {{ importing ? '正在导入…' : '导入 JSON' }}
      </button>
    </div>

    <div class="actions demo-actions">
      <button class="btn demo" :disabled="demoStarting || starting" @click="startDemo('original')">
        <span v-if="demoStarting" class="spin" />
        <AppIcon v-else name="sparkles" :size="14" />
        核验原论文全篇
      </button>
      <button class="btn demo" :disabled="demoStarting || starting" @click="startDemo('source-mismatch')"
        title="使用真实论文与专门修改过的 Excel 副本">
        演示源表差异
      </button>
    </div>

    <section class="comparison-demos" aria-labelledby="paired-demo-title">
      <h3 id="paired-demo-title">图 2B 对照演示</h3>
      <p>两组都以同一真实子图为基础。核验范围为图 2B 的 T60 目标柱。</p>
      <div class="comparison-grid">
        <article>
          <button class="btn" :disabled="demoStarting || starting" @click="startDemo('complete')">
            <AppIcon name="check" :size="14" />
            运行完整通过样例
          </button>
          <span>图表和源表数据齐全。</span>
          <a href="/api/demo/complete/xlsx" download>下载完整 XLSX</a>
        </article>
        <article>
          <button class="btn" :disabled="demoStarting || starting" @click="startDemo('incomplete')">
            <AppIcon name="question" :size="14" />
            运行残缺 AI 复核样例
          </button>
          <span>图表局部和源表数据缺失，可请 AI 判断。</span>
          <div class="demo-downloads">
            <a href="/api/demo/incomplete/xlsx" download>下载残缺 XLSX</a>
            <a href="/api/demo/incomplete/pdf" download>下载配套 PDF</a>
          </div>
        </article>
      </div>
    </section>
  </div>
</template>

<style scoped>
.launcher { display: flex; flex-direction: column; gap: 10px; }
.advanced-options {
  border: 1px solid var(--border); border-radius: 7px; background: var(--surface-2);
}
.advanced-options summary {
  display: flex; align-items: center; gap: 8px; padding: 9px 11px;
  cursor: pointer; font-size: 12.5px; font-weight: 600; color: var(--text);
}
.advanced-options summary span { font-weight: 400; color: var(--muted); }
.advanced-options[open] .opts { padding: 0 10px 10px; }
.actions { display: flex; flex-wrap: wrap; gap: 7px; }
.primary-actions .start { flex: 1 1 180px; }
.demo-actions { padding-top: 2px; border-top: 1px solid var(--border); }
.demo-actions .btn { min-height: 32px; font-size: 12px; }
.comparison-demos { border-top: 1px solid var(--border); padding-top: 12px; }
.comparison-demos h3 { font-size: 14px; color: var(--text); }
.comparison-demos p, .comparison-grid article > span {
  font-size: 12px; color: var(--muted); line-height: 1.55;
}
.comparison-demos p { margin: 2px 0 8px; }
.comparison-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
.comparison-grid article {
  display: grid; gap: 6px; justify-items: start; min-width: 0;
  padding: 8px; border: 1px solid var(--border); border-radius: 7px;
  background: var(--surface-2);
}
.comparison-grid .btn { width: 100%; justify-content: flex-start; white-space: normal; text-align: left; }
.comparison-grid a { color: var(--primary); font-size: 12px; }
.demo-downloads { display: flex; flex-wrap: wrap; gap: 5px 10px; }
@media (max-width: 520px) { .comparison-grid { grid-template-columns: 1fr; } }
.dropzone {
  display: flex; align-items: center; gap: 12px;
  padding: 18px 16px;
  border: 1.5px dashed var(--border-strong);
  border-radius: var(--radius);
  background: var(--surface-2);
  cursor: pointer;
  transition: border-color .15s ease, background .15s ease, box-shadow .15s ease;
}
.dropzone:hover { border-color: var(--primary); background: var(--primary-soft); }
.dropzone.dragging { border-color: var(--primary); background: var(--primary-soft); box-shadow: 0 0 0 4px rgba(30, 79, 163, .1); }
.dropzone.filled { border-style: solid; border-color: var(--pass-line); background: var(--pass-soft); }
.drop-icon {
  display: grid; place-items: center;
  width: 40px; height: 40px; flex: none;
  border-radius: 10px;
  background: var(--surface);
  border: 1px solid var(--border);
  color: var(--primary);
}
.drop-icon.ok { color: var(--pass); border-color: var(--pass-line); }
.drop-text { display: flex; flex-direction: column; min-width: 0; flex: 1; line-height: 1.45; }
.drop-text strong { font-size: 13.5px; font-weight: 600; }
.drop-text span { font-size: 12px; color: var(--muted); }
.remove { flex: none; }
.source-row { display: flex; align-items: center; gap: 6px; }
.source-btn {
  flex: 1; min-width: 0;
  display: flex; align-items: center; gap: 8px;
  height: 34px; padding: 0 11px;
  border: 1px solid var(--border); border-radius: var(--radius-sm);
  background: var(--surface); color: var(--muted);
  font-size: 12.5px; cursor: pointer;
  transition: border-color .15s ease, color .15s ease, background .15s ease;
}
.source-btn:hover { border-color: var(--primary); color: var(--primary); background: var(--primary-soft); }
.source-btn.filled { color: var(--text-2); border-color: var(--border-strong); background: var(--surface-2); }
.src-size { margin-left: auto; font-size: 11px; color: var(--faint); flex: none; }
.opts { display: grid; grid-template-columns: 1.4fr 1fr; gap: 10px; }
.select-wrap { display: flex; align-items: center; gap: 4px; }
.icon-btn { padding: 0 6px; min-height: 36px; }
.note {
  display: flex; align-items: center; gap: 6px; flex-wrap: wrap;
  margin: 0; font-size: 12px; color: var(--muted);
  background: var(--surface-2); border: 1px solid var(--border);
  border-radius: var(--radius-sm); padding: 6px 9px;
}
.note.warn { color: var(--nosrc); background: var(--nosrc-soft); border-color: var(--nosrc-line); }
.note.error { color: var(--fail); background: var(--fail-soft); border-color: var(--fail-line); }
.link-btn {
  border: none; background: none; padding: 0; cursor: pointer;
  color: var(--primary); font-size: 12px; font-weight: 600;
}
.link-btn:hover { text-decoration: underline; }
.progress { display: flex; flex-direction: column; gap: 5px; }
.bar { height: 4px; border-radius: 3px; background: var(--surface-3); overflow: hidden; }
.bar span { display: block; height: 100%; background: var(--primary); border-radius: 3px; transition: width .2s ease; }
.actions { display: flex; gap: 8px; margin-top: 2px; }
.start { flex: 1; }
.demo { flex: none; }
.compact .dropzone { padding: 13px 12px; }
.compact .drop-icon { width: 34px; height: 34px; }
.compact .opts { grid-template-columns: 1fr; }
@media (max-width: 520px) {
  .opts { grid-template-columns: 1fr; }
  .actions { flex-direction: column; }
}
</style>
