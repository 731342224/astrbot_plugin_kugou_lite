<script setup>
import { computed, onBeforeUnmount, ref, watch } from "vue";
import {
  CheckCircle2,
  Loader2,
  QrCode,
  RefreshCw,
  Smartphone,
  X,
  AlertCircle,
} from "lucide-vue-next";
import { apiPost, subscribeSSE, unsubscribeSSE } from "../api/bridge";

const props = defineProps({
  open: {
    type: Boolean,
    default: false,
  },
});

const emit = defineEmits(["close", "success"]);

const loading = ref(false);
const qrImg = ref("");
const qrKey = ref("");
const status = ref("waiting"); // waiting | scanned | success | expired | timeout | error
const statusText = ref("正在生成登录二维码...");
const scannedUser = ref(null);
const subId = ref(null);
let flowSeq = 0;
let successTimer = null;

const currentStep = computed(() => {
  if (status.value === "success") return 3;
  if (status.value === "scanned") return 2;
  return 1;
});

const isTerminalError = computed(() =>
  ["expired", "timeout", "error"].includes(status.value)
);

async function cleanupSSE() {
  if (successTimer) {
    clearTimeout(successTimer);
    successTimer = null;
  }
  if (subId.value) {
    const id = subId.value;
    subId.value = null;
    await unsubscribeSSE(id);
  }
}

async function startQrFlow() {
  const seq = ++flowSeq;
  await cleanupSSE();
  if (seq !== flowSeq || !props.open) return;

  loading.value = true;
  qrImg.value = "";
  qrKey.value = "";
  scannedUser.value = null;
  status.value = "waiting";
  statusText.value = "正在向酷狗概念版请求二维码...";

  try {
    const res = await apiPost("auth/qrcode", {});
    if (seq !== flowSeq || !props.open) return;

    qrImg.value = res.qrimg || "";
    qrKey.value = res.key || "";
    if (!qrKey.value) {
      throw new Error("未获取到有效的二维码 Key");
    }
    status.value = "waiting";
    statusText.value = "请打开手机「酷狗概念版」App 扫一扫";
    loading.value = false;

    const nextSubId = await subscribeSSE(
      "auth/status",
      {
        onMessage(event) {
          if (seq !== flowSeq || !props.open) return;
          let payload = event?.parsed;
          if (!payload && event?.raw) {
            try {
              payload = JSON.parse(event.raw);
            } catch {
              return;
            }
          }
          if (!payload && event?.data) {
            try {
              payload =
                typeof event.data === "string"
                  ? JSON.parse(event.data)
                  : event.data;
            } catch {
              return;
            }
          }
          if (!payload) return;

          const nextStatus = payload.status || "waiting";
          status.value = nextStatus;
          if (payload.message) {
            statusText.value = payload.message;
          }
          if (nextStatus === "scanned" && (payload.nickname || payload.pic)) {
            scannedUser.value = {
              nickname: payload.nickname || "",
              pic: payload.pic || "",
            };
          }
          if (nextStatus === "success") {
            cleanupSSE();
            successTimer = setTimeout(() => {
              if (seq !== flowSeq || !props.open) return;
              emit("success", payload.user || null);
            }, 600);
          } else if (["expired", "timeout", "error"].includes(nextStatus)) {
            cleanupSSE();
          }
        },
        onError(err) {
          if (seq !== flowSeq || !props.open) return;
          if (status.value !== "success") {
            status.value = "error";
            statusText.value = err?.message || "状态监听连接中断，请刷新二维码";
          }
          cleanupSSE();
        },
        onClose() {
          subId.value = null;
        },
      },
      { key: qrKey.value }
    );
    if (seq !== flowSeq || !props.open) {
      await unsubscribeSSE(nextSubId);
      return;
    }
    subId.value = nextSubId;
  } catch (err) {
    if (seq !== flowSeq || !props.open) return;
    loading.value = false;
    status.value = "error";
    statusText.value = err?.message || "获取二维码失败，请检查网络连接";
  }
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      startQrFlow();
    } else {
      flowSeq++;
      cleanupSSE();
    }
  }
);

onBeforeUnmount(() => {
  flowSeq++;
  cleanupSSE();
});

