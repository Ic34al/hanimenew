import sharp from "sharp";

type EpisodeCardData = {
  title: string;
  synopsis?: string;
  genres?: string[];
  poster?: string;
  episode?: string;
  season?: string;
  year?: string | number;
  studio?: string;
  totalEpisodes?: string | number;
  status?: string;
  rating?: number;
};

const esc = (value: string) => value
  .replace(/&/g, "&amp;")
  .replace(/</g, "&lt;")
  .replace(/>/g, "&gt;")
  .replace(/"/g, "&quot;")
  .replace(/'/g, "&apos;");

function wrapWords(value: string, maxChars: number, maxLines: number): string[] {
  const words = value.trim().split(/\s+/).filter(Boolean);
  const lines: string[] = [];
  let line = "";
  for (const word of words) {
    const next = line ? line + " " + word : word;
    if (next.length > maxChars && line) {
      lines.push(line);
      line = word;
    } else line = next;
    if (lines.length === maxLines) break;
  }
  if (line && lines.length < maxLines) lines.push(line);
  if (lines.length === maxLines && words.join(" ").length > lines.join(" ").length) {
    lines[maxLines - 1] = lines[maxLines - 1].replace(/[.,;:]?$/, "…");
  }
  return lines;
}

function fitMetadataText(value: string, maxWidth: number, baseFont = 18): { text: string; fontSize: number } {
  const clean = value.trim().replace(/\\s+/g, " ");
  if (!clean) return { text: "—", fontSize: baseFont };
  // Reserve a little safety margin for font-rendering differences so values never
  // touch a divider or escape the rounded metadata panel.
  const safeWidth = Math.max(40, maxWidth - 10);
  const estimatedWidth = (text: string, fontSize: number) => text.length * fontSize * 0.56;
  let fontSize = baseFont;
  while (fontSize > 11 && estimatedWidth(clean, fontSize) > safeWidth) fontSize -= 1;
  if (estimatedWidth(clean, fontSize) <= safeWidth) return { text: clean, fontSize };
  const maxChars = Math.max(4, Math.floor(safeWidth / (fontSize * 0.56)) - 1);
  return { text: clean.slice(0, maxChars).trimEnd() + "…", fontSize };
}

export async function createEpisodeCard(
  data: EpisodeCardData,
  fullPath: string,
  thumbPath: string,
): Promise<void> {
  // Render the existing 16:9 design at native 1080p. The SVG viewBox below
  // keeps every existing layout coordinate aligned while increasing output detail.
  const width = 1920;
  const height = 1080;
  // All drawing coordinates stay on the original 1280x720 design grid.
  // Sharp scales this grid uniformly to the 1920x1080 output.
  const layoutWidth = 1280;
  const layoutHeight = 720;
  const outputScale = width / layoutWidth;
  const posterWidth = 500;
  const posterPixelWidth = Math.round(posterWidth * outputScale);
  let poster: Buffer | undefined;

  if (data.poster && /^https:\/\//i.test(data.poster)) {
    try {
      const response = await fetch(data.poster, { signal: AbortSignal.timeout(12000) });
      if (!response.ok) throw new Error("Poster request returned HTTP " + response.status);
      const bytes = Buffer.from(await response.arrayBuffer());
      if (bytes.length === 0 || bytes.length >= 15 * 1024 * 1024) {
        throw new Error("Poster image is empty or exceeds the 15 MiB safety limit");
      }
      // Validate the bytes before adding the poster layer. A broken/HTML poster
      // response must never prevent the rest of the episode card from rendering.
      const imageInfo = await sharp(bytes, { limitInputPixels: 40_000_000 }).metadata();
      if (!imageInfo.width || !imageInfo.height || !imageInfo.format) {
        throw new Error("Poster response is not a supported image");
      }
      poster = bytes;
    } catch (error) {
      poster = undefined;
      console.warn("[card] poster unavailable; using built-in poster fallback:", String(error));
    }
  }

  const titleRaw = String(data.title || "H-Anime").trim().replace(/\b[a-z]/g, letter => letter.toUpperCase()).slice(0, 100);
  // Keep the title visually tied to the divider: centered in a fixed title band,
  // with a smaller two-line treatment only when the title genuinely needs it.
  const rightTitleLines = wrapWords(titleRaw, 28, 2);
  const rightLongest = Math.max(1, ...rightTitleLines.map(line => line.length));
  // Keep the title in its own band below the navigation and close to (but clear of)
  // the purple divider. Long titles shrink and wrap instead of colliding with either.
  const rightTitleFont = Math.max(24, Math.min(40, Math.floor(650 / (rightLongest * 0.59))));
  const rightTitleLineHeight = Math.round(rightTitleFont * 1.02);
  const rightTitleStartY = rightTitleLines.length > 1 ? 123 : 164;
  const rightTitleSvg = rightTitleLines.map((line, index) =>
    '<text x="552" y="' + (rightTitleStartY + index * rightTitleLineHeight) + '" font-size="' + rightTitleFont + '" font-weight="900" fill="#21103e">' + esc(line) + '</text>'
  ).join("");
  const leftTitleLines = wrapWords(titleRaw, 25, 3);
  const leftLongest = Math.max(1, ...leftTitleLines.map(line => line.length));
  const leftTitleFont = Math.max(20, Math.min(36, Math.floor(430 / (leftLongest * 0.62))));
  const leftTitleLineHeight = Math.round(leftTitleFont * 1.12);
  const leftTitleStartY = 610 - (leftTitleLines.length - 1) * leftTitleLineHeight;
  const leftTitleSvg = leftTitleLines.map((line, index) =>
    '<text x="250" y="' + (leftTitleStartY + index * leftTitleLineHeight) + '" text-anchor="middle" font-family="Arial,sans-serif" font-size="' + leftTitleFont + '" font-weight="900" fill="#fff" stroke="#160e22" stroke-width="4" paint-order="stroke">' + esc(line) + '</text>'
  ).join("");
  const season = esc((data.season || "SEASON 1").toUpperCase().slice(0, 18));
  const episodeDigits = String(data.episode || "").match(/\d+/)?.[0] || "01";
  const episode = esc(("EPISODE " + episodeDigits.padStart(2, "0")).toUpperCase());
  const synopsisRaw = (data.synopsis || "Episode details unavailable.")
    .replace(/\s+/g, " ").trim().slice(0, 420);
  const synopsisLines = wrapWords(synopsisRaw, 48, 3);
  const synopsisSvg = synopsisLines.map((line, index) =>
    `<text x="552" y="${320 + index * 35}" font-size="21" fill="#17142b">${esc(line)}</text>`
  ).join("");
  const genres = (data.genres || []).map(x => x.trim()).filter(Boolean).slice(0, 4);
  const genreWidths = genres.map(g => Math.min(190, Math.max(104, g.length * 13 + 42)));
  let genreX = 552;
  const genreSvg = genres.map((genre, index) => {
    const w = genreWidths[index];
    const x = genreX;
    genreX += w + 14;
    return `<rect x="${x}" y="630" width="${w}" height="38" rx="19" fill="#7022b8"/><text x="${x + w / 2}" y="655" text-anchor="middle" font-size="17" font-weight="bold" fill="#fff">${esc(genre.slice(0, 16))}</text>`;
  }).join("");

  const episodeNumber = episode.match(/\d+/)?.[0] || episode;
  const year = esc(data.year == null ? "" : String(data.year).slice(0, 8));
  const studioFit = fitMetadataText(data.studio || "", 150, 18);
  const studio = esc(studioFit.text);
  const totalEpisodes = esc(data.totalEpisodes == null ? "" : String(data.totalEpisodes).slice(0, 8));
  const statusFit = fitMetadataText(data.status || "", 120, 18);
  const status = esc(statusFit.text);
  const rating = Number.isFinite(data.rating) && Number(data.rating) > 0 ? Number(data.rating).toFixed(1) + "/10" : "";

  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 1280 720" preserveAspectRatio="xMidYMid meet">
    <defs>
      <linearGradient id="panel" x1="0" y1="0" x2="1" y2="1"><stop stop-color="#fff"/><stop offset="1" stop-color="#f4efff"/></linearGradient>
      <linearGradient id="purple" x1="0" y1="0" x2="1" y2="0"><stop stop-color="#5513a8"/><stop offset="1" stop-color="#8c28c7"/></linearGradient>
      <linearGradient id="shade" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#000" stop-opacity="0"/><stop offset="1" stop-color="#000" stop-opacity=".78"/></linearGradient>
    </defs>
    <rect x="${posterWidth}" y="0" width="${layoutWidth - posterWidth}" height="${layoutHeight}" fill="url(#panel)"/>
    <rect x="${posterWidth}" y="0" width="${layoutWidth - posterWidth}" height="9" fill="#7622bd"/>
    <rect x="0" y="0" width="${posterWidth}" height="${layoutHeight}" fill="#33214c" opacity=".08"/>
    <rect x="30" y="28" width="270" height="54" rx="27" fill="#08070b"/>
    <text x="58" y="64" font-family="Arial,sans-serif" font-size="27" font-weight="900" fill="#fff">H-ANIME</text>
    <text x="211" y="64" font-family="Arial,sans-serif" font-size="22" font-weight="900" fill="#f04b9b">STREAM</text>
    <rect x="0" y="520" width="500" height="200" fill="url(#shade)"/>
    <rect x="42" y="652" width="416" height="50" rx="8" fill="#100d18" opacity=".72"/>
    <text x="250" y="686" text-anchor="middle" font-family="Arial,sans-serif" font-size="25" font-weight="900" fill="#fff">${season} <tspan fill="#ed55a0">•</tspan> <tspan fill="#ed55a0">${episode}</tspan></text>

    <g font-family="Arial,sans-serif">
      <text x="552" y="67" font-size="24" font-weight="900" fill="#111">H-ANIME <tspan fill="#ed4c98">/ STREAM</tspan></text>
      <text x="1040" y="67" text-anchor="middle" font-size="19" font-weight="bold" fill="#171323">HOME</text>
      <text x="1195" y="67" text-anchor="middle" font-size="19" font-weight="bold" fill="#171323">LIBRARY</text>
      ${rightTitleSvg}
      <rect x="552" y="190" width="670" height="5" rx="3" fill="url(#purple)"/>
      <rect x="552" y="204" width="190" height="52" rx="26" fill="url(#purple)"/>
      <text x="647" y="238" text-anchor="middle" font-size="21" font-weight="900" fill="#fff">${season}</text>
      <rect x="758" y="204" width="230" height="52" rx="26" fill="#fff" stroke="#6220a8" stroke-width="2"/>
      <text x="873" y="238" text-anchor="middle" font-size="21" font-weight="900" fill="#24133d">${episode}</text>
      <rect x="1095" y="204" width="125" height="52" rx="26" fill="#fff" stroke="#7622bd" stroke-width="2"/>
      <text x="1157" y="238" text-anchor="middle" font-size="22" font-weight="900" fill="#7622bd">HD</text>
      <text x="552" y="286" font-size="24" font-weight="900" fill="#7022b8">Synopsis</text>
      ${synopsisSvg}
      <rect x="552" y="420" width="280" height="54" rx="27" fill="url(#purple)"/>
      <text x="692" y="455" text-anchor="middle" font-size="23" font-weight="900" fill="#fff">▶  WATCH NOW</text>
      <circle cx="880" cy="447" r="27" fill="#fff" stroke="#7022b8" stroke-width="2"/>
      <text x="880" y="457" text-anchor="middle" font-size="29" fill="#7022b8">☆</text>
      <rect x="535" y="495" width="690" height="76" rx="16" fill="#f0e9fb" stroke="#e0d3f1"/>
      <line x1="705" y1="506" x2="705" y2="560" stroke="#c8b5dc"/>
      <line x1="895" y1="506" x2="895" y2="560" stroke="#c8b5dc"/>
      <line x1="1065" y1="506" x2="1065" y2="560" stroke="#c8b5dc"/>
      <text x="560" y="526" font-size="16" fill="#5e5270">YEAR</text><text x="560" y="553" font-size="20" font-weight="bold" fill="#171323">${year || "—"}</text>
      <text x="725" y="526" font-size="16" fill="#5e5270">STUDIO</text><text x="725" y="553" font-size="${studioFit.fontSize}" font-weight="bold" fill="#171323">${studio}</text>
      <text x="915" y="526" font-size="16" fill="#5e5270">EPISODES</text><text x="915" y="553" font-size="20" font-weight="bold" fill="#171323">${totalEpisodes || "—"}</text>
      <text x="1085" y="526" font-size="16" fill="#5e5270">STATUS</text><text x="1085" y="553" font-size="${statusFit.fontSize}" font-weight="bold" fill="#171323">${status}</text>\n      <text x="552" y="590" font-size="16" font-weight="bold" fill="#5e5270">${rating ? "RATING " + rating : ""}</text>
      <text x="552" y="610" font-size="22" font-weight="900" fill="#7022b8">◆  Genres</text>
      ${genreSvg}
    </g>
  </svg>`;

  const base = sharp({ create: { width, height, channels: 3, background: "#f4efff" } });
  const layers: sharp.OverlayOptions[] = [];
  if (poster) {
    layers.push({
      input: await sharp(poster).rotate().resize(posterPixelWidth, height, { fit: "cover", position: "centre", kernel: sharp.kernel.lanczos3 }).sharpen({ sigma: 0.8 }).jpeg({ quality: 100, chromaSubsampling: "4:4:4" }).toBuffer(),
      left: 0,
      top: 0,
    });
  } else {
    const fallback = Buffer.from(`<svg xmlns="http://www.w3.org/2000/svg" width="500" height="720"><defs><linearGradient id="p" x2="1" y2="1"><stop stop-color="#b58bd7"/><stop offset="1" stop-color="#39205b"/></linearGradient></defs><rect width="500" height="720" fill="url(#p)"/><text x="250" y="350" text-anchor="middle" font-family="Arial" font-size="34" font-weight="bold" fill="#fff">H-ANIME</text></svg>`);
    layers.push({ input: fallback, left: 0, top: 0 });
  }
  layers.push({ input: Buffer.from(svg), left: 0, top: 0 });
  // Keep the card's full 1920x1080 resolution for the channel post.
  await base.composite(layers).jpeg({ quality: 96, chromaSubsampling: "4:4:4", mozjpeg: true }).toFile(fullPath);
  // Telegram requires a JPEG thumbnail no larger than 320x320 and 200 KB.
  // Keep the high-resolution episode card untouched; compress only this separate
  // upload thumbnail and verify its size before the caller hands it to Telegram.
  let thumbBytes = Buffer.alloc(0);
  for (const quality of [82, 72, 62, 52, 42]) {
    thumbBytes = await sharp(fullPath)
      .resize(320, 180, { fit: "cover", withoutEnlargement: true })
      .jpeg({ quality, mozjpeg: true, chromaSubsampling: "4:2:0" })
      .toBuffer();
    if (thumbBytes.length < 190 * 1024) break;
  }
  if (thumbBytes.length === 0 || thumbBytes.length >= 200 * 1024) {
    throw new Error("Could not create a Telegram-compatible thumbnail below 200 KB");
  }
  await sharp(thumbBytes).jpeg().toFile(thumbPath);
}
