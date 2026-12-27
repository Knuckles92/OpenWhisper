# Remote engine

Run speech transcription (and optional AI features) on one computer—such as a desktop with a GPU—and share it with your other computers over your local network or Tailscale.

## Pairing a host and client

1. **On the host:** Open **Settings → Dictation → Remote engine**, choose **Share this computer**, and turn on **Share this computer's engine**. Allow OpenWhisper through the firewall if Windows asks.
2. **On the client:** Open the same page, choose **Use another computer**, find the host on your network or tailnet, and click **Connect**. Compare the six-digit code on both screens, then click **Allow** on the host only if they match.
   - If the host isn't listed automatically, choose **Enter an address** on the client and **Add a computer** on the host, which shows a pairing code.
   - You can also pair directly from Quick Record by selecting **Remote computer** before pairing.
3. **Start using it:** Under **Which computer does each job?**, switch Dictation, Meetings or an AI feature to the host, or click **Send all**. You can also select **Remote computer** as your recording engine on Quick Record.

The host's selected engine handles transcription. Traffic is encrypted and limited to paired computers; revoke access any time under **Paired computers**.

## Choosing which computer does each job

Each row on the client's page is one job, with a switch between **This computer** and the host. The line under its name is the engine or provider doing it now.

- **Meetings** use the same engine as dictation until you switch them separately.
- **AI features** appear when the host offers them. The end of the list names the ones it doesn't. If the host stops offering one you send there, the row stays with a warning so you can move it back.
- **Records** can stay here, move to the host, or be kept on both.

Switching a job back to **This computer** restores what it used before: the same dictation engine, or the same AI provider. If the feature was off, it goes back to off.

The wire at the top shows the connection. If the host can't be reached, click the wire to try again. **⋯** has the host's models, its name, a connection check, and **Forget host**.

## Viewing stats across computers

Open **Stats** and choose a source.

- **This computer** shows personal usage saved on this device.
- **Connected host** shows work your paired host has handled for all its clients. Choose **Week**, **Month**, or **All time**. The charts use the host’s local time. Open this view again or click **Refresh** for new totals.
- **Hosting** shows work this computer has handled for other devices. This view includes local host controls and is available on computers that support hosting.

Both computers need a version of OpenWhisper that supports **Connected host**, and the host must be sharing. Any paired device can read the report. The totals include all clients, even when only the busiest six appear in the breakdown. Transcripts, device IDs, and storage details stay out of the report. Only the host can reset its counts.

By default, paired devices see the same computer names as the host. To hide names, turn on **Settings → Models & storage → Host Mode → Hide device names in shared stats** on the host. The next time a client opens or refreshes **Connected host**, it sees **This computer** for itself and numbered labels for other devices. **Hosting** on the host still shows the names.

## Host Mode

Choose **View → Host Mode** on a computer that mainly serves others to show a dedicated host dashboard with sharing status, address, served engine, connected computers, and recent requests.

Switch layouts at the top of the page or under **View → Host View**:

- **Signal flow:** Paired computers, the active engine, and returned results.
- **Bento deck:** Status and activity arranged in tiles.
- **Constellation:** Paired computers arranged around the host by how they connect.

## Client edition and invite links

A computer that always transcribes through a host can install the lighter **Client** edition (`OpenWhisper-Client-*`), which downloads no local speech models.

On the host, click **Add a computer → Generate invite link** to create a 15-minute link that downloads the Client and pairs it.

## Sharing AI features

A host can also share its AI cleanup, Fast judgments, walkthrough write-ups, and meeting AI with paired computers. Each service stays off until you enable it under **What they can use, besides speech**.

## Meetings over a remote engine

Select **Remote computer** in **Settings → Meeting Mode → Voice & speakers → Speech engine**. Audio is sent to the host for transcription; capture, recordings, and transcripts stay on the computer running the meeting.

## Managing host models from a client

Once the host turns on **Manage models**, open **⋯ → Manage host models** or select the host in **Settings → Models & storage → Models & engines**:

- Browse **By Model** or **By Engine**, choose a device, and install or update the host's runtime.
- If a model requires a newer runtime, choose **Update engine** first. If the host's selected model couldn't load because its runtime was missing or outdated, the host retries it automatically once the runtime is ready.
- Choose **Use on host** and confirm to switch models for every connected computer.

Hosts never expose custom models to paired computers, and paired computers cannot switch a host to a custom model.

## Shared history

Enable **Allow the paired host to query this computer's history** on a client so agents on the host can search it while the client is online. See [MCP setup](mcp.md#query-paired-clients-directly) for queries and offline copies.

## Connecting away from home (Tailscale)

Install [Tailscale](https://tailscale.com/download) on both computers. Hosts on your tailnet appear automatically in the app, and computers on the same Tailscale account can connect without a pairing code when the host allows it.

## Connection reliability and reservations

- **Host loading:** While the host is loading its speech engine, it tells paired clients to retry audio requests that have not started yet.
- **Dropped connections:** If the connection drops before or during transcription, Quick Record keeps the recording on the client and retries up to three times within 12 seconds. If the connection stays down, the recording remains in **History** to retry later.
- **Engine reservation:** Quick Record opens the microphone immediately while asking the host to reserve the engine; audio stays local until the host accepts. If the host declines or times out, finish recording and choose **Retry transcription** in **History**. Once accepted, the reservation lasts through saving, even with live preview off.
- **Unattended host updates:** On Omarchy, an unattended updater can [reserve the idle host for a restart](host-updates.md) without using a fixed maintenance window.

## macOS Keychain troubleshooting

Connection keys are stored only in the OS credential store. If macOS Keychain refuses to save a connection key:

1. Click **Retry Keychain access** and choose **Allow** or **Always Allow** when prompted.
2. If no prompt appears, click **Open Keychain Access**, unlock the **login** keychain, check the **OpenWhisper** item's **Access Control**, and retry.

The approved connection stays in memory while OpenWhisper is running, so retrying does not require another pairing code or approval from the host.
