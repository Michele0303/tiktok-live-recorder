
def setup_discord_notifications():
    print("\n=== Discord Notifications Setup ===")

    webhook_url = input(
        "Would you like to enable Discord notifications?\n"
        "Enter your Discord webhook URL (press Enter to skip): "
    ).strip()

    if not webhook_url:
        print("[INFO] Discord notifications disabled (N/A).")
        return None

    if not webhook_url.startswith("https://discord.com/api/webhooks/"):
        print("[ERROR] Invalid Discord webhook URL.")
        return None

    print("[SUCCESS] Discord notifications configured!")
    return webhook_url
