<script setup>
import { computed } from 'vue'
import AppIcon from './AppIcon.vue'
import { findingStatusMeta, kindText } from '../utils/format'

const props = defineProps({
  finding: { type: Object, required: true },
  active: { type: Boolean, default: false }
})
const emit = defineEmits(['select'])

const meta = computed(() => findingStatusMeta(props.finding.status))
const icon = computed(() => ({
  pass: 'check',
  fail: 'alert',
  review: 'question',
  no_source: 'nosrc'
}[props.finding.status] || 'question'))
const pdfCount = computed(() => props.finding.pdf?.length || 0)
const srcCount = computed(() => props.finding.source?.length || 0)
</script>

<template>
  <button class="finding-card" :class="['tone-' + meta.tone, { active }]" @click="emit('select', finding.id)">
    <span class="status-rail" />
    <div class="head">
      <span class="status-icon"><AppIcon :name="icon" :size="14" /></span>
      <span class="title">{{ finding.title }}</span>
      <span class="status-pill">{{ meta.text }}</span>
    </div>
    <p class="summary">{{ finding.summary || '暂无摘要' }}</p>
    <div class="foot">
      <span v-if="finding.kind" class="kind">{{ kindText(finding.kind) }}</span>
      <span class="ev-counts mono">
        <span title="PDF 证据位置">图 {{ pdfCount }}</span>
        <span class="dot">·</span>
        <span title="源表证据位置">表 {{ srcCount }}</span>
      </span>
      <span v-if="finding.resolution" class="resolved-tag" title="已记录复核结果">已复核</span>
      <span v-if="finding.detailsEntries && finding.detailsEntries.length" class="has-detail" title="包含详细信息">
        <AppIcon name="link" :size="11" />
      </span>
    </div>
  </button>
</template>

<style scoped>
.finding-card {
  position: relative;
  display: block; width: 100%;
  flex: none;
  text-align: left;
  padding: 9px 11px 8px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--surface);
  cursor: pointer;
  transition: border-color .15s ease, background .15s ease, box-shadow .15s ease;
  overflow: hidden;
}
.finding-card:hover { border-color: var(--border-strong); background: #fbfdff; }
.finding-card.active {
  border-color: var(--primary-line);
  background: #f8fbff;
  box-shadow: 0 0 0 2px rgba(30, 79, 163, .09), var(--shadow-sm);
}
.status-rail { position: absolute; left: 0; top: 0; bottom: 0; width: 3px; background: var(--border-strong); }
.tone-pass .status-rail { background: var(--pass); }
.tone-fail .status-rail { background: var(--fail); }
.tone-review .status-rail { background: var(--review); }
.tone-nosrc .status-rail { background: var(--nosrc); }
.head { display: flex; align-items: center; gap: 6px; }
.status-icon { display: grid; place-items: center; color: var(--muted); flex: none; }
.tone-pass .status-icon { color: var(--pass); }
.tone-fail .status-icon { color: var(--fail); }
.tone-review .status-icon { color: var(--review); }
.tone-nosrc .status-icon { color: var(--nosrc); }
.title {
  font-size: 13px; font-weight: 600; color: var(--text);
  flex: 1; min-width: 0;
  overflow: hidden; text-overflow: ellipsis; display: -webkit-box;
  -webkit-line-clamp: 2; -webkit-box-orient: vertical; line-height: 1.42;
}
.status-pill {
  flex: none;
  font-size: 10.5px; line-height: 17px;
  padding: 0 6px; border-radius: 4px;
  background: var(--surface-3); color: var(--muted);
  border: 1px solid var(--border);
}
.tone-pass .status-pill { color: var(--pass); background: var(--pass-soft); border-color: var(--pass-line); }
.tone-fail .status-pill { color: var(--fail); background: var(--fail-soft); border-color: var(--fail-line); }
.tone-review .status-pill { color: var(--review); background: var(--review-soft); border-color: var(--review-line); }
.tone-nosrc .status-pill { color: var(--nosrc); background: var(--nosrc-soft); border-color: var(--nosrc-line); }
.summary {
  margin: 4px 0 6px;
  font-size: 12px; line-height: 1.55; color: var(--muted);
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
}
.foot { display: flex; align-items: center; gap: 7px; font-size: 10.5px; color: var(--faint); }
.kind { padding: 0 5px; border-radius: 3px; background: var(--surface-3); color: var(--muted); }
.ev-counts { margin-left: auto; }
.dot { margin: 0 2px; opacity: .6; }
.has-detail { display: inline-flex; color: var(--faint); }
.resolved-tag {
  font-size: 9.5px; line-height: 15px; padding: 0 5px; border-radius: 3px;
  color: var(--pass); background: var(--pass-soft); border: 1px solid var(--pass-line);
}
</style>