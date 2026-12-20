"""Extract the SmartThings app's Samsung Account token on Windows (for debugging).

Reads the SmartThings app settings (settings.dat, ESENT) and decrypts the
AccessToken DPAPI blob, then prints the short-lived Samsung Account token.
Run from the same Windows user that runs the SmartThings app.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys

from bridge import BridgeError, SmartThingsSettings, TokenBroker


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", help="override settings.dat path")
    parser.add_argument("--jwt", action="store_true", help="also exchange for a SmartThings JWT")
    args = parser.parse_args()

    try:
        settings = SmartThingsSettings(args.settings)
        token, expires, client_id = settings.tokens()
    except BridgeError as err:
        print(f"ERRORE: {err}", file=sys.stderr)
        return 1

    print(f"utente Windows: {getpass.getuser()}")
    print(f"client_id: {client_id or '(non presente nel record)'}")
    print(f"scadenza AccessToken (Samsung Account): {expires or 'sconosciuta'}")
    print(f"Samsung Account token (len {len(token)}): {token}")

    if args.jwt:
        try:
            jwt, exp = TokenBroker(settings).jwt(force=True)
        except BridgeError as err:
            print(f"ERRORE swap: {err}", file=sys.stderr)
            return 2
        print(f"SmartThings JWT (len {len(jwt)}, exp {exp}): {jwt}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
