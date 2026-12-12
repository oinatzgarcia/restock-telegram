/**
 * Cloudflare Worker that receives Telegram updates and adds, lists and removes
 * Zara, ASOS and Bershka products in `config.json` of the restock repo.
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

  if (command === "/start") {
    await putPending(env, chatId, { step: "url" });
    await sendMessage(env, chatId, helpText(true));
    return;
  }

  if (command === "/help") {
    await sendMessage(env, chatId, helpText(false));
    return;
  }

  if (command === "/cancel") {
    await env.PENDING.delete(pendingKey(chatId));
    await sendMessage(env, chatId, "Cancelado. No he cambiado nada.");
    return;
  }

  if (["/list", "/products", "/lista"].includes(command)) {
    const { data } = await getConfig(env);
    const products = Array.isArray(data.products) ? data.products : [];
    await sendMessage(env, chatId, formatProductList(products));
    return;
  }

  if (["/delete", "/remove", "/borrar"].includes(command)) {
    const index = parseProductIndex(commandArguments(rawText));
    if (index == null) {
      const { data } = await getConfig(env);
      const products = Array.isArray(data.products) ? data.products : [];
      await sendMessage(
        env,
        chatId,
        "Indica el número del producto que quieres borrar.\n\n" +
          formatProductList(products),
      );
      return;
    }

    const result = await deleteProduct(env, index);
    if (result.status === "missing") {
      const { data } = await getConfig(env);
      const products = Array.isArray(data.products) ? data.products : [];
      await sendMessage(
        env,
        chatId,
        `No existe el producto número ${index}.\n\n` +
          formatProductList(products),
      );
      return;
    }

    await env.PENDING.delete(pendingKey(chatId));
    const remaining =
      result.remaining === 0
        ? "No queda ningún producto."
        : result.remaining === 1
          ? "Queda 1 producto."
          : `Quedan ${result.remaining} productos.`;
    await sendMessage(
      env,
      chatId,
      `Borrado: ${formatProductLine(result.product, index)}.\n${remaining}\n` +
        "Usa /list para ver los que quedan.",
    );
    return;
  }

  const pending = await getPending(env, chatId);

  if (command === "/add") {
    const url = normalizeProductUrl(commandArguments(rawText));
    if (url) {
      await putPending(env, chatId, { step: "size", url });
      await sendMessage(env, chatId, "¿Qué talla quieres vigilar? (por ejemplo M, EU 38, One Size...)");
    } else {
      await putPending(env, chatId, { step: "url" });
      await sendMessage(env, chatId, "Pásame el link de la ficha de Zara, ASOS o Bershka.");
    }
    return;
  }

  if (pending?.step === "url") {
    const url = normalizeProductUrl(rawText);
    if (!url) {
      await sendMessage(
        env,
        chatId,
        "Eso no parece una ficha de producto de Zara, ASOS o Bershka. Copia la URL completa de la ficha.",
      );
      return;
    }
    await putPending(env, chatId, { step: "size", url });
    await sendMessage(env, chatId, "¿Qué talla quieres vigilar? (por ejemplo M, EU 38, One Size...)");
    return;
  }

  if (pending?.step === "size" && pending.url) {
    const size = cleanSize(rawText);
    if (!size) {
      await sendMessage(env, chatId, "Talla no válida. Escríbela tal como aparece en la ficha.");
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

  const directUrl = normalizeProductUrl(rawText);
  if (directUrl) {
    await putPending(env, chatId, { step: "size", url: directUrl });
    await sendMessage(env, chatId, "¿Qué talla quieres vigilar? (por ejemplo M, EU 38, One Size...)");
    return;
  }

  await sendMessage(
    env,
    chatId,
    "Envíame un link de producto de Zara, ASOS o Bershka o usa /add para empezar.",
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

function isZaraHost(host) {
  return host === "zara.com" || host.endsWith(".zara.com");
}

function isAsosHost(host) {
  return host === "asos.com" || host.endsWith(".asos.com");
}

function isBershkaHost(host) {
  return host === "bershka.com" || host.endsWith(".bershka.com");
}

function isBershkaProductPath(pathname) {
  return /-(?:c\d+p|l)\d+(?:\.html)?$/i.test(String(pathname || ""));
}

function bershkaProductCode(pathname) {
  const match = String(pathname || "").match(/-((?:c\d+p|l)\d+)(?:\.html)?$/i);
  return match ? match[1].toLowerCase() : "";
}

function normalizeProductUrl(raw) {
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

  if (isZaraHost(host)) {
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

  if (isAsosHost(host)) {
    const match = parsed.pathname.match(/\/prd\/(\d+)\/?$/i);
    if (!match) return null;
    parsed.pathname = `${parsed.pathname.slice(0, match.index)}/prd/${match[1]}`;
    parsed.search = "";
    parsed.hash = "";
    return parsed.toString();
  }

  if (isBershkaHost(host)) {
    if (!isBershkaProductPath(parsed.pathname)) return null;

    const colorId = parsed.searchParams.get("colorId");
    parsed.search = "";
    if (colorId && /^\d+$/.test(colorId)) {
      parsed.searchParams.set("colorId", colorId);
    }
    parsed.hash = "";
    return parsed.toString();
  }

  return null;
}

function cleanSize(raw) {
  let value = String(raw || "").trim().replace(/\s+/g, " ");
  value = value.replace(/^talla\s+/i, "").trim();
  if (!value || value.length > 20) return null;
  if (/https?:/i.test(value) || /[\r\n]/.test(value)) return null;
  return value;
}

function commandArguments(rawText) {
  const parts = String(rawText || "").trim().split(/\s+/);
  return parts.slice(1).join(" ").trim();
}

function helpText(includeUrlPrompt) {
  const lines = [
    "Comandos:",
    "/add o envía un link de la ficha de Zara, ASOS o Bershka — añadir un producto",
    "/list — ver los productos configurados",
    "/delete <número> — borrar un producto",
    "/cancel — cancelar",
  ];
  if (includeUrlPrompt) {
    lines.push(
      "",
      "Pásame el link de la ficha de Zara, ASOS o Bershka y luego te pregunto la talla.",
    );
  }
  return lines.join("\n");
}

function productSizes(product) {
  if (!product || typeof product !== "object") return [];
  let raw = [];
  if (Array.isArray(product.sizes)) {
    raw = product.sizes;
  } else if (product.size != null) {
    raw = [product.size];
  }
  return raw
    .filter((item) => item != null)
    .map((item) => String(item).trim())
    .filter(Boolean);
}

function productCode(url) {
  const value = String(url || "");
  let parsed = null;
  try {
    parsed = new URL(value);
  } catch {
    // Keep the legacy Zara regex fallback below.
  }

  if (parsed && isAsosHost(parsed.hostname.toLowerCase())) {
    const match = parsed.pathname.match(/\/prd\/(\d+)\/?$/i);
    return match ? `ASOS ${match[1]}` : "";
  }

  if (parsed && isBershkaHost(parsed.hostname.toLowerCase())) {
    return bershkaProductCode(parsed.pathname);
  }

  const match = value.match(/-p(T?\d{6,})\.html/i);
  return match ? `p${match[1]}` : "";
}

function cleanDisplayText(value) {
  return String(value == null ? "" : value)
    .replace(/\s+/g, " ")
    .trim();
}

function formatProductList(products) {
  if (!Array.isArray(products) || products.length === 0) {
    return (
      "No hay productos configurados.\n\n" +
      "Usa /add o envía un link de Zara, ASOS o Bershka para añadir uno."
    );
  }

  const heading =
    products.length === 1
      ? "Producto configurado:"
      : `Productos configurados (${products.length}):`;
  const lines = products.map((product, index) =>
    formatProductLine(product, index + 1),
  );
  return `${heading}\n\n${lines.join("\n")}\n\nPara borrar uno: /delete <número>`;
}

function formatProductLine(product, index) {
  const name = cleanDisplayText(product?.name) || deriveName(product?.url);
  const sizes = productSizes(product);
  const sizeText = sizes.length ? sizes.join(", ") : "sin talla";
  const color = cleanDisplayText(product?.color);
  const colorText = color ? ` — color ${color}` : "";
  const paused = product?.enabled === false ? " (pausado)" : "";
  const code = productCode(product?.url);
  const codeText = code ? ` — ${code}` : "";
  return `${index}. ${name} — talla ${sizeText}${colorText}${paused}${codeText}`;
}

function parseProductIndex(raw) {
  const value = String(raw || "").trim();
  if (!/^\d+$/.test(value)) return null;
  const index = Number(value);
  if (!Number.isSafeInteger(index) || index < 1) return null;
  return index;
}

function deriveName(url) {
  try {
    const parsed = new URL(url);
    const segments = parsed.pathname.split("/").filter(Boolean);

    if (isAsosHost(parsed.hostname.toLowerCase())) {
      const prdIndex = segments.findIndex(
        (segment) => segment.toLowerCase() === "prd",
      );
      const productId =
        prdIndex >= 0 ? segments[prdIndex + 1] || "" : "";
      const slug = prdIndex > 0 ? segments[prdIndex - 1] : "";
      const isStoreCode = /^(?:[a-z]{2}|com|row|roe|ww)$/i.test(slug);
      const name = slug.replace(/-/g, " ").replace(/\s+/g, " ").trim();
      if (!name || isStoreCode || slug.toLowerCase() === "prd") {
        return productId ? `ASOS ${productId}` : "Producto ASOS";
      }
      return name.charAt(0).toUpperCase() + name.slice(1);
    }

    if (isBershkaHost(parsed.hostname.toLowerCase())) {
      const segment = segments.pop() || "";
      const slug = segment
        .replace(/-(?:c\d+p|l)\d+(?:\.html)?$/i, "")
        .replace(/-/g, " ")
        .replace(/\s+/g, " ")
        .trim();
      if (!slug) return "Producto Bershka";
      return slug.charAt(0).toUpperCase() + slug.slice(1);
    }

    const segment = segments.pop() || "";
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
      return productSizes(product).some(
        (item) => item.toLowerCase() === size.toLowerCase(),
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
    } catch (error) {
      if (error && error.message === "conflict" && attempt === 0) {
        continue;
      }
      throw error;
    }

    await dispatchWorkflow(env).catch((error) => {
      console.error("workflow_dispatch_error", error && error.message);
    });
    return "added";
  }
  throw new Error("config_conflict");
}

async function deleteProduct(env, index) {
  for (let attempt = 0; attempt < 2; attempt += 1) {
    const { data, sha } = await getConfig(env);
    const products = Array.isArray(data.products) ? data.products : [];
    if (index < 1 || index > products.length) {
      return { status: "missing" };
    }

    const [product] = products.splice(index - 1, 1);
    data.products = products;
    try {
      await putConfig(
        env,
        data,
        sha,
        `chore: remove ${
          cleanDisplayText(product?.name) || deriveName(product?.url)
        } from Telegram`,
      );
    } catch (error) {
      if (error && error.message === "conflict" && attempt === 0) {
        continue;
      }
      throw error;
    }

    await dispatchWorkflow(env).catch((error) => {
      console.error("workflow_dispatch_error", error && error.message);
    });
    return { status: "deleted", product, remaining: products.length };
  }
  throw new Error("config_conflict");
}

async function sendMessage(env, chatId, message) {
  if (!env.TELEGRAM_BOT_TOKEN) {
    console.error("telegram_token_missing");
    return;
  }

  for (const chunk of splitMessage(message)) {
    const response = await fetch(
      `https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          chat_id: chatId,
          text: chunk,
          disable_web_page_preview: true,
        }),
      },
    );
    if (!response.ok) {
      console.error("telegram_send_failed", response.status);
      return;
    }
  }
}

function splitMessage(text, limit = 4000) {
  const value = String(text == null ? "" : text);
  if (value.length <= limit) return [value];

  const chunks = [];
  let remaining = value;
  while (remaining.length > limit) {
    let cut = remaining.lastIndexOf("\n", limit);
    if (cut < Math.floor(limit / 2)) {
      cut = limit;
    }
    chunks.push(remaining.slice(0, cut).trimEnd());
    remaining = remaining.slice(cut).trimStart();
  }
  if (remaining) chunks.push(remaining);
  return chunks;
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
