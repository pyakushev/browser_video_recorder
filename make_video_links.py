#!/usr/bin/env python3
"""Generate opaque share links for companies that already have a video.

Usage:
    python make_video_links.py
    python make_video_links.py --company "ACME GmbH"
    python make_video_links.py --base-url http://localhost:8000 --force

The token is HMAC-SHA256(VIDEO_LINK_SECRET, str(company_id)); the raw database id
never appears in the generated URL.  Run with --force after rotating the secret
or to replace existing tokens.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Optional


def token_for(company_id: int, secret: str) -> str:
    """HMAC-SHA256 token for a company id (64 lowercase hex characters)."""
    from web_service import link_token_for

    return link_token_for(company_id, secret)


def _base_url(value: Optional[str]) -> str:
    base = (value or os.environ.get("VIDEO_BASE_URL") or "http://localhost:8000").strip()
    return base.rstrip("/")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate /watch links for uploaded videos.")
    parser.add_argument("--company", default=None, help="only this exact company_name")
    parser.add_argument("--base-url", default=None, help="external base URL (default: VIDEO_BASE_URL)")
    parser.add_argument("--force", action="store_true", help="replace existing link_token values")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # A .env file is convenient locally; Docker already provides the variables.
    try:
        from deepseek_client import load_env_file

        load_env_file()
    except Exception:  # noqa: BLE001 - optional convenience only
        pass

    secret = os.environ.get("VIDEO_LINK_SECRET", "").strip()
    if not secret:
        parser.error("VIDEO_LINK_SECRET is not set")
    base_url = _base_url(args.base_url)

    try:
        import web_service
    except Exception as exc:  # noqa: BLE001
        parser.error("cannot import the web-service DB layer: %s" % exc)

    try:
        web_service.init_db()
    except Exception as exc:  # noqa: BLE001
        parser.error("cannot connect to PostgreSQL or initialise the schema: %s" % exc)

    try:
        with web_service.db_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT c.id, c.company_name "
                "FROM companies c JOIN videos v ON v.company_name = c.company_name "
                "WHERE (%s IS NULL OR c.company_name = %s) "
                "AND (%s OR c.link_token IS NULL) "
                "ORDER BY c.id",
                (args.company, args.company, bool(args.force)),
            )
            rows = [dict(row) for row in cur.fetchall()]
            if not rows:
                print("nothing to do")
                return 0

            for row in rows:
                token = token_for(int(row["id"]), secret)
                cur.execute(
                    "UPDATE companies SET link_token = %s, updated_at = NOW() WHERE id = %s",
                    (token, int(row["id"])),
                )
                print("%s -> %s/watch?id=%s" % (row["company_name"], base_url, token))
    finally:
        try:
            web_service.close_pool()
        except Exception:  # noqa: BLE001
            pass

    return 0


if __name__ == "__main__":
    sys.exit(main())
