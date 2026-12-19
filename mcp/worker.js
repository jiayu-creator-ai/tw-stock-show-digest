/**
 * tw-stock-show-digest MCP 伺服器（A-stage，Cloudflare Worker）。
 *
 * 狀態：程式碼已備妥，尚未部署（見 mcp/README.md 部署步驟）。
 *
 * 讀取 GitHub 公開儲存庫的結構化股票表（data/latest.json、data/index.json、
 * data/<日期>/digest.json），以 MCP（Streamable HTTP，2026-07 修訂版：無狀態、
 * 單一 POST 端點）提供給 Claude／ChatGPT／Cursor 等 AI 應用原生查詢。
 * 資料本身就是公開的，Worker 不需任何金鑰、不存任何機密。
 *
 * Tools：
 *   list_digests — 列出可用摘要（日期、影片、檔數）
 *   get_digest   — 取某日（預設最新）結構化股票表
 *   query_stock  — 依代號查最近幾日的該檔紀錄
 * Resources：
 *   digest://latest — 最新摘要
 *   digest://<日期> — 指定日期摘要
 */

const REPO_RAW = "https://raw.githubusercontent.com/jiayu-creator-ai/tw-stock-show-digest/main/data";
const PROTOCOL_VERSION = "2026-03-26";
const SERVER_INFO = { name: "tw-stock-show-digest", version: "1.0.0" };

async function fetchJson(path) {
  const r = await fetch(`${REPO_RAW}/${path}`, { headers: { Accept: "application/json" } });
  if (!r.ok) throw new Error(`讀取 ${path} 失敗：HTTP ${r.status}`);
  return r.json();
}

const TOOLS = [
  {
    name: "list_digests",
    description: "列出可用的每日結構化股票表摘要（日期、影片 ID、檔數）。",
    inputSchema: { type: "object", properties: {}, additionalProperties: false },
  },
  {
    name: "get_digest",
    description: "取得某日（預設最新）的結構化股票表：代號、名稱、參考價、停損、停利、波段狀態、研究優先級。價格為節目播出時畫面表格價位，非即時行情；本資料不構成投資建議。",
    inputSchema: {
      type: "object",
      properties: { date: { type: "string", description: "節目日期 YYYY-MM-DD，空白為最新" } },
      additionalProperties: false,
    },
  },
  {
    name: "query_stock",
    description: "依台股代號查詢最近幾日的該檔紀錄（參考價、停損、停利、觀點、首次提及）。",
    inputSchema: {
      type: "object",
      properties: {
        code: { type: "string", description: "台股代號，例如 2330" },
        days: { type: "integer", description: "往回查幾日，預設 5，最多 10", default: 5 },
      },
      required: ["code"],
      additionalProperties: false,
    },
  },
];

async function callTool(name, args) {
  if (name === "list_digests") {
    const index = await fetchJson("index.json");
    return { digests: index.digests || [] };
  }
  if (name === "get_digest") {
    const date = (args && args.date) || (await fetchJson("latest.json")).date;
    const digest = await fetchJson(`${date}/digest.json`);
    return digest;
  }
  if (name === "query_stock") {
    const code = String((args && args.code) || "").trim();
    if (!/^\d{4}[A-Za-z]?$/.test(code)) {
      throw new Error(`代號格式不正確：${code}（應為 4 碼，或 5 碼＋字母）`);
    }
    const days = Math.min(Math.max(parseInt((args && args.days) || 5, 10) || 5, 1), 10);
    const index = await fetchJson("index.json");
    const hits = [];
    for (const d of (index.digests || []).slice(0, days)) {
      try {
        const digest = await fetchJson(`${d.date}/digest.json`);
        const s = (digest.stocks || []).find((x) => x.code === code);
        if (s) hits.push({ date: d.date, video_id: d.video_id, ...s });
      } catch (e) {
        // 單日讀取失敗不中斷整體查詢，略過該日。
        continue;
      }
    }
    return { code, days_checked: days, hits };
  }
  throw new Error(`未知工具：${name}`);
}

function rpcResult(id, result) {
  return { jsonrpc: "2.0", id, result };
}

function rpcError(id, code, message) {
  return { jsonrpc: "2.0", id, error: { code, message } };
}

async function handleRpc(body) {
  if (!body || typeof body !== "object" || body.jsonrpc !== "2.0") {
    return rpcError(body && body.id !== undefined ? body.id : null, -32600, "無效的 JSON-RPC 請求");
  }
  const id = body.id !== undefined ? body.id : null;
  const method = body.method;
  const params = body.params || {};

  // 通知（無 id）不回應。
  if (method && method.startsWith("notifications/")) return null;

  try {
    if (method === "initialize") {
      return rpcResult(id, {
        protocolVersion: PROTOCOL_VERSION,
        capabilities: { tools: {}, resources: {} },
        serverInfo: SERVER_INFO,
      });
    }
    if (method === "ping") return rpcResult(id, {});
    if (method === "tools/list") return rpcResult(id, { tools: TOOLS });
    if (method === "tools/call") {
      const out = await callTool(params.name, params.arguments || {});
      return rpcResult(id, {
        content: [{ type: "text", text: JSON.stringify(out, null, 2) }],
      });
    }
    if (method === "resources/list") {
      const index = await fetchJson("index.json");
      const resources = [{ uri: "digest://latest", name: "最新摘要", mimeType: "application/json" }];
      for (const d of (index.digests || []).slice(0, 30)) {
        resources.push({ uri: `digest://${d.date}`, name: `${d.date} 摘要`, mimeType: "application/json" });
      }
      return rpcResult(id, { resources });
    }
    if (method === "resources/read") {
      const uri = String(params.uri || "");
      const m = uri.match(/^digest:\/\/(latest|(\d{4}-\d{2}-\d{2}))$/);
      if (!m) return rpcError(id, -32602, `不支援的 resource URI：${uri}`);
      const date = m[1] === "latest" ? (await fetchJson("latest.json")).date : m[1];
      const digest = await fetchJson(`${date}/digest.json`);
      return rpcResult(id, {
        contents: [{ uri, mimeType: "application/json", text: JSON.stringify(digest) }],
      });
    }
    return rpcError(id, -32601, `不支援的方法：${method}`);
  } catch (e) {
    return rpcError(id, -32603, `伺服器錯誤：${e.message}`);
  }
}

export default {
  async fetch(request) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/") {
      return new Response(
        "tw-stock-show-digest MCP 伺服器（Streamable HTTP，POST /mcp）。" +
          "資料來源：GitHub 公開儲存庫 tw-stock-show-digest 的 data/ 目錄；" +
          "本資料為節目內容整理，不構成投資建議。",
        { headers: { "Content-Type": "text/plain; charset=utf-8" } },
      );
    }
    if (request.method !== "POST" || url.pathname !== "/mcp") {
      return new Response("Not Found", { status: 404 });
    }
    let body;
    try {
      body = await request.json();
    } catch (e) {
      return Response.json(rpcError(null, -32700, "請求不是有效 JSON"), { status: 400 });
    }
    // 支援單一請求與批次請求。
    const isBatch = Array.isArray(body);
    const results = [];
    for (const item of isBatch ? body : [body]) {
      const r = await handleRpc(item);
      if (r !== null) results.push(r);
    }
    if (results.length === 0) return new Response(null, { status: 202 });
    return Response.json(isBatch ? results : results[0], {
      headers: { "Content-Type": "application/json" },
    });
  },
};
