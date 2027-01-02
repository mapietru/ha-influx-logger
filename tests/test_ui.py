"""Clicks through the page on a PC and on a phone, every function once."""

import asyncio
import json
import os
import re

from conftest import wait_for
import pytest
import pytest_asyncio
from test_live_care import DAY, HOUR, NOW, OTHER, SECOND, rows, tags, write
from test_live_care import connected as connected
from test_live_export import meter, stored

playwright = pytest.importorskip("playwright.async_api")
expect = playwright.expect

CHROMIUM = os.environ.get("CHROMIUM")
DEVICES = {
    "pc": {"viewport": {"width": 1440, "height": 900}},
    "phone": {
        "viewport": {"width": 390, "height": 844},
        "is_mobile": True,
        "has_touch": True,
        "color_scheme": "dark",
    },
}


@pytest_asyncio.fixture(scope="module")
async def browser(connected):
    async with playwright.async_playwright() as p:
        browser = await p.chromium.launch(
            executable_path=CHROMIUM, args=["--no-proxy-server", "--no-sandbox"]
        )
        yield browser
        await browser.close()


@pytest_asyncio.fixture(params=DEVICES)
async def page(browser, app, request):
    context = await browser.new_context(
        locale="de-DE", timezone_id="Europe/Berlin", **DEVICES[request.param]
    )
    page = await context.new_page()
    page.set_default_timeout(8000)
    expect.set_options(timeout=8000)
    page.device = request.param
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda m: m.type == "error" and errors.append(m.text))
    await page.goto(f"http://127.0.0.1:{app.port}/")
    await page.wait_for_selector("#tabs [aria-current]")
    yield page
    await context.close()
    # A refused request is shown to the user and not an error of the page
    assert [e for e in errors if not re.search("status of (400|502)", e)] == []


async def fits(page):
    """Nothing is wider than the screen and no button is cut off."""
    assert (
        await page.evaluate(
            """() => [...document.querySelectorAll('body *')].filter((node) => {
                const box = node.getBoundingClientRect();
                return box.width && box.right > innerWidth + 1 && !node.closest('svg')
            }).map((node) => node.outerHTML.slice(0, 120))"""
        )
        == []
    )
    assert (
        await page.evaluate(
            """() => [...document.querySelectorAll('.btn, .seg button')]
                .filter((node) => node.offsetParent
                    && node.scrollWidth > node.clientWidth + 1)
                .map((node) => node.textContent)"""
        )
        == []
    )


async def area(page, name):
    tab = page.locator(f"[data-page={name}]")
    await tab.click()
    await expect(tab).to_have_attribute("aria-current", "page")


async def entity(page, name, everything=False):
    await area(page, "list")
    if page.device == "phone" and await page.locator("#main .back").is_visible():
        await page.click("#main .back")
    if everything:
        await page.click("#filters button:text-is('Alle')")
    await page.fill("#search", name)
    await page.click(f".eb:has-text('{name}')")
    await expect(page.locator("#main h1")).to_have_text(name)
    await expect(page.locator("#actions")).to_be_visible()


async def job(page, title):
    await area(page, "care")
    if page.device == "phone" and await page.locator("#main .back").is_visible():
        await page.click("#main .back")
    await page.click(f"#side .row:has-text('{title}')")
    await expect(page.locator("#main h1")).to_have_text(title)


async def pick(page, selector, key, search=None):
    """The menu of the app instead of the one of the browser."""
    button = page.locator(selector)
    await button.click()
    await fits(page)
    if search:
        await page.fill(".menu-search", search)
    await page.click(f'.option[data-key="{key}"]')
    await expect(page.locator(".menu")).to_have_count(0)
    await expect(button).to_have_attribute("data-value", str(key))


async def confirm(page, text):
    """The bar says what will happen, then it is done."""
    await expect(page.locator("#jobbar")).to_contain_text(text)
    await fits(page)
    await page.click("#job-go")
    await expect(page.locator("#jobbar")).to_contain_text("Erledigt.", timeout=30000)


async def undo(page):
    await page.click("#jobbar .btn:has-text('Rückgängig')")
    await expect(page.locator("#toast")).to_contain_text("zurückgenommen", timeout=30000)


@pytest_asyncio.fixture(scope="module")
async def data(app, ha, influx):
    """A sensor with a month of values, one per hour, and some outliers."""
    entity_id = "sensor.ui_power"
    attributes = {
        "friendly_name": "Pumpe Leistung", "unit_of_measurement": "W",
        "state_class": "measurement", "voltage": 231.5, "phase": "L1",
    }  # fmt: skip
    start = NOW - 30 * DAY * SECOND
    lines = [
        f"{tags(entity_id)} value={i % 24 + 100},voltage={230 + i % 3} {start + i * HOUR}"
        for i in range(30 * 24 - 2)
    ]
    lines += [f"{tags(entity_id)} value=9999 {start + 100 * HOUR + SECOND}"]
    await write(influx, lines)
    await write(influx, [f"alt.pumpe value={i / 1000} {start - i * HOUR}"
                         for i in range(1, 200)], OTHER)  # fmt: skip
    await write(influx, [f"ui.verwaist value={i} {start + i * HOUR}" for i in range(9)])
    await ha.state(entity_id, 120, **attributes)
    await app.enable(entity_id)
    await ha.state("sensor.ui_other", 5, friendly_name="Zweiter Sensor")
    await ha.state("sensor.ui_mode", "Eco", friendly_name="Pumpe Betrieb",
                   options=["Eco", "Boost"])  # fmt: skip
    await app.enable("sensor.ui_mode")
    await asyncio.sleep(2)
    return entity_id


async def test_list(page, app, data):
    await expect(page.locator(".ent").first).to_be_visible()
    # A wide page shows the first entity at once, a phone the list
    await expect(page.locator(".ent.cur")).to_have_count(int(page.device == "pc"))
    await fits(page)
    await page.fill("#search", "pumpe leistung")
    await expect(page.locator(".ent")).to_have_count(1)
    await expect(page.locator(".ent .v")).to_contain_text("120 W")
    # Attributes only if they are recorded, all of them under "Alle"
    await page.check("#attributes")
    await page.click("#filters button:text-is('Alle')")
    await expect(page.locator(".at")).to_have_count(2)
    tick = page.locator(".at .switch[aria-label^=voltage]")
    await tick.click()
    await expect(tick).to_have_attribute("aria-checked", "true")
    await page.click("#filters button:text-is('Aufgezeichnet')")
    await expect(page.locator(".at")).to_have_count(1)
    await tick.click()
    await expect(page.locator(".at")).to_have_count(0)
    await page.uncheck("#attributes")
    # Groups, remembered by the device
    await page.fill("#search", "")
    await page.click("#fold button")
    await expect(page.locator(".ent")).to_have_count(0)
    await page.reload()
    await expect(page.locator(".group").first).to_have_attribute("aria-expanded", "false")
    await page.click("#fold button")
    await page.select_option("#group", "")
    # Only copies, left by other tests, always stay a group
    await expect(page.locator(".group:not(:has-text('Kopien'))")).to_have_count(0)
    # Switching on opens the entity
    await page.click("#filters button:text-is('Alle')")
    await page.fill("#search", "zweiter")
    switch = page.locator(".ent .switch")
    if await switch.get_attribute("aria-checked") == "true":
        await switch.click()
        await expect(switch).to_have_attribute("aria-checked", "false")
    await switch.click()
    await expect(page.locator("#main h1")).to_have_text("Zweiter Sensor")
    await expect(page.locator("#main .value").first).to_contain_text("5")
    await page.locator("#main .eh .switch").click()
    await expect(page.locator(".sum")).to_have_text("Wird nicht aufgezeichnet.")


