"""Pico Post receiver for Pico 2 W + Waveshare Pico-LCD-1.3.
Install the official Waveshare driver as lcd_driver.py alongside this file.
Create pico_config.py on your Pico using the supplied template.
"""
import os
import binascii
import framebuf
import gc
import hashlib
import json
import machine
import socket
import time
import ntptime
import network
import requests
import ota_updater
import pico_config
from machine import ADC, Pin, PWM, WDT, Timer
from lcd_driver import LCD_1inch3

# pico_config.py lives on your Pico, next to main.py and lcd_driver.py.
from pico_config import (MESSAGE_URL, PAIRING_KEY,
                         POLL_SECONDS, WATCHDOG_TIMEOUT_MS, HTTP_TIMEOUT_SECONDS)

def firmware_version():
    digest = hashlib.sha256()
    with open('pico_app.py', 'rb') as firmware:
        while True:
            chunk = firmware.read(1024)
            if not chunk:
                break
            digest.update(chunk)
    return binascii.hexlify(digest.digest()).decode()[:12]


FIRMWARE_VERSION = firmware_version()
IDLE_POLL_MS = 20 * 60 * 1000
FIRMWARE_CHECK_MS = 20 * 60 * 1000
watchdog = None
started_at = time.ticks_ms()
activity = None
screen_button = None
screen_last_count = 0
screen_last_press = None
screensaver_active = False
screen_last_draw = None
screen_notice_seen = 0
screen_notice_visible = False
backlight = None
BACKLIGHT_ON_DUTY = 32768
BACKLIGHT_IDLE_MS = 60 * 1000
WATCHDOG_EVENT_PREFIX = 'watchdog-reset-'
# Setup started by the button gives up after this long and keeps the saved Wi-Fi.
WIFI_SETUP_TIMEOUT_MS = 5 * 60 * 1000
MAX_QUEUED_SENSOR_EVENTS = 50
battery_label = "BAT --"


def timestamped_error(message):
    if clock.synced:
        now = time.gmtime()
        stamp = '%04d-%02d-%02d %02d:%02d:%02d UTC' % now[:6]
    else:
        elapsed = time.ticks_diff(time.ticks_ms(), started_at) // 1000
        stamp = 'UTC not synced; uptime %ds' % elapsed
    return RuntimeError('[' + stamp + '] ' + message)


def feed_watchdog():
    # Never feed from an IRQ or background timer: stalled code must reset.
    if watchdog is not None:
        watchdog.feed()


class AppRejectedError(Exception):
    """The app answered, but refused this one request (HTTP 4xx other than 401/404)."""


def fetch(method, url, payload=None, expect_json=False):
    feed_watchdog()
    response = requests.request(method, url,
                                headers={'Authorization': 'Bearer ' + PAIRING_KEY,
                                         'X-Firmware-Version': FIRMWARE_VERSION},
                                json=payload, timeout=HTTP_TIMEOUT_SECONDS)
    try:
        if response.status_code == 401:
            raise timestamped_error('Pairing key rejected. Check PAIRING_KEY.')
        if response.status_code >= 500:
            raise OSError('App HTTP status: ' + str(response.status_code))
        if response.status_code == 404:
            raise timestamped_error('App HTTP status: 404. Check MESSAGE_URL.')
        if response.status_code != 200:
            raise AppRejectedError('App HTTP status: ' + str(response.status_code))
        return response.json() if method == 'GET' or expect_json else None
    finally:
        response.close()
        feed_watchdog()


def post_event(url, payload):
    """Send a history event. Drop it if the app rejects it, so it cannot block later events."""
    try:
        fetch('POST', url, payload)
    except AppRejectedError as error:
        print('Event dropped:', error)


class DisplayClock:
    def __init__(self):
        self.synced = False
        self.utc_offset = 0
        self.timezone = 'UTC'
        self.next_sync = None

    def set_from_server(self, unix_time):
        """Set the RTC from the app's clock; avoids a blocking DNS lookup for NTP."""
        now = time.ticks_ms()
        if self.next_sync is not None and time.ticks_diff(now, self.next_sync) < 0:
            return
        if type(unix_time) is not int or unix_time < 1700000000:
            return
        epoch_offset = 946684800 if time.gmtime(0)[0] == 2000 else 0
        tm = time.gmtime(unix_time - epoch_offset)
        machine.RTC().datetime((tm[0], tm[1], tm[2], tm[6] + 1, tm[3], tm[4], tm[5], 0))
        self.synced = True
        self.next_sync = time.ticks_add(now, 3600000)

    def sync(self):
        now = time.ticks_ms()
        if self.next_sync is not None and time.ticks_diff(now, self.next_sync) < 0:
            return
        feed_watchdog()
        try:
            ntptime.settime()
        except OSError:
            # NTP may be blocked or temporarily unavailable; keep app delivery working.
            self.next_sync = time.ticks_add(time.ticks_ms(), 60000)
            print('Clock sync unavailable; retrying in one minute.')
        else:
            self.synced = True
            self.next_sync = time.ticks_add(time.ticks_ms(), 3600000)
        feed_watchdog()

    def label(self):
        if not self.synced:
            return 'UTC --:--:--'
        now = time.gmtime(time.time() + self.utc_offset)
        return '%s %02d:%02d:%02d' % (self.timezone, now[3], now[4], now[5])


clock = DisplayClock()


def clock_indicator(lcd):
    lcd.fill_rect(0, 202, 240, 18, 0)
    time_text = clock.label().split(' ')[-1]
    large_text(lcd, time_text, 0, 203)
    battery_text = battery_label.replace('BAT ', '').replace('USB POWER', 'USB')
    large_text(lcd, battery_text, 240 - len(battery_text) * 16, 203)