function handleClose() {
  flowSeq++;
  cleanupSSE();
  emit("close");
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/50 backdrop-blur-sm"
      @click.self="handleClose"
    >
      <div
        class="bento-card w-full max-w-md p-6 relative animate-in fade-in zoom-in-95 duration-150"
      >
        <button
          type="button"
          class="absolute top-4 right-4 w-8 h-8 rounded-full flex items-center justify-center btn-secondary"
          aria-label="关闭"
          @click="handleClose"
        >
          <X class="w-4 h-4" />
        </button>

        <div class="flex items-center gap-2.5 mb-1">
          <div
            class="w-9 h-9 rounded-xl flex items-center justify-center"
            style="background: var(--accent-soft); color: var(--accent)"
          >
            <QrCode class="w-5 h-5" />
          </div>
          <div>
            <h3 class="text-base font-semibold tracking-tight">
              扫码登录酷狗概念版
            </h3>
            <p class="text-xs" style="color: var(--text-secondary)">
              仅用于读取个人歌单与高品质播放链接
            </p>
          </div>
        </div>

        <!-- QR Code Canvas -->
        <div class="mt-5 flex flex-col items-center">
          <div
            class="relative w-52 h-52 rounded-2xl p-3 flex items-center justify-center overflow-hidden bg-white border"
            style="border-color: var(--border-subtle)"
          >
            <Loader2
              v-if="loading"
              class="w-8 h-8 animate-spin text-rose-500"
            />
            <img
              v-else-if="qrImg"
              :src="qrImg"
              alt="酷狗概念版登录二维码"
              class="w-full h-full object-contain rounded-lg select-none"
            />
            <div
              v-else-if="!isTerminalError"
              class="flex flex-col items-center text-center px-3 text-gray-500 text-xs gap-2"
            >
              <AlertCircle class="w-7 h-7 text-rose-500" />
              <span>未能加载二维码</span>
            </div>

            <!-- Scanned / Expired / Success Overlay -->
            <div
              v-if="!loading && (isTerminalError || status === 'scanned' || status === 'success')"
              class="absolute inset-0 bg-black/75 backdrop-blur-[2px] flex flex-col items-center justify-center p-4 text-center text-white"
            >
              <template v-if="status === 'scanned'">
                <Smartphone class="w-8 h-8 text-amber-400 mb-2" />
                <p class="text-sm font-medium">已扫码</p>
                <p class="text-xs text-white/80 mt-0.5">
                  {{ scannedUser?.nickname ? `账号：${scannedUser.nickname}` : "请在手机端确认" }}
                </p>
              </template>
              <template v-else-if="status === 'success'">
                <CheckCircle2 class="w-9 h-9 text-emerald-400 mb-2" />
                <p class="text-sm font-medium">登录成功</p>
              </template>
              <template v-else>
                <AlertCircle class="w-8 h-8 text-rose-400 mb-2" />
                <p class="text-sm font-medium mb-3">
                  {{ status === "expired" ? "二维码已过期" : status === "timeout" ? "扫码等待超时" : "获取二维码失败" }}
                </p>
                <button
                  type="button"
                  class="px-3.5 py-1.5 rounded-lg text-xs font-medium btn-primary flex items-center gap-1.5"
                  @click="startQrFlow"
                >
                  <RefreshCw class="w-3.5 h-3.5" />
                  刷新二维码
                </button>
              </template>
            </div>
          </div>

          <p
            class="mt-3.5 text-sm font-medium text-center"
            :style="{
              color:
                status === 'success'
                  ? 'var(--emerald)'
                  : isTerminalError
                    ? 'var(--accent)'
                    : 'var(--text-primary)',
            }"
          >
            {{ statusText }}
          </p>
        </div>

        <!-- 3-Step Progress Bar -->
        <div class="mt-5 pt-4 border-t" style="border-color: var(--border-subtle)">
          <div class="grid grid-cols-3 gap-2 text-center text-xs">
            <div class="flex flex-col items-center gap-1.5">
              <div
                class="w-full h-1.5 rounded-full transition-colors"
                :style="{
                  background:
                    currentStep >= 1 ? 'var(--accent)' : 'var(--border-strong)',
                }"
              ></div>
              <span
                :style="{
                  color:
                    currentStep >= 1
                      ? 'var(--text-primary)'
                      : 'var(--text-muted)',
                }"
              >
                1. 等待扫码
              </span>
            </div>

            <div class="flex flex-col items-center gap-1.5">
              <div
                class="w-full h-1.5 rounded-full transition-colors"
                :style="{
                  background:
                    currentStep >= 2 ? 'var(--amber)' : 'var(--border-strong)',
                }"
              ></div>
              <span
                :style="{
                  color:
                    currentStep >= 2
                      ? 'var(--text-primary)'
                      : 'var(--text-muted)',
                }"
              >
                2. 手机确认
              </span>
            </div>

            <div class="flex flex-col items-center gap-1.5">
              <div
                class="w-full h-1.5 rounded-full transition-colors"
                :style="{
                  background:
                    currentStep >= 3 ? 'var(--emerald)' : 'var(--border-strong)',
                }"
              ></div>
              <span
                :style="{
                  color:
                    currentStep >= 3
                      ? 'var(--text-primary)'
                      : 'var(--text-muted)',
                }"
              >
                3. 登录成功
              </span>
            </div>
          </div>
        </div>

        <div class="mt-4 flex justify-end">
          <button
            type="button"
            class="px-3 py-1.5 rounded-lg text-xs font-medium btn-secondary flex items-center gap-1.5"
            :disabled="loading"
            @click="startQrFlow"
          >
            <RefreshCw class="w-3.5 h-3.5" :class="{ 'animate-spin': loading }" />
            刷新二维码
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
