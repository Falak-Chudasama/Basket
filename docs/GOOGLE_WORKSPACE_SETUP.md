# Google Workspace Integration & OAuth Setup

Basket hosts the centralized OAuth 2.0 (Authorization Code + PKCE S256) credential store and talks directly to Google's official Streamable HTTP MCP endpoints.

## 1. Google Cloud Console Project & APIs
In your Google Cloud project (https://console.cloud.google.com):

1. Enable these APIs under **APIs & Services -> Library**:
   - **Gmail API** (`gmail.googleapis.com`)
   - **Google Calendar API** (`calendar-json.googleapis.com`)
   - **Google Drive API** (`drive.googleapis.com`)
   - **Google Tasks API** (`tasks.googleapis.com`)
   - **Google Docs API** (`docs.googleapis.com`)
   - **Google Sheets API** (`sheets.googleapis.com`)
   - **Google People API** (`people.googleapis.com`)

2. Configure **OAuth consent screen**:
   - User Type: **External** (or **Internal** if using a Workspace domain and enabling organization directory lookups).
   - Add test users if the app is in Testing mode.

3. Create an **OAuth 2.0 Client ID** (Web application):
   - Authorized redirect URI: `http://localhost:10010/user/auth/callback` (or your configured `GOOGLE_REDIRECT_URI`).

## 2. Basket Environment Variables
Configure in `Basket/.env`:

```env
GOOGLE_CLIENT_ID=<your-oauth-client-id>
GOOGLE_CLIENT_SECRET=<your-oauth-client-secret>
GOOGLE_REDIRECT_URI=http://localhost:10010/user/auth/callback
# Optional symmetric Fernet key for encrypting stored OAuth tokens at rest:
GOOGLE_TOKEN_ENCRYPTION_KEY=<optional-base64-fernet-key>
# Optional fallback to Google's /mcp/v1self endpoint instead of /mcp/v1:
GOOGLE_MCP_USE_SELF_ENDPOINT=false
```

## 3. Connect from Quince Settings
1. Open **Quince** -> **Settings** -> **Google Workspace**.
2. Click **Connect Google Workspace** and consent to the requested scopes.
3. Tokens are encrypted with Fernet at rest in MongoDB (`basket.google_integrations`) and never exposed to the Quince browser client or Chrome extension.
4. Use **Reauthorize** if scopes change or tokens are revoked, or **Disconnect** to revoke and clear local tokens.
