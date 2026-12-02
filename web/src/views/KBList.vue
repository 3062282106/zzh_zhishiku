<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import PageHead from "../components/PageHead.vue";
import EmptyState from "../components/EmptyState.vue";
import StatusPill from "../components/StatusPill.vue";
import DocMenu from "../components/DocMenu.vue";
import Drawer from "../components/Drawer.vue";
import UploadDrawer from "../components/UploadDrawer.vue";
import LibraryRetrievalTest from "./LibraryRetrievalTest.vue";
import { store, loadLibraries, libraryById } from "../store";
import { api, enc, feishuError } from "../api";
import { VISIBILITY, SOURCE, fmtTime } from "../format";
import { toast, fail } from "../toast";

const route = useRoute();
const router = useRouter();
const libraryId = computed(() => route.params.libraryId || "");
const library = computed(() => libraryById(libraryId.value));
const testing = computed(() => !!libraryId.value && route.query.tab === "retrieval");
const docs = ref([]);
const workspace = ref(null);
const libraryStats = computed(() => Object.fromEntries((workspace.value?.libraries || []).map(row => [row.id, row])));
const workspaceError = ref("");
const selectedId = ref("");
const selectedDoc = computed(() => docs.value.find(doc => doc.id === selectedId.value));
const preview = ref(null);
const previewState = ref("");
const loading = ref(false);
const loadError = ref("");
const filters = ref({ q: "", source: "", status: "" });
const pageNo = ref(1);
const pageSize = 10;
const justAdded = new Set();
const uploadOpen = ref(false);
const feishuDraft = ref(null);
const sourceDocumentId = ref("");
const sourceDoc = computed(() => docs.value.find(doc => doc.id === sourceDocumentId.value));
const newLibraryOpen = ref(false);
const newLibraryName = ref("");
const creating = ref(false);
const busyId = ref("");
const labels = { ...VISIBILITY, running: "处理中", failed: "入库失败", update_failed: "可检索 · 更新失败" };
let request;
let timer;
let overviewRequest;

async function refreshWorkspace() {
  overviewRequest?.abort();
  const controller = new AbortController();
  overviewRequest = controller;
  try {
    workspace.value = await api("/library-workspace", { signal: controller.signal });
    workspaceError.value = "";
  } catch (error) {
    if (!controller.signal.aborted) workspaceError.value = error.message;
  }
}

watch([selectedId, () => selectedDoc.value?.current_version], async ([id, current], _, cleanup) => {
  preview.value = null;
  previewState.value = "";
  if (!id || !selectedDoc.value?.version_count) return;
  const controller = new AbortController();
  cleanup(() => controller.abort());
  previewState.value = "正在读取片段…";
  try {
    const version = current || (await api("/documents/" + enc(id) + "/versions", { signal: controller.signal }))[0]?.id;
    if (!version) return;
    const data = await api("/documents/" + enc(id) + "/versions/" + enc(version), { signal: controller.signal });
    if (!controller.signal.aborted) {
      preview.value = data;
      previewState.value = "";
    }
  } catch (error) {
    if (!controller.signal.aborted) previewState.value = error.message;
  }
});

function failure(doc) {
  if (doc.sync_requested) return "";
  if (doc.source_error) return doc.source_error;
  if (doc.file_status === "failed") return doc.file_error || "文档解析失败。";
  if (doc.publication_status === "failed") return doc.publication_error || "索引构建失败。";
  return "";
}

function status(doc) {
  if (failure(doc)) {
    if (doc.visibility_status === "live") return "update_failed";
    if (!doc.current_version) return "failed";
  }
  if (doc.current_version) return doc.visibility_status;
  if (doc.sync_requested || (doc.source === "feishu" && doc.user_imported && doc.auto_sync && !doc.version_count)
      || ["queued", "parsing"].includes(doc.file_status)
      || (doc.file_status === "ready" && (["queued", "indexing"].includes(doc.publication_status)
        || (doc.auto_publish && !doc.publication_status)))) {
    return "running";
  }
  return doc.visibility_status;
}

