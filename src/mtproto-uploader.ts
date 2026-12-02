import { Api, TelegramClient } from "teleproto";
import { StringSession } from "teleproto/sessions";

let clientPromise: Promise<TelegramClient> | undefined;
let uploadQueue: Promise<unknown> = Promise.resolve();

function getConfig() {
  const apiId = Number(process.env.TELEGRAM_USER_API_ID || process.env.API_ID || "");
  const apiHash = process.env.TELEGRAM_USER_API_HASH || process.env.API_HASH || "";
  const session = process.env.TELEGRAM_USER_SESSION || "";
  if (!Number.isSafeInteger(apiId) || apiId <= 0 || !apiHash || !session) {
    throw new Error("Large-file user-session upload is not configured. Set TELEGRAM_USER_API_ID, TELEGRAM_USER_API_HASH and TELEGRAM_USER_SESSION in Heroku Config Vars.");
  }
  return { apiId, apiHash, session };
}

/** Reuse one authorized MTProto connection for all large uploads in this dyno. */
export async function getUserUploader(): Promise<TelegramClient> {
  if (!clientPromise) {
    clientPromise = (async () => {
      const { apiId, apiHash, session } = getConfig();
      const telegramSession = new StringSession(session);
      await telegramSession.load();

      // A saved StringSession contains its own DC endpoint. Teleproto therefore
      // follows that saved address even when useIPV6=false. Heroku cannot route
      // this app's IPv6 DC endpoint, so normalize the saved endpoint to Telegram's
      // current production IPv4 bootstrap address for the SAME DC. setDC changes
      // only the address/port/DC metadata; it does not discard the saved auth key.
      // After connecting, Teleproto can refresh/rotate endpoints from help.getConfig.
      const ipv4SeedByDc: Record<number, string> = {
        1: "149.154.175.50",
        2: "149.154.167.50",
        3: "149.154.175.100",
        4: "149.154.167.91",
        5: "149.154.171.5",
      };
      const dcId = telegramSession.dcId;
      const ipv4Seed = ipv4SeedByDc[dcId];
      if (!ipv4Seed) {
        throw new Error("Unsupported Telegram production data-centre ID in session: " + dcId);
      }
      const savedAddress = telegramSession.serverAddress;
      telegramSession.setDC(dcId, ipv4Seed, 443);
      console.log("[mtproto] normalized saved Telegram DC endpoint", {
        dcId,
        from: savedAddress.includes(":") ? "IPv6" : "IPv4",
        to: "IPv4 seed",
      });

      const client = new TelegramClient(telegramSession, apiId, apiHash, {
        useIPV6: false,
        connectionRetries: 5,
        retryDelay: 1000,
        autoReconnect: true,
        entityCache: { max: 256, ttl: 30 * 60 * 1000 },
      });
      // Teleproto exposes a supported top-level transport/reconnect error hook.
      // Attach it before connect so socket failures are reported with their
      // original details and do not escape an internal client callback.
      client.onError = async error => {
        const detail = error as NodeJS.ErrnoException;
        console.error("[mtproto] client transport error", {
          name: detail?.name || "Error",
          message: detail?.message || String(error),
          code: detail?.code || null,
          syscall: detail?.syscall || null,
          stack: detail?.stack || null,
        });
      };
      await client.connect();
      if (!(await client.checkAuthorization())) {
        await client.disconnect().catch(() => undefined);
        throw new Error("The Telegram user session is not authorized. Generate a fresh session for the separate upload account.");
      }
      // Populate peer cache for Bot-API-style channel IDs (-100...) from MongoDB.
      await client.getDialogs({ limit: 100 });
      const me = await client.getMe();
      console.log("[mtproto] user-session uploader connected", { id: String((me as any)?.id || ""), username: (me as any)?.username || "no-username" });
      return client;
    })().catch(error => {
      clientPromise = undefined;
      throw error;
    });
  }
  return clientPromise;
}

export async function sendLargeVideoWithUserSession(args: {
  chatId: string;
  file: string;
  caption: string;
  thumbnail?: string;
  onProgress: (current: number, total: number) => void;
  forceDocument?: boolean;
}) {
  const task = uploadQueue.then(async () => {
    const client = await getUserUploader();
    const entity = await client.getInputEntity(args.chatId);
    return client.sendFile(entity, {
      file: args.file, caption: args.caption, parseMode: "html",
      supportsStreaming: !args.forceDocument, forceDocument: Boolean(args.forceDocument), workers: 1,
      ...(args.thumbnail ? { thumb: args.thumbnail } : {}),
      progressCallback: (sent: number, total: number) => args.onProgress(Number(sent) || 0, Number(total) || 0),
    });
  });
  // Keep one MTProto upload active at a time on small Heroku dynos.
  uploadQueue = task.then(() => undefined, () => undefined);
  return task;
}


/**
 * Create a dedicated broadcast channel with the existing authenticated user
 * session, invite the Bot API account, grant only the permissions required for
 * episode posting, and return a private invite link.
 */
export async function createAnimeChannel(args: {
  title: string;
  about: string;
  botUsername: string;
}): Promise<{ channelId: string; inviteLink: string }> {
  const task = uploadQueue.then(async () => {
    const client = await getUserUploader();
    const channel = await client.createChannel({
      title: args.title.slice(0, 128),
      about: args.about.slice(0, 255),
    });
    const channelId = String(await client.getPeerId(channel));
    try {
      const channelPeer = await client.getInputEntity(channel);
      const botPeer = await client.getInputEntity(args.botUsername.replace(/^@/, ""));
      await client.invoke(new Api.channels.InviteToChannel({
        channel: channelPeer,
        users: [botPeer as any],
      }));
      await client.editAdmin(channelPeer, botPeer, {
        postMessages: true,
        editMessages: true,
        deleteMessages: true,
        inviteUsers: true,
        rank: "Uploader",
      });
      const exported = await client.exportChatInvite(channelPeer, {
        title: "HanimeNew - " + args.title.slice(0, 100),
      });
      const inviteLink = "link" in exported && typeof exported.link === "string" ? exported.link : "";
      if (!inviteLink) throw new Error("Teleproto did not return an exported invite link.");
      return { channelId, inviteLink };
    } catch (error) {
      throw new Error("Channel " + channelId + " was created, but inviting/promoting the bot or creating its invite link failed: " + String(error));
    }
  });
  uploadQueue = task.then(() => undefined, () => undefined);
  return task;
}
