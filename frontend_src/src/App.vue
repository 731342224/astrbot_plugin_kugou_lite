<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import {
  Activity,
  AlertTriangle,
  Crown,
  Disc3,
  Loader2,
  LogOut,
  QrCode,
  RefreshCw,
  Sparkles,
  UserCheck,
  UserX,
} from "lucide-vue-next";
import { apiGet, apiPost, waitBridgeReady } from "./api/bridge";
import CacheCard from "./components/CacheCard.vue";
import PlaylistPanel from "./components/PlaylistPanel.vue";
import PlaylistTracksModal from "./components/PlaylistTracksModal.vue";
import QrLoginModal from "./components/QrLoginModal.vue";

const loading = ref(true);
const syncing = ref(false);
const clearingCache = ref(false);
const checkingIn = ref(false);
const togglingAll = ref(false);
const savingIds = ref([]);
const qrModalOpen = ref(false);
const authExpired = ref(false);
const nowSec = ref(Math.floor(Date.now() / 1000));

const previewOpen = ref(false);
const previewLoading = ref(false);
const previewPlaylist = ref(null);
const previewTracks = ref([]);

const apiStatus = ref({
  online: false,
  latency_ms: null,
  mode: "direct",
  api_base_url: "内置直连（酷狗概念版）",
  error: null,
});
const user = ref({
  logged_in: false,
  userid: "",
  nickname: "",
  avatar: "",
});
const vip = ref({
  is_vip: false,
  vip_type: "未开通",
  expire_time: "",
  expire_timestamp: 0,
  checked_at: 0,
  last_checkin_date: "",
  last_checkin_at: 0,
  last_checkin_failed_at: 0,
  last_checkin_message: "",
});
const vipSchedule = ref({
  enabled: true,
  time: "08:30",
  jitter_minutes: 15,
  strategy: "daily",
  auto_upgrade: true,
  next_run_time: "",
  next_run_timestamp: 0,
});
const cache = ref({
  file_count: 0,
  used_mb: 0,
  max_mb: 500,
});
const playlists = ref([]);
const lastSyncAt = ref(0);