function sourceLabel(doc) {
  if (doc.source !== "feishu") return SOURCE[doc.source] || doc.source;
  if (!doc.user_imported) return "飞书 · 待绑定";
  return doc.auto_sync ? "飞书 · 自动同步" : "飞书 · 已暂停";
}

const rows = computed(() => {
  const { q, source, status: selected } = filters.value;
  const needle = q.trim().toLowerCase();
  return docs.value.filter(doc =>
    (!needle || doc.title.toLowerCase().includes(needle)) &&
    (!source || doc.source === source) &&
    (!selected || status(doc) === selected)
  ).sort((a, b) => Number(justAdded.has(b.id)) - Number(justAdded.has(a.id)));
});
const pages = computed(() => Math.max(1, Math.ceil(rows.value.length / pageSize)));
const slice = computed(() => rows.value.slice((pageNo.value - 1) * pageSize, pageNo.value * pageSize));
watch(pages, value => { pageNo.value = Math.min(value, pageNo.value); });

async function refreshDocs({ background = false } = {}) {
  const id = libraryId.value;
  if (!id) return;
  if (background && request) return;
  request?.abort();
  const controller = new AbortController();
  request = controller;
  if (!background) loading.value = true;
  try {
    const next = await api("/libraries/" + enc(id) + "/documents", { signal: controller.signal });
    if (request === controller) {
      docs.value = next;
      loadError.value = "";
    }
  } catch (error) {
    if (!background && !controller.signal.aborted) loadError.value = error.message;
  } finally {
    if (request === controller) {
      request = null;
      loading.value = false;
    }
  }
}

watch(libraryId, id => {
  request?.abort();
  request = null;
  loading.value = false;
  loadError.value = "";
  docs.value = [];
  selectedId.value = "";
  sourceDocumentId.value = "";
  resetFilters();
  if (id) {
    store.activeLibrary = id;
    if (!testing.value) refreshDocs();
  } else refreshWorkspace();
}, { immediate: true });
watch(testing, value => { if (!value && !request) refreshDocs(); });
watch([docs, () => route.query.document], ([items, focus]) => {
  if (typeof focus !== "string" || selectedId.value === focus) return;
  if (!items.some(doc => doc.id === focus)) return;
  resetFilters();
  selectedId.value = focus;
  pageNo.value = Math.floor(rows.value.findIndex(doc => doc.id === focus) / pageSize) + 1;
  const query = { ...route.query };
  delete query.document;
  router.replace({ query });
});

onMounted(() => {
  const { feishu, feishu_code: code, ...query } = route.query;
  if (feishu) {
    try {
      const key = "kb.feishu.source-draft";
      const draft = JSON.parse(sessionStorage.getItem(key) || "null");
      sessionStorage.removeItem(key);
      if (draft?.library === libraryId.value) {
        feishuDraft.value = draft;
        uploadOpen.value = true;
      }
    } catch {
      // A missing or invalid form does not invalidate the authorization.
    }
    if (feishu === "ok") toast("飞书已授权。");
    else fail(feishuError(feishu, code));
    router.replace({ query });
  }
  timer = window.setInterval(() => {
    if (document.hidden || busyId.value || testing.value) return;
    if (libraryId.value) refreshDocs({ background: true });
    else refreshWorkspace();
  }, 10000);
});
onUnmounted(() => {
  request?.abort();
  overviewRequest?.abort();
  window.clearInterval(timer);
});

function open(doc, history = false) {
  if (!doc.version_count) {
    if (doc.source_id) sourceDocumentId.value = doc.id;
    return;
  }
  return router.push({ name: "doc", params: { libraryId: libraryId.value, docId: doc.id },
    query: history ? { panel: "history" } : {} });
}

function resetFilters() {
  filters.value = { q: "", source: "", status: "" };
  pageNo.value = 1;
}

