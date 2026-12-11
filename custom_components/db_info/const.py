"""Constants for the db_info integration."""

from zoneinfo import ZoneInfo

DOMAIN = "db_info"

# Configuration keys
CONF_START = "Startpunkt"
CONF_DESTINATION = "Ziel"
CONF_UPDATE_INTERVAL = "Update Intervall"
CONF_CONNECTION_TYPE = "Verkehrsmittel"
CONF_MAX_TRANSFERS = "Max_Umstiege"
CONF_TIME_OFFSET = "Zeit_Offset"

# Default values
DEFAULT_UPDATE_INTERVAL = 10
DEFAULT_MAX_CONNECTIONS = 5
# None = unbegrenzt (aktuelles/bisheriges Verhalten)
DEFAULT_MAX_TRANSFERS = None
# Minutes the search starts before the current time; 0 = search from "now"
DEFAULT_TIME_OFFSET = 0

# Connection types
CONNECTION_ALL = "all"
CONNECTION_REGIONAL = "regional"
CONNECTION_LONG_DISTANCE = "long_distance"
CONNECTION_CUSTOM = "custom"

# Config key for custom transport types
CONF_TRANSPORT_TYPES = "Verkehrsmittel_Custom"

# All available transport types (DB API values)
ALL_TRANSPORT_TYPES = [
    "SBAHN", "UBAHN", "TRAM", "BUS", "SCHIFF", "AST/RUFBUS", "ICE", "IC/EC", "NAHVERKEHR", "SONSTIGE"
]

# Default selection of the custom transport type step
TRANSPORT_TYPES_ALL = ALL_TRANSPORT_TYPES

# Entity suffixes
DATETIME_ENTITY_SUFFIX = "_departure_time"
USE_CUSTOM_TIME_SUFFIX = "_custom_time"
USE_ARRIVAL_TIME_SUFFIX = "_use_arrival_time"

# All trip-planning backends are German and interpret request times without
# an explicit UTC offset as German local time. Request times are therefore
# always built in this zone, and offset-less times in responses are
# interpreted in it - independent of the TZ of the Home Assistant process.
API_TIME_ZONE = ZoneInfo("Europe/Berlin")
