<script setup>
import { computed, nextTick, onActivated, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import * as pdfjsLib from 'pdfjs-dist'
// 由 Vite 打包成独立资源并给出最终 URL；
// 用 document.baseURI 解析，保证 hash 路由的深链接（#/audit/xxx）也能加载。
import workerAssetUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url'
import AppIcon from './AppIcon.vue'
import { clamp01 } from '../utils/format'

const resolveUrl = (u) => {
  try {
    return new URL(u, document.baseURI).href
  } catch {
    return u
  }
}

/**
 * PDF.js 6 用 new Worker(src, { type: 'module' }) 启动解析线程，Windows/Chromium 上有两个坑：
 * 1. 静态服务器把 .mjs 当 text/plain / octet-stream 返回时，模块脚本的 MIME 校验会失败，
 *    PDF.js 会静默退回主线程假 worker（看着"能用"，但没有实际 worker）；
 * 2. 把 worker 源码包成 blob: 时，worker 里的 import.meta.url 变成 blob:，
 *    按需动态 import 的资源相对路径随之失效。
 * 所以先探一次资源的 MIME：确实是 JS 就直连（真实 worker + 正确的资源基准），
 * 否则才退回 Blob 包装（text/javascript），保证 MIME 不规范的静态站点也能起 worker。
 */
async function pickWorkerSrc() {
  const assetUrl = resolveUrl(workerAssetUrl)
  let type = ''
  try {
    const res = await fetch(assetUrl, { method: 'HEAD', cache: 'no-store' })
    if (res.ok) type = String(res.headers.get('content-type') || '').toLowerCase()
  } catch {
    /* 探测失败按未知 MIME 处理 */
  }
  if (!type || /(javascript|ecmascript)/.test(type)) return assetUrl
  try {
    const res = await fetch(assetUrl)
    if (res.ok) {
      const code = await res.text()
      if (code && code.length > 1000) {
        return URL.createObjectURL(new Blob([code], { type: 'text/javascript' }))
      }
    }
  } catch {
    /* 取不到源码时退回资源地址，交给 pdf.js 自行降级 */
  }
  return assetUrl
}

let workerReady = null
function ensureWorker() {
  if (!workerReady) {
    workerReady = pickWorkerSrc()
      .then((src) => { pdfjsLib.GlobalWorkerOptions.workerSrc = src })
      .catch(() => { /* ignore */ })
  }
  return workerReady
}

const props = defineProps({
  /** PDF 地址（同源，如 /api/audits/<id>/pdf） */
  src: { type: String, default: '' },
  title: { type: String, default: '' },
  /** 当前证据页码（1 起），证据 rect 自带页码时以 rect 为准 */
  page: { type: Number, default: 1 },
  /** [{page, rect:[x0,y0,x1,y1], label, tone, index}] —— 归一化坐标，原点左上 */
  rects: { type: Array, default: () => [] },
  /** [{page, line, rect?}] —— line 为该页正文行号（1 起，由后端给出） */
  lineRefs: { type: Array, default: () => [] },
  activeRect: { type: Number, default: 0 },
  /** 传 0 表示填满父容器（父级需有确定高度） */
  height: { type: Number, default: 0 }
})
const emit = defineEmits(['ready', 'page-change', 'rect-click'])

const scroller = ref(null)
const pagesEl = ref(null)
const loading = ref(false)
const error = ref('')
const pageCount = ref(0)
const fitWidth = ref(0)
const zoom = ref(1)
const currentPage = ref(1)
const lineRows = ref([])
const pageDims = ref({})
const textLoading = ref(false)

const pdfDoc = shallowRef(null)
const pageCache = shallowRef(new Map())

/** 每页当前的渲染任务：缩放/切页时必须先取消，否则同一 canvas 会撞上 pdf.js 的并发保护 */
const renderTasks = new Map()
/** 每页的绘制队列：同一 canvas 上的多次 render 必须串行 */
const paintQueue = new Map()
/** 每页最近一次渲染请求的序号：等待期间若又发起新请求，旧结果必须丢弃 */
const paintSeq = new Map()
/** getPage 的并发去重 */
const pendingPages = new Map()
/** 已真正画上像素的页（调试/暴露用） */
const paintedPages = ref([])
let loadToken = 0
let paintQueued = false
let resizeRaf = 0
let fitObserver = null

const DEFAULT_ASPECT = 1.294

const orderedRects = computed(() =>
  (props.rects || []).map((r, i) => ({ ...r, index: i })).sort((a, b) => (Number(a.page) || 1) - (Number(b.page) || 1))
)

const activeRectInfo = computed(() => orderedRects.value.find((r) => r.index === props.activeRect) || null)

const linesByPage = computed(() => {
  const map = new Map()
  lineRows.value.forEach((row) => {
    if (!map.has(row.page)) map.set(row.page, [])
    map.get(row.page).push(row)
  })
  return map
})

/**
 * 行号引用 → 页面上的实际行位置。
 * 后端给的是"该页第 N 行"，其行切分方式可能与浏览器端不完全一致，
 * 因此优先用同一证据 rect 的纵向中心对齐到最接近的一行；
 * 没有 rect 时才退回第 N 行的位置。标注始终显示后端给出的行号。
 */
const resolvedLines = computed(() => {
  const out = []
  const seen = new Set()
  for (const ref of props.lineRefs || []) {
    const page = Number(ref?.page) || 0
    const line = Number(ref?.line)
    if (!page || !Number.isFinite(line) || line < 1) continue
    const key = page + ':' + line
    if (seen.has(key)) continue
    seen.add(key)
    const rows = linesByPage.value.get(page) || []
    let row = null
    const rect = ref?.rect
    if (Array.isArray(rect) && rect.length >= 4 && rows.length) {
      const center = (Number(rect[1]) + Number(rect[3])) / 2
      let best = null
      let bestDist = Infinity
      rows.forEach((r) => {
        const dist = Math.abs(r.yPct - center)
        if (dist < bestDist) { bestDist = dist; best = r }
      })
      // 只在该行确实落在证据区域内时采用
      if (best && bestDist <= Math.max(0.02, (Number(rect[3]) - Number(rect[1])) / 2 + 0.01)) row = best
    }
    if (!row) row = rows[line - 1] || null
    if (row) out.push({ ...row, sourceLine: line })
    else out.push({ page, index: -1, missing: true, sourceLine: line, yPct: 0.5 })
  }
  return out
})

const highlightedByPage = computed(() => {
  const map = new Map()
  resolvedLines.value.forEach((l) => {
    if (!map.has(l.page)) map.set(l.page, [])
    map.get(l.page).push(l)
  })
  return map
})

const activePage = computed(() => {
  const rect = activeRectInfo.value
  if (rect) return Number(rect.page) || Number(props.page) || 1
  if (resolvedLines.value.length) return resolvedLines.value[0].page
  return Number(props.page) || 1
})

/**
 * 需要展示（并逐页真实绘制）的页面。
 * 注意：它同时驱动模板里的 v-for，切换核验项时 page-slot / canvas 会被销毁重建，
 * 所以任何"因为尺寸缓存还在就跳过渲染"的判断都会留下空白画布。
 */
const evidencePages = computed(() => {
  const set = new Set()
  ;(props.rects || []).forEach((r) => set.add(Number(r.page) || 1))
  resolvedLines.value.forEach((l) => set.add(Number(l.page) || 1))
  if (Number(props.page)) set.add(Number(props.page))
  if (!set.size) set.add(1)
  return [...set].sort((a, b) => a - b)
})

const pageWidth = computed(() => Math.round((fitWidth.value || 760) * zoom.value))

function dims(n) {
  const d = pageDims.value[n]
  const w = pageWidth.value
  const h = d ? Math.round((d.h / d.w) * w) : Math.round(w * DEFAULT_ASPECT)
  return { w, h }
}

function pageStyle(n) {
  const { w, h } = dims(n)
  return { width: w + 'px', height: h + 18 + 'px' }
}

function surfaceStyle(n) {
  return { width: '100%', height: dims(n).h + 'px' }
}

function rectStyle(rect) {
  const r = (rect.rect || [0, 0, 0, 0]).map(clamp01)
  return {
    left: r[0] * 100 + '%',
    top: r[1] * 100 + '%',
    width: Math.max(0.5, (r[2] - r[0]) * 100) + '%',
    height: Math.max(0.4, (r[3] - r[1]) * 100) + '%'
  }
}

function lineStyle(row) {
  return { top: (clamp01(row.yPct) * 100) + '%' }
}

function scrollToActive(smooth = true) {
  const host = scroller.value
  const slot = pagesEl.value?.querySelector('[data-page-slot="' + activePage.value + '"]')
  if (!host || !slot) return
  const top = slot.getBoundingClientRect().top - host.getBoundingClientRect().top + host.scrollTop - 10
  host.scrollTo({ top: Math.max(0, top), behavior: smooth ? 'smooth' : 'auto' })
  currentPage.value = activePage.value
}

function updateCurrentPage() {
  const host = scroller.value
  if (!host || !pagesEl.value) return
  const hostRect = host.getBoundingClientRect()
  const probe = hostRect.top + Math.min(140, hostRect.height * 0.3)
  let nearest = currentPage.value
  pagesEl.value.querySelectorAll('[data-page-slot]').forEach((slot) => {
    if (slot.getBoundingClientRect().top <= probe) nearest = Number(slot.dataset.pageSlot)
  })
  if (nearest !== currentPage.value) {
    currentPage.value = nearest
    emit('page-change', nearest)
  }
}

async function loadPage(n) {
  const doc = pdfDoc.value
  if (!doc) return null
  if (pageCache.value.has(n)) return pageCache.value.get(n)
  let pending = pendingPages.get(n)
  if (!pending) {
    pending = doc.getPage(n).then((page) => {
      if (pdfDoc.value === doc) pageCache.value.set(n, page)
      return page
    })
    pendingPages.set(n, pending)
    const clear = () => { if (pendingPages.get(n) === pending) pendingPages.delete(n) }
    pending.then(clear, clear)
  }
  try {
    return await pending
  } catch {
    return null
  }
}

/** 容器宽度 → 适配宽度；容器还没有宽度时不做决定（避免用 0 把页面缩成 300px） */
function measureFit() {
  const host = scroller.value
  if (!host) return false
  const avail = host.clientWidth
  if (!avail) return false
  const next = Math.max(300, Math.min(900, Math.round(avail - 26)))
  if (next === fitWidth.value) return false
  fitWidth.value = next
  return true
}

/**
 * 把第 n 页真正画进「当前 DOM 里的」canvas。
 *
 * 这是本次修复的核心：v-for 切换证据页时 page-slot 会被销毁再创建，
 * 旧的 canvas 已不在文档中；pageDims 只是尺寸缓存，不能代表像素还在。
 * 因此每次调用都重新查询 canvas，绝不因为 pageDims 命中就跳过渲染。
 */
async function renderPage(n) {
  const num = Number(n)
  if (!num || !pdfDoc.value) return false
  // 同一页的绘制串行化：并发两次 render 会撞上 pdf.js 的 "same canvas" 保护
  const doc = pdfDoc.value
  const prev = paintQueue.get(num) || Promise.resolve()
  const job = prev.then(() => paintPage(num, doc), () => paintPage(num, doc))
  paintQueue.set(num, job)
  job.then(() => { if (paintQueue.get(num) === job) paintQueue.delete(num) }, () => {})
  return job
}

async function paintPage(num, doc) {
  if (!doc || pdfDoc.value !== doc) return false

  // 先取页对象（有缓存），拿到后再查 DOM：等待期间 v-for 可能已经重建过 canvas
  const page = await loadPage(num)
  if (!page || pdfDoc.value !== doc) return false

  // 每次都重新查：只有真的连在文档里的 canvas 才值得画
  const slot = pagesEl.value?.querySelector('[data-page-slot="' + num + '"]')
  const canvas = slot?.querySelector('canvas')
  if (!slot || !canvas || !canvas.isConnected) return false

  if (!fitWidth.value) measureFit()
  const boxWidth = dims(num).w
  const base = page.getViewport({ scale: 1 })
  const viewport = page.getViewport({ scale: boxWidth / base.width })

  // 只记录真实比例（供布局用），尺寸变化不再作为"是否渲染"的依据
  const prevDims = pageDims.value[num]
  if (!prevDims || Math.abs(prevDims.w - viewport.width) > 0.5 || Math.abs(prevDims.h - viewport.height) > 0.5) {
    pageDims.value = { ...pageDims.value, [num]: { w: viewport.width, h: viewport.height } }
  }

  const dpr = Math.min(Math.max(window.devicePixelRatio || 1, 1), 2)
  const bitmapW = Math.max(1, Math.round(viewport.width * dpr))
  const bitmapH = Math.max(1, Math.round(viewport.height * dpr))
  // 直接改 width/height 会清空画布，所以只在尺寸真的变了时设置，随后立刻重画
  if (canvas.width !== bitmapW) canvas.width = bitmapW
  if (canvas.height !== bitmapH) canvas.height = bitmapH

  const seq = (paintSeq.get(num) || 0) + 1
  paintSeq.set(num, seq)

  let task = null
  try {
    // 先发起 render，再取消上一轮：顺序反过来会出现"画布已清空、却没有任务接手"的空白窗口
    task = page.render({
      canvas,
      viewport,
      intent: 'display',
      transform: dpr === 1 ? null : [dpr, 0, 0, dpr, 0, 0]
    })
    const stale = renderTasks.get(num)
    renderTasks.set(num, task)
    if (stale && stale !== task) { try { stale.cancel() } catch { /* ignore */ } }
    slot.classList.add('is-rendering')
    await task.promise
    if (paintSeq.get(num) !== seq) return false
    if (!paintedPages.value.includes(num)) {
      paintedPages.value = [...paintedPages.value, num].sort((a, b) => a - b)
    }
    return true
  } catch (err) {
    // 只有"当前这一轮"的失败才提示；被新请求取消的旧任务直接忽略
    if (paintSeq.get(num) === seq && err?.name !== 'RenderingCancelledException') {
      error.value = '第 ' + num + ' 页渲染失败：' + (err?.message || '未知错误')
    }
    return false
  } finally {
    if (task && renderTasks.get(num) === task) renderTasks.delete(num)
    if (paintSeq.get(num) === seq) slot.classList.remove('is-rendering')
  }
}

/** 按当前 DOM 把所有证据页重画一遍（不是"没画过才画"） */
function paintAll() {
  if (!pdfDoc.value) return Promise.resolve([])
  const list = evidencePages.value.slice()
  if (!list.length) return Promise.resolve([])
  return Promise.all(list.map((p) => renderPage(p)))
}

/** 合并同一轮刷新里的多次触发 */
function paintSoon() {
  if (paintQueued || !pdfDoc.value) return
  paintQueued = true
  nextTick(() => {
    paintQueued = false
    if (pdfDoc.value) void paintAll()
  })
}

async function loadTextLines(token) {
  const doc = pdfDoc.value
  if (!doc) return
  textLoading.value = true
  const rows = []
  try {
    for (let p = 1; p <= doc.numPages; p += 1) {
      if (token !== loadToken) return
      const page = await loadPage(p)
      if (!page) continue
      const viewport = page.getViewport({ scale: 1 })
      const tc = await page.getTextContent()
      const items = []
      for (const item of tc.items || []) {
        if (!item.str || !String(item.str).trim()) continue
        const y = item.transform?.[5]
        const x = item.transform?.[4]
        if (!Number.isFinite(y)) continue
        items.push({ str: String(item.str), x: x || 0, y, w: Math.abs(item.width || 0) })
      }
      items.sort((a, b) => b.y - a.y || a.x - b.x)
      const pageRows = []
      for (const it of items) {
        const row = pageRows.find((r) => Math.abs(r.y - it.y) < 3.2)
        if (row) {
          row.text += it.str
        } else {
          pageRows.push({ page: p, y: it.y, yPct: 1 - it.y / viewport.height, text: it.str })
        }
      }
      rows.push(...pageRows)
    }
    if (token !== loadToken) return
    lineRows.value = rows
    emit('ready', { pages: doc.numPages, lines: rows })
  } catch (err) {
    if (token === loadToken) error.value = '正文行号读取失败：' + (err?.message || '未知错误')
  } finally {
    if (token === loadToken) textLoading.value = false
  }
}

function teardownDoc() {
  renderTasks.forEach((t) => { try { t.cancel() } catch { /* ignore */ } })
  renderTasks.clear()
  paintQueue.clear()
  paintSeq.clear()
  pendingPages.clear()
  paintedPages.value = []
  const doc = pdfDoc.value
  pdfDoc.value = null
  pageCache.value = new Map()
  if (doc) { try { doc.destroy() } catch { /* ignore */ } }
}

async function load() {
  const token = ++loadToken
  teardownDoc()
  if (!props.src) {
    loading.value = false
    error.value = ''
    pageCount.value = 0
    return
  }
  loading.value = true
  error.value = ''
  pageDims.value = {}
  lineRows.value = []
  try {
    await ensureWorker()
    if (token !== loadToken) return
    const doc = await pdfjsLib.getDocument({
      url: props.src,
      cMapUrl: resolveUrl('pdfjs/cmaps/'),
      cMapPacked: true,
      standardFontDataUrl: resolveUrl('pdfjs/standard_fonts/'),
      wasmUrl: resolveUrl('pdfjs/wasm/'),
      isEvalSupported: false
    }).promise
    if (token !== loadToken) { try { doc.destroy() } catch { /* ignore */ } ; return }
    pdfDoc.value = doc
    pageCount.value = doc.numPages
    // 先让模板切到滚动容器（v-if 状态），canvas 存在之后才可能真正绘制
    loading.value = false
    await nextTick()
    attachFitObserver()
    measureFit()
    await nextTick()
    await paintAll()
    await nextTick()
    scrollToActive(false)
    void loadTextLines(token)
  } catch (err) {
    if (token !== loadToken) return
    error.value = err?.name === 'PasswordException'
      ? 'PDF 已加密，暂不支持查看。'
      : '无法打开 PDF：' + (err?.message || '未知错误')
  } finally {
    if (token === loadToken) loading.value = false
  }
}

function setZoom(next) {
  const v = Math.min(2.4, Math.max(0.6, Math.round(next * 100) / 100))
  if (v === zoom.value) return
  zoom.value = v
  // 等模板把 page-surface / canvas 的 CSS 尺寸换成新值，再按新尺寸重画
  nextTick(() => { if (pdfDoc.value) void paintAll() })
}

function jumpTo(n) {
  const page = Math.min(pageCount.value || 1, Math.max(1, Number(n) || 1))
  const slot = pagesEl.value?.querySelector('[data-page-slot="' + page + '"]')
  if (!slot) return
  const host = scroller.value
  if (!host) return
  const top = slot.getBoundingClientRect().top - host.getBoundingClientRect().top + host.scrollTop - 10
  host.scrollTo({ top: Math.max(0, top), behavior: 'smooth' })
  currentPage.value = page
  emit('page-change', page)
}

/**
 * 观察"当前"滚动容器的宽度。loading 期间 v-if 会把 .scroll 整个换掉，
 * 旧的观察目标随即脱离文档，所以这里每次都重新绑定，不能因为已有观察器就跳过。
 */
function attachFitObserver() {
  fitObserver?.disconnect()
  fitObserver = null
  if (!scroller.value) return
  if (typeof ResizeObserver === 'undefined') return
  fitObserver = new ResizeObserver(onViewportResize)
  fitObserver.observe(scroller.value)
}

function onViewportResize() {
  if (resizeRaf) return
  const raf = typeof requestAnimationFrame === 'function' ? requestAnimationFrame : (fn) => setTimeout(fn, 16)
  resizeRaf = raf(() => {
    resizeRaf = 0
    if (!pdfDoc.value) return
    if (!measureFit()) return
    nextTick(() => { if (pdfDoc.value) void paintAll() })
  })
}

watch(() => props.src, () => { void load() })

/**
 * 证据项 / 证据页变化：v-for 会先销毁旧的 page-slot 再建新的，
 * 因此等 DOM 更新完再按"当前 DOM"逐页重画。绝不能用 pageDims 缓存短路。
 */
watch(
  () => [
    Number(props.page) || 0,
    Number(props.activeRect) || 0,
    (props.rects || []).map((r) => Number(r?.page) || 1).join(','),
    (props.lineRefs || []).map((r) => (Number(r?.page) || 0) + ':' + (Number(r?.line) || 0)).join(',')
  ],
  async () => {
    if (!pdfDoc.value) return
    paintSoon()
    await nextTick()
    scrollToActive(true)
  }
)

// 证据页集合本身变了（正文行号晚到、命中新页）也要补画
watch(() => evidencePages.value.join(','), () => { paintSoon() })

onMounted(() => {
  attachFitObserver()
  window.addEventListener('resize', onViewportResize)
  if (props.src) void load()
})

// 堆叠布局切换（height 变化）会同时改变可用宽度
watch(() => props.height, () => {
  if (!pdfDoc.value) return
  nextTick(() => {
    attachFitObserver()
    if (measureFit()) void paintAll()
  })
})

// 路由/页签切回来（keep-alive 恢复）时补一次，防止 DOM 被复用但像素丢失
onActivated(() => {
  if (!pdfDoc.value) return
  nextTick(() => {
    measureFit()
    void paintAll()
  })
})

onBeforeUnmount(() => {
  loadToken += 1
  paintQueued = false
  if (resizeRaf && typeof cancelAnimationFrame === 'function') {
    cancelAnimationFrame(resizeRaf)
    resizeRaf = 0
  }
  fitObserver?.disconnect()
  fitObserver = null
  window.removeEventListener('resize', onViewportResize)
  teardownDoc()
})

defineExpose({ load, jumpTo, repaint: paintAll })
</script>

<template>
  <div class="pdf-viewer" :style="{ height: height ? height + 'px' : '100%' }">
    <div class="toolbar">
      <div class="row file-info">
        <AppIcon name="pdf" :size="15" class="pdf-ico" />
        <span class="truncate title" :title="title">{{ title || '论文 PDF' }}</span>
      </div>
      <div class="row tools">
        <span class="page-ind mono">{{ currentPage }} / {{ pageCount || '—' }}</span>
        <span class="divider" />
        <button class="tool-btn" title="缩小" :disabled="zoom <= 0.6" @click="setZoom(zoom - 0.1)">
          <AppIcon name="zoomOut" :size="15" />
        </button>
        <span class="zoom mono">{{ Math.round(zoom * 100) }}%</span>
        <button class="tool-btn" title="放大" :disabled="zoom >= 2.4" @click="setZoom(zoom + 0.1)">
          <AppIcon name="zoomIn" :size="15" />
        </button>
        <span class="divider" />
        <button class="tool-btn" title="回到证据位置" @click="jumpTo(activePage)">
          <AppIcon name="scan" :size="15" />
        </button>
      </div>
    </div>

    <div class="stage">
      <div v-if="loading" class="state">
        <span class="spin" />
        <span>正在加载 PDF …</span>
      </div>
      <div v-else-if="error" class="state error">
        <AppIcon name="alert" :size="22" />
        <p>{{ error }}</p>
        <button class="btn btn-sm" @click="load">重试</button>
      </div>
      <div v-else-if="!src" class="state">
        <AppIcon name="pdf" :size="22" />
        <p>尚未选择核验任务</p>
      </div>
      <div v-else ref="scroller" class="scroll" @scroll.passive="updateCurrentPage">
        <div ref="pagesEl" class="pages">
          <div
            v-for="n in evidencePages"
            :key="n"
            class="page-slot"
            :data-page-slot="n"
            :style="pageStyle(n)"
          >
            <div class="page-label mono">
              第 {{ n }} 页
              <span class="label-tag">证据页</span>
              <span v-if="orderedRects.some((r) => Number(r.page) === n)" class="label-count">
                {{ orderedRects.filter((r) => Number(r.page) === n).length }} 处高亮
              </span>
            </div>
            <div class="page-surface" :class="{ 'is-active': n === activePage }" :style="surfaceStyle(n)">
              <canvas />
              <div class="overlay">
                <div
                  v-for="r in orderedRects.filter((x) => Number(x.page) === n && x.rect)"
                  :key="r.index"
                  class="ev-rect"
                  :class="[{ active: r.index === props.activeRect }, 'tone-' + (r.tone || 'primary')]"
                  :style="rectStyle(r)"
                  :title="r.label || '证据区域'"
                  @click="emit('rect-click', r.index)"
                >
                  <span v-if="r.index === props.activeRect && r.label" class="ev-tag">{{ r.label }}</span>
                </div>
                <div
                  v-for="row in (highlightedByPage.get(n) || [])"
                  :key="'ln-' + n + '-' + row.sourceLine"
                  class="ev-line"
                  :style="lineStyle(row)"
                  :title="'正文行 L' + row.sourceLine"
                >
                  <span class="ln-gutter mono">L{{ row.sourceLine }}</span>
                  <span class="ln-text">{{ row.missing ? '（未在本页找到该行）' : row.text }}</span>
                </div>
              </div>
              <div v-if="n === activePage" class="page-pin">
                <AppIcon name="scan" :size="12" />
                证据页
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <div v-if="textLoading && !loading" class="text-foot">
      <span class="spin" />
      正在建立正文行号…
    </div>
  </div>
</template>

<style scoped>
.pdf-viewer {
  display: flex; flex-direction: column; min-height: 320px;
  background: var(--surface); border: 1px solid var(--border);
  border-radius: var(--radius); overflow: hidden;
}
.toolbar {
  display: flex; align-items: center; justify-content: space-between; gap: 10px;
  padding: 6px 10px; border-bottom: 1px solid var(--border);
  background: var(--surface-2); flex: none;
}
.file-info { min-width: 0; gap: 7px; flex: 1; color: var(--text-2); }
.pdf-ico { color: var(--fail); }
.title { font-size: 12.5px; font-weight: 600; }
.tools { gap: 3px; flex: none; }
.page-ind { font-size: 11.5px; color: var(--muted); }
.zoom { font-size: 11px; color: var(--muted); min-width: 36px; text-align: center; }
.divider { width: 1px; height: 16px; background: var(--border); margin: 0 3px; }
.tool-btn {
  display: grid; place-items: center; width: 26px; height: 26px;
  border: 1px solid transparent; border-radius: 5px;
  background: transparent; color: var(--muted); cursor: pointer;
}
.tool-btn:hover:not(:disabled) { background: var(--surface-3); color: var(--text); }
.tool-btn:disabled { opacity: .4; cursor: not-allowed; }
.stage { position: relative; flex: 1; min-height: 0; }
.state {
  position: absolute; inset: 0; display: flex; flex-direction: column;
  align-items: center; justify-content: center; gap: 9px;
  color: var(--muted); font-size: 13px; padding: 20px; text-align: center;
}
.state.error { color: var(--fail); }
.state.error p { max-width: 380px; line-height: 1.6; }
.scroll {
  position: absolute; inset: 0; overflow: auto;
  background: repeating-linear-gradient(45deg, #f1f4f9 0 12px, #eef2f7 12px 24px);
  padding: 12px;
}
.pages { display: flex; flex-direction: column; gap: 20px; align-items: center; }
.page-slot { position: relative; display: flex; flex-direction: column; gap: 5px; }
.page-label {
  font-size: 10.5px; color: var(--muted);
  display: flex; align-items: center; gap: 6px; padding-left: 2px; height: 13px; flex: none;
}
.label-tag {
  padding: 0 5px; border-radius: 3px;
  background: var(--primary-soft); color: var(--primary);
  font-size: 9.5px; line-height: 14px;
}
.label-count { margin-left: auto; color: var(--faint); font-size: 9.5px; }
.page-surface {
  position: relative; background: #fff;
  box-shadow: 0 2px 10px rgba(16, 32, 58, .13), 0 0 0 1px rgba(16, 32, 58, .06);
  border-radius: 2px; overflow: hidden; flex: none;
  transition: box-shadow .2s ease;
}
.page-surface.is-active { box-shadow: 0 3px 16px rgba(16, 32, 58, .18), 0 0 0 2px var(--primary-line); }
.page-surface canvas { display: block; width: 100%; height: 100%; }
.overlay { position: absolute; inset: 0; pointer-events: none; }
.ev-rect {
  position: absolute; border: 1.5px solid rgba(30, 79, 163, .75);
  background: rgba(30, 79, 163, .1); border-radius: 2px;
  pointer-events: auto; cursor: pointer;
  transition: background .15s ease, border-color .15s ease, box-shadow .15s ease;
  animation: pulse-ring 1.6s ease-out 2;
}
.ev-rect.tone-fail { border-color: rgba(180, 35, 24, .85); background: rgba(180, 35, 24, .1); }
.ev-rect.tone-review { border-color: rgba(122, 75, 189, .85); background: rgba(122, 75, 189, .1); }
.ev-rect.tone-pass { border-color: rgba(21, 128, 61, .85); background: rgba(21, 128, 61, .1); }
.ev-rect.tone-nosrc { border-color: rgba(138, 100, 18, .85); background: rgba(138, 100, 18, .1); }
.ev-rect.active { border-width: 2px; box-shadow: 0 0 0 3px rgba(30, 79, 163, .22); }
.ev-rect.tone-fail.active { box-shadow: 0 0 0 3px rgba(180, 35, 24, .2); }
.ev-rect:hover { background: rgba(30, 79, 163, .16); }
.ev-tag {
  position: absolute; left: -1px; top: -19px; padding: 0 6px;
  background: var(--primary); color: #fff;
  font-size: 10px; line-height: 17px; border-radius: 3px 3px 3px 0;
  white-space: nowrap; max-width: 240px; overflow: hidden; text-overflow: ellipsis;
  box-shadow: 0 1px 3px rgba(0, 0, 0, .2);
}
.tone-fail .ev-tag { background: var(--fail); }
.tone-review .ev-tag { background: var(--review); }
.tone-pass .ev-tag { background: var(--pass); }
.tone-nosrc .ev-tag { background: var(--nosrc); }
.ev-line {
  position: absolute; left: 0; right: 0; height: 0;
  border-top: 2px solid rgba(180, 35, 24, .5); pointer-events: none;
}
.ln-gutter {
  position: absolute; left: 3px; top: -9px;
  font-size: 8.5px; line-height: 14px;
  background: var(--fail); color: #fff; padding: 0 3px; border-radius: 2px;
}
.ln-text {
  position: absolute; right: 4px; top: -9px; max-width: 46%;
  font-size: 8.5px; line-height: 14px; color: var(--fail);
  background: rgba(255, 255, 255, .9); padding: 0 3px; border-radius: 2px;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.page-pin {
  position: absolute; right: 6px; bottom: 6px;
  display: flex; align-items: center; gap: 3px;
  padding: 1px 6px; border-radius: 3px;
  background: rgba(30, 79, 163, .92); color: #fff;
  font-size: 9.5px; letter-spacing: .3px;
}
.text-foot {
  display: flex; align-items: center; gap: 6px; padding: 5px 10px;
  border-top: 1px solid var(--border); font-size: 11.5px; color: var(--muted);
  background: var(--surface-2); flex: none;
}
</style>
