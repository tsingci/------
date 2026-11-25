<script setup>
import { computed, nextTick, ref, watch } from 'vue'
import AppIcon from './AppIcon.vue'
import { actorMeta, timeText } from '../utils/format'

const props = defineProps({
  events: { type: Array, default: () => [] },
  findings: { type: Array, default: () => [] },
  activeFindingId: { type: String, default: '' },
  status: { type: String, default: '' },
  collapsible: { type: Boolean, default: true }
})
const emit = defineEmits(['select-finding', 'collapsed-change'])

const collapsed = ref(false)
const filter = ref('all')
const expanded = ref({})
const listEl = ref(null)
const follow = ref(true)

const findingTitle = (id) => props.findings.find((f) => f.id === id)?.title || ''

const filtered = computed(() => {
  if (filter.value === 'related' && props.activeFindingId) {
    return props.events.filter((e) => e.findingId === props.activeFindingId || !e.findingId)
  }
  if (filter.value === 'review') {
    return props.events.filter((e) => e.actor === 'human' || e.actor === 'ai')
  }
  return props.events
})

const counts = computed(() => {
  const c = { program: 0, ocr: 0, ai: 0, human: 0 }
  props.events.forEach((e) => { if (c[e.actor] != null) c[e.actor] += 1 })
  return c
})

const waiting = computed(() => props.status === 'awaiting_review')
const running = computed(() => props.status === 'running' || props.status === 'queued')

function stateMeta(state) {
  const s = String(state || '').toLowerCase()
  if (/fail|error|超时|失败/.test(s)) return { text: '失败', tone: 'fail' }
  if (/review|wait|pending_confirm|待复核|等待|选择/.test(s)) return { text: '等待中', tone: 'review' }
  if (/skip|cancel|未执行|跳过/.test(s)) return { text: '未执行', tone: 'muted' }
  if (/done|complete|success|ok|已完成|完成|通过|adopt|采用/.test(s)) return { text: '已完成', tone: 'pass' }
  if (/run|start|progress|processing|进行中|处理/.test(s)) return { text: '进行中', tone: 'running' }
  return { text: state || '记录', tone: 'muted' }
}

function toggle(id) {
  expanded.value = { ...expanded.value, [id]: !expanded.value[id] }
}

function toggleCollapse() {
  collapsed.value = !collapsed.value
  emit('collapsed-change', collapsed.value)
}

function onScroll() {
  const el = listEl.value
  if (!el) return
  follow.value = el.scrollHeight - el.scrollTop - el.clientHeight < 60
}

watch(
  () => props.events.length,
  async () => {
    if (!follow.value) return
    await nextTick()
    const el = listEl.value
    if (el) el.scrollTop = el.scrollHeight
  }
)
</script>

