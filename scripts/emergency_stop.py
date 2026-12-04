from __future__ import annotations

import argparse

from polykal.config.settings import load_settings
from polykal.database.db import Database
from polykal.database.repository import Repository

parser = argparse.ArgumentParser()
parser.add_argument("state", choices=["on", "off", "status"])
args = parser.parse_args()

settings = load_settings()
repository = Repository(
    Database(settings.database.path),
    settings.capital.starting_capital,
)

if args.state == "on":
    repository.set_kv("paper_stop", "1")
    repository.system_event("WARNING", "risk", "Emergency paper stop enabled")
elif args.state == "off":
    repository.set_kv("paper_stop", "0")
    repository.system_event("INFO", "risk", "Emergency paper stop disabled")

print("ON" if repository.get_kv("paper_stop", "0") == "1" else "OFF")