async def test_history(page, influx, data):
    before = await rows(influx, data)
    await entity(page, "Pumpe Leistung")
    await fits(page)
    await page.click("#main .seg button:text-is('Alles')")
    await expect(page.locator(".ends")).to_contain_text("Max 9.999 W")
    await page.select_option("#field", "voltage")
    await expect(page.locator(".ends")).to_contain_text("Max 232")
    await page.select_option("#field", "")
    await expect(page.locator(".ends")).to_contain_text("Max 9.999 W")
    # Mark a part of the chart
    plot = page.locator(".plot")
    box = await plot.bounding_box()
    y = box["y"] + 60
    await page.mouse.move(box["x"] + box["width"] * 0.4, y)
    await expect(page.locator(".tip")).to_be_visible()
    await page.mouse.down()
    await page.mouse.move(box["x"] + box["width"] * 0.45, y)
    await page.mouse.move(box["x"] + box["width"] * 0.5, y)
    await page.mouse.up()
    await expect(page.locator("#actions")).to_contain_text("markiert")
    await fits(page)
    await page.click("#actions button:text-is('Hineinzoomen')")
    await expect(page.locator("#actions")).to_contain_text("Fester Zeitraum")
    first = await page.input_value("#range-from")
    await page.click("#page-back")
    await expect(page.locator("#range-from")).not_to_have_value(first)
    # Correct one value, delete it, and take both back
    await page.locator(".value .btn").first.click()
    await fits(page)
    await page.fill("#correct-0", "42,5")
    await page.press("#correct-0", "Enter")
    await expect(page.locator(".value").first).to_contain_text("42,5 W")
    await page.locator(".value input").first.check()
    await expect(page.locator(".dot.hit")).to_have_count(1)
    await page.click("#actions button:text-is('Löschen')")
    await expect(page.locator("#actions")).to_contain_text("1 Wert aus InfluxDB löschen?")
    await page.click("#actions .danger")
    await expect(page.locator("#toast")).to_contain_text("1 Wert gelöscht")
    for left in (1, 0):
        await page.locator(".inspector .log button").first.click()
        await expect(page.locator("#toast")).to_contain_text("zurückgenommen")
        await expect(page.locator(".inspector .log")).to_have_count(left)
    old = [r for r in await rows(influx, data) if r[0] < NOW - DAY * SECOND]
    assert old == [r for r in before if r[0] < NOW - DAY * SECOND]


async def test_rules(page, app, data):
    await entity(page, "Pumpe Leistung")

    async def saved(**expected):
        async def same():
            found = (await app.get(f"entities/{data}"))["rules"]
            found.pop("attributes", None)
            return found == expected

        await wait_for(same)

    await page.select_option("#rule-repeat_min", "60")
    await expect(page.locator(".rule.own")).to_have_count(1)
    await expect(page.locator(".sum")).to_contain_text(
        "wiederholt gleiche Werte nach 1 h"
    )
    await saved(repeat_min=60)
    # A value that is not in the list
    await page.select_option("#rule-max_value", "other")
    await page.fill("#rule-max_value", "5000,5")
    await page.press("#rule-max_value", "Tab")
    await saved(repeat_min=60, max_value=5000.5)
    await expect(page.locator("#rule-max_value")).to_have_value("5000.5")
    await page.select_option("#rule-zero", "true")
    await saved(repeat_min=60, max_value=5000.5, zero=True)
    # The defaults list it, and lead back
    await area(page, "settings")
    await page.click(".row:has-text('Pumpe Leistung')")
    await expect(page.locator("#main h1")).to_have_text("Pumpe Leistung")
    await page.click("button:text-is('Alles auf Vorgabe')")
    await saved()


async def test_numbers_for_texts(page, app, data):
    await entity(page, "Pumpe Betrieb")
    await page.fill("#number-name", "Leise")
    await page.fill("#number-value", "7")
    # The page is drawn again, what was typed stays
    await page.evaluate("import('./static/entity.js').then(m => m.renderEntity())")
    await page.click(".add button")
    await fits(page)
    await page.click("button:text-is('Zahlen speichern')")

    async def saved():
        return (await app.get("entities/sensor.ui_mode"))["numbers"].get("Leise") == 7

    await wait_for(saved)


async def test_defaults(page, app, influx):
    await area(page, "settings")
    await page.select_option("#rule-silent_h", "24")

    async def saved():
        return (await app.get("settings"))["defaults"].get("silent_h") == 24

    await wait_for(saved)
    await fits(page)
    await page.select_option("#rule-silent_h", "0")
    await page.click("button:text-is('Prüfen und speichern')")
    await expect(page.locator(".result").first).to_contain_text("Gespeichert")
    await page.fill("#db-password", "falsch")
    await page.click("button:text-is('Prüfen und speichern')")
    await expect(page.locator(".result").first).to_contain_text("Nicht gespeichert")
    await page.fill("#enable-list", "- sensor.ui_power\n- sensor.gibt_es_nicht")
    await page.click("button:text-is('Einschalten')")
    await expect(page.locator(".result").last).to_contain_text("sensor.gibt_es_nicht")


async def test_status(page, data):
    await area(page, "status")
    await expect(page.locator(".hours")).to_be_visible()
    await expect(page.locator("#main")).to_contain_text("Aufbewahrung")
    await expect(page.locator("#main")).to_contain_text("ohne Aufzeichnung")
    await fits(page)
    await page.click("button:text-is('Aufräumen')")
    await expect(page.locator("#main h1")).to_have_text("Messreihen löschen")
    await area(page, "status")
    await page.locator(".hb").first.click()
    await expect(page.locator(".sum")).to_be_visible()


async def test_import_from_database(page, influx, data):
    before = await rows(influx, data)
    await job(page, "Daten übernehmen")
    await page.click("#main .seg button:text-is('Datenbank')")
    await page.click("button:text-is('Datenbanken lesen')")
    await pick(page, "#job-database", OTHER)
    await pick(page, "#job-measurement", "alt.pumpe", "pumpe")
    await pick(page, "#job-entity", data)
    await page.fill("#job-factor", "1000")
    await page.press("#job-factor", "Tab")
    await confirm(page, "199 Werte kommen dazu.")
    assert len(await rows(influx, data)) == len(before) + 199
    # The log on the left shows it as well
    if page.device == "pc":
        await expect(page.locator("#side .log").first).to_contain_text("199 Werte")
    await undo(page)
    assert len(await rows(influx, data)) == len(before)


