import os

# Settings are read at import time: routes cannot be imported without them. No connection is opened.
TEST_SETTINGS = {
    "DATABASE_URL": "postgresql+asyncpg://test:test@localhost/test",
    "API_KEY": "test",
    "SCALEWAY_PROJECT_ID": "test",
    "SCALEWAY_ACCESS_KEY": "test",
    "SCALEWAY_SECRET_KEY": "test",
    "SECRET_OAUTH_TOKEN_ID": "test",
    "WORKER_IMAGE": "test",
    "PUBLIC_URL": "http://localhost",
}
for name, value in TEST_SETTINGS.items():
    os.environ.setdefault(f"PIPOMETA_{name}", value)
