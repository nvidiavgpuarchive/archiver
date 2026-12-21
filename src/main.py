"""
Command line entry point:

    uv run python src/main.py --help
"""

# This must run before aiohttp is imported: it builds its TLS context then.
from utils.tls import use_system_ca_bundle

use_system_ca_bundle()

# isort: split
import argparse
import asyncio
import json
import os
import sys

from rich_argparse import RichHelpFormatter

import app_config
import db
import paths
from app import make_source, run_sync
from docgen import DocGen
from domain import SOURCE_AWS_S3, SOURCE_NVIDIA
from errors import ArchiverError
from logger import get_logger, setup_logging
from utils.files import proj_path

_logger = get_logger(__name__)


def parse_arguments() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Download and upload archived driver files.",
        formatter_class=RichHelpFormatter,
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--sync-nvidia",
        action="store_true",
        help="Sync NVIDIA enterprise portal downloads.",
    )
    group.add_argument(
        "--sync-aws",
        action="store_true",
        help="Sync AWS S3 gaming driver downloads.",
    )
    group.add_argument(
        "--docgen",
        type=str,
        metavar="FOLDER",
        help="Generate documentation in the specified folder.",
    )
    group.add_argument(
        "--dump-json",
        type=str,
        metavar="FILENAME",
        help="Dump database to json file.",
    )
    group.add_argument(
        "--load-json",
        type=str,
        metavar="FILENAME",
        help="Initiate db from dumped json file.",
    )
    return parser


def main() -> int:
    args = parse_arguments().parse_args()
    if os.path.exists(proj_path(paths.OLD_DB)) and not os.path.exists(
        proj_path(paths.DB)
    ):
        # Starting with no database would archive everything again.
        print(
            f"The database is at {paths.OLD_DB}, but generated files now live in "
            f"{paths.DATA_DIR}/. Move db.sqlite, cookies.json and lastlog.txt "
            f"there, then run again."
        )
        return 1
    setup_logging()
    db.init_db()

    try:
        if args.sync_nvidia or args.sync_aws:
            config = app_config.LiveConfig.from_file()
            source = make_source(
                SOURCE_NVIDIA if args.sync_nvidia else SOURCE_AWS_S3, config.current
            )
            asyncio.run(run_sync(source, config))
        elif args.docgen:
            DocGen(docdir=args.docgen).generate()
        elif args.dump_json:
            entries = db.dump_completed_to_json()
            with open(args.dump_json, "w") as f:
                json.dump(entries, f, indent=4)
            print(
                f"Dumped completed entries to '{args.dump_json}'. Total {len(entries)} entries."
            )
        elif args.load_json:
            db.load_from_json(args.load_json)
    except ArchiverError as e:
        _logger.critical(str(e))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
