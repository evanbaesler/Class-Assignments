# ==============================================================================
# ALARM CLOCK FIRMWARE - Raspberry Pi Pico 2 (MicroPython)
# Author: Evan Baesler    Created: November 27, 2026
# ==============================================================================
# Hardware:
#   Buttons GP0-GP5, GP21: active-low (0 = pressed), external pull-ups installed
#   LCD (HD44780, 4-bit): RS=GP6, EN=GP7, D4-D7=GP8-GP11; RW and D0-D3 on GND
#   ADC: GP26 = volume pot, GP28 = USB voltage sense
#   I2C0: SDA=GP12, SCL=GP13 -> DS3231 RTC at 0x68
#   SPI0: SCK=GP18, MOSI=GP19, CSN=GP17 -> 10-bit LTC1661 DAC A
#   GP16: alarm indicator, high while ringing
# ==============================================================================

from machine import ADC, Pin, I2C, SPI
import utime

# ==============================================================================
# HARDWARE CONFIGURATION
# ==============================================================================

# Buttons (no internal pull-ups: external ones are installed)
#   EDIT   toggle edit/staging mode and commit    MODE     cycle NORMAL/ALARM/TIMER
#   ADJ+/- change selected digit                  SEL+/-   move digit cursor
#   SYNC_RTC: short press toggles 12h/24h, hold >= 5 s resets DS3231 to 2005-01-15
BUTTONS = [Pin(n, Pin.IN) for n in (0, 1, 2, 3, 4, 5, 21)]
EDIT, MODE, ADJ_PLUS, ADJ_MINUS, SEL_PLUS, SEL_MINUS, SYNC_RTC = BUTTONS

# Logical IDs = indices into BUTTONS. The +/- names are intentionally swapped
# relative to the pin order (ADJ_MINUS=2, ADJ_PLUS=3, SEL_MINUS=4, SEL_PLUS=5).
BTN_EDIT, BTN_MODE, BTN_ADJ_MINUS, BTN_ADJ_PLUS, BTN_SEL_MINUS, BTN_SEL_PLUS, BTN_SYNC_RTC = range(7)

DEBOUNCE_MS = 25      # Minimum stable time to register a button edge
SYNC_HOLD_MS = 5000   # SYNC_RTC hold time that triggers an RTC reset

# LCD pins
RS = Pin(6, Pin.OUT, value=0)   # 0 = command, 1 = data
EN = Pin(7, Pin.OUT, value=0)   # high-to-low pulse latches a nibble
L = [Pin(p, Pin.OUT, value=0) for p in (8, 9, 10, 11)]  # LCD D4..D7

adc_usb = ADC(28)   # USB supply voltage sense
adc_vin = ADC(26)   # Volume pot (0..65535) scales the DAC output

# I2C0 -> DS3231. 50 kHz + 20 ms timeout tolerates breadboard capacitance and
# keeps a hung bus from stalling the main loop.
I2C_SDA, I2C_SCL = 12, 13
I2C_FREQ = 50000
I2C_TIMEOUT_US = 20000
RTC_RETRIES = 4
RTC_ADDR = 0x68


def _make_i2c():
    return I2C(0, sda=Pin(I2C_SDA), scl=Pin(I2C_SCL), freq=I2C_FREQ, timeout=I2C_TIMEOUT_US)


i2c = _make_i2c()

# SPI0 -> LTC1661: 16-bit MSB-first frames, CPOL=0, CPHA=0, up to 6 MHz
SPI_CSN = Pin(17, Pin.OUT, value=1)
spi = SPI(0, baudrate=6000000, polarity=0, phase=0, bits=8,
          firstbit=SPI.MSB, sck=Pin(18), mosi=Pin(19))

# ==============================================================================
# ALARM, TIMER & AUDIO STATE
# ==============================================================================

ALARM = Pin(16, Pin.OUT, value=0)   # High while ringing

MODES = ("NORMAL", "ALARM", "TIMER")
use_12h = False             # False = 24h "HH:MM:SS", True = 12h with AM/PM

alarm_time = [12, 0, 0]      # [h24, m, s]
alarm_triggered_sec = None  # Second-of-day already fired (prevents re-trigger)

timer_time = [0, 1, 0]      # [h, m, s]
timer_running = False
timer_finished = False

ringing_active = False
ringing_source = None       # "ALARM" or "TIMER"
snooze_active = False
snooze_until_ms = 0
SNOOZE_MS = 5 * 60 * 1000 # MINUTES * SECONDS * MS

