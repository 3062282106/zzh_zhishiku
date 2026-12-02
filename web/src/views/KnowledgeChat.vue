<script>
import { reactive, watch as watchSession } from "vue";
import { auth, CHAT_HISTORY_KEY } from "../auth";

function readHistory() {
  try {
    const saved = auth.token && JSON.parse(sessionStorage.getItem(CHAT_HISTORY_KEY) || "null");
    if (saved && Array.isArray(saved.threads)) return saved;
  } catch { /* storage unavailable */ }
  return { active: "", threads: [] };
}

const conversations = reactive(readHistory());
watchSession(() => auth.token, () => {
  conversations.active = "";
  conversations.threads = [];
}, { flush: "sync" });
watchSession(conversations, () => {
  if (!auth.token) return;
  try {
    const threads = conversations.threads.map(thread => ({
      ...thread, turns: thread.turns.filter(turn => turn.result).slice(-30),
    })).filter(thread => thread.turns.length);
    sessionStorage.setItem(CHAT_HISTORY_KEY, JSON.stringify({ active: conversations.active, threads }));
  } catch { /* storage unavailable */ }
});
</script>

<script setup>
import { computed, nextTick, onMounted, onUnmounted, ref } from "vue";
import { downloadKnowledgeFile, enc, isKnowledgeFile, knowledgeApi } from "../api";
import { chunkWhere, fmtDay } from "../format";

const libraries = ref([]);
const library = ref("");
const question = ref("");
const current = computed(() => conversations.threads.find(thread => thread.id === conversations.active));
const turns = computed(() => current.value?.turns || []);
const historyOpen = ref(false);
const examples = ["这个 SKU 可以参加哪些活动？", "售后申请需要满足什么条件？", "这项规则有哪些例外？"];
const modelReady = ref(false);
const initializing = ref(true);
const busy = ref(false);
const error = ref("");
const optionsError = ref("");
const referenceError = ref("");
const reference = ref(null);
const opening = ref(false);
const downloading = ref(false);
const transcript = ref(null);
const input = ref(null);
const lifetime = new AbortController();
let answerRequest;

const enabled = computed(() => !initializing.value && libraries.value.length > 0);

onMounted(async () => {
  try {
    const result = await knowledgeApi("/chat", { signal: lifetime.signal });
    libraries.value = result.libraries;
    modelReady.value = result.model_ready;
  } catch (problem) {
    if (!lifetime.signal.aborted) optionsError.value = problem.message;
  } finally {
    initializing.value = false;
    followAnswer();
  }
});

onUnmounted(() => {
  lifetime.abort();
  answerRequest?.abort();
});

async function followAnswer() {
  await nextTick();
  if (transcript.value) transcript.value.scrollTop = transcript.value.scrollHeight;
}

async function send() {
  const query = question.value.trim();
  if (!query || busy.value || !enabled.value) return;
  const scope = library.value || null;
  if (!current.value) {
    const id = crypto.randomUUID();
    conversations.threads.unshift({ id, title: query, turns: [] });
    conversations.threads.splice(30);
    conversations.active = id;
  }
  const discussion = current.value.turns;
  const previous = turns.value.filter(turn => turn.library === scope && turn.result)
    .slice(-2).map(turn => turn.question);
  const turn = reactive({ question: query, library: scope, result: null });
  discussion.push(turn);
  answerRequest = new AbortController();
  const { signal } = answerRequest;
  busy.value = true;
  question.value = "";
  error.value = "";
  referenceError.value = "";
  followAnswer();
  try {
    const response = await knowledgeApi("/chat", {
      method: "POST", signal, body: { question: query, library: scope, previous_questions: previous },
    });
    if (!signal.aborted) turn.result = response;
  } catch (problem) {
    if (!signal.aborted) {
      question.value = query;
      error.value = problem.message;
    }
  } finally {
    if (!turn.result) {
      const index = discussion.indexOf(turn);
      if (index >= 0) discussion.splice(index, 1);
    }
    busy.value = false;
    answerRequest = null;
    followAnswer();
  }
}

function enter(event) {
  if (event.isComposing || event.keyCode === 229 || event.shiftKey) return;
  event.preventDefault();
  send();
}

