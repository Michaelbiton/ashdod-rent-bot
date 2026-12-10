// A small MCP server (Streamable HTTP, JSON responses) so a claude.ai dashboard can read the listings
// and ask for a fresh scan through the viewer's connector. Served at /mcp/<MCP_PATH_SECRET>.

const REFRESH_EVERY_MIN = 20; // a dashboard opened twice in a row starts one scan, not two
const MAX_PHOTO_IDS = 6;
const MAX_PHOTO_BYTES = 120_000; // skip anything bigger: the dashboard gets photos inside the connector's answer
const UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36";

const TOOLS = [
  {
    name: "apartments",
    description: "Recent Ashdod rental listings (one row per apartment, duplicates across sites merged), newest first.",
    inputSchema: {
      type: "object",
      properties: {
        days: { type: "integer", minimum: 1, maximum: 60, description: "How far back, default 21" },
        photo_ids: { type: "array", items: { type: "integer" }, maxItems: MAX_PHOTO_IDS,
                     description: "Instead of the list: small photos for these apartment ids" },
        per: { type: "integer", minimum: 1, maximum: 2 },
      },
      additionalProperties: false,
    },
    annotations: { readOnlyHint: true },
  },
  {
    name: "photos",
    description: "Small photos (as data: URIs) for up to 6 apartments, by the id the apartments tool returns.",
    inputSchema: {
      type: "object",
      properties: {
        ids: { type: "array", items: { type: "integer" }, maxItems: MAX_PHOTO_IDS },
        per: { type: "integer", minimum: 1, maximum: 2, description: "Photos per apartment, default 2" },
      },
      required: ["ids"],
      additionalProperties: false,
    },
    annotations: { readOnlyHint: true },
  },
  {
    name: "refresh_scan",
    description: `Start a new scan of all sites now (at most once every ${REFRESH_EVERY_MIN} minutes). New listings appear a few minutes later.`,
    inputSchema: { type: "object", properties: {}, additionalProperties: false },
  },
];

const FIELDS = [
  "id", "group_id", "source", "url", "title", "neighborhood", "street", "house_number", "rooms", "floor", "sqm",
  "price", "has_mamad", "has_balcony", "has_parking", "has_elevator", "is_broker", "entry_date",
  "published_at", "bumped_at", "first_seen", "description", "images",
].join(",");

async function sbGet(env, path) {
  const r = await fetch(`${env.SUPABASE_URL}/rest/v1/${path}`, {
    headers: { apikey: env.SUPABASE_SERVICE_KEY, Authorization: `Bearer ${env.SUPABASE_SERVICE_KEY}` },
  });
  if (!r.ok) throw new Error(`supabase ${r.status}`);
  return r.json();
}

async function sbUpsertKv(env, key, value) {
  await fetch(`${env.SUPABASE_URL}/rest/v1/kv`, {
    method: "POST",
    headers: {
      apikey: env.SUPABASE_SERVICE_KEY,
      Authorization: `Bearer ${env.SUPABASE_SERVICE_KEY}`,
      "Content-Type": "application/json",
      Prefer: "resolution=merge-duplicates,return=minimal",
    },
    body: JSON.stringify({ key, value }),
  });
}

async function apartments(env, { days = 21 } = {}) {
  const d = Math.min(Math.max(Number(days) || 21, 1), 60);
  const since = new Date(Date.now() - d * 864e5).toISOString();
  const rows = await sbGet(env,
    `listings?select=${FIELDS}&first_seen=gte.${since}&price=not.is.null&neighborhood=not.is.null` +
    `&order=first_seen.desc&limit=1500`);
  // One row per apartment: keep the first (newest) listing of each duplicate group, remember the other sites.
  const byGroup = new Map();
  for (const r of rows) {
    const g = r.group_id || r.id;
    const seen = byGroup.get(g);
    if (seen) {
      if (!seen.also.some((a) => a.url === r.url)) seen.also.push({ source: r.source, url: r.url });
      continue;
    }
    // The dashboard can't show remote images, so send only how many photos the ad has.
    // Kept small: the dashboard gets this through the connector, and big answers stall it.
    const { images, title, ...rest } = r;
    const photoCount = (images || []).filter((u) => typeof u === "string" && u.startsWith("http")).length;
    const text = (r.description || title || "").replace(/\s+/g, " ").trim().slice(0, 160);
    byGroup.set(g, { ...rest, photo_count: photoCount, description: text, also: [] });
  }
  const lastScan = (await sbGet(env, "kv?key=eq.last_scan_finished&select=value"))[0]?.value || null;
  return { apartments: [...byGroup.values()], last_scan_finished: lastScan, days: d };
}

