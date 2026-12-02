<script setup>
import { computed, onUnmounted, ref } from "vue";
import { api, enc } from "../api";
import { chunkWhere, SOURCE } from "../format";
import EmptyState from "../components/EmptyState.vue";
import StatusPill from "../components/StatusPill.vue";

const props = defineProps({ libraryId: { type: String, required: true } });
const labels = { keyword: "关键词", vector: "向量", fusion: "混合", rerank: "重排" };
const scoreLabels = { keyword: "BM25", vector: "向量分", fusion: "RRF", rerank: "相关性" };
const states = {
  failed: { label: "失败", type: "failed" },
  degraded: { label: "已降级", type: "pending" },
  skipped: { label: "未执行", type: "draft" },
};
const question = ref("");
const active = ref("keyword");
const result = ref(null);
const selected = ref(null);
const busy = ref(false);
const error = ref("");
let request;

const stage = computed(() => result.value?.stages[active.value]);
const rankings = computed(() => Object.entries(result.value?.stages || {}).map(([key, item]) => [
  labels[key], item.hits.findIndex(hit => hit.chunk_id === selected.value?.chunk_id) + 1,
]));

onUnmounted(() => request?.abort());

async function run() {
  const query = question.value.trim();
  if (!query || busy.value) return;
  request = new AbortController();
  busy.value = true;
  error.value = "";
  selected.value = null;
  result.value = null;
  try {
    result.value = await api("/libraries/" + enc(props.libraryId) + "/retrieval-test", {
      method: "POST", signal: request.signal, body: { question: query },
    });
  } catch (problem) {
    if (!request.signal.aborted) error.value = problem.message;
  } finally {
    busy.value = false;
  }
}

function detail(message) {
  return message.replace(/^DashScope returned HTTP (\d+)\.$/, "百炼返回 HTTP $1。");
}

function formatScore(score) {
  return Number(score.toPrecision(4)).toString();
}
</script>

<template>
  <form class="card test-form" @submit.prevent="run">
    <label for="library-test-query">测试问题</label>
    <div class="test-input">
      <input id="library-test-query" v-model="question" maxlength="1024" type="text" required :readonly="busy"
             placeholder="例如：这个 SKU 可以参加活动吗？" />
      <button class="btn primary" :disabled="busy || !question.trim()">{{ busy ? '检索中…' : '开始检索' }}</button>
    </div>
    <p class="muted">检索当前知识库已生效的文档。</p>
  </form>

  <p v-if="error" class="test-error" role="alert">{{ error }}</p>
  <p v-else-if="busy" class="muted test-progress" role="status">正在对比四组检索结果…</p>
  <div v-else-if="!result" class="card test-intro">
    <b>检索对照</b>
    <p class="muted">输入一个问题，查看各阶段的命中片段、排名和耗时。</p>
    <div class="ranks"><span v-for="label in labels" :key="label">{{ label }}</span></div>
  </div>
  <div v-else-if="result" class="card stage-panel">
    <EmptyState v-if="!result.has_chunks" title="当前知识库没有已生效的片段">
      <router-link class="btn" :to="{ name: 'kb', params: { libraryId }, query: {} }">查看文档</router-link>
    </EmptyState>
    <template v-else>
      <nav class="stages" aria-label="检索方式">
        <button v-for="(label, key) in labels" :key="key" type="button" class="stage-button"
                :class="{ active: active === key }" :aria-pressed="active === key" @click="active = key">
          <b>{{ label }}</b>
          <span class="stage-meta">
            <StatusPill v-if="states[result.stages[key].state]" :status="states[result.stages[key].state].type"
                        :label="states[result.stages[key].state].label" />
            <span v-else>{{ result.stages[key].hits.length }} 条</span>
            <span v-if="result.stages[key].duration_ms !== null">{{ result.stages[key].duration_ms }} ms</span>
          </span>
        </button>
      </nav>
      <div class="test-results" :class="{ 'with-detail': selected }">
      <section>
      <p v-if="stage.detail" class="stage-message" :class="{ warning: stage.state !== 'skipped' }" role="status">
        {{ detail(stage.detail) }}
        <template v-if="active === 'rerank' && stage.state === 'degraded'"> 当前显示混合检索的排序。</template>
      </p>
      <EmptyState v-if="!stage.hits.length"
                  :title="stage.state === 'ok' || stage.state === 'degraded' ? '没有命中片段' : '暂无结果'" />
      <ol v-else class="hits" :aria-label="labels[active] + '前五条结果'">
        <li v-for="(hit, index) in stage.hits" :key="hit.chunk_id" class="hit">
          <span class="rank" aria-hidden="true">{{ index + 1 }}</span>
          <article>
            <div class="hit-title">
              <button type="button" class="btn link" :aria-pressed="selected?.chunk_id === hit.chunk_id"
                      @click="selected = hit">{{ hit.title }}</button>
              <span v-if="hit.score != null" class="score">{{ scoreLabels[active] }} {{ formatScore(hit.score) }}</span>
            </div>
            <p class="muted location">{{ hit.heading_path.join(" / ") || chunkWhere(hit) }}</p>
            <p class="snippet">{{ hit.text }}</p>
          </article>
        </li>
      </ol>
      </section>
  <aside v-if="selected" class="result-detail" aria-label="片段详情">
    <div class="detail-heading"><h3>{{ selected.title }}</h3><button class="btn ghost sm" @click="selected = null">关闭</button></div>
    <p v-if="selected.heading_path.length" class="muted">{{ selected.heading_path.join(' / ') }}</p>
    <dl class="reference-meta">
      <dt>来源</dt><dd>{{ SOURCE[selected.platform] || selected.platform }}</dd>
      <dt>原文位置</dt><dd>{{ chunkWhere(selected) }}</dd>
      <dt>版本</dt><dd class="mono">{{ selected.version }}</dd>
      <dt>前 5 名</dt>
      <dd class="ranks"><span v-for="[label, rank] in rankings" :key="label">{{ label }} {{ rank || '—' }}</span></dd>
    </dl>
    <p class="reference-text">{{ selected.text }}</p>
    <div class="detail-actions">
      <router-link v-if="selected.document_id" class="btn" :to="{ name: 'doc',
                    params: { libraryId, docId: selected.document_id }, query: { v: selected.version } }">查看文档版本</router-link>
      <a v-if="selected.source_url.startsWith('https://')" class="btn primary" :href="selected.source_url"
         target="_blank" rel="noopener noreferrer">打开原文 ↗</a>
    </div>
  </aside>
      </div>
    </template>
  </div>
