import { Bot, InputFile } from "grammy";
import { MongoClient } from "mongodb";
import { mkdtemp, rm, stat, open, readFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, join } from "node:path";
import { rename } from "node:fs/promises";
import { spawn } from "node:child_process";
import ffmpegPath from "ffmpeg-static";
import Hanime from "./providers/hanime";
import { HentaiHaven } from "./providers/hentai-haven";
import { WatchHentai } from "./providers/watchhentai";
import { createAnimeChannel, sendLargeVideoWithUserSession } from "./mtproto-uploader";
import { createEpisodeCard } from "./episode-card";

console.log("[worker] boot", { node: process.version, platform: process.platform });
process.on("uncaughtException", error => {
  const detail = error as NodeJS.ErrnoException;
  console.error("[worker] uncaught exception detail", {
    name: detail?.name || "Error",
    message: detail?.message || String(error),
    code: detail?.code || null,
    stack: detail?.stack || null,
  });
  process.exit(1);
});
process.on("unhandledRejection", reason => {
  const detail = reason instanceof Error ? reason : new Error(String(reason));
  console.error("[worker] unhandled rejection detail", {
    name: detail.name,
    message: detail.message,
    stack: detail.stack || null,
  });
  process.exit(1);
});

const token = process.env.TELEGRAM_BOT_TOKEN;
const mongoUrl = process.env.MONGODB_URL;
const admins = new Set((process.env.TELEGRAM_ADMIN_IDS || "").split(",").map(x => x.trim()).filter(Boolean));
const telegramApiRoot = (process.env.TELEGRAM_API_ROOT || "https://api.telegram.org").replace(/\/+$/, "");
const usesLocalBotApi = !telegramApiRoot.includes("api.telegram.org");
const maxBytes = Number(process.env.TELEGRAM_MAX_VIDEO_BYTES || 1900 * 1024 * 1024);
const cloudBotApiLimitBytes = Number(process.env.TELEGRAM_CLOUD_UPLOAD_LIMIT_BYTES || 48 * 1024 * 1024);
const largeEpisodeThresholdBytes = 500 * 1024 * 1024;
const largeEpisodeTargetBytes = 425 * 1024 * 1024;
const bot = token ? new Bot(token, { client: { apiRoot: telegramApiRoot } }) : undefined;
console.log("[worker] Telegram Bot API endpoint", { apiRoot: telegramApiRoot, localBotApi: usesLocalBotApi, maxUploadBytes: maxBytes });
if (!token) { console.error("[worker] startup blocked: missing TELEGRAM_BOT_TOKEN"); process.exit(1); }
if (!mongoUrl) { console.error("[worker] startup blocked: missing MONGODB_URL"); process.exit(1); }
if (!admins.size) { console.warn("[worker] TELEGRAM_ADMIN_IDS is empty; bot will start, but admin-only commands are disabled until an admin ID is configured."); }
if (!ffmpegPath) { console.warn("[worker] FFmpeg binary unavailable; direct MP4 uploads remain enabled, HLS/non-MP4 conversion will be unavailable."); }

const client = new MongoClient(mongoUrl, { serverSelectionTimeoutMS: 15000, connectTimeoutMS: 10000, maxPoolSize: 5, minPoolSize: 0 });
const db = client.db();
const mappings = db.collection<{ slug: string; channelId: string }>("telegram_channel_mappings");
const jobs = db.collection("telegram_upload_jobs");
const logs = db.collection("telegram_upload_logs");
const settings = db.collection("telegram_bot_settings");
const hanime = new Hanime();
const haven = new HentaiHaven("https://hentaihaven.xxx");
const watchHentai = new WatchHentai(process.env.WATCHHENTAI_API_BASE || "https://watchhentai-api.vercel.app/api");
const mainChannel = process.env.MAIN_CHANNEL || "";

