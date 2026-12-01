# Deploy Grounded on one host

Each account has a private document library. Listing, uploading, filtering, asking questions, showing evidence, exporting answers and deleting documents all use that account’s data. Account identifiers come from the server-side session. A new account starts empty. The original CLI index stays available to the local operator. Upload files from their originals while signed in to put them in a particular account.

## Start the public stack

Use a Linux host with Docker Engine and Docker Compose, persistent local disk and enough memory for the chosen model. Point your hostname to the host and allow inbound TCP 80 and 443. Only the HTTPS proxy publishes ports. The accounts, document indexes, certificate state and Ollama models use named volumes. Caddy handles certificate issuance and renewal. [Caddy HTTPS requirements](https://caddyserver.com/docs/automatic-https)

Set your hostname in the project’s private `.env`, for example `GROUNDED_DOMAIN=research.example.com`. The value is a hostname without a protocol or path. For the local model configuration, set `RAG_PROVIDER=ollama`, `RAG_CHAT_MODEL=qwen2.5:3b` and `RAG_EMBED_MODEL=nomic-embed-text`. Run these commands from the project directory.

```sh
docker compose -f compose.public.yaml --profile local config --quiet
docker compose -f compose.public.yaml --profile local up -d ollama
docker compose -f compose.public.yaml exec ollama ollama pull qwen2.5:3b
docker compose -f compose.public.yaml exec ollama ollama pull nomic-embed-text
docker compose -f compose.public.yaml --profile local up --build -d --wait
```

Open your HTTPS hostname and select **Create an account**. For a model-free staging run, use `RAG_PROVIDER=demo` and omit the Ollama commands and profile. The existing `compose.yaml` is the loopback development stack. Run the public file on its own. The public proxy uses a fixed private address so only that address can supply forwarded client information. If its subnet conflicts with a host network, change the subnet, proxy address and `FORWARDED_ALLOW_IPS` together.

## Launch verification

1. Create two accounts in separate browser profiles. Upload a document with a distinctive answer in the first. Verify the answer and citation there, then verify the second has an empty library and cannot retrieve that passage.
2. Upload a text PDF and a Markdown file. Sign out, sign back in and confirm the library persists. Restart the app service and repeat one question. The health endpoint checks process availability. A question checks the model and its index.
3. Back up the complete `accounts-and-documents` volume with the app stopped, or use a consistent storage snapshot. Test restoring it into a separate stack. The account registry and all user directories belong in the same backup. Use host disk encryption and restrict operator access to backups. SQLite stores extracted text and vectors in readable form. Restoring an older account registry also restores its sessions. Revoke its sessions before exposing a restored instance (with the app stopped, clear the `sessions` table in `accounts.sqlite3`).

## Hosting limits

- Public sessions use a host-only Secure, HttpOnly, SameSite cookie and expire after seven days. Sign-out revokes that session. Usernames are case-insensitive. This release has no email verification or self-service password recovery.
- The public stack supports one app process on one host. The default index cap is 1,500 passages per account and embedding configuration. Each account can submit 60 document operations per minute. Sign-in and registration also have limits. Monitor disk space, HTTP 429/5xx responses and provider latency as usage grows. Use a bounded data volume and configure provider spending limits if using a paid service.
- The PDF parser has a private network, no credentials or account volume, and a 20-second extraction deadline. PDFs must contain selectable text. Documents are processed by the configured model provider. An OpenAI configuration sends document content and questions to that provider. Ollama in this stack processes them on your server.
- The application enforces access between users. The server operator and anyone with equivalent storage or backup access can read the data. Users retain Markdown files they already exported.

## Google sign-in on multiple devices

In Google Auth Platform, choose the External audience and create a Web application client. Register the exact public HTTPS origin under Authorized JavaScript origins. When testing locally, also register the localhost origin including its port. Set the app service’s `RAG_GOOGLE_CLIENT_ID` to the public web client ID and restart it. This button flow needs only that ID. Google handles the password and returns proof of identity to Grounded. [Google web client setup](https://developers.google.com/identity/gsi/web/guides/get-google-api-clientid)

Use the public URL on each device. The verified Google subject selects a private library across sessions and devices. Existing password accounts keep their own libraries. Sign in to the original account to access its uploads. When the Google project is in testing, configure the intended audience in Google Auth Platform before wider rollout.