# Ring tone on LTC1661 DAC A: square-wave notes (equal temperament) forming a tune
DAC_MAX = 1023              # 10-bit full scale
NOTE_GAP_MS = 25            # Short silence between notes so repeated notes are distinct
ARP_MS = 25                 # Chords: each chord note plays this long, then the next one
RING_PAUSE_MS = 1000        # Silence between repeats of the tune
dac_buf = bytearray(2)

# ==============================================================================
# DISPLAY LAYOUT
# ==============================================================================

DATE_ROW, TIME_ROW = 0, 1               # "MM/DD/YY" on row 0, time on row 1
DIGIT_COLS = [0, 1, 3, 4, 6, 7]         # Editable digit columns in "HH:MM:SS" / "MM/DD/YY"
NUM_DIGITS = len(DIGIT_COLS)
ROW_ADDR = (0x00, 0x40, 0x14, 0x54)     # HD44780 DDRAM row offsets

# ==============================================================================
# DAC
# ==============================================================================


def dac_write(value):
    """Send a 10-bit sample (0..1023) to LTC1661 DAC A (control 0b1001 = load DAC A)."""
    word = (0b1001 << 12) | (max(0, min(DAC_MAX, int(value))) << 2)
    dac_buf[0] = (word >> 8) & 0xFF
    dac_buf[1] = word & 0xFF
    SPI_CSN.value(0)
    spi.write(dac_buf)
    SPI_CSN.value(1)


def dac_get_scale():
    """Return (scale 0..1023, percent 0..100) from the volume pot."""
    scale = (DAC_MAX * adc_vin.read_u16()) // 65535
    return scale, (scale * 100) // DAC_MAX


# ==============================================================================
# LCD
# ==============================================================================


def lcd_strobe():
    EN.value(1)
    utime.sleep_us(1)
    EN.value(0)
    utime.sleep_us(100)         # HD44780 needs ~40 us per instruction/character


def _nibble(n):
    for i in range(4):
        L[i].value((n >> i) & 1)
    lcd_strobe()


def lcd_write(c, mode):
    """Write a command (mode=0) or ASCII char (mode=1): upper nibble, then lower."""
    d = ord(c) if mode else c
    RS.value(mode)
    _nibble(d >> 4)
    _nibble(d & 0x0F)


def lcd_clear():
    lcd_write(0x01, 0)
    utime.sleep_ms(5)


def lcd_cursor_blink():
    lcd_write(0x0D, 0)


def lcd_cursor_off():
    lcd_write(0x0C, 0)


def lcd_puts(s):
    for ch in s:
        lcd_write(ch, 1)


def lcd_goto(col, row):
    if 0 <= row <= 3 and 0 <= col <= 19:
        lcd_write(0x80 | (ROW_ADDR[row] + col), 0)


def lcd_init():
    """HD44780 4-bit startup sequence, then 2-line mode."""
    RS.value(0)
    EN.value(0)
    utime.sleep_ms(170)         # Power-up stabilization

    _nibble(0x3)                # Three 8-bit function-set strobes...
    utime.sleep_ms(10)
    for _ in range(2):
        lcd_strobe()
        utime.sleep_ms(10)
    _nibble(0x2)                # ...then switch to 4-bit interface
    utime.sleep_ms(5)

    lcd_write(0x28, 0)          # 4-bit, 2 lines, 5x8 font
    lcd_write(0x08, 0)          # Display off while clearing
    lcd_write(0x01, 0)          # Clear
    utime.sleep_ms(10)
    lcd_write(0x06, 0)          # Entry mode: increment, no shift
    lcd_write(0x0C, 0)          # Display on, cursor off


def format_12h(h24):
    """24h hour -> (hour 1..12, "AM"/"PM")."""
    return (h24 % 12) or 12, ("PM" if h24 >= 12 else "AM")


def lcd_show_date(d):
    lcd_goto(0, DATE_ROW)
    lcd_puts("--/--/--" if d is None else "%02d/%02d/%02d" % d)


def lcd_show_time(t, show_ampm=False):
    lcd_goto(0, TIME_ROW)
    if t is None:
        lcd_puts("--:--:--   " if show_ampm else "--:--:--")
    elif show_ampm:
        h12, period = format_12h(t[0])
        lcd_puts("%02d:%02d:%02d %s" % (h12, t[1], t[2], period))
    else:
        lcd_puts("%02d:%02d:%02d" % t)


def lcd_show_dac_scale(scale):
    lcd_goto(9, DATE_ROW)
    lcd_puts("V:%04d" % scale)


# ==============================================================================
# RTC (DS3231)
# ==============================================================================


def bcd2dec(b):
    return (b >> 4) * 10 + (b & 0x0F)


