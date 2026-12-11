/**
 * Cloudflare Worker that receives Telegram updates and adds Zara products to
 * `config.json` in the restock repo.
 *
 * Required secrets:
 *   TELEGRAM_BOT_TOKEN       token from BotFather
 *   GITHUB_TOKEN             fine-grained PAT: Contents read/write, Actions read/write
 *   TELEGRAM_WEBHOOK_SECRET  random string also configured in setWebhook
 *
 * Vars:
 *   GITHUB_REPO, GITHUB_BRANCH, GITHUB_WORKFLOW_FILE, ALLOWED_CHAT_IDS
 *
 * KV binding: PENDING
 */

const PENDING_TTL_SECONDS = 600;
const MAX_TEXT_LENGTH = 500;

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);

    if (request.method === "GET" && url.pathname === "/") {
      return textResponse("Zara Restock Worker OK");
    }

    if (request.method !== "POST" || url.pathname !== "/telegram") {
      return textResponse("Not found", 404);
    }

    const expectedSecret = env.TELEGRAM_WEBHOOK_SECRET || "";
    const receivedSecret =
      request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "";
    if (!expectedSecret || receivedSecret !== expectedSecret) {
      return textResponse("Forbidden", 403);
    }

    let update;
    try {
      update = await request.json();
    } catch {
      return textResponse("Bad request", 400);
    }

    try {
      await handleUpdate(update, env);
    } catch (error) {
      console.error("worker_update_error", error && error.message);
      const chatId = update?.message?.chat?.id;
      if (chatId != null && isAllowedChat(env, chatId)) {
        await sendMessage(
          env,
          chatId,
          "No he podido completar la operación. Revisa los logs del Worker.",
        ).catch(() => {});
      }
    }

    // Always 200 so Telegram does not retry the same update indefinitely.
    return textResponse("ok");
  },
};

async function handleUpdate(update, env) {
  const message = update?.message;
  if (!message || !message.chat || message.chat.id == null) return;

  const chatId = String(message.chat.id);
  if (!isAllowedChat(env, chatId)) return;

  const rawText =
    typeof message.text === "string" ? message.text.trim() : "";
  if (!rawText || rawText.length > MAX_TEXT_LENGTH) return;

  const command = rawText
    .split(/\s+/)[0]
    .toLowerCase()
    .split("@")[0];

  if (command === "/start" || command === "/help") {
    await putPending(env, chatId, { step: "url" });
    await sendMessage(
      env,
      chatId,
      "Pásame el link de la ficha de Zara y luego te pregunto la talla.\n\n" +
        "También puedes enviar el link directamente.\n" +
        "Usa /cancel para cancelar.",
    );
    return;
  }

  if (command === "/cancel") {
    await env.PENDING.delete(pendingKey(chatId));
    await sendMessage(env, chatId, "Cancelado. No he añadido nada.");
    return;
  }

  const pending = await getPending(env, chatId);

  if (command === "/add") {
    const rest = rawText.slice(rawText.indexOf(rawText.split(/\s+/)[0]) + rawText.split(/\s+/)[0].length).trim();
    const url = normalizeZaraUrl(rest);
    if (url) {
      await putPending(env, chatId, { step: "size", url });
      await sendMessage(env, chatId, "¿Qué talla quieres vigilar? (M, 38, Única...)");
    } else {
      await putPending(env, chatId, { step: "url" });
      await sendMessage(env, chatId, "Pásame el link de la ficha de Zara.");
    }
    return;
  }

  if (pending?.step === "url") {
    const url = normalizeZaraUrl(rawText);
    if (!url) {
      await sendMessage(
        env,
        chatId,
        "Eso no parece una ficha de producto de Zara. Copia la URL completa de la ficha.",
      );
      return;
    }
    await putPending(env, chatId, { step: "size", url });
    await sendMessage(env, chatId, "¿Qué talla quieres vigilar? (M, 38, Única...)");
    return;
  }

  if (pending?.step === "size" && pending.url) {
    const size = cleanSize(rawText);
    if (!size) {
      await sendMessage(env, chatId, "Talla no válida. Escríbela tal como aparece en Zara.");
      return;
    }

    await env.PENDING.delete(pendingKey(chatId));
    const result = await addProduct(env, pending.url, size);
    if (result === "added") {
      await sendMessage(
        env,
        chatId,
        `Añadido: ${deriveName(pending.url)}, talla ${size}.\n` +
          "Lo comprobaré en el próximo ciclo.",
      );
    } else if (result === "exists") {
      await sendMessage(
        env,
        chatId,
        `Ese producto con talla ${size} ya estaba configurado.`,
      );
    }
    return;
  }

  const directUrl = normalizeZaraUrl(rawText);
  if (directUrl) {
    await putPending(env, chatId, { step: "size", url: directUrl });
    await sendMessage(env, chatId, "¿Qué talla quieres vigilar? (M, 38, Única...)");
    return;
  }

  await sendMessage(
    env,
    chatId,
    "Envíame un link de producto de Zara o usa /add para empezar.",
  );
}

function isAllowedChat(env, chatId) {
  const ids = String(env.ALLOWED_CHAT_IDS || "")
    .split(",")
    .map((value) => value.trim())
    .filter(Boolean);
  return ids.includes(String(chatId));
}

function pendingKey(chatId) {
  return `pending:${chatId}`;
}

async function putPending(env, chatId, value) {
  await env.PENDING.put(pendingKey(chatId), JSON.stringify(value), {
    expirationTtl: PENDING_TTL_SECONDS,
  });
}