function clear() {
  conversations.active = "";
  historyOpen.value = false;
  reference.value = null;
  error.value = "";
  referenceError.value = "";
  question.value = "";
  input.value?.focus();
}

function showThread(thread) {
  clear();
  conversations.active = thread.id;
  const lastScope = thread.turns.at(-1)?.library;
  library.value = libraries.value.some(item => item.id === lastScope) ? lastScope : "";
  followAnswer();
}

function useExample(value) {
  question.value = value;
  input.value?.focus();
}

function answerParts(result) {
  if (result.status !== "answer") return [{ text: result.answer }];
  return result.answer.split(/(\[\d{1,2}\]|\*\*[^*\n\[]+\*\*)/g).map(text => {
    const bold = /^\*\*[^*\n\[]+\*\*$/.test(text);
    const source = /^\[\d{1,2}\]$/.test(text)
      ? result.sources.find(item => item.number === Number(text.slice(1, -1))) : null;
    return { text: bold ? text.slice(2, -2) : text, bold, source };
  });
}

async function openSource(source) {
  if (opening.value) return;
  const thread = conversations.active;
  opening.value = true;
  referenceError.value = "";
  try {
    const result = await knowledgeApi("/chat/references/" + enc(source.chunk_id), { signal: lifetime.signal });
    if (conversations.active === thread) reference.value = result;
  } catch (problem) {
    if (!lifetime.signal.aborted) referenceError.value = problem.message;
  } finally {
    opening.value = false;
  }
}

async function download() {
  if (!reference.value || downloading.value) return;
  downloading.value = true;
  referenceError.value = "";
  try {
    await downloadKnowledgeFile(reference.value.source_url, reference.value.title);
  } catch (problem) {
    referenceError.value = problem.message;
  } finally {
    downloading.value = false;
  }
}
</script>

<template>
  <div class="chat-layout" :class="{ 'with-reference': reference }">
  <div class="chat card" :class="{ 'has-turns': turns.length }">
    <div class="chat-head">
      <h1>知识问答</h1>
      <div class="chat-actions">
        <button class="btn sm" :disabled="busy || !turns.length" @click="clear">＋ 新对话</button>
        <div v-if="conversations.threads.some(thread => thread.turns.length)" class="history">
          <button class="btn sm" :disabled="busy" :aria-expanded="historyOpen" @click="historyOpen = !historyOpen">历史会话</button>
          <div v-if="historyOpen" class="card history-menu">
            <button v-for="thread in conversations.threads.filter(thread => thread.turns.length)" :key="thread.id"
                    :class="{ active: thread.id === conversations.active }" :title="thread.title"
                    @click="showThread(thread)">{{ thread.title }}</button>
          </div>
        </div>
      </div>
    </div>

    <section v-if="turns.length" ref="transcript" class="transcript" aria-label="对话" aria-live="polite">
      <article v-for="(turn, index) in turns" :key="index" class="turn">
        <p class="question">{{ turn.question }}</p>
        <div class="reply" :class="{ 'no-evidence': turn.result?.status === 'insufficient_evidence' }">
          <span class="mark" aria-hidden="true">知</span>
          <div class="reply-body">
            <p v-if="!turn.result" class="muted" role="status">正在查找资料并回答…</p>
            <template v-else>
              <b v-if="turn.result.status === 'insufficient_evidence'" class="answer-heading">资料不足</b>
              <div class="answer">
                <template v-for="(part, at) in answerParts(turn.result)" :key="at">
                  <button v-if="part.source" type="button" class="citation" :aria-label="'查看引用 ' + part.source.number"
                          :disabled="opening" @click="openSource(part.source)">{{ part.source.number }}</button>
                  <strong v-else-if="part.bold">{{ part.text }}</strong>
                  <span v-else>{{ part.text }}</span>
                </template>
              </div>
              <div v-if="turn.result.sources.length" class="sources" aria-label="引用来源">
                <button v-for="source in turn.result.sources" :key="source.number" type="button" class="source"
                        :disabled="opening" :title="[source.title, ...source.heading_path].join(' / ')" @click="openSource(source)">
                  <span class="source-number">{{ source.number }}</span><span class="source-name">{{ source.title }}</span>
                </button>
              </div>
            </template>
          </div>
        </div>
      </article>
    </section>

    <div v-else class="welcome">
      <span class="mark welcome-mark" aria-hidden="true">知</span>
      <h2>今天想查什么？</h2>
      <p class="muted">向已授权的知识库提问，答案可查看来源。</p>
    </div>

    <div class="chat-footer">
    <p v-if="error || referenceError" class="chat-error" role="alert">{{ error || referenceError }}</p>
    <form class="composer" @submit.prevent="send">
      <textarea ref="input" v-model="question" rows="1" maxlength="1024" aria-label="输入问题"
                placeholder="输入问题，按 Enter 发送" :disabled="!enabled" @keydown.enter="enter"></textarea>
      <div class="composer-tools">
        <select v-model="library" aria-label="检索范围" :disabled="busy || initializing">
          <option value="">全部可访问知识库</option>
          <option v-for="item in libraries" :key="item.id" :value="item.id">{{ item.personal ? '个人知识库' : item.name }}</option>
        </select>
        <button class="btn primary" :disabled="busy || !enabled || !question.trim()">{{ busy ? '回答中…' : '发送' }}</button>
      </div>
    </form>
    <div v-if="enabled && !turns.length" class="examples" aria-label="示例问题">
      <button v-for="example in examples" :key="example" class="btn sm" @click="useExample(example)">{{ example }}</button>
    </div>
    <p v-if="initializing || !enabled || !modelReady" class="availability" role="status">
      {{ optionsError || (initializing ? '正在读取可用知识库…' : !enabled ? '当前账号没有可以问答的知识库。' : 'DeepSeek 尚未配置，当前可查询原文。') }}
    </p>
    </div>
  </div>

  <aside v-if="reference" class="card reference" aria-label="原文引用">
    <div class="reference-head"><h2>{{ reference.title }}</h2><button class="btn ghost sm" @click="reference = null">关闭</button></div>
    <p v-if="reference.heading_path.length" class="muted">{{ reference.heading_path.join(' / ') }}</p>
    <p class="muted">{{ chunkWhere(reference, 0) }}</p>
    <p class="snippet">{{ reference.snippet }}</p>
    <details v-if="reference.document_version" class="reference-version">
      <summary>版本信息</summary><p class="muted mono">{{ reference.document_version }}</p>
    </details>
    <p v-if="referenceError" class="chat-error" role="alert">{{ referenceError }}</p>
    <div class="reference-actions">
      <a v-if="reference.source_url.startsWith('https://')" :href="reference.source_url"
         target="_blank" rel="noopener noreferrer" class="btn">打开原文 ↗</a>
      <button v-else-if="isKnowledgeFile(reference.source_url)" class="btn" :disabled="downloading"
              @click="download">下载原文</button>
    </div>
  </aside>
  </div>
</template>

<style scoped>
.chat-layout { max-width: 1260px; margin: 0 auto; }
.chat-layout.with-reference { display:grid; grid-template-columns:minmax(0, 1.9fr) minmax(250px, 1fr); align-items:start; gap:16px; }
.chat { width:min(100%, 980px); min-width:0; margin:auto; border-radius:16px; background:#fff; }
.chat.has-turns { display:flex; flex-direction:column; min-height:340px; max-height:max(375px, calc(100dvh - 135px)); }
.chat-actions, .reference-head { display:flex; align-items:center; gap:8px; }
.examples { display:flex; flex-wrap:wrap; justify-content:center; gap:8px; margin-top:13px; }
.examples .btn { height:auto; min-height:30px; white-space:normal; border-radius:8px; font-size:12px; color:#475467; background:#f8f9fc; border-color:#edf0f5; }
.examples .btn:hover { border-color:#b8c2ff; color:var(--brand-ink); }
.history { position:relative; }
.history-menu { position:absolute; top:calc(100% + 5px); right:0; width:min(280px, 70vw); z-index:4; padding:6px; max-height:270px; overflow:auto; }
.history-menu button { display:block; width:100%; text-align:left; padding:7px 8px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; border-radius:5px; }
.history-menu button:hover, .history-menu button.active { background:var(--brand-weak); }
.reference { padding:16px; border-radius:13px; overflow-wrap:anywhere; max-height:max(420px, calc(100dvh - 135px)); overflow:auto; }
.reference-version { color:var(--ink-2); font-size:12px; }
.reference-version summary { cursor:pointer; }
.reference-head { justify-content:space-between; margin-bottom:9px; }
.reference-head h2 { font-size:15px; }
.reference-actions { margin-top:12px; }
@media (max-width: 800px) { .chat-layout.with-reference { grid-template-columns:1fr; } }
.chat-head { display:flex; align-items:center; min-height:60px; padding:12px 18px; border-bottom:1px solid var(--line); justify-content:space-between; gap:9px; }
.chat-head h1 { font-size:16px; font-weight:660; }
.welcome { display:grid; place-content:center; justify-items:center; text-align:center; padding:clamp(42px, 9vh, 79px) 12px 22px; }
.welcome-mark { width:42px;height:42px;border-radius:13px;background:var(--brand-weak);color:var(--brand-ink);font-size:19px;margin-bottom:15px; }
.welcome h2 { font-size:clamp(25px, 3.1vw, 34px); font-weight:680; letter-spacing:-.04em; margin-bottom:4px; }
.welcome p { font-size: 14px; }
.transcript { flex:1 1 auto; min-height:0; overflow-y:auto; overscroll-behavior:contain; padding:20px clamp(14px, 5vw, 80px); scrollbar-gutter:stable; }
.turn { max-width:720px; margin-inline:auto; }
.turn + .turn { margin-top: 28px; }
.question { width:fit-content; max-width:85%; margin-left:auto; background:var(--brand-weak); border-radius:13px 13px 4px 13px; padding:9px 13px; white-space:pre-wrap; overflow-wrap:anywhere; }
.reply { display: flex; gap: 12px; margin-top: 14px; min-width: 0; }
.reply-body { min-width:0; max-width:min(640px,100%); padding:10px 13px; border-radius:4px 12px 12px 12px; background:#f7f8fb; border:1px solid #eef0f4; }
.no-evidence .reply-body { color:var(--ink-2); }
.answer-heading { display:block; color:var(--ink); font-size:13px; margin-bottom:2px; }
.answer { white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.75; }
.citation, .source-number { font-size: 11px; background: var(--brand-weak); color: var(--brand-ink); border-radius: 4px; padding: 0 5px; display: inline-flex; justify-content: center; align-items: center; }
.citation { height: 18px; margin-inline: 2px; min-width: 18px; vertical-align: .1em; }
.citation:hover, .source:hover { background: #e3e9ff; }
.sources { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; }
.source { display: flex; align-items: center; min-width: 0; max-width: min(340px, 100%); gap: 6px; background: white; border: 1px solid var(--line); border-radius: 6px; padding: 4px 7px; font-size: 12px; }
.source-name { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.chat-footer { width:100%; padding:0 clamp(12px,4vw,42px) 29px; }
.has-turns .chat-footer { flex:none; padding-top:12px; padding-bottom:13px; border-top:1px solid var(--line); }
.composer { max-width:720px; margin:0 auto; padding:9px; border:1px solid var(--line-2); border-radius:13px; background:#fff; box-shadow:0 2px 8px #1e293b08; }
.composer:focus-within { border-color:#aab8ff; }
.composer textarea { display:block; width:100%; padding:7px 5px; line-height:1.55; border:0; outline:0; resize:none; field-sizing:content; min-height:38px; max-height:145px; background:transparent; }
.composer-tools { display: flex; justify-content: space-between; gap: 10px; align-items: center; }
.composer-tools select { width:auto; max-width:min(72%, 245px); height:30px; background-color:#f7f8fb; border-color:#edf0f5; font-size:12px; }
.composer-tools .btn { height:32px; border-radius:8px; }
.availability, .chat-error { margin:6px auto 0; max-width:720px; font-size:13px; color:var(--muted); }
.chat-error { color: var(--red); }
.snippet { white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.75; margin: 12px 0; }
@media (max-width: 540px) {
  .chat-head { min-height:50px; padding-inline:10px; }
  .reply { gap: 8px; }
  .welcome { padding-top:34px; }
  .chat.has-turns { min-height:320px; max-height:max(350px, calc(100dvh - 100px)); }
}
</style>
