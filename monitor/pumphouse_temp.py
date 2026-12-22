"""Read the on-Pi AHT20 (I2C 0x38) temperature/humidity sensor inside the pumphouse."""
try:
    import board
    import adafruit_ahtx0
    _AVAILABLE = True
except (ImportError, NotImplementedError):
    _AVAILABLE = False


def read_pumphouse_temp():
    """Return (temp_f, humidity_pct), or (None, None) if the sensor is unavailable."""
    if not _AVAILABLE:
        return None, None
    try:
        sensor = adafruit_ahtx0.AHTx0(board.I2C())
        return sensor.temperature * 9 / 5 + 32, sensor.relative_humidity
    except Exception:
        return None, None
