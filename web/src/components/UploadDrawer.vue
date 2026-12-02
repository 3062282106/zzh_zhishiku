<script setup>
import { computed, onMounted, ref } from "vue";
import { api, enc, knowledgeApi } from "../api";
import { store } from "../store";

const props = defineProps({
  libraryId: { type: String, default: "" },
  documentId: { type: String, default: "" },
  personal: { type: Boolean, default: false },
  allowFeishu: { type: Boolean, default: false },
  feishuDraft: { type: Object, default: null },
});
const emit = defineEmits(["close", "uploaded"]);

const ACCEPT = ".md,.txt,.pdf,.docx,.xlsx,.csv,.pptx,.png,.jpg,.jpeg,.tif,.tiff";
const MAX_FILE = 20 * 1024 * 1024;
const dialog = ref(null);
const picker = ref(null);
const rows = ref([]);
const dragging = ref(false);
const busy = ref(false);
const mode = ref(props.feishuDraft ? "feishu" : "files");
const binding = props.feishuDraft?.binding;
const target = ref(props.feishuDraft?.library || props.libraryId);
const fileTarget = ref(props.libraryId);
const url = ref(props.feishuDraft?.url || "");
const heading = ref(props.feishuDraft?.heading || "");
const authorized = ref(null);
const feishuError = ref("");
const submitted = ref([]);
const title = computed(() => binding ? "绑定飞书账号" : props.documentId ? "上传新版"
  : props.allowFeishu ? "添加文档" : "上传文档");
const count = computed(() => rows.value.filter((row) => row.done).length);
const pending = computed(() => rows.value.filter((row) => !row.done && !row.invalid));
const ready = computed(() => pending.value.length && (props.personal || pending.value.every(row => row.library)));

onMounted(() => {
  dialog.value.showModal();
  if (mode.value === "feishu") checkFeishu();
});

function selectMode(next) {
  mode.value = next;
  if (next === "feishu" && authorized.value === null) checkFeishu();
}

async function checkFeishu() {
  try {
    authorized.value = (await knowledgeApi("/feishu/status")).authorized;
  } catch (error) {
    authorized.value = false;
    feishuError.value = error.message;
  }
}

async function authorizeFeishu() {
  if (!target.value || busy.value) return;
  feishuError.value = "";
  busy.value = true;
  try {
    const result = await knowledgeApi("/feishu/authorize?source_library=" + enc(target.value), { method: "POST" });
    try {
      sessionStorage.setItem("kb.feishu.source-draft", JSON.stringify({
        library: target.value, url: url.value, heading: heading.value, binding,
      }));
    } catch {
      // Authorization still works if this tab cannot save the form.
    }
    window.location.assign(result.url);
  } catch (error) {
    feishuError.value = error.message;
    busy.value = false;
  }
}

async function addFeishu() {
  if (!target.value || busy.value || (!binding && !url.value.trim())) return;
  busy.value = true;
  feishuError.value = "";
  try {
    if (binding) {
      await api("/sources/" + enc(binding.source_id) + "/feishu-identity", {
        method: "PUT", body: { sync_identity: "account" },
      });
      submitted.value.push({ library: target.value, document: binding.id });
    } else {
      const body = { url: url.value.trim() };
      if (heading.value.trim()) body.section_heading = heading.value.trim();
      const result = await api("/libraries/" + enc(target.value) + "/sources/feishu", { method: "POST", body });
      submitted.value.push({ library: target.value, document: result.document_id });
    }
  } catch (error) {
    feishuError.value = error.message;
    if (error.message.includes("授权飞书")) authorized.value = false;
  } finally {
    busy.value = false;
  }
  if (!feishuError.value) close();
}

function add(files) {
  if (busy.value) return;
  const selected = Array.from(files);
  if (props.documentId) rows.value = [];
  for (const file of props.documentId ? selected.slice(0, 1) : selected) {
    const extension = file.name.match(/\.[^.]+$/)?.[0].toLowerCase();
    const invalid = file.size > MAX_FILE ? "超过 20 MB" : !file.size ? "文件为空"
      : (!extension || !ACCEPT.split(",").includes(extension) ? "暂不支持此格式" : "");
    const name = (file.name.replace(/\.[^.]+$/, "").trim() || file.name).slice(0, 160);
    rows.value.push({ id: crypto.randomUUID(), file, title: name, name, library: fileTarget.value,
      invalid, error: "", done: false, sending: false });
  }
}

function chooseFileTarget(next) {
  for (const row of rows.value) {
    if (!row.done && (!row.library || row.library === fileTarget.value)) row.library = next;
  }
  fileTarget.value = next;
}