function openUpload(draft = null) {
  feishuDraft.value = draft;
  uploadOpen.value = true;
}

function bindSource(doc) {
  sourceDocumentId.value = "";
  openUpload({ library: libraryId.value, binding: { source_id: doc.source_id, id: doc.id, title: doc.title } });
}

function canRetry(doc) {
  return !!failure(doc) && (doc.source !== "feishu" || doc.user_imported);
}

async function sourceAction(doc, enabled) {
  if (busyId.value) return;
  busyId.value = doc.id;
  const base = "/sources/" + enc(doc.source_id);
  try {
    if (enabled === undefined) {
      const result = await api(base + "/sync", { method: "POST" });
      if (result.changed) {
        toast("已同步为新草稿。");
        await refreshDocs();
        open(docs.value.find(row => row.id === doc.id) || doc);
        return;
      }
      toast(result.status === "queued" ? "同步已排队。" : "原文无变化。");
    } else {
      await api(base + "/auto-sync", { method: "PUT", body: { enabled } });
      toast(enabled ? "已开启自动同步。" : "已暂停自动同步。");
    }
  } catch (error) {
    fail(error);
  } finally {
    busyId.value = "";
    await refreshDocs({ background: true });
  }
}

async function retry(doc) {
  if (doc.source_id) return sourceAction(doc);
  if (busyId.value) return;
  busyId.value = doc.id;
  try {
    if (doc.file_status === "failed") {
      await api("/file-jobs/" + enc(doc.file_job_id) + "/retry", { method: "POST" });
    } else {
      await api("/documents/" + enc(doc.id) + "/versions/" + enc(doc.file_job_id) + "/publish", {
        method: "POST", body: {
          expected: doc.current_version,
          valid_from: doc.publication_valid_from,
          valid_until: doc.publication_valid_until,
        },
      });
    }
    toast("已提交重试。");
  } catch (error) {
    fail(error);
  } finally {
    busyId.value = "";
    await refreshDocs({ background: true });
  }
}

async function onUploaded(count, entries) {
  uploadOpen.value = false;
  const binding = feishuDraft.value?.binding;
  feishuDraft.value = null;
  toast(binding ? "飞书账号已绑定，同步已排队。" : "已提交 " + count + " 份文档。");
  justAdded.clear();
  for (const entry of entries) justAdded.add(entry.document);
  resetFilters();
  const targets = new Set(entries.map(entry => entry.library));
  const [target] = targets;
  if (targets.size === 1 && target !== libraryId.value) {
    await router.push({ name: "kb", params: { libraryId: target } });
  } else {
    await refreshDocs();
  }
}

async function createLibrary() {
  const name = newLibraryName.value.trim();
  if (!name || creating.value) return;
  creating.value = true;
  try {
    const created = await api("/libraries", { method: "POST", body: { name } });
    await loadLibraries();
    newLibraryOpen.value = false;
    newLibraryName.value = "";
    toast("知识库已创建。");
    router.push({ name: "kb", params: { libraryId: created.id } });
  } catch (error) {
    fail(error);
  } finally {
    creating.value = false;
  }
}
</script>

