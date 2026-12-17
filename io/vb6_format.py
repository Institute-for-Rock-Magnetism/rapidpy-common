"""VB6's number and text formats for the sample, .rmg, .UP and .stat files.

Ported from Sample.cls, RockmagStep.DemagStepLabel, modProg.FormatNumber and
Cartesian3D.WriteString. Other programs read these files by column, so each
field keeps VB6's width. Where VB6 cut a step label short, RAPID adds the whole
label at the end of the line, after every column those programs read.
"""
from __future__ import annotations

from datetime import datetime
import math
from decimal import ROUND_HALF_UP, Decimal
import re

LABEL_WIDTH = 6  # modProg.DEMAGLEN
RMG_COLUMNS = ('', 'Level', 'Bias Field (G)', 'Spin Speed (rps)', 'Hold Time (s)',
    'Mz (emu)', 'Std. Dev. Z', 'Mz/Vol', 'Moment Susceptibility (emu/Oe)',
    'Mx (emu)', 'Std. Dev. X', 'My (emu)', 'Std. Dev. Y', 'Remarks', 'Core Dec',
    'Core Inc', 'M (emu)', 'CSD', 'Sample Height (cm)', 'Date/Time')
UP_HEADER = 'Sample|Direction|Blocks|MsmtType|Block|MsmtNum|X,Y,Z'
STAT_HEADER = ('Sample     Sig/Drift     Sig/Holder     Sig/Ind     Sig/Noise     CSD'
               '     HorizErrAng     Up/Down')


def _decimal(value: float) -> Decimal:
    return Decimal(format(float(value), '.15g'))  # VB6 formats a Double's 15 digits


def _fixed(value: float, places: int, width: int) -> str:
    """``Format$(value, "00.0")``: round halves away from zero, pad with zeros, no minus on a zero."""
    if not math.isfinite(value):
        return str(value)
    number = _decimal(value).quantize(Decimal(1).scaleb(-places), ROUND_HALF_UP)
    sign = '-' if number < 0 else ''
    return sign + format(abs(number), f'0{width}.{places}f')


def write_num(value: float) -> str:
    """Sample.WriteNum: five characters with leading zeros."""
    value = min(99999., max(-9999., float(value)))
    if round(value, 1) >= 1000:
        return _fixed(value, 0, 5)
    if round(value, 1) <= -100:
        return _fixed(value, 0, 4)
    return _fixed(value, 1, 5 if value >= 0 else 4)


def write_inc(value: float) -> str:
    """Sample.WriteInc: an inclination as `` xx.x`` or ``-xx.x``."""
    value = min(99999., max(-9999., float(value)))
    if round(value, 1) >= 1000:
        return _fixed(value, 0, 5)
    if round(value, 1) <= -100:
        return _fixed(value, 0, 4)
    if round(value, 1) >= 100:
        return _fixed(value, 1, 5)
    return (' ' if value >= 0 else '-') + _fixed(abs(value), 1, 4)


def format_number(value: float) -> str:
    """modProg.FormatNumber: seven digits wherever the point falls."""
    value = float(value)
    for places, high, low in ((0, 1e6, -1e5), (1, 1e5, -1e4), (2, 1e4, -1e3), (3, 1e3, -1e2), (4, 1e2, -1e1),
                              (5, 1e1, -1e0)):
        if value >= high or value <= low:
            return _fixed(value, places, 8)
    return _fixed(value, 6, 8)


def scientific(value: float, places: int, exponent_digits: int) -> str:
    """``Format$(value, "0.00E+00")`` has two exponent digits; ``"0.0000000E+"`` has one."""
    number = _decimal(value)
    if not number.is_finite():
        return str(number)
    if not number:
        return f'{0:.{places}f}E+{0:0{exponent_digits}d}'
    exponent = number.adjusted()
    mantissa = number.scaleb(-exponent).quantize(Decimal(1).scaleb(-places), ROUND_HALF_UP)
    if abs(mantissa) >= 10:
        exponent += 1
        mantissa = (mantissa / 10).quantize(Decimal(1).scaleb(-places), ROUND_HALF_UP)
    return f'{mantissa}E{"-" if exponent < 0 else "+"}{abs(exponent):0{exponent_digits}d}'


def print_number(value: float | None) -> str:
    """``Print #file, value;``: a sign or a space, up to 15 digits, then a space."""
    number = _decimal(value or 0.)
    if not number:
        return ' 0 '
    sign, digits, exponent = number.normalize().as_tuple()
    power = len(digits) + exponent - 1
    if power >= 15 or -exponent > 15:
        text = str(digits[0]) + ('.' + ''.join(map(str, digits[1:])) if len(digits) > 1 else '')
        text += f'E{"-" if power < 0 else "+"}{abs(power):02d}'
    else:
        text = format(abs(number.normalize()), 'f')
    return ('-' if sign else ' ') + text + ' '


def timestamp(moment: datetime) -> str:
    return moment.strftime('%Y-%m-%d %H:%M:%S')


