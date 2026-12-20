import os

# Offline tests must not depend on shell credentials. These values are inert
# placeholders and are set before any test module can import core.config.
os.environ["BOT_TOKEN"] = "123456:TEST_PLACEHOLDER_TOKEN"
os.environ["API_ID"] = "12345"
os.environ["API_HASH"] = "0123456789abcdef0123456789abcdef"
