import os
from pathlib import Path
from google_auth_oauthlib.flow import InstalledAppFlow

BASE_DIR = Path(__file__).resolve().parent.parent
CLIENT_FILE = BASE_DIR / "credentials" / "gmail_oauth.json"
TOKEN_FILE = BASE_DIR / "credentials" / "gmail_token.json"

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]

def main():
    flow = InstalledAppFlow.from_client_secrets_file(
        str(CLIENT_FILE),
        SCOPES
    )

    credentials = flow.run_local_server(
        port=0,
        access_type="offline",
        prompt="consent"
    )

    TOKEN_FILE.write_text(credentials.to_json())
    os.chmod(TOKEN_FILE, 0o600)

    print("Gmail authentication successful.")
    print("Token saved locally with private permissions.")

if __name__ == "__main__":
    main()
