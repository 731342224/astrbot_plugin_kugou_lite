let readyPromise = null;

function getRawBridge() {
  return window.AstrBotPluginView || window.AstrBotPluginPage || null;
}

function applyTheme(ctx) {
  if (!ctx) return;
  const isDark =
    ctx.isDark !== undefined
      ? Boolean(ctx.isDark)
      : ctx.theme === "dark" ||
        document.documentElement.getAttribute("data-theme") === "dark";
  document.documentElement.setAttribute("data-theme", isDark ? "dark" : "light");
}

function unwrapPayload(res) {
  if (!res || typeof res !== "object") return res;
  if (res.status === "error") {
    throw new Error(res.message || res.error || "请求失败");
  }
  if ("data" in res && res.data !== undefined) {
    return res.data;
  }
  return res;
}

export async function waitBridgeReady() {
  if (readyPromise) return readyPromise;
  readyPromise = (async () => {
    for (let i = 0; i < 60; i++) {
      const b = getRawBridge();
      if (b) {
        const ctx = typeof b.ready === "function" ? await b.ready() : b.getContext?.();
        applyTheme(ctx);
        if (typeof b.onContext === "function") {
          b.onContext((nextCtx) => applyTheme(nextCtx));
        }
        return b;
      }
      await new Promise((r) => setTimeout(r, 50));
    }
    // Fallback if opened outside iframe in local preview
    return null;
  })();
  return readyPromise;
}

export async function apiGet(endpoint, params) {
  const b = await waitBridgeReady();
  const cleanEndpoint = String(endpoint || "").replace(/^\/+/, "");
  if (!b || typeof b.apiGet !== "function") {
    throw new Error("AstrBot Bridge 未就绪");
  }
  const res = await b.apiGet(cleanEndpoint, params);
  return unwrapPayload(res);
}

export async function apiPost(endpoint, data = {}) {
  const b = await waitBridgeReady();
  const cleanEndpoint = String(endpoint || "").replace(/^\/+/, "");
  if (!b || typeof b.apiPost !== "function") {
    throw new Error("AstrBot Bridge 未就绪");
  }
  const res = await b.apiPost(cleanEndpoint, data);
  return unwrapPayload(res);
}

export async function subscribeSSE(endpoint, handlers, params) {
  const b = await waitBridgeReady();
  const cleanEndpoint = String(endpoint || "").replace(/^\/+/, "");
  if (!b || typeof b.subscribeSSE !== "function") {
    throw new Error("AstrBot Bridge 不支持 SSE 订阅");
  }
  return b.subscribeSSE(cleanEndpoint, handlers, params);
}

export async function unsubscribeSSE(subscriptionId) {
  if (!subscriptionId) return;
  const b = getRawBridge();
  if (b && typeof b.unsubscribeSSE === "function") {
    try {
      await b.unsubscribeSSE(subscriptionId);
    } catch {
      // Ignore cleanup errors
    }
  }
}