<template>
  <div class="wrap library-workspace">
    <router-link v-if="libraryId" class="back" :to="{ name: 'kb' }">← 全部知识库</router-link>
    <PageHead :title="library?.name || '知识库'">
      <button v-if="!libraryId" class="btn" @click="newLibraryOpen = true">新建知识库</button>
      <button v-if="!testing" class="btn primary" :disabled="!store.libraries.length" @click="openUpload()">添加文档</button>
    </PageHead>

    <nav v-if="libraryId" class="tabs" aria-label="知识库功能">
      <router-link :to="{ name: 'kb', params: { libraryId }, query: {} }"
                   :class="{ on: !testing }" :aria-current="!testing ? 'page' : null">文档</router-link>
      <router-link :to="{ name: 'kb', params: { libraryId }, query: { tab: 'retrieval' } }"
                   :class="{ on: testing }" :aria-current="testing ? 'page' : null">检索测试</router-link>
    </nav>

    <div v-if="!libraryId" class="overview">
      <section class="library-area" aria-label="企业知识库">
        <EmptyState v-if="!store.libraries.length" title="还没有知识库" />
        <div v-else class="library-grid">
          <router-link v-for="item in store.libraries" :key="item.id" class="card library-tile"
                       :to="{ name: 'kb', params: { libraryId: item.id } }">
            <div class="library-tile-head"><span class="library-symbol" aria-hidden="true"></span><span aria-hidden="true" class="tile-arrow">↗</span></div>
            <h2>{{ item.name }}</h2>
            <div class="tile-meta">
              <span>{{ libraryStats[item.id]?.live ?? '—' }} 篇生效</span>
              <span v-if="libraryStats[item.id]?.failed" class="issue-count">{{ libraryStats[item.id].failed }} 项待处理</span>
            </div>
            <p v-if="libraryStats[item.id]?.updated_at" class="tile-date">最近发布 {{ fmtTime(libraryStats[item.id].updated_at) }}</p>
          </router-link>
        </div>
      </section>
      <section class="card overview-panel attention">
        <div class="panel-heading"><h2>待处理</h2><span v-if="workspace" class="muted">{{ workspace.issue_count }} 项</span></div>
        <p v-if="workspaceError" class="issue-empty" role="alert">{{ workspaceError }}</p>
        <p v-else-if="!workspace || !workspace.issues.length" class="issue-empty muted">
          {{ workspace ? '暂无需要处理的文档' : '正在加载…' }}
        </p>
        <ul v-else class="issues">
          <li v-for="item in workspace.issues" :key="item.document">
            <router-link :to="{ name: 'kb', params: { libraryId: item.library }, query: { document: item.document } }">
              <span class="issue-title"><b>{{ item.title }}</b><StatusPill status="failed" :label="item.kind" /></span>
              <span class="muted">{{ item.library_name }}<template v-if="item.model_error"> · 模型调用异常</template><template v-if="item.active"> · 已发布版本可检索</template></span>
              <p v-if="item.message" class="issue-message">{{ item.message }}</p>
            </router-link>
          </li>
        </ul>
        <div class="panel-footer"><router-link class="btn link" :to="{ name: 'tasks' }">查看处理任务</router-link></div>
      </section>
    </div>

    <LibraryRetrievalTest v-else-if="testing" :key="libraryId" :library-id="libraryId" />

    <div v-else class="document-layout" :class="{ 'with-preview': selectedDoc }">
    <div class="card document-list">
      <div class="doc-toolbar">
        <label class="doc-search">
          <span class="search-symbol" aria-hidden="true"></span>
          <input v-model="filters.q" type="search" aria-label="搜索文档" placeholder="搜索文档标题" @input="pageNo = 1">
        </label>
        <select v-model="filters.source" aria-label="来源" @change="pageNo = 1">
          <option value="">全部来源</option>
          <option v-for="(label, key) in SOURCE" :key="key" :value="key">{{ label }}</option>
        </select>
        <select v-model="filters.status" aria-label="状态" @change="pageNo = 1">
          <option value="">全部状态</option>
          <option v-for="(label, key) in labels" :key="key" :value="key">{{ label }}</option>
        </select>
        <button class="btn refresh" :disabled="loading" @click="refreshDocs()">刷新</button>
      </div>

      <EmptyState v-if="loadError" title="读取文档失败" :note="loadError" />
      <EmptyState v-else-if="loading && !docs.length" title="正在读取文档…" />
      <EmptyState v-else-if="!docs.length" title="暂无文档" />
      <EmptyState v-else-if="!rows.length" title="没有匹配的文档">
        <button class="btn" @click="resetFilters">清除筛选</button>
      </EmptyState>

      <template v-else>
        <div class="document-table">
          <table>
            <thead><tr><th>文档名称</th><th>来源</th><th>状态</th><th>最近发布</th><th>操作</th></tr></thead>
            <tbody>
              <tr v-for="doc in slice" :key="doc.id" :class="{ 'selected-row': selectedId === doc.id }" @click="selectedId = doc.id">
                <td>
                  <button class="doc-link" :aria-pressed="selectedId === doc.id" @click="selectedId = doc.id">{{ doc.title }}</button>
                  <small v-if="doc.owner" class="muted owner">{{ doc.owner }}</small>
                </td>
                <td class="muted source-cell">{{ sourceLabel(doc) }}</td>
                <td>
                  <StatusPill :status="status(doc) === 'update_failed' ? 'failed' : status(doc)" :label="labels[status(doc)]" />
                  <small v-if="failure(doc)" class="doc-error">{{ failure(doc) }}</small>
                  <small v-else-if="doc.sync_requested && doc.current_version" class="muted owner">同步中</small>
                </td>
                <td class="muted date-cell">{{ fmtTime(doc.live_updated_at) }}</td>
                <td @click.stop>
                  <div class="row-actions">
                    <button v-if="canRetry(doc)" class="btn sm" :disabled="!!busyId" @click="retry(doc)">重试</button>
                    <DocMenu :doc="doc" @changed="refreshDocs()" @deleted="refreshDocs()"
                             @open-doc="open(doc)" @history="open(doc, true)">
                      <template v-if="doc.source_id" #default="{ close }">
                        <button @click="close(); sourceDocumentId = doc.id">同步设置</button>
                      </template>
                    </DocMenu>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="table-foot">
          <span>共 {{ rows.length }} 篇文档</span>
          <div v-if="pages > 1" class="pager">
            <button :disabled="pageNo <= 1" aria-label="上一页" @click="pageNo--">‹</button>
            <span class="mono">{{ pageNo }} / {{ pages }}</span>
            <button :disabled="pageNo >= pages" aria-label="下一页" @click="pageNo++">›</button>
          </div>
        </div>
      </template>
    </div>
    <aside v-if="selectedDoc" class="card doc-preview">
      <div class="panel-heading"><h2>{{ selectedDoc.title }}</h2><button class="btn ghost sm" @click="selectedId = ''">关闭</button></div>
      <div class="preview-body">
        <p class="muted">{{ sourceLabel(selectedDoc) }} · {{ labels[status(selectedDoc)] }}</p>
        <p v-if="failure(selectedDoc)" class="doc-error" role="status">{{ failure(selectedDoc) }}</p>
        <p v-if="previewState" class="muted" role="status">{{ previewState }}</p>
        <template v-else-if="preview">
          <p class="muted">{{ preview.chunks.length }} 个分块</p>
          <article v-for="(part, index) in preview.chunks.slice(0, 3)" :key="part.chunk_id || index" class="preview-chunk">
            <b>{{ part.heading_path?.join(' / ') || '片段 ' + (index + 1) }}</b>
            <p>{{ part.text }}</p>
          </article>
        </template>
        <p v-else class="muted">处理完成后可预览分块。</p>
        <div class="row-actions">
          <button v-if="canRetry(selectedDoc)" class="btn sm" :disabled="!!busyId" @click="retry(selectedDoc)">重试</button>
          <button v-if="selectedDoc.source_id" class="btn sm" @click="sourceDocumentId = selectedDoc.id">同步设置</button>
          <button v-if="selectedDoc.version_count" class="btn sm primary" @click="open(selectedDoc)">打开完整文档</button>
        </div>
      </div>
    </aside>
    </div>
  </div>

  <UploadDrawer v-if="uploadOpen" :library-id="libraryId" :feishu-draft="feishuDraft" allow-feishu
                @close="uploadOpen = false" @uploaded="onUploaded" />

  <Drawer v-if="sourceDoc" title="同步设置" :subtitle="sourceDoc.title" :autofocus="false" @close="sourceDocumentId = ''">
    <dl class="source-facts">
      <dt>来源</dt><dd>{{ sourceLabel(sourceDoc) }}</dd>
      <dt>最近发布</dt><dd>{{ fmtTime(sourceDoc.live_updated_at) }}</dd>
      <dt>上次同步尝试</dt><dd>{{ fmtTime(sourceDoc.source_checked_at) }}</dd>
      <dt>文档链接</dt><dd><a class="doc-link" :href="sourceDoc.source_url" target="_blank" rel="noopener noreferrer">打开原文 ↗</a></dd>
    </dl>
    <p v-if="failure(sourceDoc)" class="doc-error" role="status">{{ failure(sourceDoc) }}</p>
    <template #footer>
      <button v-if="sourceDoc.source === 'feishu'" class="btn" :disabled="!!busyId" @click="bindSource(sourceDoc)">
        {{ sourceDoc.user_imported ? '更换飞书账号' : '绑定飞书账号' }}
      </button>
      <template v-if="sourceDoc.source !== 'feishu' || sourceDoc.user_imported">
        <button v-if="sourceDoc.source === 'feishu'" class="btn" :disabled="!!busyId"
                @click="sourceAction(sourceDoc, !sourceDoc.auto_sync)">
          {{ sourceDoc.auto_sync ? '暂停自动同步' : '开启自动同步' }}
        </button>
        <button class="btn primary" :disabled="!!busyId || !!sourceDoc.sync_requested" @click="sourceAction(sourceDoc)">
          {{ sourceDoc.sync_requested ? '同步已排队' : '立即同步' }}
        </button>
      </template>
    </template>
  </Drawer>

  <Drawer v-if="newLibraryOpen" title="新建知识库" @close="newLibraryOpen = false">
    <label class="field">
      <span>知识库名称</span>
      <input v-model="newLibraryName" type="text" placeholder="例如：售后政策" maxlength="160" @keydown.enter="createLibrary">
    </label>
    <template #footer>
      <button class="btn" @click="newLibraryOpen = false">取消</button>
      <button class="btn primary" :disabled="creating || !newLibraryName.trim()" @click="createLibrary">创建</button>
    </template>
  </Drawer>
