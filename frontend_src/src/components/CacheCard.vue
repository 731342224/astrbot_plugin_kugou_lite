<script setup>
import { computed } from "vue";
import { HardDrive, Trash2, Loader2 } from "lucide-vue-next";

const props = defineProps({
  cache: {
    type: Object,
    default: () => ({ file_count: 0, used_mb: 0, max_mb: 500 }),
  },
  clearing: {
    type: Boolean,
    default: false,
  },
});

const emit = defineEmits(["clear"]);

const percent = computed(() => {
  const max = Math.max(1, Number(props.cache?.max_mb || 500));
  const used = Math.max(0, Number(props.cache?.used_mb || 0));
  return Math.min(100, Math.round((used / max) * 100));
});
</script>

<template>
  <section class="bento-card p-5">
    <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
      <div class="flex items-start gap-3.5">
        <div
          class="w-10 h-10 rounded-xl flex items-center justify-center shrink-0"
          style="background: var(--bg-card-subtle); border: 1px solid var(--border-subtle)"
        >
          <HardDrive class="w-5 h-5" style="color: var(--text-secondary)" />
        </div>
        <div class="min-w-0 flex-1">
          <div class="flex items-center gap-2 flex-wrap">
            <h2 class="text-sm font-semibold">本地音频缓存</h2>
            <span
              class="px-2 py-0.5 rounded-full text-[11px] font-medium"
              style="background: var(--bg-card-subtle); color: var(--text-secondary); border: 1px solid var(--border-subtle)"
            >
              {{ cache.file_count || 0 }} 首已缓存
            </span>
          </div>
          <p class="text-xs mt-1" style="color: var(--text-secondary)">
            已使用
            <span class="font-medium" style="color: var(--text-primary)">
              {{ cache.used_mb || 0 }} MB
            </span>
            / {{ cache.max_mb || 500 }} MB（MP3 / M4A / FLAC，超出上限时按 LRU 自动淘汰最旧歌曲）
          </p>
        </div>
      </div>

      <button
        type="button"
        class="px-3.5 py-2 rounded-xl text-xs font-medium btn-secondary flex items-center justify-center gap-1.5 shrink-0 disabled:opacity-50"
        :disabled="clearing || !cache.file_count"
        @click="emit('clear')"
      >
        <Loader2 v-if="clearing" class="w-3.5 h-3.5 animate-spin" />
        <Trash2 v-else class="w-3.5 h-3.5" />
        {{ clearing ? "清理中..." : "清空缓存" }}
      </button>
    </div>

    <!-- Progress Bar -->
    <div class="mt-4">
      <div
        class="w-full h-2 rounded-full overflow-hidden"
        style="background: var(--bg-card-subtle)"
      >
        <div
          class="h-full rounded-full transition-all duration-300"
          :style="{
            width: `${percent}%`,
            background: percent > 85 ? 'var(--accent)' : 'var(--emerald)',
          }"
        ></div>
      </div>
    </div>
  </section>
</template>
