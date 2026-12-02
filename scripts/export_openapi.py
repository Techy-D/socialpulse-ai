import json
import sys
from pathlib import Path

sys.path.insert(0, "backend")

from app.main import app

output_path = Path("shared/openapi.json")

with output_path.open("w", encoding="utf-8") as file:
    json.dump(app.openapi(), file, indent=2)

print("wrote shared/openapi.json")