def wifi_indicator(lcd, status):
    update_screensaver(lcd)
    if screensaver_active:
        return
    # Wi-Fi arcs in the top-right corner, alongside the title.
    lcd.fill_rect(196, 2, 44, 20, 0)
    color = 0xffff
    lcd.line(200, 7, 206, 3, color)
    lcd.line(206, 3, 216, 3, color)
    lcd.line(216, 3, 222, 7, color)
    lcd.line(204, 11, 208, 8, color)
    lcd.line(208, 8, 214, 8, color)
    lcd.line(214, 8, 218, 11, color)
    lcd.line(208, 14, 211, 12, color)
    lcd.line(211, 12, 214, 14, color)
    lcd.fill_rect(210, 17, 3, 3, color)
    if status == 'OFF':
        lcd.line(200, 19, 222, 2, 0x00f8)
        lcd.line(201, 19, 223, 2, 0x00f8)
    elif status != 'ON':
        lcd.text('?', 229, 8, color)
    clock_indicator(lcd)
    lcd.show()


def wait_with_wifi(lcd, wlan, duration_ms, wake_for_sensors=False):
    # Refresh the link indicator while a message page is being displayed.
    start = time.ticks_ms()
    previous = None
    while time.ticks_diff(time.ticks_ms(), start) < duration_ms:
        update_screensaver(lcd)
        if screen_button is not None and (
                screen_button.events or screen_button.wifi_setup_requested
                or (wake_for_sensors and (screen_button.door_events or screen_button.tilt_events))):
            return
        status = 'ON' if wlan.isconnected() else 'OFF'
        state = (status, clock.label())
        if state != previous:
            wifi_indicator(lcd, status)
            previous = state
        feed_watchdog()
        time.sleep_ms(250)


DEFAULT_CHECKING_MESSAGE = 'One moment please...'
DEFAULT_WAITING_MESSAGE = 'Even geduld voor de volgende borrel (nog {minutes} minuten).'


def wrap_waiting_message(text, columns=15):
    lines = []
    for paragraph in text.split('\n'):
        while len(paragraph) > columns:
            split = paragraph.rfind(' ', 0, columns + 1)
            if split <= 0:
                split = columns
            lines.append(paragraph[:split])
            paragraph = paragraph[split:].lstrip(' ')
        lines.append(paragraph)
    return lines


def large_text(lcd, text, x, y, x_scale=2, y_scale=2):
    """Render the built-in 8x8 font using a tiny glyph buffer."""
    glyph = framebuf.FrameBuffer(bytearray(8), 8, 8, framebuf.MONO_HLSB)
    for index, character in enumerate(text):
        glyph.fill(0)
        glyph.text(character, 0, 0, 1)
        for gy in range(8):
            for gx in range(8):
                if glyph.pixel(gx, gy):
                    lcd.fill_rect(x + (index * 8 + gx) * x_scale,
                                  y + gy * y_scale, x_scale, y_scale, 0xffff)


def render_logo(lcd):
    """Draw the optional RGB565 image, or the built-in wordmark."""
    try:
        logo = open('startup_logo.rgb565', 'rb')
    except OSError as error:
        if error.errno != 2:
            raise
        # Keep a useful startup display when the optional image is not installed.
        lcd.fill(0)
        lcd.rect(36, 56, 168, 115, 0xffff)
        lcd.fill_rect(105, 75, 30, 6, 0xffff)
        lcd.fill_rect(117, 63, 6, 30, 0xffff)
        large_text(lcd, 'Drink Buddy', 32, 108)
        lcd.text('CONNECTING YOUR WORLD', 36, 147, 0xffff)
    else:
        try:
            view = memoryview(lcd.buffer)
            offset = 0
            while offset < len(view):
                amount = logo.readinto(view[offset:offset + 4096])
                if not amount:
                    raise ValueError('startup_logo.rgb565 must contain 115200 bytes')
                offset += amount
                feed_watchdog()
            if logo.read(1):
                raise ValueError('startup_logo.rgb565 must contain 115200 bytes')
        finally:
            logo.close()
    lcd.show()


def show_startup_logo(lcd, duration_ms=10000):
    render_logo(lcd)
    start = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), start) < duration_ms:
        feed_watchdog()
        time.sleep_ms(100)


def update_screensaver(lcd):
    global screen_last_count, screen_last_press, screensaver_active
    global screen_notice_seen, screen_notice_visible
    if screen_button is None:
        return
    now = time.ticks_ms()
    notice_active = (screen_button.notice_until is not None and
                     time.ticks_diff(screen_button.notice_until, now) > 0)
    new_notice = screen_button.notice_version != screen_notice_seen
    redraw = new_notice or notice_active != screen_notice_visible
    screen_notice_seen = screen_button.notice_version
    screen_notice_visible = notice_active
    if (screen_button.stable == 0 or screen_button.total != screen_last_count
            or (new_notice and notice_active)):
        screen_last_count = screen_button.total
        screen_last_press = now
        if screensaver_active:
            screensaver_active = False
            backlight.duty_u16(BACKLIGHT_ON_DUTY)
            redraw = True
    elif not screensaver_active and time.ticks_diff(now, screen_last_press) >= BACKLIGHT_IDLE_MS:
        screensaver_active = True
        backlight.duty_u16(0)
    if redraw and not screensaver_active and screen_last_draw is not None:
        draw(lcd, *screen_last_draw)


def activity_color(count):
    """RGB565 byte order for the Waveshare framebuffer sent directly over SPI."""
    if count >= 4:
        red, green, blue = 255, 0, 0
    elif count >= 2:
        red, green, blue = 255, 165, 0
    elif count >= 1:
        red, green, blue = 255, 255, 0
    else:
        red, green, blue = 144, 238, 144
    rgb565 = ((red >> 3) << 11) | ((green >> 2) << 5) | (blue >> 3)
    return ((rgb565 & 255) << 8) | (rgb565 >> 8)


