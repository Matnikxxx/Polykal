from polykal.config.settings import load_settings
from polykal.database.db import Database
from polykal.database.repository import Repository

settings = load_settings()
db = Database(settings.database.path)
Repository(db, settings.capital.starting_capital)
print(f"Database initialised: {settings.database.path}")