function choose(event) {
  add(event.target.files);
  event.target.value = "";
}

function drop(event) {
  dragging.value = false;
  add(event.dataTransfer.files);
}

function close() {
  if (busy.value) return;
  dialog.value.close();
  if (submitted.value.length) emit("uploaded", submitted.value.length, submitted.value);
  else emit("close");
}

async function send(row) {
  row.error = "";
  row.sending = true;
  const form = new FormData();
  form.set("title", row.title.trim() || row.name);
  form.set("file", row.file);
  form.set(props.documentId ? "document_id" : "upload_id", props.documentId || row.id);
  try {
    const result = props.personal
      ? await knowledgeApi("/personal/files", { method: "POST", body: form })
      : await api("/libraries/" + enc(row.library) + "/documents", { method: "POST", body: form });
    submitted.value.push({ library: row.library, document: result.job?.document_id });
    row.done = true;
  } catch (error) {
    row.error = error.message;
  } finally {
    row.sending = false;
  }
}

async function upload() {
  if (busy.value || !ready.value) return;
  busy.value = true;
  try {
    for (const row of pending.value) await send(row);
  } finally {
    busy.value = false;
  }
  if (count.value === rows.value.length) close();
}
</script>

<template>
  <Teleport to="body">
    <dialog ref="dialog" class="upload-dialog" aria-labelledby="upload-title" @cancel.prevent="close">
      <header class="upload-head">
        <h2 id="upload-title">{{ title }}</h2>
        <button class="close" type="button" :disabled="busy" @click="close">关闭</button>
      </header>

      <div v-if="allowFeishu && !binding" class="input-modes" role="group" aria-label="文档来源">
        <button v-for="[key, label] in [['files', '上传文件'], ['feishu', '飞书链接']]" :key="key" type="button"
                class="btn" :class="{ primary: mode === key }" :aria-pressed="mode === key"
                :disabled="busy || (key === 'feishu' && rows.length > 0)" @click="selectMode(key)">{{ label }}</button>
      </div>

      <div v-if="mode === 'feishu'" class="upload-body">
        <label class="field">
          <span>所属知识库</span>
          <select v-model="target" :disabled="!!binding || busy">
            <option value="" disabled>请选择知识库</option>
            <option v-for="item in store.libraries" :key="item.id" :value="item.id">{{ item.name }}</option>
          </select>
        </label>
        <p v-if="binding" class="muted">{{ binding.title }}</p>
        <template v-else>
          <label class="field"><span>飞书文档链接</span>
            <input v-model="url" type="url" maxlength="1024" placeholder="粘贴飞书 Wiki 或云文档链接"
                   :disabled="busy" @keydown.enter.prevent="authorized && addFeishu()">
          </label>
          <details :open="heading ? true : undefined">
            <summary>只导入指定章节</summary>
            <label class="field"><span class="sr-only">章节标题</span>
              <input v-model="heading" type="text" maxlength="160" placeholder="输入原文中的完整章节标题" :disabled="busy">
            </label>
          </details>
        </template>
        <p v-if="feishuError" class="upload-error" role="alert">{{ feishuError }}</p>
      </div>

      <div v-else class="upload-body">
        <label v-if="allowFeishu" class="field">
          <span>所属知识库</span>
          <select :value="fileTarget" :disabled="busy" @change="chooseFileTarget($event.target.value)">
            <option value="" disabled>请选择知识库</option>
            <option v-for="item in store.libraries" :key="item.id" :value="item.id">{{ item.name }}</option>
          </select>
        </label>
        <button type="button" class="drop upload-drop" :class="{ has: dragging }" :disabled="busy" autofocus
                @click="picker.click()" @dragover.prevent="dragging = true" @dragleave="dragging = false" @drop.prevent="drop">
          <b>{{ rows.length ? (documentId ? '更换文件' : '添加文件') : (documentId ? '选择或拖入文件' : '选择或拖入多个文件') }}</b>
          <span>PDF、Word、Excel、CSV、PPT、图片、Markdown、TXT · 单个文件最大 20 MB</span>
        </button>
        <input ref="picker" class="file-picker" type="file" tabindex="-1" :multiple="!documentId" :accept="ACCEPT"
               aria-label="选择上传文件" @change="choose">

        <div v-if="rows.length" class="upload-table">
          <table>
            <colgroup><col style="width:47%"><col style="width:31%"><col></colgroup>
            <thead><tr><th>文档名称</th><th>所属知识库</th><th>状态</th></tr></thead>
            <tbody>
              <tr v-for="row in rows" :key="row.id">
                <td>
                  <input v-model="row.title" type="text" maxlength="160" :placeholder="row.name"
                         :aria-label="'文档名称 ' + row.file.name" :disabled="busy || row.done">
                  <span class="file-name muted" :title="row.file.name">{{ row.file.name }}</span>
                </td>
                <td>
                  <span v-if="personal">个人知识库</span>
                  <span v-else-if="documentId">{{ store.libraries.find(item => item.id === row.library)?.name }}</span>
                  <select v-else v-model="row.library" :aria-label="'所属知识库 ' + row.file.name" :disabled="busy || row.done">
                    <option value="" disabled>请选择</option>
                    <option v-for="item in store.libraries" :key="item.id" :value="item.id">{{ item.name }}</option>
                  </select>
                </td>
                <td>
                  <div class="upload-state">
                    <span v-if="row.done" class="pill live">已提交</span>
                    <span v-else-if="row.sending" class="muted">提交中…</span>
                    <span v-else class="muted">{{ row.invalid || row.error ? '失败' : '待导入' }}</span>
                    <button v-if="!row.done && !busy" type="button" class="btn ghost sm"
                            :aria-label="'移除 ' + row.file.name" @click="rows = rows.filter(item => item.id !== row.id)">移除</button>
                  </div>
                  <p v-if="row.invalid || row.error" class="upload-error" role="status">{{ row.invalid || row.error }}</p>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <footer v-if="mode === 'feishu'" class="upload-foot">
        <p class="muted">使用你的飞书权限，默认自动同步</p>
        <button class="btn" type="button" :disabled="busy" @click="close">取消</button>
        <button v-if="authorized === false" class="btn primary" type="button" :disabled="busy || !target"
                @click="authorizeFeishu">授权飞书</button>
        <button v-else class="btn primary" type="button" :disabled="busy || !authorized || !target || (!binding && !url.trim())"
                @click="addFeishu">{{ binding ? '绑定并同步' : '导入并同步' }}</button>
      </footer>
      <footer v-else class="upload-foot">
        <p class="muted" aria-live="polite">
          {{ count ? '已提交 ' + count + ' / ' + rows.length + ' 份' : '处理完成后自动发布' }}
        </p>
        <button class="btn" type="button" :disabled="busy" @click="close">{{ count ? '完成' : '取消' }}</button>
        <button class="btn primary" type="button" :disabled="busy || !ready" @click="upload">
          {{ busy ? '导入中…' : pending.length ? '导入 ' + pending.length + ' 份' : '导入' }}
        </button>
      </footer>
    </dialog>
  </Teleport>
