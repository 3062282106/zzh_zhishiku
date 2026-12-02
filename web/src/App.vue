<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { auth, clearToken, setIdentity } from "./auth";
import { sessionApi } from "./api";
import { loadShell, resetStore } from "./store";
import { fail } from "./toast";
import { closeTopLayer } from "./layer";
import Login from "./views/Login.vue";
import ConfirmDialog from "./components/ConfirmDialog.vue";
import ToastHost from "./components/ToastHost.vue";

const route = useRoute();
const router = useRouter();
const admin = computed(() => auth.me?.role === "admin");
const view = ref(null);
const checking = ref(false);
const sessionError = ref("");

// The scroll container is .view, not the window, so router scrollBehavior cannot
// reset it. Without this, opening a long document and going back lands you
// halfway down the next page.
watch(
  () => route.fullPath,
  () => {
    if (view.value) view.value.scrollTop = 0;
  },
);

watch([() => auth.me?.role, () => route.name], ([role, page]) => {
  if (role === "member" && page !== "query" && page !== "chat") router.replace({ name: "chat" });
  if (role === "admin" && (page === "query" || page === "home")) router.replace({ name: "kb" });
});

const memberPersonal = computed(() => route.name === "query"
  && Boolean(route.query.personal || route.query.document || route.query.feishu));

async function connected() {
  const token = auth.token;
  if (!token || checking.value) return;
  checking.value = true;
  sessionError.value = "";
  try {
    const identity = await sessionApi("/me");
    if (auth.token !== token) return;
    setIdentity(identity);
    if (identity.role === "admin") {
      const failed = await loadShell();
      if (failed) fail(failed.reason);
    }
  } catch (error) {
    if (auth.token === token) sessionError.value = error.message;
    else if (!auth.token) fail(error);
  } finally {
    checking.value = false;
  }
}

// A reload or a deep link arrives with a token already in the tab: load the shell
// before the page asks for anything else.
onMounted(() => {
  if (auth.token) connected();
});
watch(() => auth.token, (token) => { if (!token) resetStore(); });

async function logout() {
  // Best effort: an expired session already fails server-side, and the local state
  // must be cleared either way.
  try {
    await sessionApi("/logout", { method: "POST" });
  } catch {
    /* ignore */
  }
  clearToken();
  resetStore();
  router.replace("/");
}

function onKeydown(event) {
  if (event.key === "Escape") closeTopLayer();
}
onMounted(() => window.addEventListener("keydown", onKeydown));
onUnmounted(() => window.removeEventListener("keydown", onKeydown));
</script>

<template>
  <Login v-if="!auth.token" @connected="connected" />

  <div v-else-if="!auth.me" class="login">
    <div class="box" role="status">
      <h1>{{ sessionError || "正在验证会话…" }}</h1>
      <div v-if="sessionError" class="rowacts">
        <button class="btn" @click="clearToken">返回登录</button>
        <button class="btn primary" @click="connected">重试</button>
      </div>
    </div>
  </div>

  <div v-else class="workspace-shell">
    <header class="workspace-header">
      <div class="workspace-bar">
        <router-link class="workspace-brand" :to="{ name: admin ? 'kb' : 'chat' }">
          <span class="mark">知</span><b>知序</b>
        </router-link>
        <nav class="workspace-nav" aria-label="主导航">
          <router-link v-if="admin" :class="{ active: route.name === 'kb' || route.name === 'doc' }"
                       :to="{ name: 'kb' }">知识管理</router-link>
          <router-link :class="{ active: route.name === 'chat' }" :to="{ name: 'chat' }">知识问答</router-link>
          <router-link v-if="admin" :class="{ active: route.meta.operations }" to="/operations">运维管理</router-link>
          <template v-else>
            <router-link :class="{ active: route.name === 'query' && !memberPersonal }"
                         :to="{ name: 'query', query: {} }">查询资料</router-link>
            <router-link :class="{ active: memberPersonal }"
                         :to="{ name: 'query', query: { personal: '1' } }">个人知识库</router-link>
          </template>
        </nav>
        <div class="workspace-account">
          <span>{{ auth.me.name }}</span><button class="btn ghost sm" @click="logout">退出登录</button>
        </div>
      </div>
    </header>
    <main ref="view" class="workspace-content" :class="{ 'member-main': !admin && route.name === 'query' }">
      <router-view v-if="(admin && route.name !== 'query') || (!admin && ['chat', 'query'].includes(route.name))" />
    </main>
  </div>

  <ConfirmDialog />
  <ToastHost />
</template>

<style scoped>
.workspace-shell { height: 100dvh; display: flex; flex-direction: column; background: #f7f8fa; }
.workspace-header { background: #fff; border-bottom: 1px solid var(--line); flex: none; }
.workspace-bar { max-width: 1376px; min-height: 62px; padding: 0 clamp(20px, 4vw, 48px); margin: auto; display: flex; align-items: center; gap: 26px; }
.workspace-brand, .workspace-account { display: flex; align-items: center; gap: 9px; white-space: nowrap; }
.workspace-brand { font-size: 16px; color: var(--ink); }
.workspace-brand .mark { width: 29px; height: 29px; }
.workspace-nav { display: flex; align-items: center; gap: 5px; overflow-x: auto; }
.workspace-nav a { padding: 7px 12px; border-radius: 8px; color: var(--ink-2); white-space: nowrap; font-weight: 500; }
.workspace-nav a:hover { background: var(--bg); }
.workspace-nav a.active { background: var(--brand-weak); color: var(--brand-ink); font-weight: 650; }
.workspace-account { margin-left: auto; color: var(--ink-2); }
.workspace-content { flex: 1; min-height: 0; overflow: auto; width: 100%; padding: 32px clamp(20px, 4vw, 48px) 36px; }
.member-main { max-width: 1050px; margin: 0 auto; padding-inline: 20px; }
@media (max-width: 640px) {
  .workspace-bar { gap: 9px; padding: 0 12px; }
  .workspace-nav a { padding-inline: 7px; font-size: 12px; }
  .workspace-account span { display: none; }
  .workspace-content { padding: 16px 12px; }
}
</style>