// The small version each site offers: a few KB instead of the full photo.
function thumbUrl(url) {
  if (url.includes("img.yad2.co.il") && !url.includes("?")) return `${url}?l=7&c=3&w=400&h=300`;
  if (url.includes("uploads.homeless.co.il") && !url.includes("/300/")) return url.replace(/(\/rent\/\d{6})\//, "$1/300/");
  return url;
}

function toBase64(buf) {
  const bytes = new Uint8Array(buf);
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(bin);
}

async function fetchThumb(url) {
  try {
    const r = await fetch(thumbUrl(url), { headers: { "User-Agent": UA }, cf: { cacheTtl: 86400 } });
    const type = (r.headers.get("content-type") || "").split(";")[0];
    if (!r.ok || !type.startsWith("image/")) return null;
    const buf = await r.arrayBuffer();
    if (buf.byteLength > MAX_PHOTO_BYTES) return null;
    return `data:${type};base64,${toBase64(buf)}`;
  } catch {
    return null;
  }
}

async function photos(env, { ids = [], per = 2 } = {}) {
  const wanted = [...new Set(ids.map(Number).filter(Number.isInteger))].slice(0, MAX_PHOTO_IDS);
  if (!wanted.length) return { photos: {} };
  const rows = await sbGet(env, `listings?select=id,images&id=in.(${wanted.join(",")})`);
  const n = Math.min(Math.max(Number(per) || 2, 1), 2);
  const out = {};
  await Promise.all(rows.map(async (r) => {
    const urls = (r.images || []).filter((u) => typeof u === "string" && u.startsWith("http")).slice(0, n + 1);
    const got = [];
    for (const u of urls) {  // one spare in case a photo is gone or too big
      if (got.length >= n) break;
      const d = await fetchThumb(u);
      if (d) got.push(d);
    }
    out[r.id] = got;
  }));
  return { photos: out };
}

async function refreshScan(env, triggerScrape) {
  const last = (await sbGet(env, "kv?key=eq.dashboard_refresh&select=value"))[0]?.value;
  const minutes = last ? (Date.now() - Date.parse(last)) / 6e4 : Infinity;
  if (minutes < REFRESH_EVERY_MIN) {
    return { started: false, reason: "recent", last_started: last, retry_in_minutes: Math.ceil(REFRESH_EVERY_MIN - minutes) };
  }
  const status = await triggerScrape(env);
  if (status !== 204) return { started: false, reason: `github ${status}` };
  const now = new Date().toISOString();
  await sbUpsertKv(env, "dashboard_refresh", now);
  return { started: true, last_started: now };
}

const result = (id, value) => ({ jsonrpc: "2.0", id, result: value });
const error = (id, code, message) => ({ jsonrpc: "2.0", id, error: { code, message } });

async function handle(msg, env, triggerScrape) {
  const { id, method, params = {} } = msg;
  if (id === undefined) return null; // notification (e.g. notifications/initialized): no response
  switch (method) {
    case "initialize":
      return result(id, {
        protocolVersion: params.protocolVersion || "2025-06-18",
        capabilities: { tools: {} },
        serverInfo: { name: "ashdod-rentals", version: "1.0.0" },
      });
    case "ping":
      return result(id, {});
    case "tools/list":
      return result(id, { tools: TOOLS });
    case "tools/call": {
      try {
        // apartments with photo_ids returns photos: claude.ai keeps a connector's original tool list,
        // so a dashboard may be able to call only the tools that existed when the connector was added.
        const args = params.arguments || {};
        const data = params.name === "apartments" && Array.isArray(args.photo_ids) ? await photos(env, { ids: args.photo_ids, per: args.per })
          : params.name === "apartments" ? await apartments(env, args)
          : params.name === "photos" ? await photos(env, params.arguments)
          : params.name === "refresh_scan" ? await refreshScan(env, triggerScrape)
          : null;
        if (!data) return error(id, -32602, `unknown tool ${params.name}`);
        return result(id, { content: [{ type: "text", text: JSON.stringify(data) }], structuredContent: data });
      } catch (e) {
        return result(id, { isError: true, content: [{ type: "text", text: String(e.message || e) }] });
      }
    }
    default:
      return error(id, -32601, `method not found: ${method}`);
  }
}

export async function handleMcp(request, env, triggerScrape) {
  if (request.method === "GET" || request.method === "DELETE") return new Response(null, { status: 405 });
  if (request.method !== "POST") return new Response(null, { status: 405 });
  let body;
  try {
    body = await request.json();
  } catch {
    return Response.json(error(null, -32700, "parse error"), { status: 400 });
  }
  const replies = (await Promise.all((Array.isArray(body) ? body : [body]).map((m) => handle(m, env, triggerScrape))))
    .filter(Boolean);
  if (!replies.length) return new Response(null, { status: 202 });
  return Response.json(Array.isArray(body) ? replies : replies[0]);
}