</template>

<style scoped>
.test-form { padding: 16px; display: grid; gap: 8px; }
.test-form label { font-weight: 600; }
.test-form p { font-size: 12px; }
.test-input { display: flex; align-items: center; gap: 8px; }
.test-input input { flex: 1; min-width: 0; }
.test-progress, .test-error { margin: 16px 0; }
.test-error { color: var(--red); }
.stage-panel { margin-top: 14px; }
.test-intro { margin-top:14px; padding:16px; display:grid; gap:8px; }
.test-results.with-detail { display:grid; grid-template-columns:minmax(0, 1.55fr) minmax(270px, 1fr); align-items:start; }
.result-detail { padding:14px 16px; border-left:1px solid var(--line); overflow-wrap:anywhere; }
.detail-heading { display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:8px; }
.detail-heading h3 { font-size:15px; }
.result-detail .reference-meta { margin-top:10px; }
.detail-actions { display:flex; flex-wrap:wrap; gap:7px; margin-top:12px; }
@media (max-width: 900px) {
  .test-results.with-detail { grid-template-columns:1fr; }
  .result-detail { border-left:0; border-top:1px solid var(--line); }
}
.stages { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); border-bottom: 1px solid var(--line); }
.stage-button { display: grid; gap: 5px; padding: 13px 16px 11px; min-width: 0; border-bottom: 2px solid transparent; text-align: left; }
.stage-button + .stage-button { border-left: 1px solid var(--line); }
.stage-button.active { color: var(--brand-ink); background: var(--brand-weak); border-bottom-color: var(--brand); }
.stage-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 8px; min-height: 24px; font-size: 12px; color: var(--ink-2); font-variant-numeric: tabular-nums; }
.stage-message { padding: 12px 16px 0; color: var(--ink-2); font-size: 13px; }
.stage-message.warning { color: var(--amber); }
.hits { margin: 0; padding: 0; list-style: none; }
.hit { display: grid; grid-template-columns: 26px minmax(0, 1fr); gap: 10px; padding: 15px 16px; }
.hit + .hit { border-top: 1px solid var(--line); }
.rank { display: grid; place-items: center; align-self: start; min-height: 24px; border-radius: 6px; background: var(--bg); color: var(--ink-2); font-variant-numeric: tabular-nums; }
.hit-title { display: flex; align-items: baseline; justify-content: space-between; gap: 10px; }
.hit-title button { min-width: 0; text-align: left; white-space: normal; overflow-wrap: anywhere; }
.score, .location { color: var(--muted); font-size: 12px; }
.score { flex: none; font-variant-numeric: tabular-nums; }
.snippet { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 3; overflow: hidden; white-space: pre-wrap; overflow-wrap: anywhere; margin-top: 5px; }
.reference-meta { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 10px 16px; margin: 0; }
.reference-meta dt { color: var(--muted); }
.reference-meta dd { margin: 0; overflow-wrap: anywhere; }
.ranks { display: flex; flex-wrap: wrap; gap: 6px; }
.ranks span { padding: 2px 6px; border-radius: 4px; background: var(--bg); font-size: 12px; }
.reference-text { margin-top: 16px; white-space: pre-wrap; overflow-wrap: anywhere; }
@media (max-width: 620px) {
  .stage-button { padding-inline: 8px; }
  .stage-meta { display: grid; justify-items: start; }
}
</style>
