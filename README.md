<div align="center">
  <img width="500px" alt="logo" src="logo_archiver.png"/></a>
  <br/>
</div>

## Overview

![Demo](demo.gif)

This project is a Python 3.12 utility for downloading, verifying, and managing drivers and related files from various
sources, and optionally uploading them to a remote archive. It includes functionality for chunked asynchronous
downloads, metadata handling, archiving through various storage backends, and optional email integration for
notifications. The architecture is modular, with dedicated components for database handling, email operations,
interactions with storage providers, and portal-like operations for organizing metadata.

- Asynchronous, chunked file downloads with range support
- Pluggable storage and metadata management
- Email client integration for notifications or workflow automation
- Parallel and robust workflow with graceful shutdown handling
- Integration with internet archive
- Detailed logging and progress tracking
- Conversion between sqlite and json format

## Setup Instructions

### Prerequisites

- **Python 3.12** (`uv` installs it if needed).
- [uv](https://github.com/astral-sh/uv) to manage the environment.
- Optional: **7-Zip** (`7z` on the `PATH`) checks downloaded zip files faster;
  without it Python's own zip check is used.
- For `--sync-nvidia`: Playwright's Chromium (`uv run playwright install chromium`)
  and a Gmail account (IMAP) that receives the NVIDIA account's verification emails.
  On NixOS, Playwright's Chromium only starts inside the Nix dev shell (below);
  outside it, set `nvidia_portal.browser_executable` to an installed Chrome or
  Chromium instead. If a login fails, a screenshot of the page it stopped on is
  saved to `data/last-login-failure.png`.

### Nix / direnv

`flake.nix` has a dev shell (Linux and macOS) with everything uv doesn't manage:
uv, 7-Zip (`7z`), git and CA certificates (`SSL_CERT_FILE`). uv still installs
Python 3.12 and the packages. On Linux the shell also sets `NIX_LD` and
`NIX_LD_LIBRARY_PATH`, so on NixOS (with `programs.nix-ld.enable = true`) uv's
Python and the Chromium from `uv run playwright install chromium` run as they
are; `browser_executable` isn't needed there.

```bash
nix develop           # or, with direnv and nix-direnv: direnv allow
uv sync
```

### Installation

1. **Clone the repository**
    ```bash
    git clone <your-repo-url>
    cd <your-repo-directory>
    ```

2. **Install dependencies** (including the development tools)
    ```bash
    uv sync
    ```

3. **Configuration**
   Copy `config.example/` to `config/` and fill in `config/config.yaml`.
   `config/` holds what people write; git ignores it except for
   `config/nvidia_blacklist.yaml`, a list of the downloadIds of NVIDIA drivers
   never to download (e.g. ones whose download link NVIDIA broke). What the program
   writes (the database `data/db.sqlite`, the log `data/lastlog.txt`, saved
   login cookies, crash logs) goes in `data/`, which git ignores.
   While a sync runs, saving `config/config.yaml` or the blacklist applies
   the change without a restart (see the comments in `config.example/config.yaml`).

4. **Running**
    ```bash
    uv run python src/main.py --help
    uv run python src/main.py --sync-nvidia      # archive the NVIDIA portal's files
    uv run python src/main.py --sync-aws         # archive the cloud gaming drivers
    uv run python src/main.py --docgen ../index  # regenerate the published index
    ```

### Development

```bash
uv run pytest
uv run pre-commit install
```

### Code layout

| Module | What it does |
|---|---|
| `src/main.py` | Command line |
| `src/app.py` | A sync run: the main loop that feeds the workers |
| `src/sources/` | Where drivers come from: the NVIDIA portal and the AWS S3 bucket |
| `src/worker.py` | Download, check, hash and upload one driver |
| `src/verifier.py` | Confirm uploads on the Internet Archive |
| `src/db.py` | Database models and all queries |
| `src/downloader.py`, `src/ia_client.py` | Chunked HTTP downloads; Internet Archive uploads |
| `src/docgen.py`, `templates/` | The published Markdown index, in English and in the languages of `docgen.LANGUAGES` (translations in `templates/i18n/<lang>.yaml`, keyed by the English text) |
| `src/tui.py`, `src/logger.py` | Terminal display and logging |

### Database migration

The database schema can change when the code is updated. Most changes can be
handled by dumping to JSON with the old version (`--dump-json`) and loading
that JSON into a new, empty database with the new version (`--load-json`).
Only verified (COMPLETE) entries are dumped.