const sleep = (ms: number) => new Promise(resolve => setTimeout(resolve, ms));
function formatBytes(value: number): string {
  if (!Number.isFinite(value) || value <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let amount = value, unit = 0;
  while (amount >= 1024 && unit < units.length - 1) { amount /= 1024; unit++; }
  return amount.toFixed(unit >= 2 ? 2 : 1) + " " + units[unit];
}
function formatElapsed(seconds: number): string {
  const safe = Math.max(0, Math.floor(seconds));
  const hours = Math.floor(safe / 3600), minutes = Math.floor((safe % 3600) / 60), secs = safe % 60;
  return hours ? hours + "h, " + minutes + "m, " + secs + "s" : minutes ? minutes + "m, " + secs + "s" : secs + "s";
}
const log = async (slug: string, event: string, details: Record<string, unknown> = {}) => {
  const entry = { slug, event, details, at: new Date() };
  console.log(JSON.stringify(entry));
  await logs.insertOne(entry);
  try {
    const configured = await settings.findOne({ key: "log_channel" });
    const logChannel = String(configured?.value || process.env.LOG_CHANNEL_ID || process.env.LOG_CHANNEL || "").trim();
    if (logChannel && bot) {
      const detailText = Object.entries(details).map(([k,v]) => k + ": " + String(v)).join("\n").slice(0, 1800);
      const message = "<b>Uploader status</b>\n<b>Episode:</b> " + escapeHtml(slug) +
        "\n<b>Event:</b> " + escapeHtml(event.replace(/_/g, " ")) +
        (detailText ? "\n<pre>" + escapeHtml(detailText) + "</pre>" : "") +
        "\n<code>" + new Date().toISOString() + "</code>";
      await bot.api.sendMessage(logChannel, message, { parse_mode: "HTML", link_preview_options: { is_disabled: true } });
    }
  } catch (error) {
    console.warn("[worker] log-channel notification failed (database log retained):", String(error));
  }
};
const isAdmin = (ctx: any) => admins.has(String(ctx.from?.id ?? ""));
async function retry<T>(label: string, task: () => Promise<T>): Promise<T> {
  let last: unknown;
  for (let attempt = 1; attempt <= 3; attempt++) {
    try { return await task(); }
    catch (error) {
      const detail = error as any;
      const message = error instanceof Error ? error.message : String(error);
      if (Number(detail?.error_code || detail?.errorCode) === 413 || /413|Request Entity Too Large/i.test(message)) {
        throw new Error("Telegram Bot API rejected the video with HTTP 413 (file too large). This is a permanent size rejection, so the bot stopped retrying. Use a self-hosted Telegram Bot API server for large files or encode the video below Telegram's upload limit.");
      }
      last = error;
      console.error(label + " attempt " + attempt + " failed:", error);
      if (attempt < 3) await sleep(attempt * 2000);
    }
  }
  throw last;
}
function validateSource(raw: string): string {
  const u = new URL(raw);
  if (u.protocol !== "https:" || u.username || u.password) throw new Error("Only public HTTPS video sources are accepted");
  const host = u.hostname.toLowerCase();
  if (host === "localhost" || host.endsWith(".localhost") || host.endsWith(".local") ||
      /^(127\.|10\.|192\.168\.|169\.254\.|0\.)/.test(host) || host === "::1") {
    throw new Error("Private/local video source rejected");
  }
  if (!u.hostname.includes(".") || !["http:", "https:"].includes(u.protocol)) throw new Error("Invalid provider video URL.");
  return u.toString();
}
type MediaSource = { url: string; headers?: Record<string,string>; label: string };
type UploadMetadata = { title: string; synopsis?: string; poster?: string; thumbnail?: string; genres?: string[]; episodeTitle?: string; sourceUrl?: string; year?: number; studio?: string; totalEpisodes?: number; status?: string; type?: string; rating?: number };
let currentMetadata: UploadMetadata | undefined;
async function resolveSources(key: string): Promise<{ title: string; referer: string; sources: MediaSource[] }> {
  if (key.startsWith("watchhentai:")) {
    const slug = key.slice("watchhentai:".length);
    if (!slug || !/^[a-zA-Z0-9-]+$/.test(slug)) throw new Error("Use watchhentai:<episode-slug>.");
    const episode = await watchHentai.watch(slug);
    const candidates = [...episode.sources].sort((a,b) => watchHentai.qualityScore(b.label)-watchHentai.qualityScore(a.label));
    const sources = candidates.map(s => ({ url: validateSource(s.src), label: s.label || "WatchHentai source" }));
    if (!sources.length) throw new Error("WatchHentai returned no direct MP4 sources for this episode.");
    currentMetadata = { title: episode.seriesTitle || episode.title || slug, synopsis: episode.synopsis, poster: episode.seriesPoster || episode.thumbnail, thumbnail: episode.thumbnail || episode.playerThumbnail, genres: episode.genres, episodeTitle: episode.episodeTitle || "Episode", sourceUrl: episode.url };
    return { title: currentMetadata.title, referer: "https://watchhentai.net/", sources };
  }
  if (key.startsWith("hanime:")) {
    const slug = key.slice(7);
    if (!slug) throw new Error("Use hanime:<video-slug>");
    // Fetch the signed public manifest first: hosted requests to the HTML page can return 403.
    const streams = await hanime.getEpisode(slug);
    const sources = streams.filter((s: any) => s.url && s.kind !== "premium_alert")
      .sort((a: any,b: any) => Number(b.height || 0)-Number(a.height || 0))
      .map((s: any) => ({ url: validateSource(String(s.url)), label: String(s.label || s.height || s.extension || "Hanime stream") }));
    if (!sources.length) throw new Error("Hanime manifest returned no downloadable stream URLs for this exact slug.");
    let title = slug;
    try {
      const info = await hanime.getInfo(slug);
      title = String(info.title || slug);
      const tags = Array.isArray(info.tags)
        ? info.tags.map((tag: any) => String(typeof tag === "string" ? tag : tag?.text || "")).filter(Boolean)
        : [];
      // Populate the same optional anime information card used by the other
      // providers. Public HAnime search metadata also supplies poster/cover
      // fields when the hosted video page itself is blocked.
      currentMetadata = {
        title,
        synopsis: String(info.description || ""),
        poster: String(info.posterUrl || info.coverUrl || ""),
        thumbnail: String(info.posterUrl || info.coverUrl || ""),
        genres: tags,
        episodeTitle: "Episode",
        sourceUrl: "https://hanime.tv/videos/hentai/" + encodeURIComponent(slug),
      };
    } catch (error) {
      // Metadata is optional for upload; a blocked HTML page must not discard a valid manifest.
      console.warn("Hanime metadata unavailable; using slug as title:", String(error));
    }
    return { title, referer: "https://hanime.tv/", sources };
  }
  if (key.startsWith("hh:")) {
    const encodedEpisodePath = key.slice(3);
    if (!encodedEpisodePath) throw new Error("Use hh:<base64-encoded-episode-path> from HentaiHaven episode metadata.");
    // Accept either the documented base64 episode ID or a readable anime/episode path.
    let decoded = encodedEpisodePath;
    if (!decoded.includes("/")) {
      const normalized = encodedEpisodePath.replace(/-/g, "+").replace(/_/g, "/");
      const padded = normalized + "=".repeat((4 - normalized.length % 4) % 4);
      try {
        const candidate = Buffer.from(padded, "base64").toString("utf8");
        if (candidate.includes("/") && /^[\w-]+\/[\w-]+$/.test(candidate)) decoded = candidate;
      } catch { /* report the actionable format error below */ }
    }
    if (!/^[\w-]+\/[\w-]+$/.test(decoded) || decoded.includes("..")) {
      throw new Error("Invalid HentaiHaven ID. Use hh:<anime-slug>/<episode-slug> (example: hh:series-name/episode-1), or the base64 episode ID copied from provider metadata. A title like 'Overflow' alone is not an episode ID.");
    }
    const info = await haven.fetchInfo(decoded.split("/")[0]);
    const normalizedEpisodeId = Buffer.from(decoded, "utf8").toString("base64");
    const result = await haven.fetchSources(normalizedEpisodeId);
    const sources = (result.sources || []).filter((s: any) => s.src)
      .map((s: any) => ({ url: validateSource(String(s.src)), label: String(s.label || s.type || "HentaiHaven source") }));
    if (!sources.length) throw new Error("HentaiHaven returned no downloadable video sources.");
    currentMetadata = {
      title: String(info.title || decoded.split("/")[0]),
      synopsis: String(info.summary || ""),
      poster: String(info.cover || ""),
      thumbnail: String(info.cover || result.thumbnail || ""),
      genres: Array.isArray(info.genres) ? info.genres.map((g: any) => String(g.name || "")).filter(Boolean) : [],
      totalEpisodes: Number(info.totalEpisodes) > 0 ? Number(info.totalEpisodes) : undefined,
      year: Number(info.released) > 1900 ? Number(info.released) : undefined,
      episodeTitle: "Episode",
      sourceUrl: "https://hentaihaven.xxx/watch/" + decoded.split("/")[0],
    };
    return { title: currentMetadata.title, referer: "https://hentaihaven.xxx/", sources };
  }
  throw new Error("Provider key required. Use watchhentai:<episode-slug>, hanime:<slug> or hh:<base64-episode-id>.");
}
async function enrichSynopsisFromFallbackProviders(query: string): Promise<string> {
  const cleanQuery = query.trim();
  if (!cleanQuery) return "";
  // Synopsis-only fallback order: WatchHentai first, then HentaiHaven.
  try {
    const matches = await watchHentai.search(cleanQuery);
    for (const match of matches.slice(0, 5)) {
      try {
        const series = await watchHentai.series(match.slug);
        const synopsis = String(series.synopsis || "").replace(/\s+/g, " ").trim();
        if (synopsis.length > 20) {
          console.info("[synopsis] fallback found via WatchHentai", { title: series.title, length: synopsis.length });
          return synopsis;
        }
      } catch (error) { console.warn("[synopsis] WatchHentai candidate failed:", String(error)); }
    }
  } catch (error) { console.warn("[synopsis] WatchHentai fallback unavailable:", String(error)); }
  try {
    const matches = await haven.fetchSearchResult(cleanQuery);
    for (const match of matches.slice(0, 5)) {
      try {
        const info = await haven.fetchInfo(match.id);
        const synopsis = String(info.summary || "").replace(/\s+/g, " ").trim();
        if (synopsis.length > 20) {
          console.info("[synopsis] fallback found via HentaiHaven", { title: info.title, length: synopsis.length });
          return synopsis;
        }
      } catch (error) { console.warn("[synopsis] HentaiHaven candidate failed:", String(error)); }
    }
  } catch (error) { console.warn("[synopsis] HentaiHaven fallback unavailable:", String(error)); }
  return "";
}
function cleanSeriesTitle(value: string): string {
  let title = String(value || "").replace(/\.[a-z0-9]{2,5}$/i, "").replace(/[_-]+/g, " ").replace(/\s+/g, " ").trim();
  // Provider episode names often append episode numbers, internal IDs, quality,
  // or release labels. Keep only the series title for MAL lookup and display.
  title = title.replace(/\b(?:episode|ep)\s*[-#]?\s*0*\d+\b.*$/i, "");
  title = title.replace(/\b(?:id|video)\s*[-#]?\s*0*\d+\b.*$/i, "");
  title = title.replace(/\b(?:uncensored|censored|1080p|720p|480p|2160p|hd|full\s*hd)\b.*$/i, "");
  return title.replace(/[\s|–—,:;._-]+$/g, "").trim();
}
function hasRealSynopsis(value: unknown): boolean {
  const synopsis = String(value || "").replace(/\s+/g, " ").trim();
  if (synopsis.length < 40) return false;
  return !/^(?:episode details unavailable\.?|synopsis unavailable\.?|no synopsis available\.?|not available\.?|n\/?a\.?|unknown)$/i.test(synopsis);
}
async function enrichMetadataFromMAL(fallbackTitle: string, providerKey = ""): Promise<void> {
  const clientId = (process.env.MAL_CLIENT_ID || process.env.MYANIMELIST_CLIENT_ID || process.env.MAL_API_CLIENT_ID || "").trim();
  const existing = currentMetadata || { title: fallbackTitle };
  const rawSlug = providerKey.replace(/^(?:watchhentai|hanime|hh):/i, "").trim();
  const slugTitle = cleanSeriesTitle(rawSlug.replace(/\\.(?:mkv|mp4|avi)$/i, ""));
  const providerTitle = cleanSeriesTitle(existing.title || fallbackTitle);
  const query = providerTitle.length >= 3 ? providerTitle : slugTitle;
  if (!query) {
    console.warn("[mal] lookup skipped: provider returned no searchable series title");
    return;
  }

  // Normalize the title immediately so provider episode/release text can never
  // leak into the card title or filename. Prefer the MAL poster, but retain the
  // real provider poster as a fallback so a missing MAL image never blanks a card.
  const providerPosterFallback = String(existing.poster || existing.thumbnail || "");
  currentMetadata = {
    ...existing,
    title: query,
    synopsis: "",
    poster: providerPosterFallback,
    thumbnail: providerPosterFallback,
  };

  if (clientId) try {
    const { MyAnimeList } = await import("./providers/myanimelist");
    const result = await new MyAnimeList(clientId).findBestMatch(query);
    if (!result) {
      console.warn("[mal] no confident match for provider title:", query);
    } else {
      // MAL owns catalogue fields when available. Prefer its poster, then use
      // the provider's actual series poster if MAL has no artwork for this title.
      // Other providers remain synopsis-only for catalogue text.
      const resolvedPoster = result.poster || providerPosterFallback;
      currentMetadata = {
        ...existing,
        title: query,
        synopsis: result.synopsis || "",
        poster: resolvedPoster,
        thumbnail: resolvedPoster,
        genres: result.genres,
        year: result.year,
        studio: result.studio,
        totalEpisodes: result.totalEpisodes,
        status: result.status,
        type: result.type,
        rating: result.rating,
      };
      console.info("[mal] matched:", result.title, {
        poster: Boolean(result.poster || providerPosterFallback),
        posterSource: result.poster ? "myanimelist" : providerPosterFallback ? "provider-fallback" : "none",
        synopsis: Boolean(result.synopsis),
        genres: result.genres.length,
        year: result.year || null,
        studio: result.studio || null,
        totalEpisodes: result.totalEpisodes || null,
        status: result.status || null,
      });
    }
  } catch (error) {
    // Metadata lookup failure must never stop a valid video upload.
    console.warn("[mal] lookup failed; retaining cleaned title:", String(error));
  }

  // Only synopsis may come from WatchHentai/HentaiHaven. Never copy their
  // titles, posters, genres, ratings, or other metadata into the MAL card.
  if (!hasRealSynopsis(currentMetadata?.synopsis)) {
    const synopsis = await enrichSynopsisFromFallbackProviders(query);
    if (hasRealSynopsis(synopsis)) currentMetadata = { ...(currentMetadata || existing), synopsis };
    else console.warn("[synopsis] no synopsis found on MAL, WatchHentai, or HentaiHaven");
  }
}
async function createVideoThumbnail(videoFile: string, outputFile: string): Promise<boolean> {
  if (!ffmpegPath) return false;
  try {
    await runFfmpeg(["-hide_banner","-nostdin","-y","-loglevel","error","-threads","1","-filter_threads","1","-ss","00:00:01","-i",videoFile,"-frames:v","1","-vf","scale=320:320:force_original_aspect_ratio=decrease","-q:v","5",outputFile], 120000);
    const info = await stat(outputFile);
    if (info.size <= 0 || info.size >= 200 * 1024) { await rm(outputFile,{force:true}); return false; }
    return true;
  } catch (error) {
    console.warn("[worker] generated video thumbnail unavailable; Telegram may create its own:", String(error));
    await rm(outputFile,{force:true});
    return false;
  }
}
async function remuxToMkv(input: string, dir: string): Promise<{file:string;size:number}> {
  if (!ffmpegPath) throw new Error("FFmpeg is required to create a real MKV container.");
  const output = join(dir, "episode.mkv");
  await runFfmpeg(["-hide_banner","-nostdin","-y","-loglevel","warning","-i",input,"-map","0:v:0","-map","0:a?","-map","0:s?","-c","copy","-max_muxing_queue_size","1024",output]);
  const info = await stat(output);
  if (info.size < 1024*1024 || info.size > maxBytes) throw new Error("MKV output is invalid or exceeds TELEGRAM_MAX_VIDEO_BYTES: "+info.size);
  const handle = await open(output,"r"); const header = Buffer.alloc(4); await handle.read(header,0,4,0); await handle.close();
  if (header.toString("hex") !== "1a45dfa3") throw new Error("FFmpeg output is not a valid Matroska container.");
  return {file:output,size:info.size};
}
type FfmpegCapture = { stderr: string; code: number | null; signal: NodeJS.Signals | null };

async function runFfmpegCapture(args: string[], timeoutMs = 60_000): Promise<FfmpegCapture> {
  if (!ffmpegPath) throw new Error("FFmpeg binary unavailable");
  const logDir = await mkdtemp(join(tmpdir(), "hanime-ffmpeg-log-"));
  const logPath = join(logDir, "stderr.log");
  const logHandle = await open(logPath, "w");
  let child: ReturnType<typeof spawn> | undefined;
  try {
    const result = await new Promise<{ code: number | null; signal: NodeJS.Signals | null }>((resolve, reject) => {
      let settled = false;
      const timer = setTimeout(() => {
        try { child?.kill("SIGKILL"); } catch { /* process may already have exited */ }
        finish(new Error("FFmpeg timed out after " + Math.round(timeoutMs / 1000) + " seconds."));
      }, timeoutMs);
      const finish = (error?: Error, code: number | null = null, signal: NodeJS.Signals | null = null) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (error) reject(error);
        else resolve({ code, signal });
      };
      try {
        // Redirect stderr to a file descriptor instead of a Node Pipe. This
        // removes the libuv Pipe.onStreamRead path from FFmpeg diagnostics,
        // which is the remaining pipe-backed child stream in this worker.
        child = spawn(ffmpegPath!, args, { stdio: ["ignore", "ignore", logHandle.fd] });
      } catch (error) {
        finish(error instanceof Error ? error : new Error(String(error)));
        return;
      }
      child.on("error", error => finish(new Error("FFmpeg could not start: " + error.message)));
      // FFmpeg's metadata-only invocation (-i without an output) normally
      // exits non-zero after printing the input metadata. Return its exit
      // status to the caller; only real encode jobs require code === 0.
      child.on("close", (code, signal) => finish(undefined, code, signal));
    });
    await logHandle.sync().catch(() => undefined);
    const stderr = (await readFile(logPath, "utf8")).slice(-16000);
    return { stderr, ...result };
  } finally {
    await logHandle.close().catch(() => undefined);
    await rm(logDir, { recursive: true, force: true }).catch(() => undefined);
  }
}

async function probeVideoQuality(file: string): Promise<string> {
  if (!ffmpegPath) return "HD";
  try {
    const result = await runFfmpegCapture(["-hide_banner", "-i", file], 60_000);
    const match = result.stderr.match(/Video:.*?(\d{3,4})x(\d{3,4})/s);
    const height = match ? Number(match[2]) : 0;
    return height >= 2000 ? "2160p" : height >= 1000 ? "1080p" : height >= 700 ? "720p" : height >= 450 ? "480p" : height >= 300 ? "360p" : "HD";
  } catch (error) {
    console.warn("[worker] FFmpeg quality probe failed; using HD fallback:", error);
    return "HD";
  }
}

async function probeDurationSeconds(file: string): Promise<number> {
  const result = await runFfmpegCapture(["-hide_banner", "-i", file], 60_000);
  const match = result.stderr.match(/Duration:\s*(\d{2}):(\d{2}):(\d{2}(?:\.\d+)?)/);
  if (!match) throw new Error("Could not determine video duration; FFmpeg stderr: " + (result.stderr.slice(-1200) || "no stderr captured"));
  return Number(match[1]) * 3600 + Number(match[2]) * 60 + Number(match[3]);
}

async function runFfmpeg(args: string[], timeoutMs = 45 * 60 * 1000): Promise<void> {
  const result = await runFfmpegCapture(args, timeoutMs);
  if (result.code !== 0) {
    const reason = result.signal ? "terminated by signal " + result.signal : "exit code " + String(result.code);
    throw new Error("FFmpeg " + reason + "; stderr: " + (result.stderr.slice(-2400) || "no stderr captured"));
  }
}

async function compressForTelegram(input: string, targetBytes = cloudBotApiLimitBytes): Promise<{file:string;size:number;dir:string}> {
  if (!ffmpegPath) throw new Error("FFmpeg is required to compress this file below Telegram's upload limit.");
  const duration = await probeDurationSeconds(input);
  if (!Number.isFinite(duration) || duration <= 0) throw new Error("Invalid video duration; cannot safely size compression.");
  const dir = await mkdtemp(join(tmpdir(), "hanimenew-compressed-"));
  const output = join(dir, "episode-compressed.mp4");
  const totalBitrate = Math.floor((targetBytes * 8 / duration) * 0.94);
  const audioBitrate = Math.min(128000, Math.max(96000, Math.floor(totalBitrate * 0.10)));
  const videoBitrate = totalBitrate - audioBitrate;
  if (!usesLocalBotApi && videoBitrate < 1500000) {
    throw new Error("Telegram cloud Bot API's ~50 MB limit would force this episode below HD quality. Configure a self-hosted Telegram Bot API with TELEGRAM_API_ROOT to upload 200–450 MB HD episodes without destructive compression.");
  }
  if (videoBitrate < 100000) throw new Error("Episode is too long to fit Telegram's configured upload limit at an acceptable minimum bitrate.");
  await log("compression", "telegram_size_limit_compression_started", { targetBytes, durationSeconds: Math.round(duration), videoBitrate, audioBitrate });
  try {
    await runFfmpeg([
      "-hide_banner","-nostdin","-y","-loglevel","warning","-i",input,
      "-map","0:v:0","-map","0:a:0?",
      "-vf","scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1",
      "-c:v","libx264","-preset","medium","-b:v",String(videoBitrate),
      "-maxrate",String(videoBitrate),"-bufsize",String(videoBitrate * 2),
      "-c:a","aac","-b:a",String(audioBitrate),
      "-movflags","+faststart",output
    ].filter(arg => arg !== " "));
    const info = await stat(output);
    if (info.size < 1024 * 1024 || info.size > targetBytes) throw new Error("Compressed result did not fit the Telegram upload limit (" + info.size + " bytes).");
    const handle = await open(output,"r");
    const header = Buffer.alloc(16);
    await handle.read(header,0,16,0);
    await handle.close();
    if (header.toString("ascii",4,8) !== "ftyp") throw new Error("Compressed output is not a valid MP4.");
    await log("compression", "telegram_size_limit_compression_completed", { bytes:info.size, targetBytes });
    return { file:output, size:info.size, dir };
  } catch (error) {
    await rm(dir,{recursive:true,force:true});
    throw error;
  }
}

async function downloadConvert(source: MediaSource, referer: string) {
  const dir = await mkdtemp(join(tmpdir(), "hanimenew-"));
  const output = join(dir, "episode.mp4");
  const headers = { "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/125 Safari/537.36", "Referer": referer, ...(source.headers || {}) };
  const verifyMp4 = async () => {
    const info = await stat(output);
    if (info.size < 1024 * 1024 || info.size > maxBytes) throw new Error("Downloaded video size is invalid or exceeds TELEGRAM_MAX_VIDEO_BYTES: " + info.size);
    const handle = await open(output, "r");
    const header = Buffer.alloc(16);
    await handle.read(header, 0, 16, 0);
    await handle.close();
    if (header.toString("ascii",4,8) !== "ftyp") throw new Error("Downloaded file is not a valid MP4 container");
    return { dir, file: output, size: info.size };
  };
  try {
    await log(source.label, "video_download_started", { source: new URL(source.url).hostname });
    // Use Node's supported Web-Stream bridge for downloads. Do not manually
    // read from a locked Fetch reader and then wrap that reader in another stream.
    const headerText = Object.entries(headers).map(([k,v]) => k + ": " + v + "\r\n").join("");
    const isHls = /\.m3u8(?:$|[?#])/i.test(source.url);
    let downloadedMp4 = false;
    if (!isHls) {
      const response = await fetch(source.url, {
        headers,
        signal: AbortSignal.timeout(15 *  60 * 1000),
        redirect: "follow",
      });
      if (!response.ok || !response.body) {
        throw new Error("Video source HTTP " + response.status + " " + response.statusText);
      }
      const contentType = (response.headers.get("content-type") || "").toLowerCase();
      const contentLength = Number(response.headers.get("content-length") || 0);
      const finalUrl = new URL(response.url);
      if (contentType.includes("text/html") || contentType.includes("application/xhtml")) {
        await response.body.cancel().catch(() => undefined);
        // Keep diagnostics useful without logging signed query strings or full URLs.
        throw new Error("Provider returned HTML instead of video (HTTP " + response.status +
          ", host " + finalUrl.hostname + ", content-type " + (contentType || "missing") +
          "). This source is a webpage/blocked redirect, not a media file.");
      }
      if (contentLength > maxBytes) {
        await response.body.cancel().catch(() => undefined);
        throw new Error("Source exceeds TELEGRAM_MAX_VIDEO_BYTES: " + contentLength);
      }
      // Consume the Fetch Web stream directly and write each chunk through
      // FileHandle.write(). Do not bridge a remote socket stream into a Node
      // Writable: on Heroku/Node 22 a socket close during a long response can
      // surface as an uncaught Pipe.onStreamRead error before pipeTo settles.
      // Awaited writes keep every read/write failure inside this job's promise.
      const reader = response.body.getReader();
      const outputHandle = await open(output, "wx");
      let downloadFailure: unknown;
      try {
        while (true) {
          const part = await reader.read();
          if (part.done) break;
          if (!part.value || part.value.byteLength === 0) continue;
          const chunk = Buffer.from(part.value);
          let offset = 0;
          while (offset < chunk.length) {
            const written = await outputHandle.write(chunk, offset, chunk.length - offset, null);
            if (written.bytesWritten <= 0) throw new Error("Video file write made no progress.");
            offset += written.bytesWritten;
          }
        }
      } catch (error) {
        downloadFailure = error;
        await reader.cancel().catch(() => undefined);
      } finally {
        reader.releaseLock();
        await outputHandle.close().catch(closeError => {
          if (!downloadFailure) downloadFailure = closeError;
        });
      }
      if (downloadFailure) {
        await rm(output, { force: true });
        const detail = downloadFailure instanceof Error
          ? downloadFailure.name + ": " + downloadFailure.message
          : String(downloadFailure);
        throw new Error("Video download stream failed safely (source " + finalUrl.hostname + "): " + detail);
      }
      const downloaded = await stat(output);
      if (downloaded.size > maxBytes) {
        await rm(output, { force: true });
        throw new Error("Downloaded video exceeds TELEGRAM_MAX_VIDEO_BYTES: " + downloaded.size);
      }
      if (downloaded.size < 1024) {
        await rm(output, { force: true });
        throw new Error("Provider returned an empty or invalid video response.");
      }
      const handle = await open(output, "r");
      const header = Buffer.alloc(16);
      await handle.read(header, 0, 16, 0);
      await handle.close();
      downloadedMp4 = header.toString("ascii", 4, 8) === "ftyp";
      if (!downloadedMp4) await rm(output, { force: true });
      else await log(source.label, "direct_mp4_download_completed", { contentType, contentLength, bytes: downloaded.size });
    }
    if (downloadedMp4) {
      // A valid source MP4 is already uploadable. Do not re-encode it to 720p:
      // libx264's medium preset caused R14 memory-quota failures on small Heroku
      // dynos, wasted CPU, and changed the original file size/quality. Preserve
      // the provider's original resolution, bitrate and audio; FFmpeg is used
      // only for the small single-frame thumbnail later in the upload flow.
      const verified = await verifyMp4();
      await log(source.label, "direct_mp4_passthrough_ready", {
        bytes: verified.size,
        transcoded: false,
        quality: "source-original",
      });
      return verified;
    }

    // HLS/non-MP4 media is converted to a landscape 16:9 MP4.
    await log(source.label, "ffmpeg_conversion_started", { hls: isHls });
    const baseArgs = ["-hide_banner","-nostdin","-y","-loglevel","warning","-rw_timeout","30000000","-headers",headerText,"-i",source.url];
    try {
      await runFfmpeg([...baseArgs,"-map","0:v:0","-map","0:a?","-c","copy","-movflags","+faststart","-bsf:a","aac_adtstoasc",output]);
    } catch (copyError) {
      await rm(output, { force: true });
      await runFfmpeg([...baseArgs,"-map","0:v:0","-map","0:a?","-c:v","libx264","-preset","ultrafast","-threads","1","-crf","25","-c:a","aac","-b:a","96k","-threads","1","-movflags","+faststart","-max_muxing_queue_size","1024",output]);
    }
    return await verifyMp4();
  } catch (error) {
    await rm(dir, { recursive:true, force:true });
    throw error;
  }
}
function escapeHtml(value: string): string { return value.replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;"); }
function escapeHtmlLimit(value: string, maxLength: number): string {
  let result = "";
  for (const char of value) {
    const encoded = escapeHtml(char);
    if (result.length + encoded.length > maxLength) break;
    result += encoded;
  }
  return result;
}
function getEpisodeNumber(value: string): string {
  const explicitId = value.match(/(?:^|[-_ ])id[-_ ]?(\d+)(?:$|[-_ ])/i)?.[1];
  const episode = value.match(/episode[-_ ]?(\d+)/i)?.[1];
  return (explicitId || episode || "01").padStart(2, "0");
}
function formatDisplayTitle(value: string): string {
  return String(value || "").trim().replace(/\b[a-z]/g, letter => letter.toUpperCase());
}
function buildInfoCaption(metadata: UploadMetadata | undefined, fallbackTitle: string, episodeLabel: string): string {
  const title = formatDisplayTitle(metadata?.title || fallbackTitle);
  const episodeNumber = getEpisodeNumber(episodeLabel);
  const seasonNumber = episodeLabel.match(/season[-_ ]?(\d+)/i)?.[1] || "1";
  const details = [
    "<b>Season:</b> Season " + seasonNumber,
    "<b>Episode:</b> " + episodeNumber,
    metadata?.type ? "<b>Type:</b> " + escapeHtml(metadata.type) : "",
    metadata?.genres?.length ? "<b>Genres:</b> " + escapeHtml(metadata.genres.join(", ")) : "",
    metadata?.rating ? "<b>Rating:</b> " + metadata.rating.toFixed(1) + "/10" : "",
    metadata?.status ? "<b>Status:</b> " + escapeHtml(metadata.status) : "",
    metadata?.totalEpisodes ? "<b>Episodes:</b> " + metadata.totalEpisodes : "",
    metadata?.studio ? "<b>Studio:</b> " + escapeHtml(metadata.studio) : "",
  ].filter(Boolean).join("\n");
  const titlePart = "<blockquote><b>❝ " + escapeHtmlLimit(title, 180) + " ❞</b></blockquote>";
  const divider = "━━━━━━━━━━━━━━━━━━";
  const synopsis = (metadata?.synopsis || "").replace(/\s+/g, " ").trim();
  const fixed = [titlePart, divider, details, divider].filter(Boolean).join("\n");
  const synopsisBudget = Math.max(0, 1024 - fixed.length - 45);
  const synopsisPart = synopsis && synopsisBudget > 40
    ? "<blockquote expandable><b>Synopsis:</b> " + escapeHtmlLimit(synopsis, synopsisBudget) + "</blockquote>"
    : "";
  return [titlePart, divider, "<blockquote>" + details + "</blockquote>", divider, synopsisPart].filter(Boolean).join("\n");
}
function safeFilePart(value: string): string {
  return value.replace(/[\\/:*?"<>|]/g, "").replace(/\s+/g, " ").trim().slice(0, 180);
}
function titleCaseSeriesTitle(value: string): string {
  return value.trim().toLocaleLowerCase().replace(/\b[a-z]/g, letter => letter.toLocaleUpperCase());
}
function episodeFileName(title: string, key: string): string {
  return safeFilePart(titleCaseSeriesTitle(title)) + " Episode " + getEpisodeNumber(key) + ".mkv";
}
async function uploadEpisode(key: string, requestedBy: number, forceResend = false) {
  currentMetadata = undefined;
  const mapping = await mappings.findOne({ slug:key });
  const requestedDestination = mapping?.channelId || mainChannel;
  if (!requestedDestination) throw new Error("No destination mapping exists and MAIN_CHANNEL is not configured.");
  const prior = await jobs.findOne({ slug:key });
  if (prior?.status === "completed" && !forceResend) throw new Error("Already uploaded; duplicate prevented. Use /resend " + key + " to intentionally post it again.");
  if (prior?.status === "processing") throw new Error("This episode is already being processed.");
  if (prior) {
    const allowedStatus = forceResend && prior.status === "completed" ? "completed" : "failed";
    const claim = await jobs.updateOne({ _id:prior._id, status:allowedStatus }, { $set:{ status:"processing", channelId:requestedDestination, requestedBy, updatedAt:new Date(), ...(forceResend ? { resendRequestedAt:new Date() } : {}) } });
    if (claim.modifiedCount !== 1) throw new Error("This episode is already being processed.");
  } else {
    try { await jobs.insertOne({ slug:key, status:"processing", channelId:requestedDestination, requestedBy, createdAt:new Date(), updatedAt:new Date() }); }
    catch (e:any) { if (e?.code === 11000) throw new Error("This episode is already being processed."); throw e; }
  }
  let temp: string | undefined;
  let compressedDir: string | undefined;
  try {
    await log(key,"source_lookup_started");
    const resolved = await retry("source lookup", () => resolveSources(key));
    await enrichMetadataFromMAL(resolved.title, key);
    let sent = false, last: unknown;
    for (const source of resolved.sources) {
      try {
        const video = await downloadConvert(source,resolved.referer);
        temp = video.dir;
        await log(key,"video_converted_and_verified",{ bytes:video.size, source:source.label });
        let destination = requestedDestination;
        const metadata = currentMetadata;
        const thumbnailPath = join(video.dir, "telegram-thumbnail.jpg");
        const cardPath = join(video.dir, "episode-card.jpg");
        let hasVideoThumbnail = false;
        let hasEpisodeCard = false;
        try {
          await createEpisodeCard({ title:metadata?.title || resolved.title, synopsis:metadata?.synopsis, genres:metadata?.genres, poster:metadata?.poster || metadata?.thumbnail, episode:metadata?.episodeTitle || "EPISODE", year:metadata?.year, studio:metadata?.studio, totalEpisodes:metadata?.totalEpisodes, status:metadata?.status }, cardPath, thumbnailPath);
          hasVideoThumbnail = true;
          hasEpisodeCard = true;
          await log(key,"landscape_episode_card_generated",{ width:1280, height:720, thumbnailBytes:(await stat(thumbnailPath)).size });
        } catch(cardError) {
          console.warn("[worker] landscape card generation failed; using video frame thumbnail:",String(cardError));
          hasVideoThumbnail = await createVideoThumbnail(video.file, thumbnailPath);
        }
        const stickerId = process.env.PRIORITY_STICKER_ID || process.env.STICKER_ID || "";
        const infoCaption = buildInfoCaption(metadata, resolved.title, metadata?.episodeTitle || key);
        if (hasEpisodeCard) {
          try {
            await bot!.api.sendPhoto(destination, new InputFile(cardPath), { caption: infoCaption, parse_mode: "HTML" });
          } catch (photoError) {
            if (mainChannel && mainChannel !== destination) {
              destination = mainChannel;
              await bot!.api.sendPhoto(destination, new InputFile(cardPath), { caption: infoCaption, parse_mode: "HTML" });
            } else throw photoError;
          }
        } else if (mainChannel && destination !== mainChannel) {
          // Keep the mapped destination unless it is unavailable; poster is optional.
        }
        if (stickerId) { try { await bot!.api.sendSticker(destination, stickerId); } catch (e) { console.warn("[worker] optional priority sticker failed:", String(e)); } }
        const mkv = await remuxToMkv(video.file, video.dir);
        await log(key,"video_remuxed_to_mkv",{ bytes:mkv.size, qualityPreserved:true });
        const actualQuality = await probeVideoQuality(video.file);
        const namedMkv = join(video.dir, episodeFileName(metadata?.title || resolved.title, key));
        await rename(mkv.file, namedMkv);
        let uploadFile = namedMkv;
        let uploadBytes = mkv.size;
        const sendVideoTo = async (chatId: string, file: string) => {
          const fileInfo = await stat(file);
          const configuredLog = await settings.findOne({ key: "log_channel" }).catch(() => null);
          const progressChat = String(configuredLog?.value || process.env.LOG_CHANNEL_ID || process.env.LOG_CHANNEL || requestedBy);
          let progressMessage: any;
          try {
            progressMessage = await bot!.api.sendMessage(progressChat, "<b>" + escapeHtml(metadata?.title || resolved.title) + "</b>\n<blockquote><b>Status:</b> Uploading\n<code>[□□□□□□□□□□□□]</code> 0.00%</blockquote>\n<blockquote><b>Size:</b> 0 B out of ~ " + formatBytes(fileInfo.size) + "\n<b>Speed:</b> 0 B/s\n<b>Time Took:</b> 0s\n<b>Time Left:</b> calculating…</blockquote>\n<b>File(s) Encoded:</b> 1 / 1", { parse_mode: "HTML" });
          } catch (progressStartError) {
            console.warn("[worker] could not create upload progress message:", String(progressStartError));
          }
          const startedAt = Date.now();
          let lastEditAt = 0;
          let editChain = Promise.resolve();
          const updateProgress = (current: number, total: number) => {
            if (!progressMessage) return;
            const now = Date.now();
            if (current < total && now - lastEditAt < 3000) return;
            lastEditAt = now;
            const elapsed = Math.max(0.001, (now - startedAt) / 1000);
            const percent = Math.min(100, current / Math.max(1, total) * 100);
            const speed = current / elapsed, eta = speed > 0 ? (total - current) / speed : 0;
            const filled = Math.min(12, Math.floor(percent / (100 / 12)));
            const bar = "●".repeat(filled) + "○".repeat(12 - filled);
            const body = "<b>" + escapeHtml(metadata?.title || resolved.title) + "</b>\n<blockquote><b>Status:</b> Uploading\n<code>[" + bar + "]</code> " + percent.toFixed(2) + "%</blockquote>\n<blockquote><b>Size:</b> " + formatBytes(current) + " out of ~ " + formatBytes(total) + "\n<b>Speed:</b> " + formatBytes(speed) + "/s\n<b>Time Took:</b> " + formatElapsed(elapsed) + "\n<b>Time Left:</b> " + formatElapsed(eta) + "</blockquote>\n<b>File(s) Encoded:</b> 1 / 1";
            editChain = editChain.then(() => bot!.api.editMessageText(progressMessage.chat.id, progressMessage.message_id, body, { parse_mode: "HTML" })).catch(error => {
              console.warn("[worker] upload progress edit failed (upload continues):", String(error));
            });
          };
          try {
            const caption = "<b>" + escapeHtml(formatDisplayTitle(metadata?.title || resolved.title)) + " Episode " + escapeHtml(getEpisodeNumber(key)) + " [Hanime]</b>\n<b>[Join: @Ongoing_Anime_Time]</b>";
            let sentMessage: any;
            if (fileInfo.size > cloudBotApiLimitBytes && (process.env.TELEGRAM_USER_SESSION || "").trim()) {
              // Large files use the separate admin account over MTProto; preserve the original HD file.
              sentMessage = await sendLargeVideoWithUserSession({
                chatId, file, caption,
                thumbnail: hasVideoThumbnail ? thumbnailPath : undefined,
                forceDocument: true,
                onProgress: updateProgress,
              });
            } else {
              sentMessage = await bot!.api.sendDocument(chatId, new InputFile(file), {
                caption, parse_mode: "HTML",
                ...(hasVideoThumbnail ? { thumbnail: new InputFile(thumbnailPath) } : {}),
              });
            }
            if (fileInfo.size <= cloudBotApiLimitBytes || !(process.env.TELEGRAM_USER_SESSION || "").trim()) updateProgress(fileInfo.size, fileInfo.size);
            await editChain;
            if (progressMessage) {
              const finalBody = "<b>" + escapeHtml(metadata?.title || resolved.title) + "</b>\n<blockquote><b>Status:</b> Uploaded\n<code>[●●●●●●●●●●●●]</code> 100.00%</blockquote>\n<blockquote><b>Size:</b> " + formatBytes(fileInfo.size) + " out of ~ " + formatBytes(fileInfo.size) + "\n<b>Speed:</b> —\n<b>Time Took:</b> " + formatElapsed((Date.now() - startedAt) / 1000) + "\n<b>Time Left:</b> 0s</blockquote>\n<b>File(s) Encoded:</b> 1 / 1";
              await bot!.api.editMessageText(progressMessage.chat.id, progressMessage.message_id, finalBody, { parse_mode: "HTML" }).catch(() => undefined);
            }
            return sentMessage;
          } catch (uploadError) {
            await editChain;
            throw uploadError;
          }
        };
        // Self-hosted Bot API: keep 200–500 MiB episodes untouched; shrink only >500 MiB to ~425 MiB.
        if (usesLocalBotApi && uploadBytes > largeEpisodeThresholdBytes) {
          await log(key,"large_episode_compression_started",{ originalBytes:uploadBytes,targetBytes:largeEpisodeTargetBytes });
          const compressed = await compressForTelegram(video.file,largeEpisodeTargetBytes);
          compressedDir = compressed.dir;
          const compressedMkv = await remuxToMkv(compressed.file, compressed.dir);
          uploadFile = compressedMkv.file;
          uploadBytes = compressedMkv.size;
          await log(key,"large_episode_compression_completed",{ bytes:uploadBytes,targetBytes:largeEpisodeTargetBytes });
        }
        const sendWithCompressionFallback = async (chatId: string) => {
          try { await sendVideoTo(chatId, uploadFile); }
          catch (error) {
            const detail = error as any;
            const message = error instanceof Error ? error.message : String(error);
            const tooLarge = Number(detail?.error_code || detail?.errorCode) === 413 || /HTTP 413|413:|Request Entity Too Large|file is too big/i.test(message);
            if (!tooLarge || uploadFile !== video.file) throw error;
            await log(key,"telegram_upload_rejected_too_large_compressing",{ originalBytes:uploadBytes, targetBytes:cloudBotApiLimitBytes });
            const compressed = await compressForTelegram(video.file);
            uploadFile = compressed.file;
            uploadBytes = compressed.size;
            compressedDir = compressed.dir;
            await sendVideoTo(chatId, uploadFile);
          }
        };
        try {
          await log(key,"telegram_upload_started",{ channelId:destination, bytes:uploadBytes, compressed:uploadFile !== video.file });
          await sendWithCompressionFallback(destination);
        } catch (sendError) {
          if (!mainChannel || destination === mainChannel) throw sendError;
          console.warn("[worker] mapped channel upload failed; falling back to MAIN_CHANNEL:", String(sendError));
          destination = mainChannel;
          // Re-send the info card to the fallback channel so the post sequence stays together.
          if (hasEpisodeCard) {
            await bot!.api.sendPhoto(destination, new InputFile(cardPath), { caption: infoCaption, parse_mode:"HTML" });
          }
          if (stickerId) { try { await bot!.api.sendSticker(destination, stickerId); } catch (e) { console.warn("[worker] fallback priority sticker failed:", String(e)); } }
          await sendWithCompressionFallback(destination);
        }
        if (stickerId) { try { await bot!.api.sendSticker(destination, stickerId); } catch (e) { console.warn("[worker] optional post-upload sticker failed:", String(e)); } }
        await jobs.updateOne({ slug:key },{ $set:{ status:"completed",completedAt:new Date(),sizeBytes:video.size,title:resolved.title,provider:key.split(":")[0] } });
        await log(key,"telegram_upload_completed",{ channelId:destination,bytes:uploadBytes,compressed:uploadFile !== video.file });
        sent = true; break;
      } catch (error) { last = error; await log(key,"source_attempt_failed",{ source:source.label,message:String(error) }); }
      finally { if (temp) { await rm(temp,{recursive:true,force:true}); temp=undefined; } if (compressedDir) { await rm(compressedDir,{recursive:true,force:true}); compressedDir=undefined; } }
    }
    if (!sent) throw last || new Error("All provider video sources failed.");
  } catch (error) {
    await jobs.updateOne({ slug:key },{ $set:{ status:"failed",lastError:String(error),updatedAt:new Date() } });
    await log(key,"upload_failed",{ message:String(error) });
    throw error;
  }
}
const channelCreationInFlight = new Map<string, Promise<{ channelId: string; inviteLink: string }>>();
async function ensureWatchHentaiChannel(slug: string, title: string, synopsis: string) {
  const mappingKey = "watchhentai-series:" + slug;
  const existing = await mappings.findOne({ slug: mappingKey });
  if (existing?.channelId) {
    const series = await watchHentai.series(slug);
    await Promise.all(series.episodes.map(ep =>
      mappings.updateOne(
        { slug: "watchhentai:" + ep.slug },
        { $set: { slug: "watchhentai:" + ep.slug, channelId: existing.channelId, updatedAt: new Date() } },
        { upsert: true }
      )
    ));
    return { channelId: existing.channelId, inviteLink: String((existing as any).inviteLink || ""), reused: true };
  }
  const running = channelCreationInFlight.get(slug);
  if (running) return { ...(await running), reused: true };
  const creation = (async () => {
    const me = await bot!.api.getMe();
    if (!me.username) throw new Error("The Bot API account has no public username; cannot add it to the new channel.");
    const created = await createAnimeChannel({
      title: title + " | HanimeNew",
      about: (synopsis || "Dedicated episode channel managed by HanimeNew.") + " | Managed by HanimeNew",
      botUsername: me.username,
    });
    await mappings.updateOne(
      { slug: mappingKey },
      { $set: { slug: mappingKey, channelId: created.channelId, inviteLink: created.inviteLink, title, updatedAt: new Date() } },
      { upsert: true }
    );
    const series = await watchHentai.series(slug);
    for (const episode of series.episodes) {
      await mappings.updateOne(
        { slug: "watchhentai:" + episode.slug },
        { $set: { slug: "watchhentai:" + episode.slug, channelId: created.channelId, updatedAt: new Date() } },
        { upsert: true }
      );
    }
    return created;
  })();
  channelCreationInFlight.set(slug, creation);
  try { return { ...(await creation), reused: false }; }
  finally { channelCreationInFlight.delete(slug); }
}
bot!.command("whsearch",async ctx=>{
  if(!isAdmin(ctx)) return ctx.reply("Not authorized.");
  const query=ctx.match.trim();
  if(!query) return ctx.reply("Usage: /whsearch <series title>");
  try {
    const results=await watchHentai.search(query);
    if(!results.length) return ctx.reply("No WatchHentai matches found.");
    const lines=results.slice(0,8).map((item,i)=>`${i+1}. ${item.title}\nSlug: ${item.slug}\nEpisodes: ${item.episodeCount || "?"}`);
    return ctx.reply(lines.join("\n\n")+ "\n\nOpen a series with /whseries <slug>, or create/reuse its dedicated channel with /whchannel <slug>.");
  } catch(error) { return ctx.reply("WatchHentai search failed: "+String(error).slice(0,500)); }
});
bot!.command("whchannel",async ctx=>{
  if(!isAdmin(ctx)) return ctx.reply("Not authorized.");
  const slug=ctx.match.trim();
  if(!slug || !/^[a-zA-Z0-9-]+$/.test(slug)) return ctx.reply("Usage: /whchannel <series-slug>");
  await ctx.reply("Creating or checking the dedicated channel using the configured Teleproto user session…");
  try {
    const series=await watchHentai.series(slug);
    const result=await ensureWatchHentaiChannel(slug,series.title,series.synopsis);
    const invite=result.inviteLink ? "\nInvite: "+result.inviteLink : "";
    return ctx.reply((result.reused ? "Existing channel reused." : "Dedicated channel created.")+"\nChannel ID: "+result.channelId+"\nEpisode mappings saved: "+series.episodes.length+invite+"\nUse /test watchhentai:<episode-slug> to upload an episode.",{link_preview_options:{is_disabled:true}});
  } catch(error) {
    console.error("[worker] dedicated channel setup failed:",String(error));
    return ctx.reply("Dedicated channel setup failed; no episode upload was started. Check the Teleproto user-session configuration and channel permissions. Error: "+String(error).slice(0,450));
  }
});
bot!.command("whseries",async ctx=>{
  if(!isAdmin(ctx)) return ctx.reply("Not authorized.");
  const slug=ctx.match.trim();
  if(!slug || !/^[a-zA-Z0-9-]+$/.test(slug)) return ctx.reply("Usage: /whseries <series-slug>");
  try {
    const series=await watchHentai.series(slug);
    const episodes=series.episodes.slice(0,30).map(ep=>String(ep.number)+". "+ep.title+"\n/test watchhentai:"+ep.slug);
    const photoCaption=[
      "<b>"+escapeHtmlLimit(series.title,150)+"</b>",
      series.synopsis ? escapeHtmlLimit(series.synopsis.replace(/\s+/g," ").trim(),360) : "",
      series.genres.length ? "<b>Genres:</b> "+escapeHtmlLimit(series.genres.join(", "),120) : "",
      "<b>Episodes:</b> "+series.episodes.length
    ].filter(Boolean).join("\n\n").slice(0,950);
    if(series.poster && /^https:\/\//i.test(series.poster)) await ctx.replyWithPhoto(series.poster,{caption:photoCaption,parse_mode:"HTML"});
    else await ctx.reply(photoCaption,{parse_mode:"HTML"});
    // Episode commands are separate messages, never appended to the photo caption.
    const episodeLines=episodes.length ? episodes : ["No episode links were returned by the provider."];
    let chunk="";
    for(const line of episodeLines){const next=chunk ? chunk+"\n\n"+line : line;if(next.length>3500 && chunk){await ctx.reply(chunk);chunk=line;}else chunk=next;}
    if(chunk) await ctx.reply(chunk);
  } catch(error) { return ctx.reply("WatchHentai series lookup failed: "+String(error).slice(0,500)); }
});
bot!.command("start",ctx=>ctx.reply("Uploader ready. Providers: WatchHentai, Hanime and HentaiHaven. Commands: /whsearch, /whseries, /whchannel, /map, /test, /setlogchannel, /status."));
bot!.command("map",async ctx=>{
  if(!isAdmin(ctx)) return ctx.reply("Not authorized.");
  const parts=ctx.match.trim().split(/\s+/);
  if(parts.length!==2) return ctx.reply("Usage: /map <provider:episode-slug> <channel-id>");
  const [slug,channelId]=parts;
  if(!slug.startsWith("watchhentai:")&&!slug.startsWith("hanime:")&&!slug.startsWith("hh:")) return ctx.reply("Use watchhentai:<episode-slug>, hanime:<slug> or hh:<base64-episode-id>.");
  await mappings.updateOne({slug},{ $set:{slug,channelId,updatedAt:new Date()} },{upsert:true});
  await log(slug,"destination_mapped",{channelId});
  return ctx.reply("Mapped "+slug+" to "+channelId);
});
bot!.command("test",async ctx=>{
  if(!isAdmin(ctx)) return ctx.reply("Not authorized.");
  const key=ctx.match.trim();
  if(!key||/\s/.test(key)) return ctx.reply("Usage: /test <watchhentai:episode-slug OR hanime:slug OR hh:episode-id>");
  await ctx.reply("Resolving provider source, downloading the video, checking its format, and uploading…");
  try { await uploadEpisode(key,ctx.from.id); await ctx.reply("Upload completed successfully."); }
  catch(error) { await ctx.reply("Upload failed: "+String(error).slice(0,700)); }
});
bot!.command("resend",async ctx=>{
  if(!isAdmin(ctx)) return ctx.reply("Not authorized.");
  const key=ctx.match.trim();
  if(!key||/\\s/.test(key)||! /^(watchhentai:|hanime:|hh:)/.test(key)) return ctx.reply("Usage: /resend <watchhentai:episode-slug OR hanime:slug OR hh:episode-id>");
  await ctx.reply("Intentional resend requested. Existing duplicate protection remains enabled for normal uploads.");
  try { await uploadEpisode(key,ctx.from.id,true); await ctx.reply("Resend completed successfully."); }
  catch(error) { await ctx.reply("Resend failed: "+String(error).slice(0,700)); }
});
bot!.command("setlogchannel",async ctx=>{
  if(!isAdmin(ctx)) return ctx.reply("Not authorized.");
  const channelId=String(ctx.match || "").trim().replace(/^<|>$/g,"");
  if(!channelId) {
    const current=await settings.findOne({key:"log_channel"});
    return ctx.reply("Usage: /setlogchannel <@channelusername or -100...>\nCurrent log channel: "+String(current?.value || process.env.LOG_CHANNEL_ID || process.env.LOG_CHANNEL || "not set"));
  }
  if(!/^(?:@?[A-Za-z0-9_]{5,}|-100\d+)$/.test(channelId)) return ctx.reply("Use a public channel @username or numeric -100... channel ID.");
  await settings.updateOne({key:"log_channel"},{$set:{key:"log_channel",value:channelId,updatedAt:new Date()}},{upsert:true});
  try {
    await bot!.api.sendMessage(channelId,"<b>Uploader log channel connected.</b> Episode status updates will appear here.",{parse_mode:"HTML"});
    await log("settings","log_channel_configured",{channelId});
    return ctx.reply("Log channel saved and test message sent.");
  } catch(error) {
    return ctx.reply("Saved the channel, but Telegram could not send a test message. Add the bot as an admin with permission to post. Error: "+String(error).slice(0,300));
  }
});
bot!.command("status",async ctx=>{
  if(!isAdmin(ctx)) return ctx.reply("Not authorized.");
  const recent=await jobs.find({}).sort({updatedAt:-1}).limit(10).toArray();
  return ctx.reply(recent.length?recent.map(x=>String(x.slug)+" — "+String(x.status)).join("\n"):"No upload jobs recorded.");
});
function describeError(error: unknown) {
  const e = error instanceof Error ? error : new Error(String(error));
  const detail = e as Error & { code?: unknown; cause?: unknown; syscall?: unknown; hostname?: unknown };
  return {
    name: e.name,
    message: e.message,
    code: detail.code == null ? undefined : String(detail.code),
    syscall: detail.syscall == null ? undefined : String(detail.syscall),
    hostname: detail.hostname == null ? undefined : String(detail.hostname),
    cause: detail.cause instanceof Error ? { name: detail.cause.name, message: detail.cause.message } : detail.cause == null ? undefined : String(detail.cause),
    stack: e.stack
  };
}
async function connectDatabase() {
  let attempt = 0;
  while (true) {
    attempt += 1;
    try {
      console.log("[worker] startup phase: mongodb_connect", { attempt });
      await client.connect();
      console.log("[worker] startup phase: mongodb_indexes");
      await mappings.createIndex({slug:1},{unique:true});
      await jobs.createIndex({slug:1},{unique:true});
      await logs.createIndex({slug:1,at:-1});
      console.log("[worker] MongoDB connected and indexes ready");
      return;
    } catch (error) {
      console.error("[worker] MongoDB startup failed; worker will remain alive and retry", {
        attempt,
        error: describeError(error)
      });
      await sleep(Math.min(30000, 1000 * Math.pow(2, Math.min(attempt - 1, 5))));
    }
  }
}
async function main(){
  await connectDatabase();
  console.log("[worker] startup phase: telegram_polling");
  console.log("[worker] Telegram worker starting", {
    adminCount: admins.size,
    ffmpegAvailable: Boolean(ffmpegPath),
    mongoConfigured: Boolean(mongoUrl),
  });
  let attempt = 0;
  while (true) {
    try {
      console.log("[worker] starting Telegram long polling", { attempt: attempt + 1 });
      await bot!.start({
        onStart: (info) => console.log("[worker] Telegram polling connected", { username: info.username }),
      });
      // bot.start() normally runs until stopped. If it returns, restart polling.
      console.warn("[worker] Telegram polling stopped unexpectedly; restarting");
      attempt = 0;
    } catch (error) {
      attempt += 1;
      console.error("[worker] Telegram polling failed; worker will retry", {
        attempt,
        error: describeError(error),
      });
      try { await bot!.stop(); } catch { /* polling may already be stopped */ }
      await sleep(Math.min(60000, 2000 * Math.pow(2, Math.min(attempt - 1, 5))));
    }
  }
}
main().catch(error=>{
  console.error("[worker] fatal startup failure:", JSON.stringify(describeError(error)));
  console.error(error);
  // Do not mask the original stack; Heroku will restart only on an unrecoverable startup failure.
  process.exitCode = 1;
});
