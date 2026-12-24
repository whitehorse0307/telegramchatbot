"""Run once to log your Telegram account in for the reposter:  .\\.venv\\Scripts\\python login.py"""
import asyncio

import userbot


async def main():
    client = userbot.make_client()
    await client.start()  # asks for phone number, login code, and 2FA password if you have one
    me = await client.get_me()
    print(f"\n✅ Logged in as {me.first_name}. Session saved to userbot.session — never share that file.")
    print("Now restart the bot.")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