</template>

<style scoped>
.library-workspace :deep(.page-head) { align-items:center; margin-bottom:20px; }
.library-workspace :deep(.page-head h1) { font-size:clamp(23px, 2.5vw, 30px); font-weight:690; letter-spacing:-.035em; overflow-wrap:anywhere; }
.back { display: inline-block; margin-bottom: 8px; color: var(--ink-2); font-size: 13px; }
.back:hover, .doc-link:hover { color: var(--brand-ink); text-decoration: underline; }
.library-workspace .tabs { gap:20px; }
.library-area { min-width:0; }
.library-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:14px; }
.library-tile { display:flex; flex-direction:column; gap:8px; padding:16px 18px; min-height:142px; color:var(--ink); border-radius:12px; transition:background .15s,border-color .15s; }
.library-tile:hover { border-color:#aebcfb; background:#fbfcff; }
.library-tile-head,.tile-meta { display:flex; align-items:center; gap:9px; }
.library-tile-head { justify-content:space-between; }
.library-symbol { width:28px;height:26px;border-radius:7px;background:var(--brand-weak); position:relative; }
.library-symbol::after { content:""; position:absolute; inset:7px; border:1.5px solid var(--brand-ink); border-radius:2px; box-shadow:0 -3px 0 -1.5px var(--brand-ink); }
.tile-arrow { color:var(--muted); font-size:15px; }
.library-tile h2 { font-size:16px; line-height:1.35; font-weight:650; overflow-wrap:anywhere; }
.tile-meta { font-size:13px; color:var(--ink-2); flex-wrap:wrap; }
.tile-date { font-size:12px; color:var(--muted); margin-top:auto; }
.doc-toolbar { display:grid; grid-template-columns:minmax(130px,1fr) repeat(2,minmax(95px,136px)) auto; gap:8px; align-items:center; padding:12px 14px; }
.doc-search { display:flex; align-items:center; gap:8px; height:34px; max-width:340px; min-width:0; padding:0 10px; border:1px solid var(--line-2); border-radius:6px; background:#fff; }
.doc-search:focus-within { border-color:var(--brand); }
.doc-search input { width:100%; min-width:0; color:var(--ink); border:0; background:transparent; outline:0; font-size:13px; box-shadow:none; }
.search-symbol { width:10px; height:10px; flex:none; border:1.5px solid var(--muted); border-radius:50%; position:relative; }
.search-symbol::after { content:""; width:4px; height:1.5px; background:var(--muted); position:absolute; right:-3px; bottom:-1px; transform:rotate(45deg); }
.document-table { overflow-x: auto; }
.document-table table { min-width: 600px; }
.document-table th:first-child { width: 37%; }
.document-table th:nth-child(3) { width: 23%; }
.document-table td { vertical-align:middle; padding-block:7px; }
.document-table tbody tr:hover, .document-table .selected-row { background:#f4f6ff; }
.doc-link { text-align: left; font: inherit; font-weight: 600; color: var(--ink); overflow-wrap: anywhere; white-space:normal; }
.row-actions { display: flex; gap: 6px; }
.source-cell, .date-cell, .row-actions { white-space: nowrap; }
.owner, .doc-error { display: block; margin-top: 4px; }
.doc-error { color: var(--red); font-size: 12px; overflow-wrap: anywhere; }
.refresh { margin-left: auto; }
.source-facts { display: grid; grid-template-columns: max-content 1fr; gap: 12px 24px; }
.source-facts dt { color: var(--muted); }
.source-facts dd { margin: 0; }
.overview, .document-layout.with-preview { display: grid; grid-template-columns: minmax(0, 1.9fr) minmax(280px, 1fr); align-items: start; gap: 17px; }
.overview-panel, .document-list, .doc-preview { min-width: 0; }
.panel-heading { display:flex; align-items:center; justify-content:space-between; gap:12px; padding:14px 16px; border-bottom:1px solid var(--line); }
.panel-heading h2 { font-size:15px; overflow-wrap:anywhere; }
.attention .panel-heading { background:#fbfcfe; border-radius:10px 10px 0 0; }
.panel-heading .muted, .issue-empty { font-size:13px; }
.issues { list-style:none; padding:0; margin:0; max-height:450px; overflow:auto; }
.issues a { display:block; padding:11px 16px; color:var(--ink); }
.issues a:hover { background:var(--bg); }
.issues li + li, .panel-footer { border-top:1px solid var(--line); }
.issue-title { display:flex; justify-content:space-between; align-items:flex-start; gap:8px; }
.issue-message, .issue-empty, .issue-title b { overflow-wrap:anywhere; }
.issue-message { font-size:12px; color:var(--ink-2); margin-top:4px; }
.issue-count { color:var(--red); font-weight:600; }
.issue-empty, .panel-footer, .preview-body { padding:14px 16px; }
.preview-body { display:grid; gap:10px; }
.preview-chunk { border-top:1px solid var(--line); padding-top:10px; }
.preview-chunk p { white-space:pre-wrap; overflow-wrap:anywhere; max-height:130px; overflow:auto; margin-top:4px; }
@media (max-width: 960px) { .overview, .document-layout.with-preview { grid-template-columns:1fr; } }
@media (max-width: 620px) {
  .library-workspace :deep(.page-head) { align-items:flex-start; flex-wrap:wrap; }
  .doc-toolbar { grid-template-columns:repeat(2,minmax(0,1fr)) auto; }
  .doc-search { grid-column:1/-1; max-width:none; }
}
@media (max-width: 390px) { .library-grid { grid-template-columns:1fr; } }
</style>