</template>

<style scoped>
.upload-dialog { color: var(--ink); background: var(--surface); width: min(760px, calc(100% - 32px)); max-height: min(760px, calc(100dvh - 40px)); margin: auto; border: 1px solid var(--line); border-radius: 12px; padding: 0; box-shadow: 0 20px 64px #18233d33; overflow: hidden; }
.upload-dialog[open] { display: flex; flex-direction: column; }
.upload-dialog::backdrop { background: #15203466; }
.upload-head, .upload-foot { padding: 16px 20px; display: flex; align-items: center; gap: 8px; }
.upload-head { justify-content: space-between; border-bottom: 1px solid var(--line); }
.upload-head h2 { font-size: 17px; }
.input-modes { display: flex; gap: 8px; padding: 16px 20px 0; }
.upload-body .field { display: grid; gap: 6px; margin: 0; }
.upload-body summary { cursor: pointer; color: var(--muted); margin-bottom: 6px; }
.upload-body { min-height: 0; overflow: auto; padding: 16px 20px; display: grid; gap: 14px; }
.upload-drop { width: 100%; padding: 20px 12px; color: var(--ink); }
.file-picker { position: absolute; width: 1px; height: 1px; opacity: 0; overflow: hidden; pointer-events: none; }
.upload-table { overflow: auto; border: 1px solid var(--line); border-radius: 8px; }
.upload-table table { min-width: 460px; }
.upload-table td { vertical-align: top; }
.upload-table :is(input, select) { width: 100%; min-width: 0; }
.upload-state { display: flex; align-items: center; gap: 4px; min-height: 32px; white-space: nowrap; }
.file-name { display: block; font-size: 11px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; margin-top: 4px; }
.upload-error { color: var(--red); font-size: 12px; overflow-wrap: anywhere; }
.upload-foot { border-top: 1px solid var(--line); }
.upload-foot p { margin-right: auto; font-size: 12px; }
</style>
