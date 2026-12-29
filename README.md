[![GitHub Release](https://img.shields.io/github/v/release/EiS94/db_info)](https://github.com/EiS94/db_info/releases/latest)
[![License](https://img.shields.io/github/license/EiS94/db_info)](LICENSE)
[![Stars](https://img.shields.io/github/stars/EiS94/db_info)](https://github.com/EiS94/db_info/stargazers)
[![Validate](https://img.shields.io/github/actions/workflow/status/EiS94/db_info/validate.yml?label=Validate)](https://github.com/EiS94/db_info/actions/workflows/validate.yml)
[![hacs_badge](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://github.com/hacs/integration)
[![Usage](https://img.shields.io/badge/dynamic/json?logo=home-assistant&logoColor=ccc&label=Usage&suffix=%20installs&cacheSeconds=15600&url=https://analytics.home-assistant.io/custom_integrations.json&query=$.db_info.total)](https://github.com/EiS94/db_info/releases)

## 🚉 DB Info – Public Transport with Real-Time Data

### 📌 What is DB Info?

This Home Assistant integration provides **five sensors per entry**, each showing the **upcoming public transport connections** between two locations – including **real-time updates**.

For example, you can get connections that you often need (e.g., home → main station) as a sensor, but you can also always see dynamic connections (e.g., route from my current location to home).

![DB Info Card](https://raw.githubusercontent.com/EiS94/db-info-card/main/images/skin-db-compact.gif)

> Covers public transport connections across Germany – regional and long-distance.

---

### 🔀 How connections are found

Instead of relying on a single API, DB Info combines several public transport data sources. No API key or extra setup is required.

1. **Primary source: DB Navigator API** (`app.services-bahn.de`). It is asked first, and if it returns usable connections, they are used directly.
2. **Fallback sources**, queried **in parallel** only if the primary source returns nothing:
   - **EFA**: `efa.de` (Germany-wide) and `vrr.de` (only queried if origin *and* destination are in North Rhine-Westphalia)
   - **[Transitous](https://transitous.org)** (`transitous.org`, a community-run MOTIS instance)

   Among the fallback results, the source whose next connection has **real-time data** wins; if several do, the one with the **shortest travel time** wins.

If a source is unavailable or blocked, the others take over automatically — you won't notice unless you check the `Source` attribute on a sensor, which always shows which backend served that particular connection. Only if none of the sources can be reached do the sensors become unavailable; the `Refresh` button stays usable so you can retry right away.

All times are reported in the time zone configured in Home Assistant, regardless of which source answered.

---

### ⚙️ Setup & Usage

You can use the following as both **origin** and **destination**:

- 🧍 **Person entities** (with coordinates as an attribute)  
- 📍 **Zones**

This allows you, for example, to retrieve real-time data from a **user's current location** to their **home address**.

Each origin → destination combination can be added once. The following options can also be changed later under **Configure**:

| Option | Description |
|---|---|
| Verkehrsmittel | All, regional transport only, long-distance only, or a custom selection (S-Bahn, U-Bahn, Tram, Bus, Schiff, AST/Rufbus, ICE, IC/EC, Nahverkehr, Sonstige) |
| Update-Intervall | Minutes between two updates (1–60, default 10) |
| Max. Anzahl Umstiege | Unlimited, or 0–9 transfers (0 = direct connections only) |
| Max. Fußweg zur ersten Haltestelle | Minutes (0–60, default 0 = unlimited). Hides connections with a longer walk from the start to the first stop (`Walk Before`), e.g. to see only the stop next to your home. If this leaves fewer than 5 connections, DB Info looks for more once per update; there can still be fewer than 5 |

#### Entities per entry

All entities of an entry are grouped under one device named after the route:

| Entity | Description |
|---|---|
| `sensor.…_verbindung_1` … `_5` | The next five connections (see below) |
| `sensor.…_angepinnte_verbindung` | The [pinned connection](#pinning-a-connection), `unknown` if there is none |
| `button.…_refresh` | Refreshes this entry immediately |
| `datetime.…_reisezeit` | A custom departure or arrival time |
| `switch.…_benutzerdefinierte_zeit_verwenden` | When on, connections are searched for the *Reisezeit* instead of the current time |
| `switch.…_ankunftszeit_verwenden` | When on (and the switch above is on), the *Reisezeit* is used as the desired **arrival** time instead of the departure time |

Changing the switches or the *Reisezeit* triggers an immediate update. Their state is restored after a restart.

#### Sensor state and attributes

The sensor state is the departure time of the connection (real-time if available, otherwise scheduled). Attributes:

| Attribute | Description |
|---|---|
| `Departure`, `Arrival` | Name of the first and last stop |
| `Departure Time`, `Arrival Time` | Scheduled times |
| `Departure Time Real`, `Arrival Time Real` | Real-time values, `null` if no real-time data is available |
| `Duration` | Travel time, e.g. `1h 5min` |
| `Name` | Lines used, e.g. `RE 1 -> S 2` |
| `Transfers` | Number of transfers |
| `Problems` | The most severe problem of the connection: cancellation, stop not served, a transfer that can't be made, or delay (in that order) |
| `Details` | Per-segment details as a JSON string (train name, stops, times, platforms, `Departure Direction`, `Notes`; missing values are `null`). `Notes` is a list of the realtime messages for that train and the stops where you get on and off, e.g. `Verspätung aus vorheriger Fahrt` |
| `Source` | Which data source served this connection |
| `Walk Before`, `Walk After` | Minutes of walking from the start location to the first stop, and from the last stop to the destination. `0` if there is no walk (e.g. the start is a station) |
| `Walk Before Distance`, `Walk After Distance` | Length of these walks in metres, `null` if the source doesn't say |
| `Leave At` | When to leave the start location: the departure at the first stop (real-time if available) minus the walk |
| `Arrive At Destination` | When the destination location is reached: the arrival at the last stop plus the walk |
| `Duration Door To Door` | Travel time including both walks, e.g. `27min` |

<img src="https://raw.githubusercontent.com/EiS94/db_info/main/images/sensor_example.png" alt="Sensor Example" width="300"/>


`Departure Time`, `Arrival Time` and `Duration` always refer to the first and last stop. With a zone or a person as start or destination, use `Leave At` for automations like "when do I have to leave the house?".

#### Delayed connections

Deutsche Bahn compares the planned departure with the current time, so a delayed train can drop out of the results before it has actually left. Such a connection stays in the list on its own: it is fetched individually at every update and shown until its actual departure has passed. This applies only to searches from the current time, not with a custom time. Connections served by EFA can't be fetched individually and drop out as before.

#### Pinning a connection

Connections leave the list once they can no longer be reached. To keep following one, e.g. a delayed train or the one you are sitting in, pin it: with the button in the expanded details of the [DB Info Card](https://github.com/EiS94/db-info-card), or with the action `db_info.pin_connection`. The sensor `…_angepinnte_verbindung` then shows that connection with the attributes above plus `Pinned`.

- It is updated together with the other connections, also after departure, and released shortly after its actual arrival.
- Each entry has one pinned connection. It applies to all users and dashboards and survives a restart.
- Connections served by EFA can't be fetched individually. They are updated as long as they are in the list, after that the last known data stays.

---

### 📊 Lovelace

#### ✅ Recommended: DB Info Card

The easiest and most feature-rich way to display your connections is the dedicated [**DB Info Card**](https://github.com/EiS94/db-info-card) — a custom Lovelace card built specifically for this integration.

**Features:**
- Three designs: a compact table, a layout modelled on bahn.de and a one-line variant of it
- Real-time delays, cancellations and warnings such as "Anschluss gefährdet"
- Expandable connections with per-segment details (stops, platforms, train direction, delays, transfers)
- Light and dark mode, switching automatically with your Home Assistant theme (with theme mode *Auto* also with your device's system setting)
- Built-in visual editor — no YAML required

👉 **[Installation & Documentation](https://github.com/EiS94/db-info-card)**

**`default`** – compact table:

![DB Info Card, default skin](https://raw.githubusercontent.com/EiS94/db-info-card/main/images/skin-default.gif)

**`db`** – modelled on the connection list of bahn.de, trains colour-coded by type:

![DB Info Card, db skin](https://raw.githubusercontent.com/EiS94/db-info-card/main/images/skin-db.gif)

**`db-compact`** – the `db` look with one line per connection:

![DB Info Card, db-compact skin](https://raw.githubusercontent.com/EiS94/db-info-card/main/images/skin-db-compact.gif)

---

<details>
<summary>⚙️ Alternative: flex-table-card (old method)</summary>

To display the sensors using flex-table-card, make sure the following custom cards are installed:

- [**flex-table-card**](https://github.com/custom-cards/flex-table-card)
- [**card-mod**](https://github.com/thomasloven/lovelace-card-mod)

<img src="https://raw.githubusercontent.com/EiS94/db_info/main/images/table_example.png" alt="Flex Table Card Preview" width="500"/>


```yaml
type: custom:flex-table-card
entities:
  include: sensor.<NAME_OF_SENSORS_WITH_WILDCARD>* # e.g. sensor.wu_hbf_max_morlock_stadion_verbindung_*
sort_by: sort_time
columns:
  - name: Start
    data: Departure
  - name: Verbindung
    data: Name
  - name: Abfahrt
    multi:
      - - attr
        - Departure Time
      - - attr
        - Departure Time Real
    modify: >
      var time = new Date(x.split(" ")[0]); var timeReal = new Date(x.split(
      " ")[1]); if (isNaN(timeReal.getTime())) {
        time.toLocaleTimeString('de-DE', {hour: '2-digit', minute: '2-digit'});
      } else if (time >= timeReal) {
        '<div style="color:green">' +
        time.toLocaleTimeString('de-DE', {hour: '2-digit', minute: '2-digit'}) +
        '</div>';
      } else {
        var delayMinutes = (timeReal - time) / (1000 * 60);
        if (delayMinutes > 4) {
          '<s><div style="color:grey">' +
          time.toLocaleTimeString('de-DE', {hour: '2-digit', minute: '2-digit'}) +
          '</div></s><div style="color:red">' +
          timeReal.toLocaleTimeString('de-DE', {hour: '2-digit', minute: '2-digit'}) +
          '</div>';
        } else {
          '<s><div style="color:grey">' +
          time.toLocaleTimeString('de-DE', {hour: '2-digit', minute: '2-digit'}) +
          '</div></s><div style="color:green">' +
          timeReal.toLocaleTimeString('de-DE', {hour: '2-digit', minute: '2-digit'}) +
          '</div>';
        }
      }
  - name: Ankunft
    multi:
      - - attr
        - Arrival Time
      - - attr
        - Arrival Time Real
    modify: >
      var time = new Date(x.split(" ")[0]); var timeReal = new Date(x.split(
      " ")[1]); if (isNaN(timeReal.getTime())) {
        time.toLocaleTimeString('de-DE', {hour: '2-digit', minute: '2-digit'});
      } else if (time >= timeReal) {
        '<div style="color:green">' +
        time.toLocaleTimeString('de-DE', {hour: '2-digit', minute: '2-digit'}) +
        '</div>';
      } else {
        var delayMinutes = (timeReal - time) / (1000 * 60);
        if (delayMinutes > 4) {
          '<s><div style="color:grey">' +
          time.toLocaleTimeString('de-DE', {hour: '2-digit', minute: '2-digit'}) +
          '</div></s><div style="color:red">' +
          timeReal.toLocaleTimeString('de-DE', {hour: '2-digit', minute: '2-digit'}) +
          '</div>';
        } else {
          '<s><div style="color:grey">' +
          time.toLocaleTimeString('de-DE', {hour: '2-digit', minute: '2-digit'}) +
          '</div></s><div style="color:green">' +
          timeReal.toLocaleTimeString('de-DE', {hour: '2-digit', minute: '2-digit'}) +
          '</div>';
        }
      }
  - name: sort_time
    multi:
      - - attr
        - Departure Time
      - - attr
        - Departure Time Real
    modify: >
      var time = new Date(x.split(" ")[0]); var timeReal = new Date(x.split(
      " ")[1]); if (isNaN(timeReal.getTime())) {
        time.toLocaleTimeString('de-DE', {hour: '2-digit', minute: '2-digit'});
      } else {
        '<div style="color:green">' +
        timeReal.toLocaleTimeString('de-DE', {hour: '2-digit', minute: '2-digit'}) +
        '</div>';
      }
    hidden: true
css:
  table+: "padding: 1px 5px 16px 5px;"
card_mod:
  style:
    $: |
      h1.card-header {
        font-size: 20px;
        padding-top: 3px;
        padding-bottom: 1px; 
      }
```

</details>

---

### 🛠️ Services

DB Info provides these actions:

| Service | Description |
|---|---|
| `db_info.refresh_all` | Manually refreshes **all** DB Info entries at once, instead of waiting for their individual update intervals. Useful for e.g. an automation right before you leave the house. |
| `db_info.pin_connection` | [Pins](#pinning-a-connection) the connection the targeted sensor currently shows, replacing a previously pinned one |
| `db_info.unpin_connection` | Releases the pinned connection. Any connection sensor of the entry can be the target |

Call them under **Developer Tools → Actions** or from YAML:

```yaml
action: db_info.refresh_all
```

```yaml
action: db_info.pin_connection
target:
  entity_id: sensor.home_hbf_verbindung_1
```

---

### 📥 Installation

#### 🔹Via [HACS](https://hacs.xyz/) 
<a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=EiS94&repository=db_info&category=integration" target="_blank"><img src="https://my.home-assistant.io/badges/hacs_repository.svg" alt="Open your Home Assistant instance and open the DB Info Repository inside the Home Assistant Community Store." /></a>

#### 🔹 Manual Installation
Copy the folder: `custom_components/db_info` into your Home Assistant directory: `config/custom_components`

---

### 🗑️ Removal

1. Go to **Settings → Devices & Services → DB Info**, open each entry and remove it (this also removes its sensors, button, switches and datetime entity).
2. If installed via HACS, remove it there too: **HACS → Integrations → DB Info → ⋮ → Remove**.
3. If installed manually, delete the `custom_components/db_info` folder from your Home Assistant config directory.
4. Restart Home Assistant.

---

Enjoy using the integration! 🚆

<a href="https://www.buymeacoffee.com/eis94" target="_blank"><img src="https://cdn.buymeacoffee.com/buttons/default-orange.png" alt="Buy Me A Coffee" height="41" width="174"></a>