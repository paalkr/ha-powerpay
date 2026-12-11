"""Constants for the PowerPay integration."""

DOMAIN = "powerpay"

CONF_EMAIL = "email"
CONF_PASSWORD = "password"
CONF_SITE_ID = "site_id"
CONF_DEVICE_ID = "device_id"
CONF_OUTLETS = "outlets"

# PowerPay gateway: Keycloak sign-in + cookie session; REST APIs behind it.
POWERPAY_GATEWAY = "https://identity.powerpay.no"
POWERPAY_API_BASE = f"{POWERPAY_GATEWAY}/api/v1"
POWERPAY_FASTIFY_BASE = f"{POWERPAY_GATEWAY}/report"

# Polling intervals (seconds)
SCAN_INTERVAL_ACTIVE = 60
SCAN_INTERVAL_IDLE = 300

# Platforms
PLATFORMS = ["sensor", "binary_sensor", "switch"]

# Default timeout for API calls (seconds)
API_TIMEOUT = 30

# Firebase token refresh buffer (seconds before expiry to refresh)
TOKEN_REFRESH_BUFFER = 300