<template>
  <aside class="events" :class="{ collapsed }">
    <header class="ev-head">
      <button class="head-btn" :class="{ disabled: !collapsible }" :title="collapsed ? '展开流程' : '收起流程'" @click="collapsible && toggleCollapse()">
        <span class="pulse" :class="{ live: running }" />
        <span class="head-title">核验流程</span>
        <span class="count mono">{{ events.length }}</span>
        <AppIcon v-if="collapsible" name="chevron" :size="14" class="chev" />
      </button>
      <span v-if="!collapsed" class="head-sub">后台实时事件</span>
    </header>

    <template v-if="!collapsed">
      <div class="filters">
        <button class="f-btn" :class="{ active: filter === 'all' }" @click="filter = 'all'">全部</button>
        <button class="f-btn" :class="{ active: filter === 'related' }" :disabled="!activeFindingId" @click="filter = 'related'">本项</button>
        <button class="f-btn" :class="{ active: filter === 'review' }" @click="filter = 'review'">AI / 人工</button>
      </div>

      <div class="actors">
        <span v-for="a in ['program','ocr','ai','human']" :key="a" class="actor-chip" :class="'a-' + a">
          <span class="dot" /> {{ actorMeta(a).text }} {{ counts[a] }}
        </span>
      </div>

      <div ref="listEl" class="ev-list" @scroll.passive="onScroll">
        <p v-if="!filtered.length" class="ev-empty">
          <AppIcon name="scan" :size="18" />
          <span>{{ events.length ? '当前筛选下没有事件' : '后台尚未回传事件。任务开始后会逐条出现。' }}</span>
        </p>
        <article
          v-for="e in filtered"
          :key="e.id"
          class="ev-item"
          :class="['a-' + e.actor, { clickable: !!e.findingId, expanded: expanded[e.id] }]"
          @click="e.findingId ? emit('select-finding', e.findingId) : toggle(e.id)"
        >
          <div class="ev-top">
            <span class="actor-badge">{{ actorMeta(e.actor).text }}</span>
            <span class="ev-state" :class="'s-' + stateMeta(e.state).tone">{{ stateMeta(e.state).text }}</span>
            <span class="ev-time mono">{{ timeText(e.ts || e.receivedAt) }}</span>
          </div>
          <p class="ev-title">{{ e.title }}</p>
          <p v-if="e.findingId" class="ev-link">
            <AppIcon name="link" :size="11" />
            {{ findingTitle(e.findingId) || '关联核验项' }}
          </p>
          <button v-if="e.detailEntries && e.detailEntries.length" class="ev-more" @click.stop="toggle(e.id)">
            {{ expanded[e.id] ? '收起详情' : '查看详情' }}
            <AppIcon name="chevron" :size="11" :style="{ transform: expanded[e.id] ? 'rotate(180deg)' : 'none' }" />
          </button>
          <div v-if="e.detailEntries && e.detailEntries.length && expanded[e.id]" class="ev-detail">
            <p v-for="(d, i) in e.detailEntries" :key="i" class="ev-detail-row">
              <span v-if="d.label" class="ev-detail-label">{{ d.label }}</span>
              <span class="ev-detail-text">{{ d.text }}</span>
            </p>
          </div>
        </article>
      </div>

      <footer class="ev-foot">
        <span v-if="running" class="live-note"><span class="spin" /> 任务进行中，事件会自动追加</span>
        <span v-else-if="waiting" class="live-note">等待复核，后续处理会追加到流程</span>
        <span v-else class="live-note done">任务已结束，展示本次全部 {{ events.length }} 条事件</span>
      </footer>
    </template>
  </aside>
</template>