def dec2bcd(d):
    return ((d // 10) << 4) | (d % 10)


def valid_bcd(b):
    return (b & 0x0F) <= 9 and (b >> 4) <= 9


_last_recover = None    # ticks_ms of the most recent I2C bus recovery


def i2c_recover():
    """Free a wedged I2C bus: clock SCL up to 9 times, issue STOP, rebuild I2C."""
    global i2c, _last_recover
    _last_recover = utime.ticks_ms()

    scl = Pin(I2C_SCL, Pin.OPEN_DRAIN, value=1)
    for _ in range(9):
        scl.value(0)
        utime.sleep_us(10)
        scl.value(1)
        utime.sleep_us(10)

    sda = Pin(I2C_SDA, Pin.OPEN_DRAIN, value=0)
    utime.sleep_us(10)
    scl.value(1)
    utime.sleep_us(10)
    sda.value(1)
    utime.sleep_us(10)

    i2c = _make_i2c()


def rtc_read(reg, n):
    """Read n bytes from DS3231 register reg with retries; None on failure.

    After all retries fail, recovers the bus (rate-limited to every 500 ms).
    """
    for _ in range(RTC_RETRIES):
        try:
            return i2c.readfrom_mem(RTC_ADDR, reg, n)
        except OSError:
            utime.sleep_ms(2)

    if _last_recover is None or utime.ticks_diff(utime.ticks_ms(), _last_recover) > 500:
        i2c_recover()
    return None


def rtc_write(reg, data):
    """Write data to DS3231 register reg with retries; True if acknowledged."""
    for _ in range(RTC_RETRIES):
        try:
            i2c.writeto_mem(RTC_ADDR, reg, data)
            return True
        except OSError:
            utime.sleep_ms(2)
    return False


def rtc_init():
    """Recover the bus, check for the DS3231, and log oscillator status."""
    i2c_recover()
    devices = i2c.scan()
    print("I2C devices:", [hex(x) for x in devices])

    if RTC_ADDR not in devices:
        print("ERROR: DS3231 NOT FOUND")
        return False

    raw = rtc_read(0x0F, 1)
    if raw is None:
        print("DS3231 communication error: no valid read after retries")
        return False

    # Bit 7 of status register 0x0F is OSF (Oscillator Stop Flag)
    print("WARNING: DS3231 OSCILLATOR STOP FLAG SET" if raw[0] & 0x80
          else "DS3231 oscillator running normally")
    print("DS3231 datetime:", rtc_read_datetime())
    return True


def rtc_clear_osf():
    """Clear the Oscillator Stop Flag (bit 7 of 0x0F); True on success."""
    try:
        # Read 1 byte from DS3231 status register (0x0F) and grab the byte value ([0])
        status = i2c.readfrom_mem(RTC_ADDR, 0x0F, 1)[0]
        # Clear bit 7 (OSF, Oscillator Stop Flag) using mask 0x7F (0111_1111) and write it back
        i2c.writeto_mem(RTC_ADDR, 0x0F, bytes([status & 0x7F]))
        return True
    except OSError:
        return False


def rtc_decode(raw):
    """Decode registers 0x00..0x02 into (h24, m, s); None if invalid."""
    sb, mb, hr = raw[0] & 0x7F, raw[1] & 0x7F, raw[2]
    is_12h = hr & 0x40 # bit 6: 12h mode, bit 5: PM
    hb = hr & (0x1F if is_12h else 0x3F)

    if not (valid_bcd(sb) and valid_bcd(mb) and valid_bcd(hb)):
        return None

    s, m, h = bcd2dec(sb), bcd2dec(mb), bcd2dec(hb)

    if is_12h:
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if hr & 0x20 else 0)

    if h > 23 or m > 59 or s > 59:
        return None
    return (h, m, s)


def rtc_decode_date(raw):
    """Decode registers 0x04..0x06 into (month, day, year_2d); None if invalid."""
    db, mb, yb = raw[0] & 0x3F, raw[1] & 0x1F, raw[2]

    if not (valid_bcd(db) and valid_bcd(mb) and valid_bcd(yb)):
        return None

    dd, mm, yy = bcd2dec(db), bcd2dec(mb), bcd2dec(yb)
    if not (1 <= mm <= 12 and 1 <= dd <= 31):
        return None
    return (mm, dd, yy)


def _rtc_read_decoded(reg, decode):
    for _ in range(RTC_RETRIES):
        raw = rtc_read(reg, 3)
        if raw is None:
            return None
        v = decode(raw)
        if v is not None:
            return v
        utime.sleep_ms(2)
    return None


def rtc_read_time():
    """Current (h24, m, s) or None."""
    return _rtc_read_decoded(0x00, rtc_decode)


def rtc_read_date():
    """Current (mm, dd, yy) or None."""
    return _rtc_read_decoded(0x04, rtc_decode_date)


def rtc_read_datetime():
    d, t = rtc_read_date(), rtc_read_time()
    return None if d is None or t is None else (d, t)


def rtc_set_time(h, m, s):
    """Write time in 24h mode (writing seconds also resets the sub-second prescaler)."""
    return rtc_write(0x00, bytes([dec2bcd(s), dec2bcd(m), dec2bcd(h)]))


def rtc_set_date(mm, dd, yy):
    return rtc_write(0x04, bytes([dec2bcd(dd), dec2bcd(mm), dec2bcd(yy)]))


def rtc_reset():
    """Registers 0x00..0x06 -> 00:00:00, Saturday, January 15, 2005."""
    return rtc_write(0x00, bytes([0x00, 0x00, 0x00, 0x06, 0x15, 0x01, 0x05]))


# ==============================================================================
# TIME ARITHMETIC
# ==============================================================================


def hms_secs(t):
    "Converts hours to seconds"
    return t[0] * 3600 + t[1] * 60 + t[2]


def secs_hms(s):
    "Converts minutes to seconds"
    return (s // 3600, (s // 60) % 60, s % 60)


def hms_set(lst, t):
    "Adds remaining seconds and sets"
    lst[0], lst[1], lst[2] = t


def adjust_hms_tuple(hms, digit_idx, sign, in_12h=False):
    """Step one digit of (h24, m, s) by sign (+1/-1), wrapping within that digit.

    No carry into other digits. Hour tens/ones wrap so the hour stays valid
    (00..23, or 1..12 with AM/PM unchanged in 12h mode); minute/second tens
    wrap 0..5 and ones wrap 0..9.
    """
    h24, m, s = hms

    if digit_idx < 2:
        # Editing an hour digit (0 = hour tens, 1 = hour ones)
        if in_12h:
            pm = h24 >= 12                          # Preserve AM/PM across hour edits
            t, o = divmod(h24 % 12 or 12, 10)       # Map 0..23 to 1..12, then split into tens/ones
            if digit_idx == 0:
                t = (t + sign) % 2                  # Toggle tens digit between 0 and 1
                # Keep hours in 01..12: disallow 00 when t==0, disallow 13..19 when t==1
                o = max(1, o) if t == 0 else min(2, o)
            else:
                # Ones digit wraps 1..9 when tens==0, or 0..2 when tens==1 (10..12)
                o = (o - 1 + sign) % 9 + 1 if t == 0 else (o + sign) % 3
            # Convert 1..12 back to 24-hour (12 -> 0 before adding +12 for PM)
            h24 = (t * 10 + o) % 12 + (12 if pm else 0)
        else:
            t, o = divmod(h24, 10)                  # Split 24-hour value (0..23) into tens/ones
            if digit_idx == 0:
                # Allow tens 0..2 only if ones <= 3 (24..29 invalid); otherwise wrap 0..1
                t = (t + sign) % (3 if o <= 3 else 2)
            else:
                # If tens == 2, cap ones at 0..3 (20..23); otherwise wrap 0..9
                o = (o + sign) % (4 if t == 2 else 10)
            h24 = t * 10 + o
    else:
        # Editing a minute (2..3) or second (4..5) digit
        v = m if digit_idx < 4 else s
        t, o = divmod(v, 10)                        # Split 0..59 into tens and ones
        if digit_idx % 2 == 0:
            t = (t + sign) % 6                      # Even index = tens digit, wraps 0..5
        else:
            o = (o + sign) % 10                     # Odd index = ones digit, wraps 0..9
        if digit_idx < 4:
            m = t * 10 + o
        else:
            s = t * 10 + o

    return (h24, m, s)

def adjust_hms_list(hms_list, digit_idx, sign, in_12h=False):
    # Convert the mutable list to a tuple, step one digit, and write the result back in place
    hms_set(hms_list, adjust_hms_tuple(tuple(hms_list), digit_idx, sign, in_12h))


def rtc_adjust(digit_idx, sign, in_12h=False):
    """Read the RTC time, step one digit, write it back."""
    t = rtc_read_time()
    # Skip writing if the I2C read failed and returned None
    if t is not None:
        # Unpack the adjusted (h24, m, s) tuple into rtc_set_time
        rtc_set_time(*adjust_hms_tuple(t, digit_idx, sign, in_12h))


def adjust_date_tuple(d, digit_idx, delta):
    """Step the month/day/year digit at digit_idx (0..5) of (mm, dd, yy) by delta.

    Month wraps 1..12, day wraps 1..31, year wraps 0..99.
    """
    mm, dd, yy = d
    # Even digit_idx = tens place (step by 10), odd = ones place (step by 1)
    step = (10 if digit_idx % 2 == 0 else 1) * delta
    if digit_idx < 2:
        # Shift 1..12 to 0..11, wrap modulo 12, then shift back to 1..12
        mm = ((mm - 1 + step) % 12) + 1
    elif digit_idx < 4:
        # Shift 1..31 to 0..30, wrap modulo 31, then shift back to 1..31
        dd = ((dd - 1 + step) % 31) + 1
    else:
        # Year wraps directly across 0..99
        yy = (yy + step) % 100
    return (mm, dd, yy)

# ==============================================================================
# BUTTONS
# ==============================================================================

_btn_raw = [1] * len(BUTTONS)       # Last raw level
_btn_stable = [1] * len(BUTTONS)    # Last debounced level
_btn_since = [0] * len(BUTTONS)     # ticks_ms when _btn_raw last changed


def buttons_debounce():
    """Return indices of buttons that newly went pressed (1 -> 0) after DEBOUNCE_MS."""
    pressed = []
    now = utime.ticks_ms()

    for i, pin in enumerate(BUTTONS):
        raw = pin.value()
        if raw != _btn_raw[i]:
            _btn_raw[i] = raw
            _btn_since[i] = now
        elif raw != _btn_stable[i] and utime.ticks_diff(now, _btn_since[i]) >= DEBOUNCE_MS:
            _btn_stable[i] = raw
            if raw == 0:
                pressed.append(i)
    return pressed


# ==============================================================================
# ALARM, SNOOZE & TIMER
# ==============================================================================


def start_ringing(source):
    global ringing_active, ringing_source, snooze_active
    snooze_active = False
    ringing_active = True
    ringing_source = source
    ALARM.value(1)


def alarm_set(h, m, s):
    alarm_time[0], alarm_time[1], alarm_time[2] = h % 24, m % 60, s % 60


def alarm_check(rtc_now):
    """Fire once per matching second unless snoozed."""
    global alarm_triggered_sec
    if rtc_now is None:
        return

    now_s = hms_secs(rtc_now)
    if now_s == hms_secs(alarm_time):
        if alarm_triggered_sec != now_s:
            alarm_triggered_sec = now_s
            if not snooze_active:
                start_ringing("ALARM")
    else:
        alarm_triggered_sec = None


def alarm_stop():
    """Stop ringing and clear snooze."""
    global ringing_active, ringing_source, snooze_active, timer_finished
    ringing_active = False
    ringing_source = None
    snooze_active = False
    timer_finished = False
    ALARM.value(0)
    dac_write(0)


def alarm_snooze(now_ms, snooze_ms=SNOOZE_MS):
    """Silence the ring and replay it after snooze_ms."""
    global ringing_active, snooze_active, snooze_until_ms
    ringing_active = False
    snooze_active = True
    snooze_until_ms = utime.ticks_add(now_ms, snooze_ms)
    ALARM.value(0)
    dac_write(0)


def snooze_check(now_ms):
    global snooze_active
    if snooze_active and utime.ticks_diff(now_ms, snooze_until_ms) >= 0:
        snooze_active = False
        start_ringing(ringing_source or "ALARM")


def timer_tick(seconds=1):
    """Count timer_time down by `seconds` while running; True if it changed."""
    global timer_running, timer_finished
    if not timer_running:
        return False

    total = hms_secs(timer_time)
    if total > 0:
        total = max(0, total - seconds)
        hms_set(timer_time, secs_hms(total))
        if total == 0:
            timer_running = False
            timer_finished = True
            start_ringing("TIMER")
        return True

    timer_running = False
    return False


def _keep_ringing():
    """True while ringing and neither EDIT nor MODE is held (so main() can debounce them)."""
    return ringing_active and EDIT.value() == 1 and MODE.value() == 1


def _sleep_interruptible(duration_ms):
    end_ms = utime.ticks_add(utime.ticks_ms(), duration_ms)
    while _keep_ringing():
        rem_ms = utime.ticks_diff(end_ms, utime.ticks_ms())
        if rem_ms <= 0:
            break
        utime.sleep_ms(min(10, rem_ms))


# ---- Notes ----
# Equal temperament: every semitone is a factor of 2**(1/12), so a note n
# semitones away from A4 (440 Hz) has frequency  f = 440 * 2**(n/12).

NOTE_SEMITONE = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}   # Offset from C

def note_freq(name):
    """Note name -> frequency in Hz. 'A4' = 440, 'C4' = 261.6, 'F#5', 'Bb3' also work."""
    n = NOTE_SEMITONE[name[0]]              # Look up base note semitone offset from C
    i = 1                                   # Start scanning after the base note letter
    if name[i] == "#":
        n += 1                              # Sharp raises pitch by 1 semitone
        i += 1                              # Move index past '#' to the octave number
    elif name[i] == "b":
        n -= 1                              # Flat lowers pitch by 1 semitone
        i += 1                              # Move index past 'b' to the octave number
    n += 12 * (int(name[i:]) - 4) - 9       # Octave shift, then measure from A4 (9 above C4)
    return 440 * 2 ** (n / 12)              # Convert semitone offset from A4 (440 Hz) to Hz


def _play_tone(freq, duration_ms):
    """Square wave at freq Hz for duration_ms: alternate 0 and the volume-pot level."""
    half_period_us = int(500000 / freq)         # Half a cycle in us: (1,000,000 us/s / freq) / 2
    level = dac_get_scale()[0]                  # Read 0..1023 high output level from volume pot
    end_ms = utime.ticks_add(utime.ticks_ms(), duration_ms)  # Millisecond deadline when tone stops
    next_edge = utime.ticks_us()                # Microsecond timestamp of the next toggle edge
    high = False                                # Tracks whether the wave is currently high or low

    while _keep_ringing() and utime.ticks_diff(end_ms, utime.ticks_ms()) > 0:
        high = not high                         # Flip square-wave state each half-period
        dac_write(level if high else 0)         # Output pot-scaled high level or 0 to the DAC

        # Schedule from the previous edge so timing errors don't add up
        next_edge = utime.ticks_add(next_edge, half_period_us)
        remaining = utime.ticks_diff(next_edge, utime.ticks_us())
        if remaining > 0:
            utime.sleep_us(remaining)           # Wait only for the time left until next_edge


def play(notes, ms):
    """Play a note ('A4'), a chord ('C4 E4 G4') or a rest ('R') for ms milliseconds.

    Chords are arpeggiated: the DAC makes one tone at a time, so the notes are
    cycled every ARP_MS and the ear blends them into a chord.
    """
    freqs = [note_freq(n) for n in notes.split() if n != "R"]
    if not freqs:
        _sleep_interruptible(ms)
        return

    end_ms = utime.ticks_add(utime.ticks_ms(), ms)
    step = ARP_MS if len(freqs) > 1 else ms
    i = 0
    while _keep_ringing():
        left = utime.ticks_diff(end_ms, utime.ticks_ms())
        if left <= 0:
            break
        _play_tone(freqs[i % len(freqs)], min(step, left))
        i += 1
    dac_write(0)


# Tune as (notes, milliseconds): the opening of "Ode to Joy" ending on a C major chord
MELODY = [
    ("E4", 250), ("E4", 250), ("F4", 250), ("G4", 250),
    ("G4", 250), ("F4", 250), ("E4", 250), ("D4", 250),
    ("C4", 250), ("C4", 250), ("D4", 250), ("E4", 250),
    ("E4", 375), ("D4", 125), ("D4", 500),
    ("C4 E4 G4", 600),
]


def alarm_sound():
    """Play MELODY once, then pause; called repeatedly from the main loop while ringing."""
    if not ringing_active:
        dac_write(0)
        return

    for notes, ms in MELODY:
        if not _keep_ringing():
            break
        play(notes, ms)
        _sleep_interruptible(NOTE_GAP_MS)

    dac_write(0)
    if _keep_ringing():
        _sleep_interruptible(RING_PAUSE_MS)


# ==============================================================================
# DISPLAY & EDIT HELPERS
# ==============================================================================


def load_draft(mode):
    """Return (draft_time, draft_date) to start editing in `mode`."""
    if mode == "NORMAL":
        return rtc_read_time(), rtc_read_date()
    return tuple(alarm_time if mode == "ALARM" else timer_time), None


def render_screen(mode, locked_in, active_row, selected, disp_date, disp_time, show_ampm, dac_scale):
    lcd_clear()
    lcd_goto(0, DATE_ROW)

    if snooze_active:
        lcd_puts("SNOOZE")
    elif ringing_active:
        lcd_puts("RING " + (ringing_source or ""))
    elif mode == "NORMAL":
        lcd_show_date(disp_date)
        lcd_show_dac_scale(dac_scale)
    elif mode == "ALARM":
        lcd_puts("ALARM LOCK" if locked_in else "ALARM EDIT")
    else:
        if not locked_in:
            status = "EDIT"
        elif timer_running:
            status = "RUN"
        elif timer_finished:
            status = "END"
        else:
            status = "LOCK"
        lcd_puts("TIMER " + status)

    lcd_show_time(disp_time, show_ampm)

    if not locked_in and not ringing_active and not snooze_active:
        lcd_cursor_blink()
        lcd_goto(DIGIT_COLS[selected], active_row)
    else:
        lcd_cursor_off()


# ==============================================================================
# MAIN PROGRAM
# ==============================================================================


def main():
    global timer_running, timer_finished, use_12h

    lcd_init()
    dac_write(0)
    rtc_init()

    mode_idx = 0
    locked_in = True            # True = locked in; False = editing/staging
    active_row = TIME_ROW
    selected = 0                # 0..5 = time digits; 6..11 = date digits (NORMAL edit only)

    # Staged values while editing; applied on the committing EDIT press
    draft_time = draft_date = None
    timer_was_running = False
    bg_elapsed_sec = bg_accum_ms = 0    # Elapsed timer seconds/ms accumulated while editing TIMER

    dac_scale = 0
    last_dac_ms = utime.ticks_add(utime.ticks_ms(), -1000)   # Report DAC on first pass
    last_state = None                   # Cached display state to skip redundant LCD redraws
    sync_press_ms = None                # Timestamp when SYNC_RTC press started (None if released)
    sync_reset_fired = False            # True once 5 s hold reset triggers so release won't toggle 12h
    last_timer_tick_ms = utime.ticks_ms()  # Timestamp of last 1 s timer countdown step

    while True:
        now_ms = utime.ticks_ms()       # Current millisecond tick count for non-blocking timers
        mode = MODES[mode_idx]          # Active screen mode ("NORMAL", "ALARM", or "TIMER")

        # Sample the volume pot once per second
        if utime.ticks_diff(now_ms, last_dac_ms) >= 1000:
            last_dac_ms = utime.ticks_add(last_dac_ms, 1000)  # Advance schedule by 1 s without drift
            dac_scale, dac_pct = dac_get_scale()
            print("DAC scale: %d/1023 (%d%%)" % (dac_scale, dac_pct))

        # ---- Debounced button presses ----
        for b in buttons_debounce():

            # While ringing, MODE stops sound/snooze; EDIT snoozes an alarm
            if ringing_active and b in (BTN_EDIT, BTN_MODE):
                if b == BTN_MODE:
                    alarm_stop()
                elif ringing_source == "ALARM":     # Only the alarm can snooze, not the timer
                    alarm_snooze(now_ms)
                continue

            # While snoozing, MODE cancels snooze completely
            if snooze_active and b == BTN_MODE:
                alarm_stop()
                continue

            if b == BTN_MODE:
                mode_idx = (mode_idx + 1) % len(MODES)  # Cycle through NORMAL -> ALARM -> TIMER
                mode = MODES[mode_idx]
                active_row, selected = TIME_ROW, 0      # Reset cursor to first time digit
                if not locked_in:
                    draft_time, draft_date = load_draft(mode)  # Reload staged values for new mode

            elif b == BTN_EDIT:
                if locked_in:
                    # Enter edit/staging mode and snapshot current values
                    locked_in = False
                    draft_time, draft_date = load_draft(mode)
                    if mode == "TIMER":
                        timer_was_running = timer_running  # Remember if timer was active before edit
                        timer_running = False            # Pause live countdown while staging
                        bg_elapsed_sec = bg_accum_ms = 0
                else:
                    # Commit staged draft values back to RTC, alarm, or timer
                    if mode == "NORMAL":
                        if draft_time is not None:
                            rtc_set_time(*draft_time)
                        if draft_date is not None:
                            rtc_set_date(*draft_date)
                    elif mode == "ALARM":
                        if draft_time is not None:
                            alarm_set(*draft_time)
                    else:
                        if draft_time is not None:
                            hms_set(timer_time, draft_time)
                        if bg_elapsed_sec > 0:
                            timer_tick(bg_elapsed_sec)   # Apply time elapsed while editing
                        if hms_secs(timer_time) > 0:
                            timer_finished = False
                            timer_running = True
                            last_timer_tick_ms = now_ms
                        elif timer_was_running:
                            # Timer ran out while editing
                            timer_finished = True
                            start_ringing("TIMER")

                    # Return to locked view and clear staging state
                    locked_in = True
                    draft_time = draft_date = None
                    bg_elapsed_sec = bg_accum_ms = 0

            elif b in (BTN_SEL_PLUS, BTN_SEL_MINUS):
                # In NORMAL edit mode, cycle all 12 digits (time + date); otherwise 6 time digits
                span = NUM_DIGITS * 2 if (mode == "NORMAL" and not locked_in) else NUM_DIGITS
                selected = (selected + (1 if b == BTN_SEL_PLUS else -1)) % span
                active_row = TIME_ROW if selected < NUM_DIGITS else DATE_ROW

            elif b in (BTN_ADJ_PLUS, BTN_ADJ_MINUS):
                sign = 1 if b == BTN_ADJ_PLUS else -1
                digit = selected % NUM_DIGITS

                if mode == "NORMAL":
                    if not locked_in:
                        # Adjust staged draft time or date before committing
                        if selected < NUM_DIGITS and draft_time is not None:
                            draft_time = adjust_hms_tuple(draft_time, digit, sign, use_12h)
                        elif selected >= NUM_DIGITS and draft_date is not None:
                            draft_date = adjust_date_tuple(draft_date, selected - NUM_DIGITS, sign)
                    elif selected < NUM_DIGITS:
                        # Adjust RTC time directly when locked in
                        rtc_adjust(digit, sign, use_12h)
                    else:
                        # Adjust RTC date directly when locked in
                        cur_d = rtc_read_date()
                        if cur_d is not None:
                            rtc_set_date(*adjust_date_tuple(cur_d, selected - NUM_DIGITS, sign))
                else:
                    is_timer = mode == "TIMER"
                    in_12h = use_12h and not is_timer   # Timer shows duration, not 12h clock time
                    if is_timer:
                        timer_finished = False
                    if not locked_in and draft_time is not None:
                        draft_time = adjust_hms_tuple(draft_time, digit, sign, in_12h)
                    else:
                        adjust_hms_list(timer_time if is_timer else alarm_time, digit, sign, in_12h)

            elif b == BTN_SYNC_RTC:
                sync_press_ms = now_ms          # Start timing hold duration
                sync_reset_fired = False

        # ---- SYNC_RTC: 5 s hold resets the RTC, short press toggles 12h/24h ----
        if _btn_stable[BTN_SYNC_RTC] == 0:
            if sync_press_ms is None:
                sync_press_ms = now_ms
            elif not sync_reset_fired and utime.ticks_diff(now_ms, sync_press_ms) >= SYNC_HOLD_MS:
                sync_reset_fired = True
                if rtc_reset():
                    print("RTC reset to 00:00:00 on 2005-01-15")
                    if not locked_in and mode == "NORMAL":
                        draft_time, draft_date = load_draft("NORMAL")  # Refresh draft after reset
                else:
                    print("RTC reset failed")
        else:
            # Button released: toggle 12h/24h only if it wasn't already a 5 s reset hold
            if sync_press_ms is not None and not sync_reset_fired:
                use_12h = not use_12h
                print("Display format:", "12-hour (AM/PM)" if use_12h else "24-hour")
            sync_press_ms = None
            sync_reset_fired = False

        # ---- Timer counting ----
        if not locked_in and mode == "TIMER" and timer_was_running:
            # Track elapsed time in background while user edits timer
            bg_accum_ms += 10       # Assumes ~10 ms per loop pass
            if bg_accum_ms >= 1000:
                bg_elapsed_sec += bg_accum_ms // 1000
                bg_accum_ms %= 1000
        elif timer_running and utime.ticks_diff(now_ms, last_timer_tick_ms) >= 1000:
            # Normal 1-second timer countdown
            last_timer_tick_ms = utime.ticks_add(last_timer_tick_ms, 1000)
            timer_tick(1)

        # ---- Snooze expiry, RTC read, alarm match ----
        snooze_check(now_ms)
        rtc_date, rtc_time = rtc_read_date(), rtc_read_time()
        alarm_check(rtc_time)

        # ---- Choose what to display ----
        editing = not locked_in and draft_time is not None
        if mode == "NORMAL":
            disp_date = draft_date if (not locked_in and draft_date is not None) else rtc_date
            disp_time = draft_time if editing else rtc_time
        else:
            disp_date = None
            disp_time = draft_time if editing else tuple(alarm_time if mode == "ALARM" else timer_time)

        col_index = selected % NUM_DIGITS
        show_ampm = use_12h and mode != "TIMER"

        # Redraw only when something visible changed (the LCD is slow)
        state = (mode, locked_in, ringing_active, snooze_active, col_index, active_row,
                 show_ampm, disp_date, disp_time, dac_scale if mode == "NORMAL" else None)
        if state != last_state:
            render_screen(mode, locked_in, active_row, col_index, disp_date, disp_time, show_ampm, dac_scale)
            last_state = state

        # ---- Audio ----
        if ringing_active:
            alarm_sound()
        else:
            dac_write(0)            # Keep DAC output at 0 V when silent
            utime.sleep_ms(10)      # Pace idle loop iterations

main()