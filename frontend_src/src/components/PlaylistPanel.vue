<script setup>
import { computed, ref } from "vue";
import {
  Disc3,
  Eye,
  ListMusic,
  Loader2,
  RefreshCw,
  Search,
} from "lucide-vue-next";

const props = defineProps({
  playlists: {
    type: Array,
    default: () => [],
  },
  lastSyncAt: {
    type: Number,
    default: 0,
  },
  loggedIn: {
    type: Boolean,
    default: false,
  },
  syncing: {
    type: Boolean,
    default: false,
  },
  savingIds: {
    type: Array,
    default: () => [],
  },
  togglingAll: {
    type: Boolean,
    default: false,
  },
});

const emit = defineEmits(["sync", "toggle", "toggleAll", "preview"]);

const searchKeyword = ref("");

const filteredPlaylists = computed(() => {
  const q = searchKeyword.value.trim().toLowerCase();
  if (!q) return props.playlists;
  return props.playlists.filter((pl) =>
    (pl.name || "").toLowerCase().includes(q)
  );
});

const enabledCount = computed(
  () => props.playlists.filter((pl) => pl.enabled).length
);

const allEnabled = computed(
  () => props.playlists.length > 0 && enabledCount.value === props.playlists.length
);

const syncTimeText = computed(() => {
  if (!props.lastSyncAt) return "尚未同步";
  const d = new Date(props.lastSyncAt * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(
    d.getHours()
  )}:${pad(d.getMinutes())}`;
});
</script>

<template>
  <section class="bento-card p-5">
    <!-- Header -->
    <div
      class="flex flex-col md:flex-row md:items-center justify-between gap-3.5 pb-4 border-b"
      style="border-color: var(--border-subtle)"
    >
      <div>
        <div class="flex items-center gap-2 flex-wrap">
          <ListMusic class="w-4 h-4" style="color: var(--accent)" />
          <h2 class="text-base font-semibold tracking-tight">个人歌单管理</h2>
          <span
            class="px-2 py-0.5 rounded-full text-[11px] font-medium"
            style="background: var(--accent-soft); color: var(--accent)"
          >
            已开放 {{ enabledCount }} / {{ playlists.length }}
          </span>
        </div>
        <p class="text-xs mt-1" style="color: var(--text-secondary)">
          仅勾选开启的歌单会开放给 Telegram 私聊点歌与大模型读取 · 上次同步：{{ syncTimeText }}
        </p>
      </div>

      <div class="flex items-center gap-2 flex-wrap">
        <div class="relative flex-1 sm:w-48">
          <Search
            class="w-3.5 h-3.5 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none"
            style="color: var(--text-muted)"
          />
          <input
            v-model="searchKeyword"
            type="text"
            placeholder="过滤歌单名称..."
            class="w-full pl-8 pr-3 py-1.5 rounded-xl text-xs outline-none transition-colors"
            style="
              background: var(--bg-card-subtle);
              border: 1px solid var(--border-subtle);
              color: var(--text-primary);
            "
          />
        </div>

        <button
          v-if="playlists.length > 0"
          type="button"
          class="px-2.5 py-1.5 rounded-xl text-xs font-medium btn-secondary shrink-0 disabled:opacity-50"
          :disabled="togglingAll || syncing || savingIds.length > 0"
          @click="emit('toggleAll', !allEnabled)"
        >
          {{ togglingAll ? "处理中..." : allEnabled ? "全部关闭" : "全部开放" }}
        </button>

        <button
          type="button"
          class="px-3.5 py-1.5 rounded-xl text-xs font-medium btn-primary flex items-center gap-1.5 shrink-0 disabled:opacity-50"
          :disabled="syncing || !loggedIn"
          @click="emit('sync')"
        >
          <Loader2 v-if="syncing" class="w-3.5 h-3.5 animate-spin" />
          <RefreshCw v-else class="w-3.5 h-3.5" />
          {{ syncing ? "同步中..." : "立即同步歌单" }}
        </button>
      </div>
    </div>

    <!-- Empty State -->
    <div
      v-if="playlists.length === 0"
      class="py-12 flex flex-col items-center justify-center text-center"
    >
      <div
        class="w-12 h-12 rounded-2xl flex items-center justify-center mb-3"
        style="background: var(--bg-card-subtle); border: 1px solid var(--border-subtle)"
      >
        <Disc3 class="w-6 h-6" style="color: var(--text-muted)" />
      </div>
      <p class="text-sm font-medium">
        {{ loggedIn ? "暂未缓存歌单数据" : "请先扫码登录酷狗概念版" }}
      </p>
      <p class="text-xs mt-1 max-w-sm" style="color: var(--text-secondary)">
        {{
          loggedIn
            ? "点击右上角「立即同步歌单」从酷狗概念版拉取自建与收藏歌单。"
            : "完成扫码登录后即可在此查看自建与收藏歌单，并控制对 Bot 开放的范围。"
        }}
      </p>
    </div>

    <!-- Filtered Empty -->
    <div
      v-else-if="filteredPlaylists.length === 0"
      class="py-10 text-center text-xs"
      style="color: var(--text-secondary)"
    >
      没有匹配“{{ searchKeyword }}”的歌单
    </div>

    <!-- Playlist Rows -->
    <div v-else class="mt-3 divide-y" style="border-color: var(--border-subtle)">
      <div
        v-for="pl in filteredPlaylists"
        :key="pl.id"
        class="py-3 flex items-center justify-between gap-3 transition-colors rounded-xl px-2 -mx-2 hover:bg-black/[0.02] dark:hover:bg-white/[0.02]"
      >
        <div class="flex items-center gap-3 min-w-0">
          <div
            class="w-11 h-11 rounded-xl overflow-hidden shrink-0 flex items-center justify-center"
            style="background: var(--bg-card-subtle); border: 1px solid var(--border-subtle)"
          >
            <img
              v-if="pl.cover_url"
              :src="pl.cover_url"
              :alt="pl.name"
              class="w-full h-full object-cover"
              loading="lazy"
            />
            <Disc3 v-else class="w-5 h-5" style="color: var(--text-muted)" />
          </div>

          <div class="min-w-0">
            <div class="flex items-center gap-2">
              <span class="text-sm font-medium truncate">{{ pl.name }}</span>
              <span
                class="px-1.5 py-0.5 rounded-md text-[10px] font-medium shrink-0"
                :style="
                  pl.source_type === '自建'
                    ? 'background: var(--accent-soft); color: var(--accent)'
                    : 'background: var(--bg-card-subtle); color: var(--text-secondary); border: 1px solid var(--border-subtle)'
                "
              >
                {{ pl.source_type || "自建" }}
              </span>
            </div>
            <p class="text-xs mt-0.5" style="color: var(--text-secondary)">
              {{ pl.count || 0 }} 首曲目
              <span v-if="pl.enabled && pl.cached_tracks > 0">
                · 已缓存 {{ pl.cached_tracks }} 首索引
              </span>
            </p>
          </div>
        </div>

        <div class="flex items-center gap-2.5 shrink-0">
          <button
            v-if="pl.cached_tracks > 0"
            type="button"
            class="px-2.5 py-1 rounded-lg text-[11px] font-medium btn-secondary flex items-center gap-1"
            title="查看已缓存曲目"
            @click="emit('preview', pl)"
          >
            <Eye class="w-3 h-3" />
            曲目
          </button>

          <!-- Toggle Switch -->
          <button
            type="button"
            role="switch"
            :aria-checked="pl.enabled"
            :disabled="togglingAll || savingIds.includes(pl.id)"
            class="relative inline-flex h-6 w-11 shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none disabled:opacity-60"
            :style="{
              backgroundColor: pl.enabled
                ? 'var(--emerald)'
                : 'var(--border-strong)',
            }"
            @click="emit('toggle', pl)"
          >
            <span
              class="pointer-events-none inline-block h-5 w-5 transform rounded-full bg-white shadow ring-0 transition duration-200 ease-in-out"
              :class="pl.enabled ? 'translate-x-5' : 'translate-x-0'"
            ></span>
          </button>
        </div>
      </div>
    </div>
  </section>
</template>
