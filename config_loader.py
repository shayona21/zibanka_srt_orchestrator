import json
from functools import lru_cache
from pathlib import Path


CONFIG_PATH = Path(__file__).with_name("config.json")


@lru_cache(maxsize=1)
def load_config():
    with CONFIG_PATH.open("r", encoding="utf-8") as config_file:
        return json.load(config_file)