async def test_import_from_csv(page, influx, data, tmp_path):
    file = tmp_path / "alt.csv"
    file.write_text(
        "Zeit;Fühler;Wert\n"
        + "\n".join(
            f"0{day}.03.2024 12:00;{name};{day},5"
            for day in range(1, 8)
            for name in ("a", "b")
        )
    )
    # From the page of the entity, so the target is known
    await entity(page, "Pumpe Leistung")
    await page.click(".inspector .row:has-text('Daten übernehmen')")
    await expect(page.locator("#job-entity")).to_have_attribute("data-value", data)
    await page.click("#main .seg button:text-is('CSV')")
    await page.set_input_files("#job-file", file)
    await expect(page.locator("#job-time")).to_have_attribute("data-value", "0")
    await expect(page.locator("#job-valuecolumn")).to_have_attribute("data-value", "2")
    if await page.locator("#job-only").count():
        await pick(page, "#job-only", "a")
    await confirm(page, "kommen dazu.")
    await undo(page)


async def test_import_from_statistics(page, data):
    await job(page, "Daten übernehmen")
    await page.click("#main .seg button:text-is('HA-Statistik')")
    await pick(page, "#job-entity", "sensor.ui_mode")
    await expect(page.locator("#main .note")).to_contain_text("Langzeitstatistik")
    await expect(page.locator("#job-go")).to_be_disabled()


async def test_condense(page, app, influx, data):
    before = await rows(influx, data)
    await job(page, "Alte Werte verdichten")
    await pick(page, "#job-entity", data)
    await pick(page, "#job-days", "7")
    # One value per hour, only the outlier shares a slot with another one
    await expect(page.locator("#jobbar")).to_contain_text(
        re.compile(r"Aus 55\d Werten werden 55\d")
    )
    await pick(page, "#job-seconds", "3600")
    await page.locator("#main .switch").click()
    await confirm(page, "Aus ")
    await expect(page.locator("#main")).to_contain_text("Läuft schon automatisch")
    assert (await app.get("condense"))[0]["id"] == data
    await undo(page)
    old = [r for r in await rows(influx, data) if r[0] < NOW - DAY * SECOND]
    assert old == [r for r in before if r[0] < NOW - DAY * SECOND]
    await page.click("#main button:text-is('Beenden')")
    await expect(page.locator("#main")).not_to_contain_text("Läuft schon automatisch")
    assert await app.get("condense") == []


async def test_condense_shows_another_part(page, app, ha, influx):
    """The chart starts at the peak, can be moved and keeps its place."""
    entity_id = f"sensor.ui_view_{page.device}"
    await ha.state(entity_id, 1, friendly_name=f"Ausschnitt {page.device}",
                   unit_of_measurement="W", state_class="measurement")  # fmt: skip
    await app.enable(entity_id)
    start = NOW - 4 * DAY * SECOND
    await write(influx, [
        f"{tags(entity_id)} value={i % 50 if 20_000 < i < 20_300 else 0}"
        f" {start + i * 5 * SECOND}" for i in range(40_000)
    ])  # fmt: skip
    await job(page, "Alte Werte verdichten")
    await pick(page, "#job-entity", entity_id)
    await pick(page, "#job-days", "1")
    await pick(page, "#job-seconds", "10")
    view = page.locator(".view")
    chosen = view.locator("[aria-pressed=true]")
    await expect(chosen).to_have_text("10 min")
    # A number of the axis belongs to the peak
    await expect(page.locator("#main .plot")).to_contain_text("40")
    await expect(page.locator("#main path.area")).to_have_count(1)
    await expect(page.locator("#main .legend")).to_contain_text("Min bis Max")
    await fits(page)
    peak = await page.input_value("#view-from")
    for _ in range(5):
        await page.click("#view-back")
    await expect(page.locator("#main .plot")).not_to_contain_text("40")
    moved = await page.input_value("#view-from")
    assert moved < peak
    # Another length of the slots shows the same part
    await pick(page, "#job-seconds", "30")
    await expect(page.locator("#jobbar")).to_contain_text("Aus 4")
    await expect(page.locator("#main .stale")).to_have_count(0)
    assert await page.input_value("#view-from") == moved
    await view.locator("button:text-is('24 h')").click()
    await expect(chosen).to_have_text("24 h")
    await expect(page.locator("#main")).to_contain_text("aus 17.280 Werten")
    if page.device == "pc":
        # Dragging shows the marked part
        box = await page.locator("#main .plot").bounding_box()
        y = box["y"] + box["height"] / 2
        await page.mouse.move(box["x"] + box["width"] * 0.25, y)
        await page.mouse.down()
        await page.mouse.move(box["x"] + box["width"] * 0.5, y, steps=5)
        await page.mouse.up()
        await expect(chosen).to_have_text("6 h")
        await expect(page.locator("#main")).to_contain_text(
            re.compile(r"aus 4\.[23]\d\d")
        )
    await page.fill("#view-from", peak)
    await page.locator("#view-from").blur()
    await expect(page.locator("#main .plot")).to_contain_text("40")
    await fits(page)


async def test_missing_attributes(page, app, ha, influx):
    """Switching on an attribute offers the older values of it."""
    entity_id = f"sensor.ui_fill_{page.device}"
    name = f"Nachtrag {page.device}"
    for value in (1, 2, 3):
        await ha.state(entity_id, value, friendly_name=name, level=value * 10,
                       unit_of_measurement="W", state_class="measurement")  # fmt: skip
        if value == 1:
            await app.enable(entity_id)
        await asyncio.sleep(0.5)
    # Home Assistant writes its history every 5 seconds
    await asyncio.sleep(7)
    await page.reload()
    await entity(page, name)
    # One value is older than the switching on, so there is no "nothing more"
    await page.click("#main .row:has-text('HA-Verlauf übernehmen')")
    await expect(page.locator("#main .note")).to_contain_text("kennt noch")
    await expect(page.locator("#toast")).not_to_contain_text("keine weiteren")
    await page.click("#main .attr button.switch[aria-label^=level]")
    offer = page.locator("#main .note:has-text('fehlt level')")
    await expect(offer).to_contain_text("Home Assistant kennt das Attribut noch")
    await fits(page)
    await offer.locator("button:text-is('Ansehen')").click()
    await expect(page.locator("#main h1")).to_have_text("Daten übernehmen")
    await expect(page.locator("#main .plot")).to_be_visible()
    await expect(page.locator("#job-mode")).to_have_count(0)
    await fits(page)
    await confirm(page, "ergänzt")

    def levels(found):
        fields = [dict(x[2]) for x in found]
        return {x["value"]: x.get("level") for x in fields}

    assert levels(await rows(influx, entity_id)) == {1: 10, 2: 20, 3: 30}
    await undo(page)
    assert levels(await rows(influx, entity_id))[1] is None
    # The same from another database has the form for it
    await page.click("#main .seg button:text-is('Datenbank')")
    await expect(page.locator("#job-mode")).to_have_attribute("data-value", "before")
    await pick(page, "#job-mode", "fields")
    await expect(page.locator("#job-factor")).to_have_count(0)
    await page.click("#main .seg button:text-is('CSV')")
    await expect(page.locator("#job-mode")).to_have_attribute("data-value", "before")
    await expect(page.locator("#job-factor")).to_have_count(1)


