"""
Where the program's files live, relative to the project folder:

    config/   what people write: config.yaml, nvidia_blacklist.yaml and the
              gaming driver listings (see config.example/)
    data/     what the program writes: the database, the log, saved login
              cookies, crash logs. Git ignores it.
"""

import os

from utils.files import proj_path

CONFIG = "config/config.yaml"
NVIDIA_BLACKLIST = "config/nvidia_blacklist.yaml"

DATA_DIR = "data"
DB = "data/db.sqlite"
LOG = "data/lastlog.txt"
COOKIES = "data/cookies.json"
LOGIN_FAILURE_SCREENSHOT = "data/last-login-failure.png"

# Where the files in data/ used to be kept.
OLD_DB = "config/db.sqlite"


def make_data_dir() -> None:
    os.makedirs(proj_path(DATA_DIR), exist_ok=True)
