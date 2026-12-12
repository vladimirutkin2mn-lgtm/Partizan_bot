# Connect results

In the customer workspace, open **Results → Connect results**, choose the product destination and select the goal. The project owner can skip this connection and keep using acquisition links and activity history.

| Destination | One-time customer action | Evidence in Results |
| --- | --- | --- |
| Website with GA4 or Yandex Metrica | Authorize read-only reporting, then enter the property or counter and an existing event or goal. Use the Partizan-tagged URL in the placement. | The provider’s last 30 days of goal completions, grouped by tagged traffic source. Refresh imports a new snapshot. |
| Website sending events | Give the developer the integration instructions and a product-specific key. Preserve the campaign attribution value from the landing URL through the conversion. | Confirmed registrations, activations or payments for the selected goal. |
| Telegram bot | Supply the ordinary bot URL. The existing bot handler reads the argument to /start, saves it for later goals if needed, and reports the selected event with the event key. | Bot starts, activations or payments by originating platform. The Partizan test deep link checks that the argument survives a real launch. |
| Telegram group or channel | Make the dedicated measurement bot an administrator with invite rights, choose the managed chat and create a source link. | Confirmed first joins through those links. Direct public joins cannot be attributed. See [Telegram setup](RESULTS_TELEGRAM_MEMBERSHIP.md). |

The owner sees the event key only when creating or replacing it. The customer should store it on their server. The developer can repeat a delivery safely by reusing the original event ID. The test endpoint verifies the connection independently of campaign scheduling. A real conversion requires a valid attribution reference for the same product. The counts begin with the selected goal configuration.

For the FemDom pilot, use the existing Telegram profile route. Choose **Telegram bot → Bot start**, integrate the bot's existing handler, open the test link from Results, press Start, and refresh the status. The first genuine launch from a tagged placement should appear separately under Telegram. A shared profile link identifies that profile's route. Individual comments that point readers to the same profile share that source.


The connection panel shows the saved product link, the current Meta draft destination
when present, and the saved measurement goal. Telegram invites appear by type
without their private token. A mismatch prompts the owner to check the destination
and goal. Changes require the existing goal form. When the destination changes,
a previous Meta draft can require preparation again from channel settings. Test verification and live
server deliveries are displayed separately from provider reports.


## Deployment and acceptance

The API and workspace serve the customer connection and server-to-server events. Website OAuth needs HTTPS, the provider’s client credentials and a stable provider-secret encryption key. Register each provider’s exact callback URL from the [environment example](../.env.example). Telegram membership requires the dedicated bot, its username and webhook secret. Entering these values in a local test fixture does not establish a production connection.

Check with an owner account, a fresh test delivery and one consenting real user or an authorized provider report. Confirm the chosen goal, source, timestamp, duplicate handling and isolation from other projects. Provider summaries, Telegram invite counts and first-party event counts can cover overlapping users. The workspace presents each source separately.