async def test_outliers(page, influx, data):
    before = await rows(influx, data)
    await job(page, "Ausreißer suchen")
    await pick(page, "#job-entity", data)
    await pick(page, "#job-days", "0")
    await page.fill("#job-high", "1000")
    await page.press("#job-high", "Tab")
    await expect(page.locator(".dot.hit")).to_have_count(1)
    await confirm(page, "1 Wert wird gelöscht.")
    assert len(await rows(influx, data)) == len(before) - 1
    await undo(page)
    assert len(await rows(influx, data)) == len(before)


async def test_change(page, influx, data):
    before = await rows(influx, data)
    await entity(page, "Pumpe Leistung")
    await page.click("#main .seg button:text-is('7 T')")
    await expect(page.locator(".ends")).to_contain_text("Max 123 W")
    await page.click(".inspector .row:has-text('Zeitraum ändern')")
    await expect(page.locator("#main h1")).to_have_text("Zeitraum ändern")
    await page.click("#main .seg button:text-is('Umrechnen')")
    await expect(page.locator("#job-go")).to_be_disabled()
    await page.fill("#job-factor", "0,5")
    await page.press("#job-factor", "Tab")
    await confirm(page, "werden geändert.")
    assert await rows(influx, data) != before
    await undo(page)
    await page.click("#main .seg button:text-is('Setzen auf')")
    await expect(page.locator("#main .none")).to_contain_text("neuen Wert")
    await page.click("#main .seg button:text-is('Löschen')")
    await expect(page.locator("#job-go")).to_have_text("Löschen")
    old = [r for r in await rows(influx, data) if r[0] < NOW - DAY * SECOND]
    assert old == [r for r in before if r[0] < NOW - DAY * SECOND]


async def test_drop(page, app, data):
    await job(page, "Messreihen löschen")
    line = page.locator("#main label:has-text('ui.verwaist')")
    await line.locator("input").check()
    await confirm(page, "1 Messreihe mit 9 Werten verschwindet.")
    assert "ui.verwaist" not in {m["name"] for m in await app.get("measurements")}
    await undo(page)
    assert "ui.verwaist" in {m["name"] for m in await app.get("measurements")}


async def test_held_values(page, app, ha):
    entity_id = f"sensor.ui_counter_{page.device}"
    counter = {"state_class": "total_increasing", "friendly_name": "Zähler Haus"}
    await ha.state(entity_id, 500, **counter)
    await app.enable(entity_id)
    for value in (501, 0, 502):
        await ha.state(entity_id, value, **counter)
    await asyncio.sleep(1)
    await job(page, "Zurückgehaltene Werte")
    line = page.locator("#main .row:has-text('Zähler Haus: 0')").first
    await expect(line).to_contain_text("davor 501, danach 502")
    await fits(page)
    count = len(await app.get("held"))
    await line.locator("button:text-is('Verwerfen')").click()

    async def decided():
        return len(await app.get("held")) == count - 1

    await wait_for(decided)


async def test_menu(page, data):
    """Search, keys and a name that is not in the list."""
    await job(page, "Daten übernehmen")
    button = page.locator("#job-entity")
    await button.focus()
    await page.keyboard.press("Enter")
    menu = page.locator(".menu")
    await expect(menu).to_be_visible()
    await expect(button).to_have_attribute("aria-expanded", "true")
    await page.keyboard.press("Escape")
    await expect(menu).to_have_count(0)
    await expect(button).to_be_focused()
    # A click elsewhere closes it as well
    await button.click()
    box = await menu.bounding_box()
    await page.mouse.click(box["x"] - 5, box["y"] + box["height"] / 2)
    await expect(menu).to_have_count(0)
    await page.click("#job-measurement")
    await expect(menu).to_be_visible()
    await page.fill(".menu-search", "ui verw")
    await expect(page.locator(".option.at")).to_have_text("ui.verwaist")
    await page.press(".menu-search", "Enter")
    await expect(page.locator("#job-measurement")).to_have_text("ui.verwaist")
    await page.click("#job-measurement")
    await page.fill(".menu-search", "gibt es nicht")
    await page.press(".menu-search", "Enter")
    await expect(page.locator("#job-measurement")).to_have_text("gibt es nicht")
    await page.click("#job-mode")
    await page.keyboard.press("ArrowDown")
    await page.keyboard.press("Enter")
    await expect(page.locator("#job-mode")).to_have_attribute("data-value", "gaps")
    await fits(page)
    await expect(page.locator("#main")).to_contain_text("neu = alt × Faktor + Offset")


async def span(page):
    """Length of the time in the chart in hours."""
    first, last = [
        await page.evaluate(f"new Date(document.getElementById('{x}').value).getTime()")
        for x in ("range-from", "range-to")
    ]
    return (last - first) / 3_600_000


async def test_zoom_and_keys(page, data):
    await entity(page, "Pumpe Leistung")
    await page.click("#main .seg button:text-is('30 T')")
    # A click on the largest value leads to it
    await page.click(".jump:has-text('Max 9.999 W')")
    await expect(page.locator(".value")).to_have_count(1)
    await expect(page.locator(".value")).to_contain_text("9.999 W")
    await expect(page.locator("#actions")).to_contain_text("1 Wert markiert")
    assert await span(page) < 60
    await page.keyboard.press("Escape")
    await expect(page.locator("#actions")).to_contain_text("Fester Zeitraum")
    await page.keyboard.press("Escape")
    await expect(page.locator(".seg [aria-pressed=true]").last).to_have_text("30 T")
    assert await span(page) == pytest.approx(720, abs=2)
    plot = page.locator(".plot")
    if page.device == "pc":
        box = await plot.bounding_box()
        x, y = box["x"] + box["width"] * 0.25, box["y"] + 50
        before = await page.input_value("#range-from")
        await page.mouse.move(x, y)
        # Without Ctrl nothing is zoomed
        await page.mouse.wheel(0, 30)
        await asyncio.sleep(0.4)
        assert await page.input_value("#range-from") == before
        await page.locator("#main").evaluate("(node) => { node.scrollTop = 0 }")
        await page.keyboard.down("Control")
        for _ in range(6):
            await page.mouse.wheel(0, -100)
            await asyncio.sleep(0.03)
        await page.keyboard.up("Control")
        await expect(page.locator("#actions")).to_contain_text("Fester Zeitraum")
        small = await span(page)
        assert 50 < small < 120
        # The time under the pointer stays there
        start = await page.evaluate(
            "new Date(document.getElementById('range-from').value).getTime()"
        )
        middle = start / 3_600_000 + small * 0.25
        first = NOW // SECOND / 3600 - 720 + 180
        assert middle == pytest.approx(first, abs=4)
        # All of it was one step
        await page.keyboard.press("Escape")
        await expect(page.locator(".seg [aria-pressed=true]").last).to_have_text("30 T")
    else:
        # Two fingers, sent as the browser of a phone does
        await plot.scroll_into_view_if_needed()
        box = await plot.bounding_box()
        session = await page.context.new_cdp_session(page)
        y = box["y"] + 60

        async def touch(kind, *shares):
            points = [
                {"x": box["x"] + box["width"] * s, "y": y, "id": i}
                for i, s in enumerate(shares)
            ]
            await session.send(
                "Input.dispatchTouchEvent", {"type": kind, "touchPoints": points}
            )

        await touch("touchStart", 0.4)
        await touch("touchStart", 0.4, 0.6)
        for step in range(1, 6):
            await touch("touchMove", 0.4 - step * 0.06, 0.6 + step * 0.06)
        await touch("touchEnd", 0.1)
        await touch("touchEnd")
        await expect(page.locator("#actions")).to_contain_text("Fester Zeitraum")
        assert await span(page) == pytest.approx(720 / 4, rel=0.1)
        await fits(page)
        await page.keyboard.press("Escape")
        await expect(page.locator(".seg [aria-pressed=true]").last).to_have_text("30 T")
    await page.keyboard.press("+")
    await expect(page.locator("#actions")).to_contain_text("Fester Zeitraum")
    assert await span(page) == pytest.approx(360, abs=2)
    first = await page.input_value("#range-from")
    await page.keyboard.press("ArrowLeft")
    await expect(page.locator("#range-from")).not_to_have_value(first)
    await page.keyboard.press("ArrowRight")
    await expect(page.locator("#range-from")).to_have_value(first)
    await page.keyboard.press("-")
    await page.click("#main .seg button:text-is('24 h')")
    await expect(page.locator(".seg [aria-pressed=true]").last).to_have_text("24 h")
    assert await span(page) == pytest.approx(24, abs=0.1)
    if page.device == "phone":
        return
    await page.fill("#search", "")
    await page.keyboard.press("Escape")
    title = await page.locator("#main h1").inner_text()
    # "Pumpe Betrieb" is always above it, below may be nothing
    await page.keyboard.press("ArrowUp")
    await expect(page.locator("#main h1")).not_to_have_text(title)
    await page.keyboard.press("ArrowDown")
    await expect(page.locator("#main h1")).to_have_text(title)
    await page.keyboard.press("/")
    await expect(page.locator("#search")).to_be_focused()
    # Typing is typing
    await page.keyboard.type("+-")
    await expect(page.locator("#search")).to_have_value("+-")
    await page.fill("#search", "")


