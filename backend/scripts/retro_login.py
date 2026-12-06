"""Signs in to Retro and prints a refresh token for the hub's ATHENA_RETRO_REFRESH_TOKEN.

Run it yourself, on your own computer, for your own Retro account:

    cd backend && uv run python scripts/retro_login.py

Retro texts a code to your phone; type it in. The token is printed once and saved nowhere. Paste it straight
into the hub's ATHENA_RETRO_REFRESH_TOKEN secret (Coolify) and don't send it to anyone: it can do anything you
can do on Retro. The hub only reads your friends' posts with it. To stop, remove the secret and sign out of
Retro on your devices.
"""
import getpass

from retro_sdk import Retro


def main() -> None:
    phone = input("Your phone number, international format (e.g. +441234567890): ").strip()
    retro = Retro()
    retro.send_code(phone)
    code = getpass.getpass("Code from the text message (not shown): ").strip()
    if not retro.verify_code(code, phone_number=phone):
        raise SystemExit("That code didn't work. Run this again for a new one.")
    print("\nPaste this into ATHENA_RETRO_REFRESH_TOKEN, then clear your terminal:\n")
    print(retro.refresh_token)


if __name__ == "__main__":
    main()
