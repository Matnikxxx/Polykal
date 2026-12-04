from pathlib import Path

from polykal.config.settings import load_settings

settings = load_settings()
path = Path(settings.runtime.stop_file)
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text("safe-stop-requested\n", encoding="utf-8")
print(f"Safe-stop request written to {path}")