async def test_compare(page, app, ha, influx, data):
    other = f"sensor.ui_twin_{page.device}"
    name = f"Zwilling {page.device}"
    start = (await rows(influx, data))[0][0]
    lines = [
        f"{tags(other)} value={(i % 24 + 100) / 1000!r} {start + i * HOUR}"
        for i in range(30 * 24 - 2)
    ]
    await write(influx, lines)
    await ha.state(other, 0.12, friendly_name=name, unit_of_measurement="kW")
    await app.enable(other)
    await page.reload()
    await entity(page, "Pumpe Leistung")
    await page.click("#main .seg button:text-is('7 T')")
    await page.click("#main button:text-is('Vergleichen')")
    await pick(page, "#compare-other", other)
    await expect(page.locator(".legend")).to_contain_text(name)
    await expect(page.locator(".plot")).to_have_count(2)
    await expect(page.locator(".compare")).to_contain_text("Abweichung im Mittel")
    await expect(page.locator(".compare .note")).to_contain_text("Mit Faktor 1000 passt")
    await fits(page)
    # It follows the time of the chart
    await page.click("#main .seg button:text-is('30 T')")
    await expect(page.locator(".compare")).to_contain_text("vergl")
    await page.click(".compare .seg button:text-is('Datenbank')")
    await pick(page, "#compare-database", OTHER)
    await pick(page, "#compare-measurement", "alt.pumpe")
    await page.click("#main .seg button:text-is('7 T')")
    await expect(page.locator(".compare .hint")).to_contain_text("nicht beide")
    await page.click(".compare .seg button:text-is('Messreihe')")
    await pick(page, "#compare-measurement", other)
    await page.click(".compare .note .btn")
    await expect(page.locator("#main h1")).to_have_text("Daten übernehmen")
    await expect(page.locator("#job-factor")).to_have_value("1000")
    await expect(page.locator("#job-measurement")).to_have_attribute("data-value", other)
    await area(page, "list")
    await expect(page.locator(".compare")).to_be_visible()
    await page.click(".compare button:text-is('Beenden')")
    await expect(page.locator(".plot")).to_have_count(1)
    await app.enable(other, False)


async def test_equal_values(page, app, influx, ha):
    entity_id = f"sensor.ui_states_{page.device}"
    name = f"Zustand {page.device}"
    start = NOW - 20 * DAY * SECOND
    lines = [
        f'{tags(entity_id)} state="{("Auto", "Hand")[i // 500 % 2]}" '
        f"{start + i * 60 * SECOND}"
        for i in range(4000)
    ]
    await write(influx, lines)
    before = await rows(influx, entity_id)
    await ha.state(entity_id, "Auto", friendly_name=name)
    await app.enable(entity_id)
    await page.reload()
    await entity(page, name)
    await page.click(".inspector .row:has-text('Alte Werte verdichten') button")
    await expect(page.locator("#main h1")).to_have_text("Alte Werte verdichten")
    await pick(page, "#job-days", 7)
    await pick(page, "#job-seconds", 3600)
    await expect(page.locator("#main .switch")).to_have_attribute("aria-checked", "true")
    await confirm(page, "Aus 4.000 Werten werden")
    await expect(page.locator("#main")).to_contain_text("gleiche Werte nur alle 1 h")
    left = [r for r in await rows(influx, entity_id) if r[0] < NOW - DAY * SECOND]
    assert len(left) < 100
    await undo(page)
    left = [r for r in await rows(influx, entity_id) if r[0] < NOW - DAY * SECOND]
    assert left == before
    await page.click("#main button:text-is('Beenden')")
    # The other method only offers numbers
    await page.click("#main .seg button:text-is('Mittelwert')")
    await expect(page.locator("#job-entity")).to_have_attribute("data-value", "")
    await fits(page)

    # A number for every text of the whole series
    await job(page, "Zahlen zu Texten")
    await pick(page, "#job-entity", entity_id)
    line = page.locator("#main .row:has(label:text-is('Hand')) input")
    await line.fill("5")
    await line.press("Tab")
    await confirm(page, "2.000 Werte bekommen eine neue Zahl")
    values = {
        dict(f)["state"]: dict(f).get("value")
        for _, _, f in await rows(influx, entity_id)
    }
    assert values["Hand"] == 5
    await undo(page)


async def test_keep_measurement(page, app, influx):
    name = f"ui.fremd_{page.device}"
    await write(influx, [f"{name} value=1 {NOW - 3 * DAY * SECOND}"])
    await job(page, "Messreihen löschen")
    await page.click(f"#main label:has-text('{name}') button:text-is('Behalten')")
    line = page.locator(f"#main div.row:has-text('{name}')")
    await expect(line.locator("button")).to_have_text("Freigeben")
    await expect(page.locator(f"#main label:has-text('{name}')")).to_have_count(0)
    await fits(page)
    await line.locator("button").click()
    await expect(page.locator(f"#main label:has-text('{name}')")).to_have_count(1)


