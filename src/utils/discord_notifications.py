
import requests


def setup_discord_notifications():
    print("\n=== Discord Notifications Setup ===")

    webhook_url = input(
        "Enter your Discord webhook URL (press Enter to skip): "
    ).strip()

    if not webhook_url:
        print("[INFO] Discord notifications disabled.")
        return None

    if not webhook_url.startswith("https://discord.com/api/webhooks/"):
        print("[ERROR] Invalid Discord webhook URL.")
        return None

    print("[SUCCESS] Discord notifications configured!")
    return webhook_url


def send_discord_notification(webhook_url, user, room_id):
    if not webhook_url:
        return

    live_url = f"https://www.tiktok.com/@{user}/live"

    payload = {
        "embeds": [
            {
                "title": "TikTok LIVE Recording Started",
                "description": f"Recording has started for **@{user}**.",
                "color": 5763719,
                "fields": [
                    {
                        "name": "TikTok Username",
                        "value": f"@{user}",
                        "inline": True,
                    },
                    {
                        "name": "Room ID",
                        "value": str(room_id),
                        "inline": True,
                    },
                    {
                        "name": "LIVE URL",
                        "value": f"[Watch LIVE]({live_url})",
                        "inline": False,
                    },
                ],
                "footer": {
                    "text": "TikTok Live Recorder"
                },
            }
        ]
    }

    response = requests.post(
        webhook_url,
        json=payload,
        timeout=10,
    )
    response.raise_for_status()
