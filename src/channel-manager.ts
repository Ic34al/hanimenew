import { Api, type TelegramClient } from "teleproto";

/**
 * Creates a broadcast channel using the already-authenticated Teleproto user
 * session. The caller owns persistence so the upload worker's mapping schema
 * remains the source of truth.
 */
export async function createManagedChannel(args: {
  client: TelegramClient;
  title: string;
  about: string;
  botUsername: string;
}): Promise<{ channelId: string; inviteLink: string }> {
  const title = args.title.replace(/\s+/g, " ").trim().slice(0, 120);
  if (!title) throw new Error("A channel title is required.");
  const username = args.botUsername.replace(/^@/, "").trim();
  if (!username) throw new Error("The bot username could not be resolved.");

  const channel = await args.client.createChannel({
    title,
    about: args.about.slice(0, 255),
    megagroup: false,
  });

  // Teleproto's getPeerId returns Bot-API-style IDs (-100...) by default,
  // which are the same IDs consumed by the existing upload mapping/uploader.
  const channelId = String(await args.client.getPeerId(channel));
  const channelPeer = await args.client.getInputEntity(channel);
  const botPeer = await args.client.getInputEntity(username);

  // Invite the existing bot account through Telegram's MTProto method, then
  // grant only the posting permission required by the current upload flow.
  await args.client.invoke(new Api.channels.InviteToChannel({
    channel: channelPeer,
    users: [botPeer as Api.TypeInputUser],
  }));
  await args.client.editAdmin(channel, botPeer, {
    postMessages: true,
    inviteUsers: true,
    rank: "Uploader",
  });

  const invite = await args.client.exportChatInvite(channel, { title: "HanimeNew channel" });
  const inviteLink = String((invite as any)?.link || "");
  if (!/^https:\/\//i.test(inviteLink)) {
    throw new Error("Telegram created the channel but did not return a valid invite link.");
  }

  return { channelId, inviteLink };
}