async function getPending(env, chatId) {
  const raw = await env.PENDING.get(pendingKey(chatId));
  if (!raw) return null;
  try {
    return JSON.parse(raw);
  } catch {
    await env.PENDING.delete(pendingKey(chatId));
    return null;
  }
}

function normalizeZaraUrl(raw) {
  if (typeof raw !== "string") return null;
  const value = raw.trim();
  if (!value || value.length > MAX_TEXT_LENGTH) return null;

  let parsed;
  try {
    parsed = new URL(value);
  } catch {
    return null;
  }

  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
  const host = parsed.hostname.toLowerCase();
  if (host !== "zara.com" && !host.endsWith(".zara.com")) return null;
  if (!/-p(T?)(\d{6,})\.html$/i.test(parsed.pathname)) return null;

  const params = new URLSearchParams();
  for (const key of ["v1", "v2"]) {
    const item = parsed.searchParams.get(key);
    if (item) params.set(key, item);
  }
  parsed.search = params.toString();
  parsed.hash = "";
  return parsed.toString();
}

function cleanSize(raw) {
  let value = String(raw || "").trim().replace(/\s+/g, " ");
  value = value.replace(/^talla\s+/i, "").trim();
  if (!value || value.length > 20) return null;
  if (/https?:/i.test(value) || /[\r\n]/.test(value)) return null;
  return value;
}

function deriveName(url) {
  try {
    const segment = new URL(url).pathname.split("/").filter(Boolean).pop() || "";
    const name = segment
      .replace(/-p(T?)\d{6,}\.html$/i, "")
      .replace(/-/g, " ")
      .trim();
    if (!name) return "Producto Zara";
    return name.charAt(0).toUpperCase() + name.slice(1);
  } catch {
    return "Producto Zara";
  }
}

function githubHeaders(env) {
  return {
    Authorization: `Bearer ${env.GITHUB_TOKEN || ""}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "zara-restock-worker",
  };
}

function repoConfig(env) {
  return {
    repo: env.GITHUB_REPO || "oinatzgarcia/restock-telegram",
    branch: env.GITHUB_BRANCH || "main",
    workflow: env.GITHUB_WORKFLOW_FILE || "check.yml",
  };
}

async function github(env, path, options = {}) {
  return fetch(`https://api.github.com${path}`, {
    ...options,
    headers: {
      ...githubHeaders(env),
      ...(options.headers || {}),
    },
  });
}

async function getConfig(env) {
  const { repo, branch } = repoConfig(env);
  const response = await github(
    env,
    `/repos/${repo}/contents/config.json?ref=${encodeURIComponent(branch)}`,
  );
  if (!response.ok) {
    throw new Error(`github_get_config_${response.status}`);
  }
  const payload = await response.json();
  const text = decodeBase64(payload.content);
  return { data: JSON.parse(text), sha: payload.sha };
}

async function putConfig(env, data, sha, message) {
  const { repo, branch } = repoConfig(env);
  const content = encodeBase64(JSON.stringify(data, null, 2) + "\n");
  const response = await github(env, `/repos/${repo}/contents/config.json`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      message,
      content,
      sha,
      branch,
    }),
  });
  if (response.status === 409) {
    throw new Error("conflict");
  }
  if (!response.ok) {
    throw new Error(`github_put_config_${response.status}`);
  }
}

async function dispatchWorkflow(env) {
  const { repo, branch, workflow } = repoConfig(env);
  const response = await github(
    env,
    `/repos/${repo}/actions/workflows/${encodeURIComponent(workflow)}/dispatches`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ref: branch }),
    },
  );
  if (!response.ok && response.status !== 204) {
    console.error("workflow_dispatch_failed", response.status);
  }
}

async function addProduct(env, url, size) {
  for (let attempt = 0; attempt < 2; attempt += 1) {
    const { data, sha } = await getConfig(env);
    const products = Array.isArray(data.products) ? data.products : [];
    const exists = products.some((product) => {
      if (!product || typeof product !== "object") return false;
      if (product.url !== url) return false;
      const sizes = Array.isArray(product.sizes)
        ? product.sizes
        : [product.size];
      return sizes.some(
        (item) =>
          item != null &&
          String(item).trim().toLowerCase() === size.toLowerCase(),
      );
    });
    if (exists) return "exists";

    products.push({
      name: deriveName(url),
      url,
      size,
      enabled: true,
    });
    data.products = products;

    try {
      await putConfig(
        env,
        data,
        sha,
        `feat: add ${deriveName(url)} size ${size} from Telegram`,
      );
      await dispatchWorkflow(env);
      return "added";
    } catch (error) {
      if (error && error.message === "conflict" && attempt === 0) {
        continue;
      }
      throw error;
    }
  }
  throw new Error("config_conflict");
}

async function sendMessage(env, chatId, message) {
  if (!env.TELEGRAM_BOT_TOKEN) {
    console.error("telegram_token_missing");
    return;
  }
  const response = await fetch(
    `https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        chat_id: chatId,
        text: message,
        disable_web_page_preview: true,
      }),
    },
  );
  if (!response.ok) {
    console.error("telegram_send_failed", response.status);
  }
}

function decodeBase64(value) {
  const binary = atob(String(value || "").replace(/\n/g, ""));
  const bytes = Uint8Array.from(binary, (char) => char.charCodeAt(0));
  return new TextDecoder().decode(bytes);
}

function encodeBase64(value) {
  const bytes = new TextEncoder().encode(value);
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary);
}

function textResponse(body, status = 200) {
  return new Response(body, {
    status,
    headers: { "Content-Type": "text/plain; charset=utf-8" },
  });
}