function beijingDateStr(tsSec) {
  const cn = new Date((tsSec + 8 * 3600) * 1000);
  const y = cn.getUTCFullYear();
  const m = String(cn.getUTCMonth() + 1).padStart(2, "0");
  const d = String(cn.getUTCDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

const vipRemainingText = computed(() => {
  if (!vip.value?.is_vip || !vip.value?.expire_timestamp) return "";
  const diffSec = vip.value.expire_timestamp - nowSec.value;
  if (diffSec <= 0) return "已过期";
  const days = Math.floor(diffSec / 86400);
  const hours = Math.floor((diffSec % 86400) / 3600);
  if (days > 0) return `剩余 ${days} 天 ${hours} 小时`;
  if (hours > 0) return `剩余 ${hours} 小时`;
  const mins = Math.max(1, Math.floor(diffSec / 60));
  return `剩余 ${mins} 分钟`;
});

const scheduleHintText = computed(() => {
  if (!vipSchedule.value?.enabled) return "每日自动签到已关闭";
  const baseTime = vipSchedule.value.time || "08:30";
  const jitter = Number(vipSchedule.value.jitter_minutes ?? 15);
  const modeTag =
    jitter <= 0 ? `${baseTime} 固定` : `${baseTime} +0~${jitter}分`;
  const nextRaw = vipSchedule.value.next_run_time;
  if (!nextRaw) {
    return `每日自动签到（${modeTag}）`;
  }
  const hhmm = nextRaw.slice(11, 16) || baseTime;
  const targetDate = nextRaw.slice(0, 10);
  if (targetDate) {
    const todayCn = beijingDateStr(nowSec.value);
    const tomorrowCn = beijingDateStr(nowSec.value + 86400);
    const dayLabel =
      targetDate === todayCn
        ? "今天"
        : targetDate === tomorrowCn
          ? "明天"
          : nextRaw.slice(5, 10);
    return `下次自动签到：${dayLabel} ${hhmm}（${modeTag}）`;
  }
  return `下次自动签到：${nextRaw}（${modeTag}）`;
});

const toast = ref({ show: false, text: "", type: "info" });
let toastTimer = null;
let clockTimer = null;

function showToast(text, type = "info") {
  if (toastTimer) clearTimeout(toastTimer);
  toast.value = { show: true, text, type };
  toastTimer = setTimeout(() => {
    toast.value.show = false;
  }, 3000);
}

async function loadAll(silent = false) {
  if (!silent) loading.value = true;
  try {
    const [statusData, playlistData] = await Promise.all([
      apiGet("status"),
      apiGet("playlists"),
    ]);
    if (statusData) {
      apiStatus.value = statusData.api || apiStatus.value;
      user.value = statusData.user || user.value;
      authExpired.value = Boolean(statusData.auth_expired);
      if (statusData.vip) {
        vip.value = statusData.vip;
      }
      if (statusData.vip_schedule) {
        vipSchedule.value = statusData.vip_schedule;
      }
      cache.value = statusData.cache || cache.value;
      if (statusData.last_sync_at !== undefined) {
        lastSyncAt.value = statusData.last_sync_at || 0;
      }
    }
    if (playlistData) {
      playlists.value = playlistData.playlists || [];
      lastSyncAt.value = playlistData.last_sync_at || lastSyncAt.value;
    }
  } catch (err) {
    showToast(err?.message || "加载控制面板状态失败", "error");
  } finally {
    loading.value = false;
  }
}

async function handleSyncPlaylists() {
  syncing.value = true;
  try {
    const res = await apiPost("playlists/sync", {});
    playlists.value = res.playlists || [];
    lastSyncAt.value = res.last_sync_at || Date.now() / 1000;
    showToast("歌单同步完成", "success");
  } catch (err) {
    showToast(err?.message || "同步歌单失败", "error");
  } finally {
    syncing.value = false;
  }
}

async function handleTogglePlaylist(pl) {
  const nextEnabled = !pl.enabled;
  if (!savingIds.value.includes(pl.id)) {
    savingIds.value = [...savingIds.value, pl.id];
  }
  pl.enabled = nextEnabled;
  try {
    const res = await apiPost("playlists/toggle", {
      playlist_id: pl.id,
      enabled: nextEnabled,
    });
    const updated = (res.playlists || []).find((item) => item.id === pl.id);
    if (updated) {
      Object.assign(pl, updated);
    }
    showToast(
      nextEnabled ? `已开放《${pl.name}》` : `已关闭《${pl.name}》`,
      "success"
    );
  } catch (err) {
    pl.enabled = !nextEnabled;
    showToast(err?.message || "保存歌单开关失败", "error");
  } finally {
    savingIds.value = savingIds.value.filter((id) => id !== pl.id);
  }
}

async function handleToggleAll(enabled) {
  togglingAll.value = true;
  try {
    const res = await apiPost("playlists/toggle_all", { enabled: Boolean(enabled) });
    playlists.value = res.playlists || playlists.value;
    showToast(enabled ? "已全部开放歌单" : "已关闭所有歌单", "success");
  } catch (err) {
    showToast(err?.message || "批量操作失败", "error");
  } finally {
    togglingAll.value = false;
  }
}

async function handlePreviewPlaylist(pl) {
  previewPlaylist.value = pl;
  previewTracks.value = [];
  previewLoading.value = true;
  previewOpen.value = true;
  try {
    const res = await apiGet("playlists/tracks", { id: pl.id });
    previewTracks.value = res?.tracks || [];
  } catch (err) {
    previewOpen.value = false;
    showToast(err?.message || "读取歌单曲目失败", "error");
  } finally {
    previewLoading.value = false;
  }
}

async function handleClearCache() {
  clearingCache.value = true;
  try {
    const res = await apiPost("cache/clear", {});
    cache.value = res.cache || { ...cache.value, file_count: 0, used_mb: 0 };
    const freed = res.cleared?.freed_mb ?? 0;
    showToast(`缓存已清空，释放 ${freed} MB`, "success");
  } catch (err) {
    showToast(err?.message || "清空缓存失败", "error");
  } finally {
    clearingCache.value = false;
  }
}

async function handleLogout() {
  try {
    await apiPost("auth/logout", {});
    user.value = { logged_in: false, userid: "", nickname: "", avatar: "" };
    authExpired.value = false;
    vip.value = {
      is_vip: false,
      vip_type: "未开通",
      expire_time: "",
      expire_timestamp: 0,
      checked_at: 0,
      last_checkin_date: "",
      last_checkin_at: 0,
      last_checkin_failed_at: 0,
      last_checkin_message: "",
    };
    playlists.value = [];
    lastSyncAt.value = 0;
    showToast("已退出酷狗概念版账号并清理歌单缓存", "info");
  } catch (err) {
    showToast(err?.message || "退出登录失败", "error");
  }
}

async function handleVipCheckin() {
  checkingIn.value = true;
  try {
    const res = await apiPost("vip/checkin", {});
    if (res?.vip) {
      vip.value = res.vip;
    }
    if (res?.vip_schedule) {
      vipSchedule.value = res.vip_schedule;
    }
    showToast(
      res?.message || "签到操作已完成",
      res?.claimed ? "success" : "info"
    );
  } catch (err) {
    showToast(err?.message || "VIP 签到失败", "error");
  } finally {
    checkingIn.value = false;
  }
}

async function handleLoginSuccess(loggedInUser) {
  qrModalOpen.value = false;
  authExpired.value = false;
  if (loggedInUser) {
    user.value = loggedInUser;
  }
  showToast("酷狗概念版登录成功，正在同步歌单...", "success");
  await loadAll(true);
  await handleSyncPlaylists();
}

onMounted(async () => {
  clockTimer = setInterval(() => {
    nowSec.value = Math.floor(Date.now() / 1000);
  }, 60000);
  await waitBridgeReady();
  await loadAll(false);
});

onBeforeUnmount(() => {
  if (clockTimer) clearInterval(clockTimer);
  if (toastTimer) clearTimeout(toastTimer);
});
</script>

<template>
  <div class="min-h-screen p-4 sm:p-6 lg:p-8 max-w-5xl mx-auto space-y-5">
    <!-- Top Header -->
    <header class="flex items-center justify-between gap-3">
      <div class="flex items-center gap-3">
        <div
          class="w-10 h-10 rounded-2xl flex items-center justify-center shadow-sm"
          style="background: var(--accent); color: #ffffff"
        >
          <Disc3 class="w-5 h-5" />
        </div>
        <div>
          <h1 class="text-lg font-semibold tracking-tight">酷狗概念版控制台</h1>
          <p class="text-xs" style="color: var(--text-secondary)">
            Telegram 私聊点歌 · 个人歌单授权管理
          </p>
        </div>
      </div>

      <button
        type="button"
        class="px-3 py-1.5 rounded-xl text-xs font-medium btn-secondary flex items-center gap-1.5"
        :disabled="loading"
        @click="loadAll(false)"
      >
        <RefreshCw class="w-3.5 h-3.5" :class="{ 'animate-spin': loading }" />
        刷新状态
      </button>
    </header>

    <!-- Auth Expired Warning Banner -->
    <div
      v-if="authExpired"
      class="bento-card px-4 py-3 flex items-center justify-between gap-3 border"
      style="border-color: var(--accent); background: var(--accent-soft)"
    >
      <div class="flex items-center gap-2.5 text-xs font-medium" style="color: var(--accent)">
        <AlertTriangle class="w-4 h-4 shrink-0" />
        <span>酷狗概念版登录凭证已过期或失效，自动 VIP 签到与歌单读取已暂停，请重新扫码授权。</span>
      </div>
      <button
        type="button"
        class="px-3 py-1.5 rounded-xl text-xs font-medium btn-primary shrink-0"
        @click="qrModalOpen = true"
      >
        立即扫码
      </button>
    </div>

    <!-- Bento Top Row: Account + API Health -->
    <div class="grid grid-cols-1 md:grid-cols-3 gap-4">
      <!-- Account Card (2 cols) -->
      <section class="bento-card p-5 md:col-span-2 flex flex-col justify-between gap-4">
        <div class="flex items-center justify-between gap-4 flex-wrap">
          <div class="flex items-center gap-3.5 min-w-0">
            <div
              class="w-14 h-14 rounded-2xl overflow-hidden shrink-0 flex items-center justify-center"
              style="background: var(--bg-card-subtle); border: 1px solid var(--border-subtle)"
            >
              <img
                v-if="user.logged_in && user.avatar"
                :src="user.avatar"
                :alt="user.nickname"
                class="w-full h-full object-cover"
              />
              <UserCheck
                v-else-if="user.logged_in"
                class="w-6 h-6"
                style="color: var(--emerald)"
              />
              <UserX v-else class="w-6 h-6" style="color: var(--text-muted)" />
            </div>

            <div class="min-w-0">
              <div class="flex items-center gap-2 flex-wrap">
                <h2 class="text-base font-semibold truncate">
                  {{ user.logged_in ? user.nickname || "酷狗用户" : authExpired ? "登录已过期" : "未登录酷狗概念版" }}
                </h2>
                <span
                  class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium"
                  :style="
                    user.logged_in
                      ? 'background: var(--emerald-soft); color: var(--emerald)'
                      : 'background: var(--amber-soft); color: var(--amber)'
                  "
                >
                  <span
                    class="w-1.5 h-1.5 rounded-full"
                    :style="{
                      background: user.logged_in ? 'var(--emerald)' : 'var(--amber)',
                    }"
                  ></span>
                  {{ user.logged_in ? "在线" : authExpired ? "已失效" : "未登录" }}
                </span>
              </div>
              <p class="text-xs mt-1 truncate" style="color: var(--text-secondary)">
                {{
                  user.logged_in
                    ? `User ID：${user.userid}`
                    : "请扫码登录以同步个人歌单与高品质音频权限"
                }}
              </p>
            </div>
          </div>

          <div class="flex items-center gap-2 shrink-0">
            <button
              type="button"
              class="px-3.5 py-2 rounded-xl text-xs font-medium btn-primary flex items-center gap-1.5"
              @click="qrModalOpen = true"
            >
              <QrCode class="w-3.5 h-3.5" />
              {{ user.logged_in || authExpired ? "重新扫码" : "扫码登录" }}
            </button>
            <button
              v-if="user.logged_in || authExpired"
              type="button"
              class="px-3 py-2 rounded-xl text-xs font-medium btn-secondary flex items-center gap-1.5"
              @click="handleLogout"
            >
              <LogOut class="w-3.5 h-3.5" />
              退出
            </button>
          </div>
        </div>

        <!-- VIP Status & Check-in Strip -->
        <div
          class="subtle-surface px-3.5 py-2.5 flex flex-col sm:flex-row sm:items-center justify-between gap-3"
        >
          <div class="flex items-start gap-2.5 min-w-0">
            <Crown
              class="w-4 h-4 mt-0.5 shrink-0"
              :style="{
                color:
                  user.logged_in && vip.is_vip
                    ? 'var(--amber)'
                    : 'var(--text-muted)',
              }"
            />
            <div class="min-w-0 text-xs">
              <div class="flex items-center gap-2 flex-wrap">
                <span class="font-medium">
                  {{
                    !user.logged_in
                      ? "VIP 状态未知"
                      : vip.is_vip
                        ? vip.vip_type || "概念版 VIP"
                        : "VIP 未开通或已过期"
                  }}
                </span>
                <span
                  v-if="user.logged_in && vip.is_vip && vipRemainingText"
                  class="px-2 py-0.5 rounded-full text-[11px] font-medium"
                  style="background: var(--amber-soft); color: var(--amber)"
                >
                  {{ vipRemainingText }}
                </span>
              </div>
              <p class="mt-0.5 truncate" style="color: var(--text-secondary)">
                <template v-if="user.logged_in && vip.is_vip && vip.expire_time">
                  到期时间：{{ vip.expire_time }} · {{ scheduleHintText }}
                </template>
                <template v-else-if="user.logged_in">
                  {{ vip.last_checkin_message || scheduleHintText }}
                </template>
                <template v-else>
                  登录后将自动检测 VIP 到期时间并支持每日定时自动签到
                </template>
              </p>
            </div>
          </div>

          <button
            type="button"
            class="px-3 py-1.5 rounded-xl text-xs font-medium btn-secondary flex items-center justify-center gap-1.5 shrink-0 disabled:opacity-50"
            :disabled="!user.logged_in || checkingIn"
            @click="handleVipCheckin"
          >
            <Loader2 v-if="checkingIn" class="w-3.5 h-3.5 animate-spin" />
            <Sparkles v-else class="w-3.5 h-3.5" style="color: var(--amber)" />
            {{ checkingIn ? "签到中..." : "立即签到领 VIP" }}
          </button>
        </div>
      </section>

      <!-- Direct Connection Status Card (1 col) -->
      <section class="bento-card p-5 flex flex-col justify-between gap-3">
        <div class="flex items-center justify-between">
          <div class="flex items-center gap-2">
            <Activity class="w-4 h-4" style="color: var(--text-secondary)" />
            <h2 class="text-sm font-semibold">酷狗直连状态</h2>
          </div>

          <span
            class="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-[11px] font-medium"
            :style="
              apiStatus.online
                ? 'background: var(--emerald-soft); color: var(--emerald)'
                : 'background: var(--accent-soft); color: var(--accent)'
            "
          >
            <span
              class="w-2 h-2 rounded-full"
              :class="{ 'animate-pulse': apiStatus.online }"
              :style="{
                background: apiStatus.online ? 'var(--emerald)' : 'var(--accent)',
              }"
            ></span>
            {{ apiStatus.online ? "连通正常" : "连接异常" }}
          </span>
        </div>

        <div class="subtle-surface px-3 py-2.5 text-xs space-y-1">
          <div class="flex items-center justify-between gap-2">
            <span style="color: var(--text-secondary)">连接模式</span>
            <span class="font-medium truncate max-w-[170px]">
              {{ apiStatus.api_base_url || "内置直连（酷狗概念版）" }}
            </span>
          </div>
          <div class="flex items-center justify-between gap-2">
            <span style="color: var(--text-secondary)">响应延迟</span>
            <span class="font-medium">
              {{ apiStatus.online && apiStatus.latency_ms !== null ? `${apiStatus.latency_ms} ms` : "-" }}
            </span>
          </div>
        </div>
      </section>
    </div>

    <!-- Cache Management Card -->
    <CacheCard
      :cache="cache"
      :clearing="clearingCache"
      @clear="handleClearCache"
    />

    <!-- Playlist Management Card -->
    <PlaylistPanel
      :playlists="playlists"
      :last-sync-at="lastSyncAt"
      :logged-in="user.logged_in"
      :syncing="syncing"
      :saving-ids="savingIds"
      :toggling-all="togglingAll"
      @sync="handleSyncPlaylists"
      @toggle="handleTogglePlaylist"
      @toggle-all="handleToggleAll"
      @preview="handlePreviewPlaylist"
    />

    <!-- Playlist Tracks Preview Modal -->
    <PlaylistTracksModal
      :open="previewOpen"
      :loading="previewLoading"
      :playlist="previewPlaylist"
      :tracks="previewTracks"
      @close="previewOpen = false"
    />

    <!-- QR Login Modal -->
    <QrLoginModal
      :open="qrModalOpen"
      @close="qrModalOpen = false"
      @success="handleLoginSuccess"
    />

    <!-- Toast Notification -->
    <Transition
      enter-active-class="transition duration-200 ease-out"
      enter-from-class="opacity-0 translate-y-2"
      enter-to-class="opacity-100 translate-y-0"
      leave-active-class="transition duration-150 ease-in"
      leave-from-class="opacity-100 translate-y-0"
      leave-to-class="opacity-0 translate-y-2"
    >
      <div
        v-if="toast.show"
        class="fixed bottom-5 right-5 z-50 px-4 py-2.5 rounded-xl text-xs font-medium shadow-lg border"
        :style="
          toast.type === 'error'
            ? 'background: var(--bg-card); color: var(--accent); border-color: var(--accent)'
            : toast.type === 'success'
              ? 'background: var(--bg-card); color: var(--emerald); border-color: var(--emerald)'
              : 'background: var(--bg-card); color: var(--text-primary); border-color: var(--border-strong)'
        "
      >
        {{ toast.text }}
      </div>
    </Transition>
  </div>
</template>
