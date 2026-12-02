import json
import sys

sys.path.insert(0, "backend")
from app.main import app

json.dump(app.openapi(), open("shared/openapi.json", "w"), indent=2)
print("wrote shared/openapi.json")
