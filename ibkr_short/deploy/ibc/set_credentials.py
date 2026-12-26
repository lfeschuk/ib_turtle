#!/usr/bin/env python3
"""Store the IBKR paper login for IBC in ~/ibc/config.ini (file mode 600, readable only by you).

Run it yourself on the PC:   python3 ~/ibc/set_credentials.py
The password is typed into a hidden prompt; it is never printed, logged or passed on a command line.
"""
import getpass
import os
import pathlib
import re
import sys

CFG = pathlib.Path.home() / "ibc" / "config.ini"


def main() -> int:
    if not CFG.exists():
        print(f"{CFG} not found (install IBC first)")
        return 1
    user = input("IBKR paper username [lfesch111]: ").strip() or "lfesch111"
    pw = getpass.getpass("IBKR paper password (hidden): ")
    if not pw:
        print("Empty password: nothing changed.")
        return 1
    if pw != getpass.getpass("Repeat password (hidden): "):
        print("Passwords differ: nothing changed.")
        return 1
    if "\n" in pw or "\\" in pw:
        print("Passwords with a backslash or newline are not supported by IBC's config file: nothing changed.")
        return 1
    text = CFG.read_text()
    text = re.sub(r"(?m)^IbLoginId=.*$", lambda _m: "IbLoginId=" + user, text)
    text = re.sub(r"(?m)^IbPassword=.*$", lambda _m: "IbPassword=" + pw, text)
    tmp = CFG.with_name(CFG.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.replace(tmp, CFG)
    os.chmod(CFG, 0o600)
    print(f"Saved for user {user}. IBC will use it from the next IB Gateway start (tonight's switch).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
