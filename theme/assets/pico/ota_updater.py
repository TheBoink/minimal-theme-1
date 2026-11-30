"""Signed firmware update support for the Pico recovery loader."""
import binascii
import hashlib
import os
import machine
import requests


class UpdateRejectedError(ValueError):
    pass


def sha256(data):
    return hashlib.sha256(data).digest()


def signature_hashes(key):
    key = key.encode('utf-8')
    if len(key) > 64:
        key = sha256(key)
    key = key + b'\x00' * (64 - len(key))
    inner = bytes(byte ^ 0x36 for byte in key)
    outer = bytes(byte ^ 0x5c for byte in key)
    return hashlib.sha256(inner), outer


def file_digest(path, feed_watchdog):
    digest = hashlib.sha256()
    with open(path, 'rb') as file:
        while True:
            block = file.read(1024)
            if not block:
                return digest.digest()
            digest.update(block)
            feed_watchdog()


def exists(path):
    try:
        os.stat(path)
        return True
    except OSError as error:
        if error.args[0] == 2:
            return False
        raise


def confirm():
    if exists('ota_trial'):
        os.remove('ota_trial')


def check(url, pairing_key, signing_key, feed_watchdog, can_install, timeout=3):
    # Keep this signature compatible with older pico_app.py versions.
    if not signing_key:
        return
    candidate = 'pico_app.new'
    try:
        if not download(url, pairing_key, signing_key, candidate, feed_watchdog, timeout) or not can_install():
            return
        if exists('pico_app.bak'):
            os.remove('pico_app.bak')
        with open('ota_trial', 'w') as file:
            file.write('pending')
        os.rename('pico_app.py', 'pico_app.bak')
        os.rename(candidate, 'pico_app.py')
    finally:
        # Once a trial is staged, leave recovery files to the loader.
        if not exists('ota_trial') and exists(candidate):
            os.remove(candidate)
    feed_watchdog()
    machine.reset()


def download(url, pairing_key, signing_key, candidate, feed_watchdog, timeout):
    feed_watchdog()
    response = requests.get(url, headers={
        'Authorization': 'Bearer ' + pairing_key,
        'Accept': 'application/octet-stream',
    }, timeout=timeout)
    try:
        if response.status_code == 204:
            return False
        if response.status_code != 200:
            raise OSError('Firmware request failed: %s' % response.status_code)
        headers = {name.lower(): value for name, value in response.headers.items()}
        signature = headers.get('x-firmware-signature')
        if not signature:
            raise OSError('Firmware server did not return a signed binary update')
        # Skip the download when the offered release is one the loader already rolled back.
        offered = headers.get('x-firmware-hash')
        if offered and exists('ota_rejected'):
            with open('ota_rejected', 'r') as file:
                if file.read() == offered:
                    return False
        inner, outer = signature_hashes(signing_key)
        digest = hashlib.sha256()
        size = 0
        with open(candidate, 'wb') as file:
            while True:
                feed_watchdog()
                try:
                    block = response.raw.read(1024)
                except ValueError:
                    raise OSError('Firmware download was incomplete')
                if not block:
                    break
                size += len(block)
                if size > 65536:
                    raise UpdateRejectedError('Firmware exceeds the size limit')
                inner.update(block)
                digest.update(block)
                file.write(block)
    finally:
        response.close()
        feed_watchdog()
    if not size or binascii.hexlify(sha256(outer + inner.digest())).decode() != signature:
        raise UpdateRejectedError('Firmware signature invalid')
    downloaded_hash = digest.digest()
    if exists('ota_rejected'):
        with open('ota_rejected', 'r') as file:
            if file.read() == binascii.hexlify(downloaded_hash).decode():
                return False
    return file_digest('pico_app.py', feed_watchdog) != downloaded_hash
