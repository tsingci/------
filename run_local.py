"""Run ChartAudit locally and expose the verified open-access demo pair."""

from __future__ import annotations

from argparse import ArgumentParser
from getpass import getpass
import os
import sys

from backend import config, security


def set_model_key() -> None:
    """Write the preset model credential as ciphertext, outside the web root."""
    encrypted_path = config.DATA_DIR / "ecloud.enc"
    value = (getpass("ecloud API key: ") if sys.stdin.isatty() else sys.stdin.readline()).strip()
    if not value:
        raise SystemExit("No credential was provided.")
    security._secure_write(encrypted_path, security.encrypt_api_key(value))
    print("Saved encrypted ecloud credential.")


def load_model_key() -> None:
    encrypted_path = config.DATA_DIR / "ecloud.enc"
    if not os.environ.get("CHARTAUDIT_AI_KEY") and encrypted_path.is_file():
        key = security.decrypt_api_key(encrypted_path.read_bytes())
        if not key:
            raise SystemExit("The encrypted model credential could not be opened.")
        os.environ["CHARTAUDIT_AI_KEY"] = key


def main() -> None:
    parser = ArgumentParser(description="Run the ChartAudit desktop demo")
    parser.add_argument("--port", default=8872, type=int)
    parser.add_argument("--set-ecloud-key", action="store_true")
    args = parser.parse_args()
    config.ensure_dirs()
    if args.set_ecloud_key:
        set_model_key()
        return

    load_model_key()
    security.admin_token()
    from backend.app import create_app
    from waitress import serve

    app = create_app()
    print(f"ChartAudit http://127.0.0.1:{args.port}", flush=True)
    serve(app, host="127.0.0.1", port=args.port, threads=8)


if __name__ == "__main__":
    main()