async def test_step_rule_of_an_entity(page, app, ha, data):
    await entity(page, "Pumpe Leistung")
    await page.select_option("#rule-mode", '"all"')
    await expect(page.locator("#rule-repeat_min")).to_be_visible()
    await page.select_option("#rule-repeat_min", "5")
    await page.select_option("#rule-hold_min", "1")

    async def saved():
        found = (await app.get(f"entities/{data}"))["rules"]
        return (found.get("hold_min"), found.get("mode")) == (1, "all")

    await wait_for(saved)
    await page.click("button:text-is('Alles auf Vorgabe')")
    entity_id = f"sensor.ui_date_{page.device}"
    name = f"Termin {page.device}"
    await ha.state(entity_id, "2026-12-31T17:00:00+00:00", friendly_name=name)
    await app.enable(entity_id)
    await page.reload()
    await entity(page, name)
    await page.select_option("#rule-store", "time")
    await expect(page.locator(".inspector code")).to_contain_text("value=1798736400000")
    await page.click(".note button:text-is('Nachtragen')")
    await confirm(page, "eine neue Zahl")


async def test_two_changes_at_once(page, app, data):
    """The second change was sent with the rules from before the first one."""

    async def slow(route):
        await asyncio.sleep(0.5)
        await route.continue_()

    change = """rules => { for (const [id, value] of rules) {
        const select = document.getElementById(id);
        select.value = value;
        select.dispatchEvent(new Event("change")); } }"""
    await page.route("**/api/**", slow)
    await entity(page, "Pumpe Leistung")
    await page.evaluate(change, [["rule-repeat_min", "5"], ["rule-hold_min", "1"]])

    async def saved():
        found = (await app.get(f"entities/{data}"))["rules"]
        return (found.get("repeat_min"), found.get("hold_min")) == (5, 1)

    await wait_for(saved, 8)
    await page.click("button:text-is('Alles auf Vorgabe')")

    await area(page, "settings")
    await page.evaluate(change, [["rule-repeat_min", "5"], ["rule-silent_h", "24"]])
    await page.click("button:text-is('Prüfen und speichern')")

    async def stored():
        found = (await app.get("settings"))["defaults"]
        return (found.get("repeat_min"), found.get("silent_h")) == (5, 24)

    await wait_for(stored, 8)
    # The answer stays, although the page was drawn again
    await expect(page.locator(".result").first).to_contain_text("Gespeichert")
    await page.evaluate(change, [["rule-repeat_min", "0"], ["rule-silent_h", "0"]])
    await asyncio.sleep(3)
    await page.unroute("**/api/**")


async def test_running_job_and_problem(page, app, influx, ha):
    """Progress, cancel, and what the page says when the database is away."""
    entity_id = f"sensor.ui_long_{page.device}"
    await ha.state(entity_id, 1, friendly_name="Lange Reihe", unit_of_measurement="W")
    await app.enable(entity_id)
    start = NOW - 60 * DAY * SECOND
    count = 200_000
    await write(influx, [f"{tags(entity_id)} value={i % 97} {start + i * 20 * SECOND}"
                         for i in range(count)])  # fmt: skip
    await job(page, "Alte Werte verdichten")
    await pick(page, "#job-entity", entity_id)
    await pick(page, "#job-days", "7")
    await expect(page.locator("#job-go")).to_be_enabled()
    await page.click("#job-go")
    await expect(page.locator("#jobbar progress")).to_be_visible()
    await page.click("#jobbar button:text-is('Abbrechen')")
    await expect(page.locator("#jobbar")).to_contain_text("wie vorher", timeout=30000)
    assert len(await rows(influx, entity_id)) >= count
    await app.influx.unplug()
    try:
        await ha.state(entity_id, 2, friendly_name="Lange Reihe", unit_of_measurement="W")
        await area(page, "status")
        await expect(page.locator("#main h1")).to_have_text(
            "InfluxDB ist nicht erreichbar", timeout=20000
        )
        await fits(page)
    finally:
        await app.influx.plug()
    await expect(page.locator("#main h1")).to_have_text(
        re.compile("Alles wird geschrieben|Label|Auftrag|meldet"), timeout=40000
    )


async def job_row(page, title):
    return page.locator(f"#main .row:has-text('{title}')").first


async def test_menu_survives_a_redraw(page, data):
    """The list of measurements comes late and the page is drawn again."""

    async def late(route):
        await asyncio.sleep(2)
        await route.continue_()

    await page.route("**/api/measurements", late)
    async with page.expect_response("**/api/measurements"):
        await job(page, "Daten übernehmen")
        button = page.locator("#job-entity")
        await button.click()
        await expect(button).to_have_attribute("aria-expanded", "true")
        before = await button.element_handle()
    for _ in range(50):
        if not await before.evaluate("node => node.isConnected"):
            break
        await asyncio.sleep(0.1)
    else:
        pytest.fail("The page was not drawn again")
    await expect(page.locator(".menu")).to_be_visible()
    await expect(button).to_have_attribute("aria-expanded", "true")
    await page.keyboard.press("Escape")
    await expect(page.locator(".menu")).to_have_count(0)
    await expect(button).to_have_attribute("aria-expanded", "false")
    await expect(button).to_be_focused()
    await page.unroute_all(behavior="wait")


async def test_queue(page, app, ha, influx):
    """Two jobs, the second one waits, is struck out, and the list tells it all."""
    # Held values, left by other tests, go first on the badge
    ids = [held["id"] for held in await app.get("held")]
    await app.request("POST", "held", {"ids": ids, "write": False})
    names = {}
    for key, days in (("lang", 200), ("kurz", 3)):
        entity_id = f"sensor.ui_queue_{key}_{page.device}"
        name = names[key] = f"Schlange {key} {page.device}"
        await ha.state(entity_id, 1, friendly_name=name, unit_of_measurement="W")
        await app.enable(entity_id)
        start = NOW - (days + 2) * DAY * SECOND
        lines = [
            f"{tags(entity_id)} value={i % 97} {start + i * 15 * SECOND}"
            for i in range(days * 5760)
        ]
        # In parts. The long job has to outlast all clicks, also on a fast machine.
        for part in range(0, len(lines), 50_000):
            await write(influx, lines[part : part + 50_000])
    await asyncio.sleep(1.5)
    await job(page, "Alte Werte verdichten")
    for key in ("lang", "kurz"):
        await pick(page, "#job-entity", f"sensor.ui_queue_{key}_{page.device}")
        await pick(page, "#job-days", "1")
        # The new short slots
        await pick(page, "#job-seconds", "60" if key == "lang" else "5")
        await pick(page, "#job-seconds", "300" if key == "lang" else "60")
        await expect(page.locator("#jobbar")).to_contain_text("Aus ")
        await expect(page.locator("#job-go")).to_be_enabled()
        await page.click("#job-go")
        if key == "lang":
            await expect(page.locator("#jobbar progress")).to_be_visible()
            await page.click("#jobbar button:text-is('Weiterer Auftrag')")
            await expect(page.locator("#jobbar")).to_contain_text("kommt danach")
    await expect(page.locator("#jobbar")).to_contain_text("Wartet.")
    await expect(page.locator("#tabs em.busy")).to_have_text("2")
    await fits(page)
    if page.device == "phone":
        await page.click("#main .back")
    await expect(page.locator("#side .queue")).to_contain_text("1 läuft, 1 wartet")
    await page.click("#side .queue")
    await expect(page.locator("#main h1")).to_have_text("Aufgaben")
    await fits(page)
    running = await job_row(page, names["lang"])
    await expect(running.locator("progress")).to_be_visible()
    await running.locator("button:text-is('Abbrechen')").hover()
    await page.click("#main .row:has-text('kurz') button:text-is('Streichen')")
    await expect(await job_row(page, names["kurz"])).to_contain_text("gestrichen")
    await expect(await job_row(page, names["lang"])).to_contain_text(
        "wurden", timeout=90000
    )
    await expect(page.locator("#tabs em.busy")).to_have_count(0)
    await fits(page)
    await running.locator("button:text-is('Rückgängig')").click()
    await expect(page.locator("#toast")).to_contain_text("zurückgenommen", timeout=90000)