<style scoped>
.events {
  display: flex; flex-direction: column;
  min-height: 0;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  overflow: hidden;
  width: 100%;
  height: 100%;
}
.events.collapsed { height: auto; align-self: flex-start; }
.ev-head {
  display: flex; align-items: center; justify-content: space-between; gap: 6px;
  padding: 6px 9px;
  min-width: 0;
  border-bottom: 1px solid var(--border);
  background: var(--surface-2);
  flex: none;
}
.ev-head .head-btn {
  display: flex; align-items: center; gap: 5px; min-width: 0; flex: 1; white-space: nowrap; overflow: hidden;
  border: none; background: none; padding: 2px 0; cursor: pointer; color: var(--text-2);
}
.ev-head .head-btn.disabled { cursor: default; }
.head-title { font-size: 12.5px; font-weight: 700; letter-spacing: .3px; white-space: nowrap; }
.count { font-size: 10.5px; color: var(--muted); background: var(--surface-3); border: 1px solid var(--border); border-radius: 999px; padding: 0 6px; }
.chev { color: var(--muted); transition: transform .18s ease; }
.collapsed .chev { transform: rotate(-90deg); }
.head-sub { font-size: 10px; color: var(--faint); white-space: nowrap; flex: none; }
.pulse { width: 7px; height: 7px; border-radius: 50%; background: var(--faint); flex: none; }
.pulse.live { background: var(--pass); box-shadow: 0 0 0 2px rgba(21, 128, 61, .18); animation: pulse-ring 1.6s ease-out infinite; }
.filters { display: flex; gap: 3px; padding: 6px 8px 0; flex: none; }
.f-btn {
  padding: 2px 7px; font-size: 11px;
  border: 1px solid transparent; border-radius: 4px;
  background: transparent; color: var(--muted); cursor: pointer;
}
.f-btn:hover:not(:disabled) { background: var(--surface-3); color: var(--text); }
.f-btn.active { background: var(--primary-soft); color: var(--primary); border-color: var(--primary-line); font-weight: 600; }
.f-btn:disabled { opacity: .4; cursor: not-allowed; }
.actors { display: flex; flex-wrap: wrap; gap: 4px; padding: 6px 8px 8px; flex: none; }
.actor-chip {
  display: inline-flex; align-items: center; gap: 4px;
  font-size: 10px; padding: 0 6px; line-height: 16px;
  border-radius: 999px; border: 1px solid var(--border);
  background: var(--surface-2); color: var(--muted);
}
.actor-chip .dot { width: 5px; height: 5px; border-radius: 50%; background: currentColor; }
.a-program { color: var(--program); }
.a-ocr { color: var(--ocr); }
.a-ai { color: var(--ai); }
.a-human { color: var(--human); }
.ev-list { flex: 1; min-height: 0; overflow: auto; padding: 0 8px 8px; display: flex; flex-direction: column; gap: 14px; }
.ev-empty {
  display: flex; flex-direction: column; align-items: center; gap: 6px;
  padding: 26px 12px; font-size: 11.5px; color: var(--faint); text-align: center; line-height: 1.6;
}
.ev-item {
  position: relative;
  padding: 6px 8px 7px 10px;
  border: 1px solid var(--border);
  border-left-width: 3px;
  border-radius: 7px;
  background: var(--surface);
  animation: rise .18s ease-out;
}
.ev-item + .ev-item::before {
  content: '↓'; position: absolute; left: 12px; top: -15px;
  font-size: 12px; line-height: 13px; color: var(--muted);
}
.ev-item.clickable { cursor: pointer; }
.ev-item.clickable:hover { background: #fbfdff; border-color: var(--border-strong); }
.ev-item.a-program { border-left-color: var(--program); }
.ev-item.a-ocr { border-left-color: var(--ocr); }
.ev-item.a-ai { border-left-color: var(--ai); }
.ev-item.a-human { border-left-color: var(--human); }
.ev-top { display: flex; align-items: center; gap: 5px; }
.actor-badge {
  font-size: 9.5px; font-weight: 700; letter-spacing: .4px;
  padding: 0 4px; border-radius: 3px; line-height: 14px;
}
.a-program .actor-badge { background: var(--program-soft); color: var(--program); }
.a-ocr .actor-badge { background: var(--ocr-soft); color: var(--ocr); }
.a-ai .actor-badge { background: var(--ai-soft); color: var(--ai); }
.a-human .actor-badge { background: var(--human-soft); color: var(--human); }
.ev-state {
  font-size: 9.5px; line-height: 14px; padding: 0 4px; border-radius: 3px;
  background: var(--surface-3); color: var(--muted);
}
.ev-state.s-pass { background: var(--pass-soft); color: var(--pass); }
.ev-state.s-fail { background: var(--fail-soft); color: var(--fail); }
.ev-state.s-review { background: var(--review-soft); color: var(--review); }
.ev-state.s-running { background: var(--primary-soft); color: var(--primary); }
.ev-time { margin-left: auto; font-size: 9.5px; color: var(--faint); }
.ev-title { margin-top: 2px; font-size: 11.5px; line-height: 1.5; color: var(--text-2); }
.ev-link {
  display: flex; align-items: center; gap: 3px;
  margin-top: 2px; font-size: 10px; color: var(--primary);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.ev-more {
  display: inline-flex; align-items: center; gap: 2px;
  margin-top: 3px; padding: 0; border: none; background: none;
  color: var(--muted); font-size: 10px; cursor: pointer;
}
.ev-more:hover { color: var(--primary); }
.ev-detail {
  margin-top: 4px; padding: 5px 7px;
  background: var(--surface-2); border: 1px dashed var(--border);
  border-radius: 5px;
  font-size: 11px; line-height: 1.6; color: var(--text-2);
  display: flex; flex-direction: column; gap: 3px;
}
.ev-detail-row { display: flex; gap: 5px; align-items: flex-start; }
.ev-detail-label {
  flex: none; font-size: 10px; color: var(--muted);
  background: var(--surface-3); border: 1px solid var(--border);
  border-radius: 3px; padding: 0 4px; line-height: 15px;
}
.ev-detail-text { white-space: pre-wrap; word-break: break-word; }
.ev-foot { flex: none; padding: 6px 10px; border-top: 1px solid var(--border); background: var(--surface-2); }
.live-note { display: flex; align-items: center; gap: 5px; font-size: 10.5px; color: var(--muted); }
.live-note.done { color: var(--faint); }
</style>