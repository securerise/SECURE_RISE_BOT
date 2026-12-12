import os
import sys

# Provide required env vars before config import
os.environ.setdefault("MONGODB_URI", "mongodb://localhost:27017/test")
os.environ.setdefault("DERIV_APP_ID", "test-app-id")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
