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
  opening.value = true;
  referenceError.value = "";
  try {
    reference.value = await knowledgeApi("/chat/references/" + enc(source.chunk_id), { signal: lifetime.signal });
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
  <div class="chat">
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
        <div class="reply">
          <span class="mark" aria-hidden="true">知</span>
          <div class="reply-body">
            <p v-if="!turn.result" class="muted" role="status">正在查找资料并回答…</p>
            <template v-else>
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
      <h2>你想查什么？</h2>
      <p class="muted">从已授权的资料里查答案。</p>
      <div v-if="enabled" class="examples">
        <button v-for="example in examples" :key="example" class="btn sm" @click="useExample(example)">{{ example }}</button>
      </div>
    </div>

    <p v-if="error || referenceError" class="chat-error" role="alert">{{ error || referenceError }}</p>
    <form class="composer card" @submit.prevent="send">
      <textarea ref="input" v-model="question" rows="2" maxlength="1024" aria-label="输入问题"
                placeholder="输入问题，按 Enter 发送" :disabled="!enabled" @keydown.enter="enter"></textarea>
      <div class="composer-tools">
        <select v-model="library" aria-label="检索范围" :disabled="busy || initializing">
          <option value="">全部可访问知识库</option>
          <option v-for="item in libraries" :key="item.id" :value="item.id">{{ item.personal ? '个人知识库' : item.name }}</option>
        </select>
        <button class="btn primary" :disabled="busy || !enabled || !question.trim()">{{ busy ? '回答中…' : '发送' }}</button>
      </div>
    </form>
    <p v-if="initializing || !enabled || !modelReady" class="availability" role="status">
      {{ optionsError || (initializing ? '正在读取可用知识库…' : !enabled ? '当前账号没有可以问答的知识库。' : 'DeepSeek 尚未配置，当前可查询原文。') }}
    </p>
  </div>

  <aside v-if="reference" class="card reference" aria-label="原文引用">
    <div class="reference-head"><h2>{{ reference.title }}</h2><button class="btn ghost sm" @click="reference = null">关闭</button></div>
    <p v-if="reference.heading_path.length" class="muted">{{ reference.heading_path.join(' / ') }}</p>
    <p class="muted">{{ chunkWhere(reference, 0) }}</p>
    <p v-if="reference.document_version" class="muted">版本 {{ reference.document_version }}</p>
    <p class="snippet">{{ reference.snippet }}</p>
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
.chat-layout { max-width: 1240px; margin: 0 auto; }
.chat-layout.with-reference { display:grid; grid-template-columns:minmax(0, 1.8fr) minmax(280px, 1fr); align-items:start; gap:16px; }
.chat { width: min(100%, 920px); margin: 0 auto; min-height: min(520px, calc(100dvh - 125px)); display: grid; grid-template-rows: auto 1fr auto; gap: 14px; }
.chat-actions, .reference-head { display:flex; align-items:center; gap:8px; }
.examples { display:flex; flex-wrap:wrap; justify-content:center; gap:8px; margin-top:15px; }
.history { position:relative; }
.history-menu { position:absolute; top:calc(100% + 5px); right:0; width:min(280px, 70vw); z-index:4; padding:6px; max-height:270px; overflow:auto; }
.history-menu button { display:block; width:100%; text-align:left; padding:7px 8px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; border-radius:5px; }
.history-menu button:hover, .history-menu button.active { background:var(--brand-weak); }
.reference { padding:15px; overflow-wrap:anywhere; }
.reference-head { justify-content:space-between; margin-bottom:9px; }
.reference-head h2 { font-size:15px; }
.reference-actions { margin-top:12px; }
@media (max-width: 900px) { .chat-layout.with-reference { grid-template-columns:1fr; } }
.chat-head { display: flex; align-items: center; min-height: 36px; justify-content: space-between; gap: 12px; }
.chat-head h1 { font-size: 19px; font-weight: 650; }
.welcome { display: grid; place-content: center; justify-items: center; text-align: center; padding: 36px 12px; min-height: 220px; }
.welcome h2 { font-size: clamp(23px, 3.2vw, 34px); font-weight: 650; letter-spacing: -.035em; margin-bottom: 5px; }
.welcome p { font-size: 14px; }
.transcript { max-height: max(280px, calc(100dvh - 325px)); overflow-y: auto; overscroll-behavior: contain; padding: 6px 12px 10px 0; }
.turn + .turn { margin-top: 28px; }
.question { width: fit-content; max-width: 85%; margin-left: auto; background: var(--brand-weak); border-radius: 12px 12px 3px 12px; padding: 10px 14px; white-space: pre-wrap; overflow-wrap: anywhere; }
.reply { display: flex; gap: 12px; margin-top: 14px; min-width: 0; }
.reply-body { min-width: 0; flex: 1; padding-top: 2px; }
.answer { white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.75; }
.citation, .source-number { font-size: 11px; background: var(--brand-weak); color: var(--brand-ink); border-radius: 4px; padding: 0 5px; display: inline-flex; justify-content: center; align-items: center; }
.citation { height: 18px; margin-inline: 2px; min-width: 18px; vertical-align: .1em; }
.citation:hover, .source:hover { background: #e3e9ff; }
.sources { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; }
.source { display: flex; align-items: center; min-width: 0; max-width: min(340px, 100%); gap: 6px; background: white; border: 1px solid var(--line); border-radius: 6px; padding: 4px 7px; font-size: 12px; }
.source-name { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.composer { padding: 12px 12px 10px; box-shadow: 0 2px 10px #1d294a0b; }
.composer:focus-within { border-color: #aab8ff; }
.composer textarea { width: 100%; padding: 5px 6px; line-height: 1.55; border: 0; outline: 0; resize: vertical; min-height: 58px; max-height: 175px; background: transparent; }
.composer-tools { display: flex; justify-content: space-between; gap: 10px; align-items: center; }
.composer-tools select { max-width: min(72%, 300px); }
.availability, .chat-error { margin: 0 3px; font-size: 13px; color: var(--muted); }
.chat-error { color: var(--red); }
.snippet { white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.75; margin: 12px 0; }
@media (max-width: 540px) {
  .chat { min-height: 0; }
  .transcript { padding-right: 5px; }
  .reply { gap: 8px; }
  .welcome { padding-block: 22px; min-height: 170px; }
}
</style>