def draw_activity(lcd):
    """Yesterday first, today last; each with 12 two-hour boxes."""
    if activity is None:
        lcd.text('Activity: syncing...', 4, 50, 0xffff)
        return
    for row, day in enumerate(activity.get('days', [activity])[:2][::-1]):
        y = 48 + row * 20
        large_text(lcd, day['date'], 4, y)
        counts = day.get('counts')
        for index, occupied in enumerate(day['slots']):
            x = 104 + index * 11
            count = counts[index] if counts is not None else int(occupied)
            lcd.fill_rect(x, y, 9, 16, activity_color(count))


def draw_notice(lcd, message):
    # Use the space between the header and clock while a notice is visible.
    top, height, width = 45, 154, 240
    for x_scale, y_scale in ((4, 4), (3, 3), (2, 3), (2, 2)):
        glyph_width = 8 * x_scale
        glyph_height = 8 * y_scale
        line_step = glyph_height + 2
        lines = wrap_waiting_message(message, width // glyph_width)
        text_height = len(lines) * line_step - 2
        if text_height <= height:
            break
    y = top + max(0, (height - text_height) // 2)
    for line in lines:
        if y + glyph_height > top + height:
            break
        large_text(lcd, line, (width - len(line) * glyph_width) // 2, y, x_scale, y_scale)
        y += line_step


def draw(lcd, wifi_status='WAIT', app_status=None):
    global screen_last_draw
    screen_last_draw = (wifi_status, app_status)
    update_screensaver(lcd)
    if screensaver_active:
        return
    lcd.fill(0)
    large_text(lcd, 'Drink Buddy', 8, 4)
    lcd.hline(8, 44, 224, 0xffff)
    lcd.hline(8, 199, 224, 0xffff)
    if screen_button is not None and screen_notice_visible:
        draw_notice(lcd, screen_button.notice_text)
    else:
        draw_activity(lcd)
        lcd.hline(8, 86, 224, 0xffff)
    lcd.text('FW ' + FIRMWARE_VERSION, 8, 28, 0xffff)
    if app_status:
        lcd.text(app_status, 8, 224, 0xffff)
    wifi_indicator(lcd, wifi_status)


def read_battery(wlan):
    """Temporarily stop Wi-Fi to measure the shared VSYS input."""
    if Pin('WL_GPIO2', Pin.IN).value():
        return 'USB POWER'
    wlan.active(False)
    try:
        Pin(25, Pin.OUT, Pin.PULL_DOWN).value(1)
        Pin(29, Pin.IN)
        voltage = ADC(3).read_u16() * (3 * 3.3 / 65535)
    finally:
        Pin(29, Pin.ALT, Pin.PULL_DOWN, alt=7)
        wlan.active(True)
    if voltage < 2.0 or voltage > 4.5:
        return 'BAT --'
    percentage = max(0, min(100, int((voltage - 2.8) * 100 / (4.2 - 2.8))))
    return 'BAT ~%d%%' % percentage


def connect(wlan, credentials, on_status, should_cancel=None):
    feed_watchdog()
    if wlan.isconnected():
        return
    on_status('JOIN')
    wlan.active(True)
    wlan.disconnect()
    wlan.connect(*credentials)
    start = time.ticks_ms()
    while not wlan.isconnected():
        if should_cancel is not None and should_cancel():
            return
        if wlan.status() < 0 or time.ticks_diff(time.ticks_ms(), start) > 20000:
            raise OSError('Wi-Fi connection failed')
        on_status('JOIN')
        feed_watchdog()
        time.sleep_ms(250)
    wlan.config(pm=network.WLAN.PM_POWERSAVE)
    on_status('ON')


# CYW43_AUTH_WPA2_AES_PSK from the Pico SDK.
SETUP_WPA2 = 0x00400004
WIFI_SETTINGS = 'wifi_settings.json'
SETUP_PAGE = """<!doctype html>
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DrinkBuddy Wi-Fi setup</title>
<style>
body{font:1rem system-ui;max-width:28rem;margin:3rem auto;padding:0 1rem;color:#173125}
label,input,button{display:block}input,button{font:inherit;padding:.65rem;margin:.35rem 0 1rem}
input{box-sizing:border-box;width:100%%}
</style>
<h1>Connect DrinkBuddy</h1><p>Enter the name and password of your 2.4 GHz Wi-Fi network.</p>
<form method="post" action="/">
<input type="hidden" name="token" value="%s">
<label for="ssid">Wi-Fi network name</label>
<input id="ssid" name="ssid" maxlength="32" required>
<label for="password">Wi-Fi password</label>
<input id="password" name="password" type="password" maxlength="63">
<button>Connect</button>
</form>
"""


def valid_wifi(ssid, password):
    return (isinstance(ssid, str) and 1 <= len(ssid.encode()) <= 32
            and isinstance(password, str)
            and (not password or 8 <= len(password.encode()) <= 63)
            and '\x00' not in ssid and '\x00' not in password)


def load_wifi():
    try:
        with open(WIFI_SETTINGS) as file:
            saved = json.load(file)
    except OSError as error:
        if error.args[0] != 2:
            raise
    except ValueError:
        pass
    else:
        if isinstance(saved, list) and len(saved) == 2 and valid_wifi(*saved):
            return tuple(saved)
    ssid = getattr(pico_config, 'WIFI_SSID', '')
    password = getattr(pico_config, 'WIFI_PASSWORD', '')
    if ssid != 'YOUR_WIFI_NAME' and valid_wifi(ssid, password):
        return ssid, password
    return None


def save_wifi(credentials):
    temporary_file = WIFI_SETTINGS + '.tmp'
    with open(temporary_file, 'w') as file:
        json.dump(credentials, file)
    os.rename(temporary_file, WIFI_SETTINGS)


def decode_form_value(value):
    result = bytearray()
    parts = value.replace(b'+', b' ').split(b'%')
    result.extend(parts[0])
    for part in parts[1:]:
        result.extend(binascii.unhexlify(part[:2]))
        result.extend(part[2:])
    return result.decode('utf-8')


def reply_setup(client, status, html):
    body = html.encode()
    feed_watchdog()
    client.write(('HTTP/1.1 %s\r\nContent-Type: text/html; charset=utf-8\r\n'
                  'Cache-Control: no-store\r\nConnection: close\r\n'
                  'Content-Length: %d\r\n\r\n' % (status, len(body))).encode())
    feed_watchdog()
    client.write(body)


def setup_request(client, token):
    client.settimeout(1)
    start = time.ticks_ms()
    request = b''
    while b'\r\n\r\n' not in request:
        feed_watchdog()
        chunk = client.recv(512)
        if not chunk or len(request) + len(chunk) > 4096 or time.ticks_diff(time.ticks_ms(), start) > 3000:
            return None
        request += chunk
    headers, body = request.split(b'\r\n\r\n', 1)
    lines = headers.split(b'\r\n')
    method = lines[0].split(b' ')[:2]
    if method == [b'GET', b'/']:
        reply_setup(client, '200 OK', SETUP_PAGE % token)
        return None
    if method != [b'POST', b'/']:
        reply_setup(client, '404 Not Found', '<a href="/">Open DrinkBuddy Wi-Fi setup</a>')
        return None
    try:
        length = next((int(line.split(b':', 1)[1]) for line in lines[1:]
                       if line.lower().startswith(b'content-length:')), 0)
        if not 1 <= length <= 1024:
            raise ValueError()
        while len(body) < length:
            feed_watchdog()
            chunk = client.recv(length - len(body))
            if not chunk or time.ticks_diff(time.ticks_ms(), start) > 3000:
                return None
            body += chunk
        fields = {}
        for field in body[:length].split(b'&'):
            name, value = field.split(b'=', 1)
            fields[name] = decode_form_value(value)
        ssid = fields.get(b'ssid')
        password = fields.get(b'password')
        if fields.get(b'token') != token or not valid_wifi(ssid, password):
            raise ValueError()
    except (ValueError, UnicodeError):
        reply_setup(client, '400 Bad Request', '<p>Check the Wi-Fi details and try again.</p>' + SETUP_PAGE % token)
        return None
    reply_setup(client, '200 OK',
                '<h1>Testing Wi-Fi</h1><p>Check the DrinkBuddy screen. If the connection fails, '
                'rejoin its setup network and try again.</p>')
    return ssid, password


def setup_screen(lcd, *lines):
    lcd.fill(0)
    for index, line in enumerate(lines):
        lcd.text(line, 8, 24 + index * 24, 0xffff)
    lcd.show()


# Pre-rendered QR for the Pico access point's default setup address.
SETUP_QR_URL = 'http://192.168.4.1/'
SETUP_QR_ROWS = (
    0x0, 0x0, 0x0, 0x0, 0x1fdd97f0,
    0x105cc410, 0x1759c5d0, 0x174af5d0, 0x1756c5d0, 0x104bd410,
    0x1fd557f0, 0x29000, 0x13f0a970, 0x101af9e0, 0xe6aaf90,
    0x19a3a9f0, 0x7699c10, 0x11a4e320, 0x1fdbb8f0, 0x17121150,
    0x13685f60, 0x1ff120, 0x1fda1590, 0x10595120, 0x1759ff90,
    0x175846b0, 0x17414170, 0x10406f70, 0x1fd4f490, 0x0,
    0x0, 0x0, 0x0,
)


# QR version 3-L, mask 0, with one block of 55 data and 15 parity bytes.
# Row masks contain the fixed dark modules and the available data modules.
JOIN_QR_FIXED = (
    0x1fc0007f, 0x10400041, 0x1740015d, 0x1740005d, 0x1740005d, 0x10400041,
    0x1fd5557f, 0x100, 0x46001f7, 0x0, 0x40, 0x0,
    0x40, 0x0, 0x40, 0x0, 0x40, 0x0,
    0x40, 0x0, 0x1f00040, 0x1100100, 0x150017f, 0x1100141,
    0x1f0015d, 0x5d, 0x15d, 0x141, 0x17f,
)
JOIN_QR_DATA = (
    0x1ffe00, 0x1ffe00, 0x1ffe00, 0x1ffe00, 0x1ffe00, 0x1ffe00,
    0x0, 0x1ffe00, 0x1ffe00, 0x1fffffbf, 0x1fffffbf, 0x1fffffbf,
    0x1fffffbf, 0x1fffffbf, 0x1fffffbf, 0x1fffffbf, 0x1fffffbf, 0x1fffffbf,
    0x1fffffbf, 0x1fffffbf, 0x1e0fffbf, 0x1e0ffe00, 0x1e0ffe00, 0x1e0ffe00,
    0x1e0ffe00, 0x1ffffe00, 0x1ffffe00, 0x1ffffe00, 0x1ffffe00,
)
JOIN_QR_RS = (
    0x1d, 0xc4, 0x6f, 0xa3, 0x70, 0x4a,
    0xa, 0x69, 0x69, 0x8b, 0x84, 0x97,
    0x20, 0x86, 0x1a,
)


def qr_field_multiply(left, right):
    result = 0
    while right:
        if right & 1:
            result ^= left
        right >>= 1
        left <<= 1
        if left & 256:
            left ^= 0x11d
    return result


def hotspot_qr(name, password):
    payload = ('WIFI:T:WPA;S:%s;P:%s;;' % (name, password)).encode()
    # The firmware generates both fields from an ASCII prefix and hex digits.
    # Byte mode and the length occupy 12 bits. The final low nibble terminates.
    data = bytearray([0x40 | (len(payload) >> 4)])
    carry = (len(payload) & 15) << 4
    for character in payload:
        data.append(carry | (character >> 4))
        carry = (character & 15) << 4
    data.append(carry)
    pad_start = len(data)
    while len(data) < 55:
        data.append(0xec if (len(data) - pad_start) % 2 == 0 else 0x11)
    parity = bytearray(15)
    for codeword in data:
        factor = codeword ^ parity[0]
        for index, coefficient in enumerate(JOIN_QR_RS):
            following = parity[index + 1] if index < 14 else 0
            parity[index] = following ^ qr_field_multiply(coefficient, factor)
    data.extend(parity)

    rows = list(JOIN_QR_FIXED)
    position = 0
    upward = True
    right = 28
    while right > 0:
        if right == 6:
            right -= 1
        for row in (range(28, -1, -1) if upward else range(29)):
            for column in (right, right - 1):
                module = 1 << column
                if JOIN_QR_DATA[row] & module:
                    dark = (data[position // 8] >> (7 - position % 8)) & 1 if position < 560 else 0
                    if dark ^ ((row + column) % 2 == 0):
                        rows[row] |= module
                    position += 1
        upward = not upward
        right -= 2
    # Add four white modules on every side, matching the setup-page bitmap.
    return [0] * 4 + [reverse_qr_row(row) << 4 for row in rows] + [0] * 4


def reverse_qr_row(row):
    result = 0
    for column in range(29):
        result = (result << 1) | ((row >> column) & 1)
    return result


def draw_setup_qr(lcd, rows, x, y):
    scale = 3
    size = len(rows)
    lcd.fill_rect(x, y, size * scale, size * scale, 0xffff)
    for row, bits in enumerate(rows):
        for column in range(size):
            if bits & (1 << (size - 1 - column)):
                lcd.fill_rect(x + column * scale, y + row * scale, scale, scale, 0)


def show_setup_hotspot(lcd, name, password, address, failure):
    url = 'http://' + address + '/'
    lcd.fill(0)
    large_text(lcd, 'Wi-Fi setup', 4, 1)
    if failure:
        lcd.text('Try again', 164, 5, 0xffff)
    prefix, suffix = name.split('-', 1)
    large_text(lcd, prefix + '-', 4, 19)
    large_text(lcd, suffix, 4, 36)
    lcd.text('Pass:', 4, 58, 0xffff)
    large_text(lcd, password, 44, 54)
    large_text(lcd, address, 0, 73)
    lcd.text('1 Join hotspot', 3, 104, 0xffff)
    draw_setup_qr(lcd, hotspot_qr(name, password), 3, 120)
    if url == SETUP_QR_URL:
        lcd.text('2 Open setup', 130, 104, 0xffff)
        draw_setup_qr(lcd, SETUP_QR_ROWS, 130, 120)
    else:
        lcd.text('2 Open http://', 120, 104, 0xffff)
        lcd.text('address above', 120, 120, 0xffff)
    lcd.show()


def provision_wifi(lcd, wlan, timeout_ms=None):
    """Run the phone setup. Returns new credentials, or None if timeout_ms expires first."""
    backlight.duty_u16(BACKLIGHT_ON_DUTY)
    ap = network.WLAN(network.AP_IF)
    name = 'DrinkBuddy-' + binascii.hexlify(os.urandom(3)).decode()
    password = binascii.hexlify(os.urandom(6)).decode()
    token = binascii.hexlify(os.urandom(16)).decode()
    failure = ''
    started = time.ticks_ms()
    while True:
        wlan.active(False)
        ap.config(ssid=name, key=password, security=SETUP_WPA2)
        ap.active(True)
        try:
            address = ap.ifconfig()[0]
            show_setup_hotspot(lcd, name, password, address, failure)
            listener = socket.socket()
            try:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind((address, 80))
                listener.listen(1)
                listener.settimeout(1)
                credentials = None
                while credentials is None:
                    feed_watchdog()
                    if timeout_ms is not None and time.ticks_diff(time.ticks_ms(), started) > timeout_ms:
                        return None
                    try:
                        client, _ = listener.accept()
                    except OSError as error:
                        if error.args[0] not in (11, 110, 116):
                            raise
                        continue
                    try:
                        credentials = setup_request(client, token)
                    except OSError:
                        # A phone may disconnect or time out mid-request.
                        pass
                    finally:
                        client.close()
                # Give the phone time to receive the response before dropping Wi-Fi.
                feed_watchdog()
                time.sleep_ms(300)
            finally:
                listener.close()
        finally:
            ap.active(False)
        setup_screen(lcd, 'Testing Wi-Fi...')
        try:
            connect(wlan, credentials, lambda status: feed_watchdog())
        except OSError:
            failure = 'Join failed. Try again.'
            continue
        save_wifi(credentials)
        setup_screen(lcd, 'Wi-Fi connected', 'Connecting to DrinkBuddy...')
        return credentials


def restart_after_setup(lcd):
    """Reboot so the Wi-Fi stack starts clean after the setup hotspot.

    New credentials are already saved; after a timeout the saved ones are reused.
    A deliberate reset is not counted as a watchdog reset."""
    setup_screen(lcd, 'Restarting...')
    time.sleep_ms(500)
    machine.reset()


class ButtonA:
    """Debounce press and release with fixed-interval GPIO sampling."""
    WIFI_SETUP_HOLD_MS = 10000

    def __init__(self, pulse_output):
        self.total = 0
        # Queue per-press outcomes until the server acknowledges them.
        self.events = []
        self.ready = False
        self.checking_message = DEFAULT_CHECKING_MESSAGE
        self.pulse_output = pulse_output
        self.pulse_active = False
        self.pulse_gap_ms = 500
        self.cooldown_minutes = 0
        self.waiting_message = DEFAULT_WAITING_MESSAGE
        self.last_action_tick = None
        self.notice_until = None
        self.notice_text = ''
        self.notice_version = 0
        # External switch: physical pin 19 (GP14) to physical pin 18 (GND).
        self.pin = Pin(14, Pin.IN, Pin.PULL_UP)
        self.stable = self.pin.value()
        self.candidate = self.stable
        self.candidate_since = time.ticks_ms()
        self.pressed_since = None
        self.wifi_setup_requested = False
        # The default soft timer works across Pico MicroPython versions.
        self.door_pin = Pin(27, Pin.IN, Pin.PULL_UP)
        self.door_open_level = getattr(pico_config, 'DOOR_OPEN_LEVEL', 0)
        self.door_stable = self.door_candidate = self.door_pin.value()
        self.door_since = time.ticks_ms()
        self.door_events = []
        self.door_sequence = 0
        self.tilt_pin = Pin(26, Pin.IN, Pin.PULL_DOWN)
        self.tilt_active_level = getattr(pico_config, 'TILT_ACTIVE_LEVEL', 1)
        self.tilt_stable = self.tilt_candidate = self.tilt_pin.value()
        self.tilt_since = time.ticks_ms()
        self.tilt_events = []
        self.tilt_sequence = 0
        self.unix_offset = 946684800 if time.gmtime(0)[0] == 2000 else 0
        self.timer = Timer(-1)
        self.timer.init(period=10, mode=Timer.PERIODIC, callback=self.sample)

    def sample(self, timer):
        value = self.pin.value()
        now = time.ticks_ms()
        door_level = self.door_pin.value()
        if door_level != self.door_candidate:
            self.door_candidate = door_level
            self.door_since = now
        if door_level != self.door_stable and time.ticks_diff(now, self.door_since) >= 100:
            self.door_stable = door_level
            if door_level == self.door_open_level:
                self.door_sequence += 1
                opened_at = int(time.time()) + self.unix_offset if clock.synced else None
                self.door_events.append((self.door_sequence, opened_at))
                if len(self.door_events) > MAX_QUEUED_SENSOR_EVENTS:
                    del self.door_events[0]
        tilt_level = self.tilt_pin.value()
        if tilt_level != self.tilt_candidate:
            self.tilt_candidate = tilt_level
            self.tilt_since = now
        if tilt_level != self.tilt_stable and time.ticks_diff(now, self.tilt_since) >= 100:
            self.tilt_stable = tilt_level
            if tilt_level == self.tilt_active_level:
                self.tilt_sequence += 1
                tilted_at = int(time.time()) + self.unix_offset if clock.synced else None
                self.tilt_events.append((self.tilt_sequence, tilted_at))
                if len(self.tilt_events) > MAX_QUEUED_SENSOR_EVENTS:
                    del self.tilt_events[0]
        # Drop expired action times before the tick counter can wrap ambiguously.
        if (self.last_action_tick is not None and
                time.ticks_diff(now, self.last_action_tick) >= 86400000):
            self.last_action_tick = None
        if value != self.candidate:
            self.candidate = value
            self.candidate_since = now
        if (self.candidate != self.stable
                and time.ticks_diff(now, self.candidate_since) >= 100):
            self.stable = self.candidate
            if self.stable == 0:
                if not self.wifi_setup_requested:
                    self.pressed_since = self.candidate_since
            elif self.pressed_since is not None:
                held_ms = time.ticks_diff(self.candidate_since, self.pressed_since)
                self.pressed_since = None
                if held_ms >= self.WIFI_SETUP_HOLD_MS:
                    self.wifi_setup_requested = True
                else:
                    self.total += 1
                    if self.ready:
                        self.events.append(self.total)
                    else:
                        self.notice('Wi-Fi sync needed.', now)
        if (self.pressed_since is not None and self.candidate == 0
                and time.ticks_diff(now, self.pressed_since) >= self.WIFI_SETUP_HOLD_MS):
            self.pressed_since = None
            self.wifi_setup_requested = True

    def notice(self, message, now):
        self.notice_text = message
        self.notice_until = time.ticks_add(now, 20000)
        self.notice_version += 1

    def dispense(self, gap_ms, now):
        self.last_action_tick = now
        # GP22 is open drain: 0 sinks to ground; 1 releases the line.
        self.pulse_active = True
        try:
            for pulse in range(2):
                self.pulse_output.value(0)
                try:
                    time.sleep_ms(100)
                finally:
                    self.pulse_output.value(1)
                if pulse == 0:
                    remaining = gap_ms
                    while remaining > 0:
                        step = min(remaining, 100)
                        time.sleep_ms(step)
                        remaining -= step
                        feed_watchdog()
        finally:
            self.pulse_active = False


def load_watchdog_events(boot_id):
    # RP2350 distinguishes a timer expiry from a forced reset (including OTA).
    if ('RP2350' in os.uname().machine and machine.reset_cause() == machine.WDT_RESET
            and machine.mem32[0x400d8008] & 1):
        with open(WATCHDOG_EVENT_PREFIX + boot_id, 'w'):
            pass
    return [name[len(WATCHDOG_EVENT_PREFIX):] for name in os.listdir()
            if name.startswith(WATCHDOG_EVENT_PREFIX) and len(name) == len(WATCHDOG_EVENT_PREFIX) + 16]


def report_watchdog_events(url, pending):
    if not pending:
        return
    batch = pending[:16]
    try:
        fetch('POST', url, {'event_ids': batch})
    except OSError:
        print('Watchdog history upload unavailable; retrying later.')
        return
    for event_id in batch:
        os.remove(WATCHDOG_EVENT_PREFIX + event_id)
    del pending[:len(batch)]


def main():
    global watchdog, activity, screen_button, screen_last_count, screen_last_press, battery_label
    global screensaver_active, backlight
    if not isinstance(PAIRING_KEY, str) or len(PAIRING_KEY) != 43:
        raise timestamped_error('Provision the pairing key in pico_config.py on your Pico.')
    if not isinstance(MESSAGE_URL, str) or not MESSAGE_URL.startswith('https://') or not MESSAGE_URL.endswith('/device/message'):
        raise timestamped_error('Set MESSAGE_URL to the HTTPS Device polling endpoint in pico_config.py.')
    if (type(POLL_SECONDS) is not int or POLL_SECONDS < 1
            or type(WATCHDOG_TIMEOUT_MS) is not int or not 1000 <= WATCHDOG_TIMEOUT_MS <= 8000
            or type(HTTP_TIMEOUT_SECONDS) is not int or HTTP_TIMEOUT_SECONDS < 1
            or HTTP_TIMEOUT_SECONDS * 1000 >= WATCHDOG_TIMEOUT_MS):
        raise timestamped_error('Check the timing settings in pico_config.py.')
    # Release GP22 before the startup delay, so an active-low interface is off.
    pulse_output = Pin(22, Pin.OPEN_DRAIN, value=1)
    boot_id = binascii.hexlify(os.urandom(8)).decode()
    pending_resets = load_watchdog_events(boot_id)
    force_setup = Pin(14, Pin.IN, Pin.PULL_UP).value() == 0
    tilt_debug = getattr(pico_config, 'TILT_DEBUG', False)
    if tilt_debug:
        print('Tilt debug enabled. Watchdog is off.')
    else:
        print('Starting watchdog in 5 seconds; Ctrl+C to stop for maintenance.')
        time.sleep(5)
        watchdog = WDT(timeout=WATCHDOG_TIMEOUT_MS)
    feed_watchdog()
    ntptime.timeout = 1
    button_url = MESSAGE_URL[:-len('/message')] + '/button'
    firmware_url = MESSAGE_URL[:-len('/message')] + '/firmware'
    tilt_url = MESSAGE_URL[:-len('/message')] + '/tilt'
    door_url = MESSAGE_URL[:-len('/message')] + '/door'
    battery_url = MESSAGE_URL[:-len('/message')] + '/battery'
    watchdog_url = MESSAGE_URL[:-len('/message')] + '/watchdog'
    ota_key = getattr(pico_config, 'OTA_SIGNING_KEY', '')
    next_update_check = None
    pending_event = None
    pending_battery = None
    battery_sequence = 0
    lcd = LCD_1inch3()
    backlight = PWM(Pin(13))
    backlight.freq(1000)
    backlight.duty_u16(BACKLIGHT_ON_DUTY)
    feed_watchdog()
    # After a watchdog reset, skip the 10 s logo so the Pico is back in service sooner.
    show_startup_logo(lcd, 0 if machine.reset_cause() == machine.WDT_RESET else 10000)
    wlan = network.WLAN(network.STA_IF)
    credentials = load_wifi()
    if credentials is None or force_setup:
        # With saved Wi-Fi, a forced setup gives up after a while and keeps using it.
        provision_wifi(lcd, wlan, None if credentials is None else WIFI_SETUP_TIMEOUT_MS)
        restart_after_setup(lcd)
    button = ButtonA(pulse_output)
    def wifi_setup_requested():
        return button.wifi_setup_requested

    screen_button = button
    screen_last_count = button.total
    screen_last_press = time.ticks_ms()
    draw(lcd)
    next_battery_check = None
    next_poll = time.ticks_ms()
    startup_complete = False
    last_tilt_state = None

    def can_check_firmware():
        return (startup_complete and ota_key and not button.wifi_setup_requested
            and button.candidate == 1 and button.stable == 1
            and not (button.tilt_events or button.door_events or button.events
                     or button.pulse_active or pending_event is not None)
            and (button.last_action_tick is None or
                 time.ticks_diff(time.ticks_ms(), button.last_action_tick)
                 >= button.cooldown_minutes * 60000))

    while True:
        if button.wifi_setup_requested:
            button.ready = False
            provision_wifi(lcd, wlan, WIFI_SETUP_TIMEOUT_MS)
            restart_after_setup(lcd)
        if tilt_debug:
            state = (button.tilt_candidate, button.tilt_stable, button.tilt_sequence)
            if state != last_tilt_state:
                print('GP26 raw=%d stable=%d detected=%d active=%d' % (state + (button.tilt_active_level,)))
                last_tilt_state = state
        feed_watchdog()
        checking_press = False
        try:
            connect(wlan, credentials, lambda status: wifi_indicator(lcd, status), wifi_setup_requested)
            if button.wifi_setup_requested:
                continue
            if next_battery_check is not None and time.ticks_diff(time.ticks_ms(), next_battery_check) >= 0:
                next_battery_check = time.ticks_add(time.ticks_ms(), 3600000)
                battery_label = read_battery(wlan)
                battery_sequence += 1
                battery_status = 'usb' if battery_label == 'USB POWER' else 'unavailable' if battery_label == 'BAT --' else 'battery'
                battery_percentage = int(battery_label[5:-1]) if battery_status == 'battery' else None
                pending_battery = {'event_id': boot_id + '-battery-' + str(battery_sequence), 'status': battery_status, 'percentage': battery_percentage}
                connect(wlan, credentials, lambda status: wifi_indicator(lcd, status), wifi_setup_requested)
                if button.wifi_setup_requested:
                    continue
            wifi_indicator(lcd, 'ON')
            if pending_event is not None:
                post_event(button_url, pending_event)
                pending_event = None
            if button.events:
                number = button.events.pop(0)
                gap = button.pulse_gap_ms
                event = {'button': 'A', 'count': 1, 'event_id': boot_id + '-' + str(number),
                         'pulse_gap_ms': gap}
                checking_press = True
                button.notice(button.checking_message, time.ticks_ms())
                update_screensaver(lcd)
                decision = fetch('POST', button_url, dict(event, authorize=True), expect_json=True)
                if decision['allowed'] is True:
                    button.dispense(gap, time.ticks_ms())
                    pending_event = dict(event, drink_triggered=True)
                    if decision['message']:
                        button.notice(decision['message'], time.ticks_ms())
                    else:
                        button.notice_until = None
                else:
                    button.notice(decision['message'], time.ticks_ms())
                checking_press = False
                update_screensaver(lcd)
            # Confirm after showing the result, before waiting for any scheduled work.
            if pending_event is not None:
                post_event(button_url, pending_event)
                pending_event = None
            if pending_battery is not None:
                post_event(battery_url, pending_battery)
                pending_battery = None
            if button.door_events:
                sequence, opened_at = button.door_events[0]
                post_event(door_url, {'event_id': boot_id + '-door-' + str(sequence),
                                      'opened_at': opened_at})
                button.door_events.pop(0)
            if button.tilt_events:
                sequence, tilted_at = button.tilt_events[0]
                post_event(tilt_url, {'event_id': boot_id + '-tilt-' + str(sequence),
                                      'tilted_at': tilted_at})
                button.tilt_events.pop(0)
                if tilt_debug:
                    print('Tilt %d acknowledged by Anvil' % sequence)
            if not startup_complete:
                print('Wi-Fi connected; requesting activity from Anvil.')
            data = None
            if time.ticks_diff(time.ticks_ms(), next_poll) >= 0:
                data = fetch('GET', MESSAGE_URL)
                if not isinstance(data, dict):
                    raise ValueError('Invalid device poll response')
        except (OSError, ValueError, AppRejectedError) as error:
            # Network trouble, an unusable response (bad JSON, unsupported encoding)
            # or a refused request: retry rather than crash and reboot.
            print('Request failed:', repr(error))
            button.ready = False
            next_poll = time.ticks_ms()
            if checking_press or button.events:
                button.notice('Wi-Fi sync needed.', time.ticks_ms())
            button.events.clear()
            # Network outages are expected; preserve the last message and retry.
            print('Network unavailable; retrying in %s seconds.' % POLL_SECONDS)
            draw(lcd, 'ON' if wlan.isconnected() else 'OFF', 'APP: RETRY')
            wait_with_wifi(lcd, wlan, POLL_SECONDS * 1000)
            gc.collect()
            continue
        if button.wifi_setup_requested:
            continue
        if data is not None:
            next_poll = time.ticks_add(time.ticks_ms(), IDLE_POLL_MS)
            gap = data.get('pulse_gap_ms', 500)
            if type(gap) is not int or not 0 <= gap <= 5000:
                raise timestamped_error('Invalid pulse delay received from the app.')
            button.pulse_gap_ms = gap
            cooldown = data.get('cooldown_minutes', 0)
            if type(cooldown) is not int or not 0 <= cooldown <= 1440:
                raise timestamped_error('Invalid waiting period received from the app.')
            button.cooldown_minutes = cooldown
            message = data.get('waiting_message', DEFAULT_WAITING_MESSAGE)
            if (not isinstance(message, str) or message.count('{minutes}') != 1 or
                    any(len(wrap_waiting_message(message.replace('{minutes}', n))) > 5 for n in ('1', '10', '100', '1440'))):
                raise timestamped_error('Invalid waiting message received from the app.')
            button.waiting_message = message
            button.checking_message = data.get('drink_checking_message', DEFAULT_CHECKING_MESSAGE)
            button.ready = True
            clock.utc_offset = data.get('utc_offset', 0)
            clock.timezone = data.get('timezone', 'UTC')
            if 'unix_time' in data:
                clock.set_from_server(data['unix_time'])
            elif startup_complete:
                # Older app version: fall back to NTP (its DNS lookup can block for seconds).
                clock.sync()
            activity = data.get('activity')
            draw(lcd, 'ON' if wlan.isconnected() else 'OFF')
            if not startup_complete:
                # Confirm only after applying the poll response and drawing the dashboard.
                ota_updater.confirm()
                startup_complete = True
                now = time.ticks_ms()
                next_battery_check = now
                next_update_check = time.ticks_add(now, FIRMWARE_CHECK_MS)
                print('Activity displayed; startup complete.')
        report_watchdog_events(watchdog_url, pending_resets)
        if can_check_firmware() and time.ticks_diff(time.ticks_ms(), next_update_check) >= 0:
            next_update_check = time.ticks_add(time.ticks_ms(), FIRMWARE_CHECK_MS)
            try:
                ota_updater.check(firmware_url, PAIRING_KEY, ota_key, feed_watchdog,
                                  can_check_firmware,
                                  HTTP_TIMEOUT_SECONDS)
            except ota_updater.UpdateRejectedError:
                print('Firmware update rejected: check the update signing key.')
                # Do not download the same bad release again every minute.
                next_update_check = time.ticks_add(time.ticks_ms(), 3 * FIRMWARE_CHECK_MS)
            except (OSError, ValueError):
                print('Firmware update temporarily unavailable; retrying later.')
        now = time.ticks_ms()
        wait_ms = min(time.ticks_diff(next_poll, now), time.ticks_diff(next_battery_check, now))
        if can_check_firmware():
            wait_ms = min(wait_ms, time.ticks_diff(next_update_check, now))
        wait_with_wifi(lcd, wlan, wait_ms, wake_for_sensors=True)
        gc.collect()


if __name__ == '__main__':
    main()
