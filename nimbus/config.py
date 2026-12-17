import os
from pathlib import Path
from hydra import compose, initialize_config_dir
from dotenv import load_dotenv

load_dotenv()
CONFIG_DIR = Path(__file__).resolve().parents[1] / "conf"


def load_config(version=None):
    version = version or os.getenv("CONFIG", "baseline")
    if version not in {"baseline", "candidate"}:
        raise ValueError(f"Unknown config: {version}")
    with initialize_config_dir(config_dir=str(CONFIG_DIR), version_base="1.3"):
        return compose(config_name="config", overrides=[f"+preset={version}"])