def printed_date(moment: datetime) -> str:
    """``Print #file, Now;`` as this lab's computers write it."""
    return f'{moment.month}/{moment.day}/{moment.year} {moment.strftime("%I:%M:%S %p")} '


def _plain(value: float) -> str:
    return format(Decimal(format(float(value), '.10g')), 'f')


def step_label(step_type: str, level: float | None, bias_g: float | None = None,
               spin_rps: float | None = None) -> tuple[str, str]:
    """RockmagStep.DemagStepLabel, and the whole label if VB6's six characters can't hold it."""
    shown = bias_g if step_type == 'ARM' else level
    number = round(shown or 0)
    room = max(0, LABEL_WIDTH - len(step_type))
    digits = str(number) if number else ''
    label = (step_type[:LABEL_WIDTH] + (digits.rjust(LABEL_WIDTH)[-room:] if room else '')).ljust(LABEL_WIDTH)
    complete = len(step_type) <= LABEL_WIDTH and len(digits) <= room and number == (shown or 0)
    if step_type == 'ARM':
        complete = complete and not level
    if complete and not spin_rps:
        return label, ''
    whole = step_type + (_plain(level) if level is not None else '')
    if bias_g is not None and (step_type.startswith('ARM') or bias_g):
        whole += '_' + _plain(bias_g)
    if spin_rps:
        whole += '/' + _plain(spin_rps)
    return label, re.sub(r'\s+', '', whole)


def sample_row(label: str, whole_label: str, *, gdec, ginc, sdec, sinc, intensity, error_angle, crdec, crinc,
               sd_raw, instrument: str, moment: datetime) -> str:
    """One Sample.WriteData line, without its line ending."""
    angle = 999.9 if error_angle > 999 else error_angle
    fields = (label, write_num(gdec), write_inc(ginc), write_num(sdec), write_inc(sinc),
              scientific(intensity, 2, 2), _fixed(angle, 1, 5), write_num(crdec), write_inc(crinc),
              *(format_number(value) for value in sd_raw), instrument.lower()[:8], timestamp(moment))
    return ' '.join(fields) + ' ' + whole_label


def sample_header(comment: str, strike, dip, bedding_strike, bedding_dip, volume) -> str:
    """The two lines Sample.WriteData starts a missing sample file with."""
    numbers = ' '.join(write_num(value) for value in (strike, dip, bedding_strike, bedding_dip))
    return f'{comment or "original spec file not found"}\r\n        {numbers} {header_number(volume)}\r\n'


def header_number(value: float) -> str:
    """Five characters. Small volumes keep the decimals that VB6 rounded away."""
    if 0 < value < 10 and round(value, 1) != value:
        return f'{value:.3f}'
    return write_num(value)


def rmg_header(name: str, comment: str, volume: float) -> str:
    heading = ' ,' + ','.join(RMG_COLUMNS[1:]) + ' '
    return f'{name},{comment},Vol:{print_number(volume).rstrip()}, \r\n{heading}\r\n'


def rmg_row(step_type: str, numbers, remarks: str, core, moment: datetime) -> str:
    """One Sample.WriteRockmagData line: twelve values, remarks, five values and the time."""
    fields = [step_type, *(print_number(value) for value in numbers), remarks,
              *(print_number(value) for value in core), printed_date(moment)]
    return ','.join(fields) + ' '


def rmg_info_row(description: str, holder_emu, moment: datetime) -> str:
    """Sample.WriteRockmagInfoLine: the holder correction in use when a run starts."""
    x, y, z = holder_emu
    fields = [description, *[' 0 '] * 5, print_number(z), *[' 0 '] * 3, print_number(x), ' 0 ', print_number(y),
              ' Holder ', ' 0 ', ' 0 ', print_number((x * x + y * y + z * z) ** .5), ' 0 ', ' 0 ',
              printed_date(moment)]
    return ','.join(fields) + ' '


def up_rows(name: str, blocks, moment: datetime) -> str:
    """Sample.WriteUpMeasurements: raw zero, sample and holder readings for every block."""
    lines = []
    for number, block in enumerate(blocks, start=1):
        start = f'{name}|{"U" if block.is_up else "D"}|{len(blocks)}|'
        for kind, vectors in (('Z', (block.zero_before, block.zero_after)), ('S', block.positions),
                              ('H', block.holder_positions)):
            for position, vector in enumerate(vectors, start=1):
                values = ','.join(scientific(value, 7, 1) for value in vector)
                lines.append(f'{start}{kind}|{number}|{position}|{values}|{timestamp(moment)}\r\n')
    return ''.join(lines)


def stat_row(name: str, statistics) -> str:
    """Sample.WriteStatsTable."""
    fields = [write_num(value) for value in (
        statistics.sig_drift, statistics.sig_holder, statistics.sig_induced, statistics.sig_noise,
        statistics.fischer_sd_deg, statistics.error_horizontal_deg)]
    return '     '.join([name, *fields, _fixed(statistics.up_to_down, 3, 5)])
