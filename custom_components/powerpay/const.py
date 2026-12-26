"""Constants for the PowerPay integration."""

DOMAIN = "powerpay"

CONF_EMAIL = "email"
CONF_PASSWORD = "password"
CONF_SITE_ID = "site_id"
CONF_DEVICE_ID = "device_id"
CONF_OUTLETS = "outlets"

# PowerPay identity gateway. Since Dec 2026 the web app signs in through
# Keycloak (realm "powerpay" at login.powerpay.no) via this gateway, which keeps
# the login in a session cookie and proxies the REST APIs:
#   python API:  {gateway}/api/v1{namespace}/{endpoint}
#   fastify API: {gateway}/report{namespace}/{endpoint}
POWERPAY_GATEWAY = "https://identity.powerpay.no"
POWERPAY_API_BASE = f"{POWERPAY_GATEWAY}/api/v1"
POWERPAY_FASTIFY_BASE = f"{POWERPAY_GATEWAY}/report"
POWERPAY_LOGIN_HOST = "login.powerpay.no"
# The gateway rejects state-changing requests without the web app's Origin.
POWERPAY_APP_ORIGIN = "https://app.powerpay.no"

# Polling intervals (seconds)
SCAN_INTERVAL_ACTIVE = 60
SCAN_INTERVAL_IDLE = 300

# Platforms
PLATFORMS = ["sensor", "binary_sensor", "switch", "button"]

# Default timeout for API calls (seconds)
API_TIMEOUT = 30