async def test_copy(page, app, influx, data):
    """Copy, compare with the original, condense the copy and delete it."""
    original = await rows(influx, data)
    await entity(page, "Pumpe Leistung")
    await page.click("#main .row:has-text('Messreihe kopieren')")
    await expect(page.locator("#main h1")).to_have_text("Messreihe kopieren")
    name = f"sensor.ui_test_{page.device}"
    await page.fill("#job-name", name)
    await page.press("#job-name", "Enter")
    await expect(page.locator("#jobbar")).to_contain_text("Das Original bleibt")
    await expect(page.locator("#main .row:has-text('Neue Messreihe')")).to_contain_text(
        name
    )
    await confirm(page, "werden kopiert")
    await page.click("#jobbar button:text-is('Kopie ansehen')")
    await expect(page.locator("#main h1")).to_have_text("Pumpe Leistung, Kopie")
    await expect(page.locator("#main .switch")).to_have_count(0)
    await page.click("#main .seg button:text-is('30 T')")
    await expect(page.locator("#main .ends").first).to_contain_text("Anzahl")
    await fits(page)
    await page.click("#main button:text-is('Mit Original vergleichen')")
    await expect(page.locator(".compare")).to_contain_text("Abweichung im Mittel")
    await page.click("#main .row:has-text('Alte Werte verdichten')")
    await expect(page.locator("#job-entity")).to_have_attribute("data-value", name)
    await expect(page.locator("#main .row:has-text('Künftig')")).to_have_count(0)
    await pick(page, "#job-days", "1")
    await pick(page, "#job-seconds", "3600")
    await expect(page.locator("#jobbar")).to_contain_text("nichts zu verdichten")
    # In the list the copies have a group of their own
    await area(page, "list")
    if page.device == "phone":
        await page.click("#main .back")
    await page.fill("#search", name)
    await expect(page.locator("#rows .group")).to_have_count(1)
    await expect(page.locator("#rows .group")).to_contain_text("Kopien")
    await page.click(".eb:has-text('Kopie')")
    await page.click("#main button:text-is('Kopie löschen')")
    await confirm(page, "verschwindet")
    await area(page, "list")
    if page.device == "phone" and await page.locator("#main .back").is_visible():
        await page.click("#main .back")
    await page.fill("#search", name)
    await expect(page.locator("#rows .eb")).to_have_count(0)
    after = await rows(influx, data)
    assert [x for x in after if x in original] == original


async def test_largest_measurements(page, app, data):
    await app.request("POST", "sizes", {})
    await area(page, "status")
    block = page.locator("#main .block:has(h2:text-is('Größte Messreihen'))")
    await expect(block).to_contain_text("Geschätzt", timeout=40000)
    shown = block.locator(".sized")
    assert 1 <= await shown.count() <= 10
    await fits(page)
    more = block.locator("button:has-text('zeigen')")
    if await more.count():
        await more.click()
        await expect(more).to_have_text("Weniger zeigen")
    line = shown.filter(has_text="Pumpe Leistung").first
    await expect(line).to_contain_text("Werte")
    await line.locator("button:text-is('Verdichten')").click()
    await expect(page.locator("#job-entity")).to_have_attribute("data-value", data)
    await area(page, "status")
    line = shown.filter(has_text="ui.verwaist").first
    await line.locator("button:text-is('Löschen')").click()
    await expect(page.locator("#main h1")).to_have_text("Messreihen löschen")
    await expect(page.locator("#main")).to_contain_text("ui.verwaist")


async def test_direct_link(browser, app, data):
    """Inside of Home Assistant the address chooses the entity."""
    page = await browser.new_page()
    await page.route(
        f"http://127.0.0.1:{app.port}/frame",
        lambda route: route.fulfill(
            content_type="text/html",
            body='<iframe src="/" style="width:1200px;height:800px"></iframe><script>'
            "addEventListener('message', (e) => { if (e.data.type.endsWith("
            "'subscribe-properties')) e.source.postMessage({type:"
            "'home-assistant/properties', narrow: true, route: {path: '/"
            + data
            + "'}}, '*'); else document.title = JSON.stringify(e.data) })</script>",
        ),
    )
    await page.goto(f"http://127.0.0.1:{app.port}/frame")
    frame = page.frame_locator("iframe")
    await expect(frame.locator("#main h1")).to_have_text("Pumpe Leistung")
    await expect(frame.locator("#menu")).to_be_visible()
    # The dialog with the details opens in the frame around the app
    await page.evaluate(
        """() => { const home = document.createElement('home-assistant');
        home.addEventListener('hass-more-info',
            (e) => { document.title = `Details ${e.detail.entityId}`; });
        document.body.append(home) }"""
    )
    await frame.locator("button:text-is('Details in Home Assistant')").click()
    await expect(page).to_have_title(f"Details {data}")
    await frame.locator("button:text-is('Verlauf in Home Assistant')").click()
    await expect(page).to_have_title(re.compile("navigate"))
    assert json.loads(await page.title())["path"] == f"/history?entity_id={data}"
    await page.close()


async def test_steps(page, app, ha, influx):
    """From the page of an entity, with a preview of the old slopes."""
    entity_id = f"sensor.ui_steps_{page.device}"
    name = f"Warmwasser {page.device}"
    await ha.state(entity_id, "Eco", friendly_name=name, options=["Eco", "Boost"])
    start = NOW - 2 * DAY * SECOND
    await write(influx, [
        f'{tags(entity_id)} state="{"Boost" if i % 2 else "Eco"}" {start + i * HOUR}'
        for i in range(40)
    ])  # fmt: skip
    await app.enable(entity_id)
    await asyncio.sleep(1.5)
    before = await rows(influx, entity_id)
    await page.reload()
    await entity(page, name)
    await page.click("#main .row:has-text('Stufen ergänzen')")
    await expect(page.locator("#main h1")).to_have_text("Stufen ergänzen")
    await expect(page.locator("#job-entity")).to_have_attribute("data-value", entity_id)
    await expect(page.locator("#main .plot path")).to_have_count(2)
    await expect(page.locator("#main")).to_contain_text("0 = Eco, 1 = Boost")
    await expect(page.locator("#main")).to_contain_text("noch keine Zahl")
    if folder := os.environ.get("SHOTS"):
        await page.screenshot(path=f"{folder}/steps_{page.device}.png", full_page=True)
    await expect(page.locator("#jobbar")).to_contain_text(re.compile("(39|40) Werte"))
    await fits(page)
    await page.click("#view-back")
    await expect(page.locator("#main")).to_contain_text("Im Ausschnitt")
    await pick(page, "#job-seconds", "1800")
    await expect(page.locator("#main")).to_contain_text("Wiederholte Werte")
    await expect(page.locator("#jobbar")).to_contain_text(re.compile("9[6-9] Werte"))
    await pick(page, "#job-seconds", "0")
    await confirm(page, "Werte kommen dazu")
    assert len(await rows(influx, entity_id)) in (len(before) + 39, len(before) + 40)
    await undo(page)
    assert await rows(influx, entity_id) == before
    # All at once
    await pick(page, "#job-entity", "")
    await expect(page.locator("#jobbar")).to_contain_text("dazu")
    await fits(page)


