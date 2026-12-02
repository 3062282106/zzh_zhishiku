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
  sourceDocumentId.value = "";
  resetFilters();
  if (id) {
    store.activeLibrary = id;
    if (!testing.value) refreshDocs();
  }
}, { immediate: true });
watch(testing, value => { if (!value && !request) refreshDocs(); });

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
    if (!document.hidden && !busyId.value && !testing.value) refreshDocs({ background: true });
  }, 10000);
});
onUnmounted(() => {
  request?.abort();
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
  <div class="wrap">
    <router-link v-if="libraryId" class="back" :to="{ name: 'kb' }">‹ 全部知识库</router-link>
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

    <div v-if="!libraryId" class="card">
      <EmptyState v-if="!store.libraries.length" title="还没有知识库" />
      <table v-else class="library-table">
        <thead><tr><th>知识库名称</th><th></th></tr></thead>
        <tbody>
          <tr v-for="item in store.libraries" :key="item.id">
            <td><router-link class="library-name" :to="{ name: 'kb', params: { libraryId: item.id } }">{{ item.name }}</router-link></td>
            <td class="right"><router-link class="btn sm" :to="{ name: 'kb', params: { libraryId: item.id } }">查看文档</router-link></td>
          </tr>
        </tbody>
      </table>
    </div>

    <LibraryRetrievalTest v-else-if="testing" :key="libraryId" :library-id="libraryId" />

    <div v-else class="card document-list">
      <div class="filters">
        <input v-model="filters.q" class="search" type="search" aria-label="搜索文档" placeholder="搜索文档标题" @input="pageNo = 1">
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
              <tr v-for="doc in slice" :key="doc.id">
                <td>
                  <button v-if="doc.version_count || doc.source_id" class="doc-link" @click="open(doc)">{{ doc.title }}</button>
                  <span v-else>{{ doc.title }}</span>
                  <small v-if="doc.owner" class="muted owner">{{ doc.owner }}</small>
                </td>
                <td class="muted source-cell">{{ sourceLabel(doc) }}</td>
                <td>
                  <StatusPill :status="status(doc) === 'update_failed' ? 'failed' : status(doc)" :label="labels[status(doc)]" />
                  <small v-if="failure(doc)" class="doc-error">{{ failure(doc) }}</small>
                  <small v-else-if="doc.sync_requested && doc.current_version" class="muted owner">同步中</small>
                </td>
                <td class="muted date-cell">{{ fmtTime(doc.live_updated_at) }}</td>
                <td>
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
.back { display: inline-block; margin-bottom: 10px; color: var(--muted); font-size: 13px; }
.back:hover, .doc-link:hover, .library-name:hover { color: var(--brand-ink); text-decoration: underline; }
.library-name { font-weight: 550; }
.document-table { overflow-x: auto; }
.document-table table { min-width: 650px; }
.document-table th:first-child { width: 35%; }
.document-table th:nth-child(3) { width: 26%; }
.document-table th, .document-table td { vertical-align: top; }
.doc-link { text-align: left; font: inherit; font-weight: 550; color: var(--brand-ink); overflow-wrap: anywhere; }
.row-actions { display: flex; gap: 6px; }
.source-cell, .date-cell, .row-actions { white-space: nowrap; }
.owner, .doc-error { display: block; margin-top: 4px; }
.doc-error { color: var(--red); font-size: 12px; overflow-wrap: anywhere; }
.refresh { margin-left: auto; }
.source-facts { display: grid; grid-template-columns: max-content 1fr; gap: 12px 24px; }
.source-facts dt { color: var(--muted); }
.source-facts dd { margin: 0; }
</style>
