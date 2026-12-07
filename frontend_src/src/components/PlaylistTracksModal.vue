<script setup>
import { computed, ref, watch } from "vue";
import { Disc3, Loader2, Search, X } from "lucide-vue-next";

const props = defineProps({
  open: {
    type: Boolean,
    default: false,
  },
  loading: {
    type: Boolean,
    default: false,
  },
  playlist: {
    type: Object,
    default: null,
  },
  tracks: {
    type: Array,
    default: () => [],
  },
});

const emit = defineEmits(["close"]);
const keyword = ref("");

watch(
  () => props.open,
  (val) => {
    if (!val) keyword.value = "";
  }
);

const filteredTracks = computed(() => {
  const q = keyword.value.trim().toLowerCase();
  if (!q) return props.tracks;
  return props.tracks.filter(
    (t) =>
      (t.title || "").toLowerCase().includes(q) ||
      (t.artist || "").toLowerCase().includes(q) ||
      (t.album || "").toLowerCase().includes(q)
  );
});

function formatDuration(sec) {
  const s = Math.max(0, Number(sec || 0));
  if (!s) return "-";
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return `${m}:${String(rem).padStart(2, "0")}`;
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/50 backdrop-blur-sm"
      @click.self="emit('close')"
    >
      <div class="bento-card w-full max-w-xl max-h-[80vh] flex flex-col p-5 relative">
        <div class="flex items-start justify-between gap-3 pb-3 border-b" style="border-color: var(--border-subtle)">
          <div class="min-w-0">
            <h3 class="text-base font-semibold truncate">
              {{ playlist?.name || "歌单曲目" }}
            </h3>
            <p class="text-xs mt-0.5" style="color: var(--text-secondary)">
              共缓存 {{ tracks.length }} 首曲目索引
            </p>
          </div>
          <button
            type="button"
            class="w-8 h-8 rounded-full flex items-center justify-center btn-secondary shrink-0"
            aria-label="关闭"
            @click="emit('close')"
          >
            <X class="w-4 h-4" />
          </button>
        </div>

        <div class="mt-3 relative">
          <Search
            class="w-3.5 h-3.5 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none"
            style="color: var(--text-muted)"
          />
          <input
            v-model="keyword"
            type="text"
            placeholder="搜索歌曲名、歌手或专辑..."
            class="w-full pl-8 pr-3 py-1.5 rounded-xl text-xs outline-none"
            style="
              background: var(--bg-card-subtle);
              border: 1px solid var(--border-subtle);
              color: var(--text-primary);
            "
          />
        </div>

        <div class="mt-3 flex-1 overflow-y-auto divide-y pr-1" style="border-color: var(--border-subtle)">
          <div v-if="loading" class="py-12 flex items-center justify-center">
            <Loader2 class="w-6 h-6 animate-spin" style="color: var(--accent)" />
          </div>
          <div
            v-else-if="filteredTracks.length === 0"
            class="py-10 text-center text-xs"
            style="color: var(--text-secondary)"
          >
            暂无匹配的曲目
          </div>
          <div
            v-else
            v-for="(t, idx) in filteredTracks"
            :key="t.hash || idx"
            class="py-2.5 flex items-center justify-between gap-3"
          >
            <div class="flex items-center gap-2.5 min-w-0">
              <span class="text-[11px] w-6 text-right shrink-0" style="color: var(--text-muted)">
                {{ idx + 1 }}
              </span>
              <div
                class="w-8 h-8 rounded-lg overflow-hidden shrink-0 flex items-center justify-center"
                style="background: var(--bg-card-subtle)"
              >
                <img
                  v-if="t.cover_url"
                  :src="t.cover_url"
                  :alt="t.title"
                  class="w-full h-full object-cover"
                  loading="lazy"
                />
                <Disc3 v-else class="w-4 h-4" style="color: var(--text-muted)" />
              </div>
              <div class="min-w-0">
                <p class="text-xs font-medium truncate">{{ t.title }}</p>
                <p class="text-[11px] truncate" style="color: var(--text-secondary)">
                  {{ t.artist }}<template v-if="t.album"> · {{ t.album }}</template>
                </p>
              </div>
            </div>
            <span class="text-[11px] shrink-0 tabular-nums" style="color: var(--text-muted)">
              {{ formatDuration(t.duration) }}
            </span>
          </div>
        </div>
      </div>
    </div>
  </Teleport>
</template>