async def test_home_assistant_writes_too(page, app, data):
    """The page of the state tells it, and an entity which rules have no effect."""
    await app.rules(data, min_delta=2, decimals=1)

    async def status(route):
        answer = await route.fetch()
        body = await answer.json()
        twin = {"kind": "twin", "text": "Home Assistant schreibt auch selbst in „x“",
                "detail": "Die InfluxDB-Integration ist noch aktiv.", "problem": False,
                "target": ""}  # fmt: skip
        body |= {"twin": True, "messages": [*body["messages"], twin]}
        await route.fulfill(response=answer, json=body)

    await page.route("**/api/status", status)
    await page.reload()
    await area(page, "status")
    await expect(page.locator("#main")).to_contain_text("schreibt auch selbst")
    await fits(page)
    await entity(page, "Pumpe Leistung")
    warning = page.locator(".warn:has-text('schreibt noch selbst')")
    await expect(warning).to_contain_text("wirken nicht: Kleinste Änderung, Runden.")
    await app.rules(data)
    await page.unroute("**/api/status")
    await page.reload()
    await entity(page, "Pumpe Leistung")
    await expect(warning).to_have_count(0)


async def test_statistics_of_home_assistant(page, app, ha, influx):
    """Older hours of a counter, with the backup that is needed."""
    entity_id, name = f"sensor.ui_export_{page.device}", f"Zähler {page.device}"
    old = await meter(
        app, ha, influx, f"ui_export_{page.device}", lambda h: 500 + h * 1.5,
        days=100, friendly_name=name,
    )  # fmt: skip
    assert old == entity_id
    there = await stored(ha, entity_id)
    await page.reload()
    await entity(page, name)
    await page.click("#main .row:has-text('In HA-Statistik schreiben')")
    await expect(page.locator("#main h1")).to_have_text("In HA-Statistik schreiben")
    await expect(page.locator("#job-entity")).to_have_attribute("data-value", entity_id)
    await expect(page.locator("#main .plot path")).to_have_count(2)
    await expect(page.locator("#main")).to_contain_text(
        "Zum Vergleich mit eigenen Zahlen"
    )
    await expect(page.locator("#jobbar")).to_contain_text("2.352 Stunden kommen dazu")
    backup = page.locator("#main .switch")
    if await backup.count():
        await expect(page.locator("#jobbar")).to_contain_text("Backup bestätigen")
        await expect(page.locator("#job-go")).to_be_disabled()
        await backup.click()
    await expect(page.locator("#job-go")).to_be_enabled()
    await fits(page)
    if folder := os.environ.get("SHOTS"):
        await page.screenshot(path=f"{folder}/export_{page.device}.png", full_page=True)
    await page.fill("#job-limit", "0,5")
    await page.keyboard.press("Tab")
    await expect(page.locator("#main")).to_contain_text("Über dem größten Zuwachs")
    await page.fill("#job-limit", "")
    await page.keyboard.press("Tab")
    await expect(page.locator("#main")).not_to_contain_text("Über dem größten Zuwachs")
    await confirm(page, "Stunden kommen dazu")
    await expect(page.locator("#jobbar")).to_contain_text("2.352 Stunden ab")
    assert len(await stored(ha, entity_id)) == 2352 + len(there)
    if page.device == "phone":
        await page.click("#main .back")
    await expect(page.locator("#side .log").first).to_contain_text("2.352 Stunden nach")
    if page.device == "phone":
        await page.click("#side .row:has(b:text-is('In HA-Statistik schreiben'))")
    await undo(page)
    assert await stored(ha, entity_id) == there


async def test_progress_tells_more(page, app, data):
    """Values, the present step, the time, and that the database is away."""
    job_ = {
        "id": "1", "kind": "condense", "title": "Werte verdichten", "target": "Ventil",
        "state": "running", "done": 120000, "total": 414000, "unit": "Werte",
        "step": "Ventil Bad, 3 von 12, 03.2026", "waits": "", "took": 185, "created": 1,
        "started": 1, "ended": 0, "text": "", "error": "", "entry": "", "made": "",
    }  # fmt: skip

    async def jobs(route):
        body = {"job": job_, "jobs": [job_], "background": [], "planned": None}
        await route.fulfill(json=body)

    await page.route("**/api/job", jobs)
    await page.reload()
    await area(page, "care")
    await page.click("#side .row.queue")
    progress = page.locator("#main .progress")
    await expect(progress).to_contain_text("120.000 von 414.000 Werten, seit 3 min")
    await expect(progress).to_contain_text("Ventil Bad, 3 von 12, 03.2026")
    await fits(page)
    if folder := os.environ.get("SHOTS"):
        await page.screenshot(path=f"{folder}/progress_{page.device}.png")
    job_["waits"] = "InfluxDB"
    await expect(progress).to_contain_text("Wartet auf InfluxDB, macht dann weiter")
    await page.unroute("**/api/job")


async def test_somebody_else_goes_on(page, app, influx, data):
    """A mark in the list and on the page, and nothing that looks unused."""
    entity_id = "sensor.ui_other"
    await app.enable(entity_id)
    await app.request("POST", f"entities/{entity_id}/enabled", {"on": False})
    later = (NOW // SECOND + 2 * 3600) * SECOND
    await write(influx, [f"{tags(entity_id)} value=5 {later}"])
    assert [x["foreign"] for x in await app.get("measurements") if x["name"] == entity_id]
    await page.reload()
    await entity(page, "Zweiter Sensor", everything=True)
    await expect(
        page.locator(".warn:has-text('bekommt aber noch Werte')")
    ).to_be_visible()
    await expect(page.locator("#rows .ent")).to_contain_text(["bekommt noch Werte"])
    await fits(page)
    await job(page, "Messreihen löschen")
    hint = page.locator("#main .hint:has-text('zeichnet die App nicht auf')")
    await expect(hint).to_be_visible()
    await expect(page.locator(f"#main label:has-text('{entity_id}')")).to_have_count(0)
    await page.fill("#job-query", "ui_other")
    line = page.locator(f"#main label:has-text('{entity_id}')")
    await expect(line).to_contain_text("bekommt noch Werte")
    await line.locator("input").check()
    await expect(page.locator("#main")).to_contain_text("entsteht sofort wieder neu")
    await fits(page)
    await influx.query(f'DROP MEASUREMENT "{entity_id}"')
