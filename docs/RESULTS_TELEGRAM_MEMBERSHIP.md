# Telegram group and channel results

The Results connection supports a dedicated Bot API bot for people joining a group or subscribing to a channel. It works with private and public chats. Each project binds one chat. A project can create a separate invite link per source (Telegram, Meta, other). A placement can use the invite directly or send the visitor through a Partizan tracking link that resolves to it. Partizan may reuse an existing invite when the project, chat type, verified public username and source match.

## Customer setup

1. Give the Partizan measurement bot administrator access to the intended group or channel with permission to invite users. The account performing setup also needs authority to invite members.
2. In the project, choose Telegram group or Telegram channel, then open the private connection link. It expires in 15 minutes. Keep it private.
3. Press Start and use the Telegram chat picker. The bot checks the selected chat type and both accounts’ current permissions with Telegram. Return to the workspace and refresh the connection.
4. Create an invite link for each traffic source. Use it in that source’s placements. For a private destination without a public username, copy the invite directly. An opening or pending join request does not establish membership. The first delivered, confirmed membership transition per person in this project counts once. Leaving and rejoining through a different source does not add a second acquisition.

Ordinary public joins, other administrators’ invite links, and historical joins do not have this attribution. A reused or forwarded invite link retains its original source. Link-level attribution does not identify a campaign within a source, a purchase, retention, or a particular ad click. Telegram administrators can revoke a link or remove the bot in Telegram to stop future use. In this version the project binding is fixed, and a revoked link cannot be regenerated in the workspace.

Without the measurement bot, a chat administrator can create a named invite link per source in Telegram and review the people who joined through each link there. Those figures are not imported into Partizan.

## Deployment

Use a **dedicated** bot created for membership measurement. Its Telegram update stream is independent of a customer’s product bot and the publishing account. Configure the API service with the following environment variables.

| Name | Value |
| --- | --- |
| `RESULTS_TELEGRAM_BOT_TOKEN` | Dedicated BotFather bot token |
| `RESULTS_TELEGRAM_BOT_USERNAME` | Registered username of that same bot |
| `RESULTS_TELEGRAM_WEBHOOK_SECRET` | Independent, randomly generated secret made from Telegram’s allowed alphanumeric characters, hyphens and underscores |

Use durable runtime storage. Register a Bot API `setWebhook` request for the dedicated token with these fields, substituting the production API origin and the configured secret. This is a one-time operator action after the public HTTPS endpoint is deployed.

```json
{
  "url": "https://YOUR_API_ORIGIN/webhooks/results-telegram-membership",
  "secret_token": "YOUR_WEBHOOK_SECRET",
  "allowed_updates": ["message", "chat_member"]
}
```

Check `getWebhookInfo` for the expected URL, update types and delivery errors. Complete one private chat selection and have a fresh, consenting member join through a test project's invite. Confirm the per-source number advances exactly once. Telegram updates are time-limited, so delayed setup or a prolonged outage can cause gaps.

Customer endpoints use the existing project session and ownership checks. The webhook requires Telegram's secret header. It never accepts a project or source from a joining user. The server matches the exact bot-generated invite and chat to their project. The deduplication ledger stores a project-salted HMAC of the Telegram user ID, source and join time. It does not store member usernames, Telegram profiles or message contents. The same chat can appear in separate authorized projects; each gets its own links and results.

[Telegram chat selection](https://core.telegram.org/bots/api#keyboardbuttonrequestchat) · [Invite links](https://core.telegram.org/bots/api#createchatinvitelink) · [Membership updates](https://core.telegram.org/bots/api#chatmemberupdated) · [Webhook configuration](https://core.telegram.org/bots/api#setwebhook)
