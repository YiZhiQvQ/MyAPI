"""Safe billing-expression engine for MyAPI.

Expressions are parsed by a small hand-written recursive-descent parser and
executed on a tiny stack machine.  Python's ``eval``/``exec``/``compile`` are
never used: only the tokens, variables, functions and operators listed below
are understood, and the worst a malformed or hostile expression can do is
raise :class:`BillingError`.

Grammar (lowest to highest precedence)
--------------------------------------
``expr``        ternary: ``cond ? then : else`` (right associative)
``||``          logical OR (short circuit, yields 1/0)
``&&``          logical AND (short circuit, yields 1/0)
``== !=``       equality (numbers with numbers, strings with strings;
                mismatched types are simply unequal)
``< <= > >=``   numeric ordering
``+ -``         numeric addition/subtraction
``* / %``       numeric multiplication, true division, Python-style modulo
unary           ``! - +`` (``!`` is logical negation, yields 1/0)
primary         number, string, ``p``/``c``/``cr``, function call, ``(expr)``

Values are numbers and strings only.  Numbers may be integers or decimals
(``2``, ``0.04``, ``1e3``).  Strings use single or double quotes and are data
only (timezone names and tier names); there is no string concatenation.
Truthiness (for ``!``, ``&&``, ``||`` and ``?:``) is: 0, 0.0 and ``""`` are
false; every other number and non-empty string is true.  ``&&``/``||`` return
booleans, which are treated as 1/0 when used as numbers or rounded.

Variables
---------
``p``  prompt tokens, i.e. non-cached input (Anthropic includes cache writes)
``c``  completion tokens
``cr`` cache-read tokens

All three must be non-negative integers; booleans, floats and negative values
are rejected with :class:`BillingError`.

Functions
---------
``weekday([tz])``  ISO weekday, Monday=1 .. Sunday=7
``hour([tz])``     local hour 0..23
``tier(name, expr)``  records billing tier ``name`` and returns ``expr``

``weekday`` and ``hour`` may be written bare (``hour >= 9``) or called with no
argument (``hour() >= 9``); both use the configured ``tz_offset``.  With a
string argument (``weekday("Asia/Shanghai")``) that timezone is used instead.
The last actually executed ``tier()`` wins; an un-executed tier in a
short-circuited branch or untaken ternary branch is not recorded.  Calling
``tier()`` more than once records the last call to *finish* (the outer call of
``tier("outer", tier("inner", p))`` wins).

Time zones
----------
Timezone strings may be IANA names (case-insensitive) or fixed offsets such
as ``"+08:00"``, ``"-05:30"``, ``"UTC+8"``, ``"GMT-5"``.  Asia/Shanghai,
UTC, Asia/Tokyo, Asia/Hong_Kong, Asia/Taipei, America/New_York and
Europe/London are all supported, along with the other common IANA zones in
the tables below.  Daylight-saving rules for the US/Canada, EU/EEA (including
Greenland, Moldova's 00:00 UTC variant and Antarctica/Troll), Australia and
Norfolk Island, Lord Howe Island (30-minute DST), New Zealand and Chatham
Islands, Egypt, Chile/Easter Island, Cuba, Israel and Lebanon are evaluated
with built-in rules, so no ``zoneinfo``/``tzdata`` dependency is needed on
Python 3.8.  The tables model the current IANA schedules and were
cross-checked hourly and around every transition against IANA tzdata for
2025-2028.  Zones whose current rules are not modelled (e.g. the
Ramadan-based Africa/Casablanca, Asia/Gaza and Asia/Hebron) are rejected;
historical or far-future timestamps may differ from IANA.

Limits and security
-------------------
* ``MAX_EXPR_LENGTH`` = 4000 characters (surrounding whitespace counts).
* ``MAX_RECURSION_DEPTH`` = 64 nested constructs (parentheses, unary chains,
  ternary branches, function-call arguments).  64 levels are allowed and 65
  are rejected.  Flat operator chains (``p + p + ...``) are not nesting and
  are evaluated iteratively, so they cannot exhaust the Python stack.
* Attribute access (``.``), subscription (``[``), assignment (``=``), bitwise
  operators, comprehensions, lambdas and any unknown identifier are rejected
  by the tokenizer/parser.  Identifiers are ASCII only and case-sensitive.

Numeric edge cases
------------------
Division by zero, modulo by zero, non-finite intermediate results and
numeric overflow raise :class:`BillingError`.  The final value is rounded
with Python's ``round`` (round-half-to-even) and clamped:
``quota = max(0, int(round(raw)))``.  Negative raw values are allowed (and
retained in ``BillingResult.raw``) but yield ``quota == 0``.

Pricing and cache-write note
----------------------------
With the default ``billing.quota_per_unit`` of 1,000,000, the coefficient of
a token count in an expression equals the CNY price per million tokens.  The
default my-model formula ``p*2 + cr*0.04 + c*8`` (peak) therefore equals
DeepSeek V4.1 Flash list price, and ``DEFAULT_BILLING_EXPR_MODEL_PRO`` equals
DeepSeek V4 Pro list price.  ``p`` includes cache-write tokens (Anthropic
``input_tokens + cache_creation_input_tokens``); there is no separate
cache-write variable, so a formula that prices cache writes differently
(e.g. Anthropic 5m/1h write multipliers) must fold them into the ``p``
coefficient.  ``compute_quota`` accepts and validates ``cache_creation_tokens``
for interface compatibility but does not expose it to expressions.
"""

from __future__ import annotations

import calendar
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

from . import defaults, timeutil
from .db import (
    get_json_option,
    get_option,
    get_quota_per_unit,
    get_timezone_offset,
)

__all__ = [
    "BillingError",
    "BillingResult",
    "MAX_EXPR_LENGTH",
    "MAX_RECURSION_DEPTH",
    "validate_expr",
    "evaluate_expr",
    "compute_quota",
    "get_billing_config",
]

MAX_EXPR_LENGTH = 4000
MAX_RECURSION_DEPTH = 64

_VARIABLES = ("p", "c", "cr")
_FUNCTIONS = ("weekday", "hour", "tier")


class BillingError(ValueError):
    """A billing expression is invalid or cannot be evaluated."""

    def __init__(self, message: str = "计费表达式无效") -> None:
        super().__init__(message)
        self.message = message


@dataclass
class BillingResult:
    """Result of evaluating a billing expression."""

    quota: int
    tier: str
    expression: str
    raw: float


# ---------------------------------------------------------------------------
# Time zones
# ---------------------------------------------------------------------------
#
# The tables are grouped to stay compact.  They model the current IANA
# schedules and were validated hourly plus around every DST transition
# against IANA tzdata for 2025-2028.  DST rule families:
#   us         second Sunday March 02:00 standard -> first Sunday November 02:00 DST
#   eu         last Sunday March 01:00 UTC -> last Sunday October 01:00 UTC
#   eu_east    last Sunday March 02:00 standard -> last Sunday October 03:00 DST
#              (Moldova; transitions happen at 00:00 UTC, unlike the EU)
#   au         first Sunday October 02:00 standard -> first Sunday April 03:00 DST
#   nz         last Sunday September 02:00 standard -> first Sunday April 03:00 DST
#              (same UTC instants for Auckland and Chatham: 14:00 UTC on the previous day)
#   lord_howe  first Sunday October 02:00 standard -> first Sunday April 02:00 DST
#              (30-minute DST shift; 15:30/15:00 UTC on the previous day)
#   eg         last Friday April 00:00 standard -> last Thursday October 24:00 DST
#   cl         first Sunday September 04:00 UTC -> first Sunday April 03:00 UTC
#   cu         second Sunday March 05:00 UTC -> first Sunday November 05:00 UTC
#   il         Friday before last Sunday March 00:00 UTC -> Saturday before
#              last Sunday October 23:00 UTC
#   lb         last Sunday March 00:00 standard -> last Sunday October 00:00 DST
#   troll      last Sunday March 01:00 UTC -> last Sunday October 01:00 UTC,
#              with a 2-hour shift (UTC+0 <-> UTC+2)
# Formulas take the zone's standard offset into account, including fractional
# offsets such as Australia/Adelaide +09:30 or America/St_Johns -03:30.

_FIXED_ZONE_GROUPS: Dict[float, Tuple[str, ...]] = {
    -11: (
        'pacific/midway', 'pacific/niue', 'pacific/pago_pago', 'pacific/samoa', 'us/samoa',
    ),
    -10: (
        'hst', 'pacific/honolulu', 'pacific/johnston', 'pacific/rarotonga', 'pacific/tahiti',
        'us/hawaii',
    ),
    -9.5: (
        'pacific/marquesas',
    ),
    -9: (
        'pacific/gambier',
    ),
    -8: (
        'pacific/pitcairn',
    ),
    -7: (
        'america/creston', 'america/dawson', 'america/dawson_creek', 'america/fort_nelson',
        'america/hermosillo', 'america/mazatlan', 'america/phoenix', 'america/whitehorse',
        'canada/yukon', 'mexico/bajasur', 'mst', 'us/arizona',
    ),
    -6: (
        'america/bahia_banderas', 'america/belize', 'america/chihuahua', 'america/costa_rica',
        'america/el_salvador', 'america/guatemala', 'america/managua', 'america/merida',
        'america/mexico_city', 'america/monterrey', 'america/regina', 'america/swift_current',
        'america/tegucigalpa', 'canada/saskatchewan', 'mexico/general', 'pacific/galapagos',
    ),
    -5: (
        'america/atikokan', 'america/bogota', 'america/cancun', 'america/cayman',
        'america/coral_harbour', 'america/eirunepe', 'america/guayaquil', 'america/jamaica',
        'america/lima', 'america/panama', 'america/porto_acre', 'america/rio_branco',
        'brazil/acre', 'est', 'jamaica',
    ),
    -4: (
        'america/anguilla', 'america/antigua', 'america/aruba', 'america/barbados',
        'america/blanc-sablon', 'america/boa_vista', 'america/campo_grande', 'america/caracas',
        'america/cuiaba', 'america/curacao', 'america/dominica', 'america/grenada',
        'america/guadeloupe', 'america/guyana', 'america/kralendijk', 'america/la_paz',
        'america/lower_princes', 'america/manaus', 'america/marigot', 'america/martinique',
        'america/montserrat', 'america/port_of_spain', 'america/porto_velho',
        'america/puerto_rico', 'america/santo_domingo', 'america/st_barthelemy',
        'america/st_kitts', 'america/st_lucia', 'america/st_thomas', 'america/st_vincent',
        'america/tortola', 'america/virgin', 'brazil/west',
    ),
    -3: (
        'america/araguaina', 'america/argentina/buenos_aires', 'america/argentina/catamarca',
        'america/argentina/comodrivadavia', 'america/argentina/cordoba', 'america/argentina/jujuy',
        'america/argentina/la_rioja', 'america/argentina/mendoza',
        'america/argentina/rio_gallegos', 'america/argentina/salta', 'america/argentina/san_juan',
        'america/argentina/san_luis', 'america/argentina/tucuman', 'america/argentina/ushuaia',
        'america/asuncion', 'america/bahia', 'america/belem', 'america/buenos_aires',
        'america/catamarca', 'america/cayenne', 'america/cordoba', 'america/coyhaique',
        'america/fortaleza', 'america/jujuy',
        'america/maceio', 'america/mendoza', 'america/montevideo', 'america/paramaribo',
        'america/punta_arenas', 'america/recife', 'america/rosario', 'america/santarem',
        'america/sao_paulo', 'antarctica/palmer', 'antarctica/rothera', 'atlantic/stanley',
        'brazil/east',
    ),
    -2: (
        'america/noronha', 'atlantic/south_georgia', 'brazil/denoronha',
    ),
    -1: (
        'atlantic/cape_verde',
    ),
    0: (
        'africa/abidjan', 'africa/accra', 'africa/bamako', 'africa/banjul', 'africa/bissau',
        'africa/conakry', 'africa/dakar', 'africa/freetown', 'africa/lome', 'africa/monrovia',
        'africa/nouakchott', 'africa/ouagadougou', 'africa/sao_tome', 'africa/timbuktu',
        'america/danmarkshavn', 'atlantic/reykjavik', 'atlantic/st_helena', 'etc/gmt', 'etc/gmt+0',
        'etc/gmt-0', 'etc/gmt0', 'etc/greenwich', 'etc/uct', 'etc/universal', 'etc/utc',
        'etc/zulu', 'gmt', 'gmt+0', 'gmt-0', 'gmt0', 'greenwich', 'iceland', 'uct', 'universal',
        'utc', 'z', 'zulu',
    ),
    1: (
        'africa/algiers', 'africa/bangui', 'africa/brazzaville', 'africa/douala',
        'africa/kinshasa', 'africa/lagos', 'africa/libreville', 'africa/luanda', 'africa/malabo',
        'africa/ndjamena', 'africa/niamey', 'africa/porto-novo', 'africa/tunis',
    ),
    2: (
        'africa/blantyre', 'africa/bujumbura', 'africa/gaborone', 'africa/harare',
        'africa/johannesburg', 'africa/juba', 'africa/khartoum', 'africa/kigali',
        'africa/lubumbashi', 'africa/lusaka', 'africa/maputo', 'africa/maseru', 'africa/mbabane',
        'africa/tripoli', 'africa/windhoek', 'europe/kaliningrad', 'libya',
    ),
    3: (
        'africa/addis_ababa', 'africa/asmara', 'africa/asmera', 'africa/dar_es_salaam',
        'africa/djibouti', 'africa/kampala', 'africa/mogadishu', 'africa/nairobi',
        'antarctica/syowa', 'asia/aden', 'asia/amman', 'asia/baghdad', 'asia/bahrain',
        'asia/damascus', 'asia/istanbul', 'asia/kuwait', 'asia/qatar', 'asia/riyadh',
        'europe/istanbul', 'europe/kirov', 'europe/minsk', 'europe/moscow', 'europe/simferopol',
        'europe/volgograd', 'indian/antananarivo', 'indian/comoro', 'indian/mayotte', 'turkey',
        'w-su',
    ),
    3.5: (
        'asia/tehran', 'iran',
    ),
    4: (
        'asia/baku', 'asia/dubai', 'asia/muscat', 'asia/tbilisi', 'asia/yerevan',
        'europe/astrakhan', 'europe/samara', 'europe/saratov', 'europe/ulyanovsk', 'indian/mahe',
        'indian/mauritius', 'indian/reunion',
    ),
    4.5: (
        'asia/kabul',
    ),
    5: (
        'antarctica/mawson', 'antarctica/vostok', 'asia/almaty', 'asia/aqtau', 'asia/aqtobe',
        'asia/ashgabat', 'asia/ashkhabad', 'asia/atyrau', 'asia/dushanbe', 'asia/karachi',
        'asia/oral', 'asia/qostanay', 'asia/qyzylorda', 'asia/samarkand', 'asia/tashkent',
        'asia/yekaterinburg', 'indian/kerguelen', 'indian/maldives',
    ),
    5.5: (
        'asia/calcutta', 'asia/colombo', 'asia/kolkata',
    ),
    5.75: (
        'asia/kathmandu', 'asia/katmandu',
    ),
    6: (
        'asia/bishkek', 'asia/dacca', 'asia/dhaka', 'asia/kashgar', 'asia/omsk', 'asia/thimbu',
        'asia/thimphu', 'asia/urumqi', 'indian/chagos',
    ),
    6.5: (
        'asia/rangoon', 'asia/yangon', 'indian/cocos',
    ),
    7: (
        'antarctica/davis', 'asia/bangkok', 'asia/barnaul', 'asia/ho_chi_minh', 'asia/hovd',
        'asia/jakarta', 'asia/krasnoyarsk', 'asia/novokuznetsk', 'asia/novosibirsk',
        'asia/phnom_penh', 'asia/pontianak', 'asia/saigon', 'asia/tomsk', 'asia/vientiane',
        'indian/christmas',
    ),
    8: (
        'antarctica/casey', 'asia/brunei', 'asia/choibalsan', 'asia/chongqing', 'asia/chungking',
        'asia/harbin', 'asia/hong_kong', 'asia/irkutsk', 'asia/kuala_lumpur', 'asia/kuching',
        'asia/macao', 'asia/macau', 'asia/makassar', 'asia/manila', 'asia/shanghai',
        'asia/singapore', 'asia/taipei', 'asia/ujung_pandang', 'asia/ulaanbaatar',
        'asia/ulan_bator', 'australia/perth', 'australia/west', 'hongkong', 'prc', 'roc',
        'singapore',
    ),
    8.75: (
        'australia/eucla',
    ),
    9: (
        'asia/chita', 'asia/dili', 'asia/jayapura', 'asia/khandyga', 'asia/pyongyang',
        'asia/seoul', 'asia/tokyo', 'asia/yakutsk', 'japan', 'pacific/palau', 'rok',
    ),
    9.5: (
        'australia/darwin', 'australia/north',
    ),
    10: (
        'antarctica/dumontdurville', 'asia/ust-nera', 'asia/vladivostok', 'australia/brisbane',
        'australia/lindeman', 'australia/queensland', 'pacific/chuuk', 'pacific/guam',
        'pacific/port_moresby', 'pacific/saipan', 'pacific/truk', 'pacific/yap',
    ),
    11: (
        'asia/magadan', 'asia/sakhalin', 'asia/srednekolymsk', 'pacific/bougainville',
        'pacific/efate', 'pacific/guadalcanal', 'pacific/kosrae', 'pacific/noumea',
        'pacific/pohnpei', 'pacific/ponape',
    ),
    12: (
        'asia/anadyr', 'asia/kamchatka', 'kwajalein', 'pacific/fiji', 'pacific/funafuti',
        'pacific/kwajalein', 'pacific/majuro', 'pacific/nauru', 'pacific/tarawa', 'pacific/wake',
        'pacific/wallis',
    ),
    13: (
        'pacific/apia', 'pacific/enderbury', 'pacific/fakaofo', 'pacific/kanton',
        'pacific/tongatapu',
    ),
    14: (
        'pacific/kiritimati',
    ),
}

_DST_ZONE_GROUPS: Dict[Tuple[str, float], Tuple[str, ...]] = {
    ('us', -10): (
        'america/adak', 'america/atka', 'us/aleutian',
    ),
    ('us', -9): (
        'america/anchorage', 'america/juneau', 'america/metlakatla', 'america/nome',
        'america/sitka', 'america/yakutat', 'us/alaska',
    ),
    ('us', -8): (
        'america/ensenada', 'america/los_angeles', 'america/santa_isabel', 'america/tijuana',
        'america/vancouver', 'canada/pacific', 'mexico/bajanorte', 'pst8pdt', 'us/pacific',
    ),
    ('us', -7): (
        'america/boise', 'america/cambridge_bay', 'america/ciudad_juarez', 'america/denver',
        'america/edmonton', 'america/inuvik', 'america/shiprock', 'america/yellowknife',
        'canada/mountain', 'mst7mdt', 'navajo', 'us/mountain',
    ),
    ('us', -6): (
        'america/chicago', 'america/indiana/knox', 'america/indiana/tell_city', 'america/knox_in',
        'america/matamoros', 'america/menominee', 'america/north_dakota/beulah',
        'america/north_dakota/center', 'america/north_dakota/new_salem', 'america/ojinaga',
        'america/rainy_river', 'america/rankin_inlet', 'america/resolute', 'america/winnipeg',
        'canada/central', 'cst6cdt', 'us/central', 'us/indiana-starke',
    ),
    ('us', -5): (
        'america/detroit', 'america/fort_wayne', 'america/grand_turk',
        'america/indiana/indianapolis', 'america/indiana/marengo', 'america/indiana/petersburg',
        'america/indiana/vevay', 'america/indiana/vincennes', 'america/indiana/winamac',
        'america/indianapolis', 'america/iqaluit', 'america/kentucky/louisville',
        'america/kentucky/monticello', 'america/louisville', 'america/montreal', 'america/nassau',
        'america/new_york', 'america/nipigon', 'america/pangnirtung', 'america/port-au-prince',
        'america/thunder_bay', 'america/toronto', 'canada/eastern', 'est5edt', 'us/east-indiana',
        'us/eastern', 'us/michigan',
    ),
    ('us', -4): (
        'america/glace_bay', 'america/goose_bay', 'america/halifax', 'america/moncton',
        'america/thule', 'atlantic/bermuda', 'canada/atlantic',
    ),
    ('us', -3.5): (
        'america/st_johns', 'canada/newfoundland',
    ),
    ('us', -3): (
        'america/miquelon',
    ),
    ('eu', -2): (
        'america/godthab', 'america/nuuk', 'america/scoresbysund',
    ),
    ('eu', -1): (
        'atlantic/azores',
    ),
    ('eu', 0): (
        'atlantic/canary', 'atlantic/faeroe', 'atlantic/faroe', 'atlantic/madeira', 'eire',
        'europe/belfast', 'europe/dublin', 'europe/guernsey', 'europe/isle_of_man',
        'europe/jersey', 'europe/lisbon', 'europe/london', 'gb', 'gb-eire', 'portugal', 'wet',
    ),
    ('eu', 1): (
        'africa/ceuta', 'arctic/longyearbyen', 'atlantic/jan_mayen', 'cet', 'europe/amsterdam',
        'europe/andorra', 'europe/belgrade', 'europe/berlin', 'europe/bratislava',
        'europe/brussels', 'europe/budapest', 'europe/busingen', 'europe/copenhagen',
        'europe/gibraltar', 'europe/ljubljana', 'europe/luxembourg', 'europe/madrid',
        'europe/malta', 'europe/monaco', 'europe/oslo', 'europe/paris', 'europe/podgorica',
        'europe/prague', 'europe/rome', 'europe/san_marino', 'europe/sarajevo', 'europe/skopje',
        'europe/stockholm', 'europe/tirane', 'europe/vaduz', 'europe/vatican', 'europe/vienna',
        'europe/warsaw', 'europe/zagreb', 'europe/zurich', 'met', 'poland',
    ),
    ('eu', 2): (
        'asia/famagusta', 'asia/nicosia', 'eet', 'europe/athens', 'europe/bucharest',
        'europe/helsinki', 'europe/kiev', 'europe/kyiv', 'europe/mariehamn', 'europe/nicosia',
        'europe/riga', 'europe/sofia', 'europe/tallinn', 'europe/uzhgorod', 'europe/vilnius',
        'europe/zaporozhye',
    ),
    ('eu_east', 2): (
        'europe/chisinau', 'europe/tiraspol',
    ),
    ('au', 9.5): (
        'australia/adelaide', 'australia/broken_hill', 'australia/south', 'australia/yancowinna',
    ),
    ('au', 10): (
        'antarctica/macquarie', 'australia/act', 'australia/canberra', 'australia/currie',
        'australia/hobart', 'australia/melbourne', 'australia/nsw', 'australia/sydney',
        'australia/tasmania', 'australia/victoria',
    ),
    ('au', 11): (
        'pacific/norfolk',
    ),
    ('lord_howe', 10.5): (
        'australia/lhi', 'australia/lord_howe',
    ),
    ('nz', 12): (
        'antarctica/mcmurdo', 'antarctica/south_pole', 'nz', 'pacific/auckland',
    ),
    ('nz', 12.75): (
        'nz-chat', 'pacific/chatham',
    ),
    ('eg', 2): (
        'africa/cairo', 'egypt',
    ),
    ('cl', -4): (
        'america/santiago', 'chile/continental',
    ),
    ('cl', -6): (
        'chile/easterisland', 'pacific/easter',
    ),
    ('cu', -5): (
        'america/havana', 'cuba',
    ),
    ('il', 2): (
        'asia/jerusalem', 'asia/tel_aviv', 'israel',
    ),
    ('lb', 2): (
        'asia/beirut',
    ),
    ('troll', 0): (
        'antarctica/troll',
    ),
}


def _build_timezone_tables() -> Tuple[Dict[str, float], Dict[str, Tuple[float, str]]]:
    fixed: Dict[str, float] = {}
    for offset, names in _FIXED_ZONE_GROUPS.items():
        for name in names:
            fixed[name] = float(offset)
    dst: Dict[str, Tuple[float, str]] = {}
    for (rule, std), names in _DST_ZONE_GROUPS.items():
        for name in names:
            dst[name] = (float(std), rule)
    return fixed, dst


_FIXED_OFFSETS, _DST_ZONES = _build_timezone_tables()

_NUMERIC_TZ_RE = re.compile(r"^(?:(?:utc|gmt)\s*)?([+-])(\d{1,2})(?::?(\d{2}))?$")


@lru_cache(maxsize=256)
def _parse_timezone_spec(name: str) -> Tuple[Any, ...]:
    """Return ``("fixed", hours)`` or ``("dst", standard_hours, rule)``."""
    if not isinstance(name, str):
        raise BillingError("时区名称必须是字符串")
    raw = name.strip()
    if not raw:
        raise BillingError("时区名称不能为空")
    key = raw.lower()
    dst = _DST_ZONES.get(key)
    if dst is not None:
        return ("dst", dst[0], dst[1])
    fixed = _FIXED_OFFSETS.get(key)
    if fixed is not None:
        return ("fixed", fixed)
    match = _NUMERIC_TZ_RE.match(key)
    if match is not None:
        sign = 1 if match.group(1) == "+" else -1
        hours = int(match.group(2))
        minutes = int(match.group(3) or "0")
        if hours > 14 or minutes > 59:
            raise BillingError("不支持的时区偏移: %r" % name)
        total_minutes = sign * (hours * 60 + minutes)
        if total_minutes < -12 * 60 or total_minutes > 14 * 60:
            raise BillingError("时区偏移超出范围（-12:00 到 +14:00）: %r" % name)
        return ("fixed", total_minutes / 60.0)
    raise BillingError("不支持的时区: %r" % name)


def _nth_weekday_day(year: int, month: int, weekday: int, nth: int) -> int:
    """Day number of the nth weekday in a month (weekday: Monday=0..Sunday=6).

    ``nth == -1`` selects the last such weekday.
    """
    if nth == -1:
        last_day = calendar.monthrange(year, month)[1]
        last = date(year, month, last_day)
        return last_day - ((last.weekday() - weekday) % 7)
    first = date(year, month, 1)
    return 1 + ((weekday - first.weekday()) % 7) + (nth - 1) * 7


def _is_dst(utc: datetime, std: float, rule: str) -> bool:
    """Whether naive-UTC ``utc`` is in daylight saving time for a rule."""
    year = utc.year
    if rule == "us":
        start = datetime(year, 3, _nth_weekday_day(year, 3, 6, 2), 2, 0) - timedelta(hours=std)
        end = datetime(year, 11, _nth_weekday_day(year, 11, 6, 1), 2, 0) - timedelta(
            hours=std + 1
        )
        return start <= utc < end
    if rule == "eu":
        start = datetime(year, 3, _nth_weekday_day(year, 3, 6, -1), 1, 0)
        end = datetime(year, 10, _nth_weekday_day(year, 10, 6, -1), 1, 0)
        return start <= utc < end
    if rule == "eu_east":
        # Moldova: same dates as the EU but at 00:00 UTC (02:00/03:00 local).
        start = datetime(year, 3, _nth_weekday_day(year, 3, 6, -1), 2, 0) - timedelta(
            hours=std
        )
        end = datetime(year, 10, _nth_weekday_day(year, 10, 6, -1), 3, 0) - timedelta(
            hours=std + 1
        )
        return start <= utc < end
    if rule == "au":
        start = datetime(year, 10, _nth_weekday_day(year, 10, 6, 1), 2, 0) - timedelta(hours=std)
        end = datetime(year, 4, _nth_weekday_day(year, 4, 6, 1), 3, 0) - timedelta(
            hours=std + 1
        )
        return utc >= start or utc < end
    if rule == "nz":
        # Both Auckland and Chatham switch at 14:00 UTC on the previous day.
        start = datetime(year, 9, _nth_weekday_day(year, 9, 6, -1), 14, 0) - timedelta(
            days=1
        )
        end = datetime(year, 4, _nth_weekday_day(year, 4, 6, 1), 14, 0) - timedelta(
            days=1
        )
        return utc >= start or utc < end
    if rule == "lord_howe":
        # 30-minute DST: starts 02:00 standard (15:30 UTC), ends 02:00 DST
        # (15:00 UTC) on the previous day.
        start = datetime(
            year, 10, _nth_weekday_day(year, 10, 6, 1), 2, 0
        ) - timedelta(hours=10.5)
        end = datetime(year, 4, _nth_weekday_day(year, 4, 6, 1), 2, 0) - timedelta(
            hours=11
        )
        return utc >= start or utc < end
    if rule == "eg":
        # Egypt: last Friday of April 00:00 standard -> last Thursday of
        # October 24:00 DST (i.e. Friday 00:00 local daylight time).
        start = datetime(year, 4, _nth_weekday_day(year, 4, 4, -1), 0, 0) - timedelta(
            hours=std
        )
        end = datetime(
            year, 10, _nth_weekday_day(year, 10, 3, -1), 0, 0
        ) + timedelta(days=1) - timedelta(hours=std + 1)
        return start <= utc < end
    if rule == "cl":
        # Chile (mainland and Easter Island switch at the same UTC instants).
        start = datetime(year, 9, _nth_weekday_day(year, 9, 6, 1), 4, 0)
        end = datetime(year, 4, _nth_weekday_day(year, 4, 6, 1), 3, 0)
        return utc >= start or utc < end
    if rule == "cu":
        start = datetime(year, 3, _nth_weekday_day(year, 3, 6, 2), 5, 0)
        end = datetime(year, 11, _nth_weekday_day(year, 11, 6, 1), 5, 0)
        return start <= utc < end
    if rule == "il":
        start = datetime(year, 3, _nth_weekday_day(year, 3, 6, -1) - 2, 0, 0)
        end = datetime(year, 10, _nth_weekday_day(year, 10, 6, -1) - 1, 23, 0)
        return start <= utc < end
    if rule == "lb":
        start = datetime(year, 3, _nth_weekday_day(year, 3, 6, -1), 0, 0) - timedelta(
            hours=std
        )
        end = datetime(year, 10, _nth_weekday_day(year, 10, 6, -1), 0, 0) - timedelta(
            hours=std + 1
        )
        return start <= utc < end
    if rule == "troll":
        start = datetime(year, 3, _nth_weekday_day(year, 3, 6, -1), 1, 0)
        end = datetime(year, 10, _nth_weekday_day(year, 10, 6, -1), 1, 0)
        return start <= utc < end
    raise BillingError("未知的夏令时规则: %r" % rule)


_EPOCH = datetime(1970, 1, 1)


def _utc_from_timestamp(at: Any) -> datetime:
    try:
        return _EPOCH + timedelta(seconds=at)
    except (OverflowError, ValueError):
        raise BillingError("at 时间戳超出支持范围")


def _local_parts(utc: datetime, spec: Tuple[Any, ...]) -> Tuple[int, int]:
    """Return ``(hour, iso_weekday)`` for a naive-UTC datetime and tz spec."""
    try:
        if spec[0] == "fixed":
            offset = spec[1]
        else:
            std, rule = spec[1], spec[2]
            if _is_dst(utc, std, rule):
                if rule == "troll":
                    offset = std + 2.0
                elif rule == "lord_howe":
                    offset = std + 0.5
                else:
                    offset = std + 1.0
            else:
                offset = std
        local = utc + timedelta(hours=offset)
    except (OverflowError, ValueError):
        raise BillingError("at 时间戳超出支持范围")
    return local.hour, local.isoweekday()


class _TimeContext:
    """Per-evaluation clock with cached timezone conversions."""

    __slots__ = ("utc", "tz_offset", "_spec_cache", "_parts_cache")

    def __init__(self, at_value: Any, tz_offset: int) -> None:
        self.utc = _utc_from_timestamp(at_value)
        self.tz_offset = tz_offset
        self._spec_cache: Dict[str, Tuple[Any, ...]] = {}
        self._parts_cache: Dict[Tuple[Any, ...], Tuple[int, int]] = {}

    def local_parts(self, tz_name: Optional[str]) -> Tuple[int, int]:
        if tz_name is None:
            key: Tuple[Any, ...] = ("offset", self.tz_offset)
            spec: Tuple[Any, ...] = ("fixed", float(self.tz_offset))
        else:
            key = ("name", tz_name)
            spec = self._spec_cache.get(tz_name)
            if spec is None:
                spec = _parse_timezone_spec(tz_name)
                self._spec_cache[tz_name] = spec
        cached = self._parts_cache.get(key)
        if cached is None:
            cached = _local_parts(self.utc, spec)
            self._parts_cache[key] = cached
        return cached


# ---------------------------------------------------------------------------
# Tokenizer
# ---------------------------------------------------------------------------

_OPERATORS_TWO = ("==", "!=", "<=", ">=", "&&", "||")
_OPERATORS_ONE = "?:<>+-*/%!(),"
_DIGITS = "0123456789"
_HEX_DIGITS = "0123456789abcdefABCDEF"


def _is_ident_start(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ch == "_"


def _is_ident_part(ch: str) -> bool:
    return _is_ident_start(ch) or ("0" <= ch <= "9")


def _tokenize(source: str) -> List[Tuple[str, Any, int]]:
    """Turn expression source into ``(kind, value, position)`` tokens.

    ``kind`` is one of ``num``, ``str``, ``ident``, ``op`` or ``eof``;
    positions are 1-based character offsets for error messages.  The only
    escapes understood in strings are ``\\\\ \\' \\" \\n \\r \\t \\uXXXX``.
    """
    tokens: List[Tuple[str, Any, int]] = []
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        if ch.isspace():
            i += 1
            continue
        pos = i + 1
        if ch == '"' or ch == "'":
            quote = ch
            i += 1
            chars: List[str] = []
            closed = False
            while i < n:
                c = source[i]
                if c == quote:
                    i += 1
                    closed = True
                    break
                if c == "\n" or c == "\r":
                    raise BillingError("字符串字面量未闭合（位置 %d）" % pos)
                if c == "\\":
                    i += 1
                    if i >= n:
                        raise BillingError("字符串字面量未闭合（位置 %d）" % pos)
                    esc = source[i]
                    if esc == "\\":
                        chars.append("\\")
                    elif esc == "'":
                        chars.append("'")
                    elif esc == '"':
                        chars.append('"')
                    elif esc == "n":
                        chars.append("\n")
                    elif esc == "r":
                        chars.append("\r")
                    elif esc == "t":
                        chars.append("\t")
                    elif esc == "u":
                        hex_digits = source[i + 1:i + 5]
                        if len(hex_digits) != 4 or any(
                            h not in _HEX_DIGITS for h in hex_digits
                        ):
                            raise BillingError("无效的 Unicode 转义（位置 %d）" % (i + 1))
                        code_point = int(hex_digits, 16)
                        if 0xD800 <= code_point <= 0xDFFF:
                            raise BillingError(
                                "无效的 Unicode 转义（不允许代理项，位置 %d）" % (i + 1)
                            )
                        chars.append(chr(code_point))
                        i += 4
                    else:
                        raise BillingError(
                            "不支持的转义序列 '\\%s'（位置 %d）" % (esc, i + 1)
                        )
                    i += 1
                    continue
                chars.append(c)
                i += 1
            if not closed:
                raise BillingError("字符串字面量未闭合（位置 %d）" % pos)
            tokens.append(("str", "".join(chars), pos))
            continue
        if ch in _DIGITS or (
            ch == "." and i + 1 < n and source[i + 1] in _DIGITS
        ):
            start = i
            has_dot = False
            has_exp = False
            if ch == ".":
                has_dot = True
                i += 1
                while i < n and source[i] in _DIGITS:
                    i += 1
            else:
                while i < n and source[i] in _DIGITS:
                    i += 1
                if i < n and source[i] == ".":
                    if i + 1 < n and source[i + 1] in _DIGITS:
                        has_dot = True
                        i += 1
                        while i < n and source[i] in _DIGITS:
                            i += 1
                    else:
                        raise BillingError("数字字面量格式错误（位置 %d）" % (i + 1))
            if i < n and source[i] in "eE":
                j = i + 1
                if j < n and source[j] in "+-":
                    j += 1
                k = j
                while k < n and source[k] in _DIGITS:
                    k += 1
                if k > j:
                    has_exp = True
                    i = k
                # Otherwise leave the 'e' for the identifier scanner; it will
                # surface as a syntax error ("1e" is not a number).
            text = source[start:i]
            if has_dot or has_exp:
                try:
                    number: Any = float(text)
                except (ValueError, OverflowError):
                    raise BillingError("数字字面量无效（位置 %d）" % pos)
                if not math.isfinite(number):
                    raise BillingError("数字字面量超出范围（位置 %d）" % pos)
            else:
                try:
                    number = int(text)
                except (ValueError, OverflowError):
                    raise BillingError("数字字面量无效（位置 %d）" % pos)
                try:
                    float(number)
                except (OverflowError, ValueError):
                    raise BillingError("数字字面量超出范围（位置 %d）" % pos)
            tokens.append(("num", number, pos))
            continue
        if _is_ident_start(ch):
            start = i
            i += 1
            while i < n and _is_ident_part(source[i]):
                i += 1
            tokens.append(("ident", source[start:i], pos))
            continue
        pair = source[i:i + 2]
        if pair in _OPERATORS_TWO:
            tokens.append(("op", pair, pos))
            i += 2
            continue
        if ch in _OPERATORS_ONE:
            tokens.append(("op", ch, pos))
            i += 1
            continue
        if ch == "=":
            raise BillingError("不支持赋值运算符 '='（位置 %d）" % pos)
        if ch == "&":
            raise BillingError("不支持单个 '&'，请使用 '&&'（位置 %d）" % pos)
        if ch == "|":
            raise BillingError("不支持单个 '|'，请使用 '||'（位置 %d）" % pos)
        if ch == ".":
            raise BillingError("不支持属性访问 '.'（位置 %d）" % pos)
        if ch == "[":
            raise BillingError("不支持下标访问 '['（位置 %d）" % pos)
        raise BillingError("表达式包含非法字符 %r（位置 %d）" % (ch, pos))
    tokens.append(("eof", "", n + 1))
    return tokens


# ---------------------------------------------------------------------------
# Parser / bytecode compiler
# ---------------------------------------------------------------------------
#
# The parser both validates statically (syntax, names, arity, operand types,
# literal timezones, literal zero divisors) and emits a flat instruction
# list.  It never builds a deep Python expression tree, so long flat chains
# such as ``p+p+...+p`` cannot exhaust Python's recursion limit.  Nesting is
# bounded explicitly by MAX_RECURSION_DEPTH.

_BINARY_PRECEDENCE: Dict[str, int] = {
    "||": 1,
    "&&": 2,
    "==": 3,
    "!=": 3,
    "<": 4,
    "<=": 4,
    ">": 4,
    ">=": 4,
    "+": 5,
    "-": 5,
    "*": 6,
    "/": 6,
    "%": 6,
}

_NUM = "num"
_STR = "str"


class _Parser:
    def __init__(self, tokens: List[Tuple[str, Any, int]]) -> None:
        self.tokens = tokens
        self.index = 0
        self.code: List[Tuple[Any, ...]] = []

    # -- token helpers -----------------------------------------------------
    def _peek(self, offset: int = 0) -> Tuple[str, Any, int]:
        idx = self.index + offset
        if idx >= len(self.tokens):
            return self.tokens[-1]
        return self.tokens[idx]

    def _advance(self) -> Tuple[str, Any, int]:
        tok = self.tokens[self.index]
        if tok[0] != "eof":
            self.index += 1
        return tok

    def _emit(self, instruction: Tuple[Any, ...]) -> int:
        self.code.append(instruction)
        return len(self.code) - 1

    # -- grammar -----------------------------------------------------------
    def parse(self) -> List[Tuple[Any, ...]]:
        if self._peek()[0] == "eof":
            raise BillingError("计费表达式不能为空")
        expr_type, _ = self._parse_expr(0)
        tok = self._peek()
        if tok[0] != "eof":
            raise BillingError("表达式存在多余内容 %r（位置 %d）" % (tok[1], tok[2]))
        if expr_type != _NUM:
            raise BillingError("计费表达式的结果必须是数值，不能是字符串")
        return self.code

    def _parse_expr(self, depth: int) -> Tuple[str, int]:
        """expr := binary ( '?' expr ':' expr )?  -- right associative."""
        if depth > MAX_RECURSION_DEPTH:
            raise BillingError(
                "计费表达式嵌套过深（最多 %d 层）" % MAX_RECURSION_DEPTH
            )
        cond_type, cond_pos = self._parse_binary(1, depth)
        tok = self._peek()
        if tok[0] == "op" and tok[1] == "?":
            self._advance()
            jf_index = self._emit(("JF", -1))
            then_type, then_pos = self._parse_expr(depth + 1)
            colon = self._peek()
            if not (colon[0] == "op" and colon[1] == ":"):
                raise BillingError("三元表达式缺少 ':'（位置 %d）" % colon[2])
            self._advance()
            jmp_index = self._emit(("JMP", -1))
            self.code[jf_index] = ("JF", len(self.code))
            else_type, else_pos = self._parse_expr(depth + 1)
            self.code[jmp_index] = ("JMP", len(self.code))
            if then_type != else_type:
                raise BillingError(
                    "三元表达式两个分支的类型必须一致（数值或字符串，位置 %d）"
                    % tok[2]
                )
            return then_type, cond_pos
        return cond_type, cond_pos

    def _parse_binary(self, min_prec: int, depth: int) -> Tuple[str, int]:
        left_type, left_pos = self._parse_unary(depth)
        while True:
            tok = self._peek()
            if tok[0] != "op":
                break
            op = tok[1]
            prec = _BINARY_PRECEDENCE.get(op)
            if prec is None or prec < min_prec:
                break
            self._advance()
            if op in ("&&", "||"):
                # Short circuit: if the left operand decides the result, skip
                # the right operand's code entirely (including any tier()).
                jump_index = self._emit(
                    ("AND_JMP" if op == "&&" else "OR_JMP", -1)
                )
                self._parse_binary(prec + 1, depth)
                self._emit(("TO_BOOL",))
                self.code[jump_index] = (self.code[jump_index][0], len(self.code))
                left_type = _NUM
                continue
            right_start = len(self.code)
            right_type, right_pos = self._parse_binary(prec + 1, depth)
            result_type = self._check_binary(op, left_type, right_type, tok[2])
            if op in ("/", "%"):
                right_code = self.code[right_start:]
                if len(right_code) == 1 and right_code[0][0] == "PUSH":
                    divisor = right_code[0][1]
                    if isinstance(divisor, (int, float)) and divisor == 0:
                        if op == "/":
                            raise BillingError(
                                "除数不能为 0（位置 %d）" % tok[2]
                            )
                        raise BillingError(
                            "取模运算的除数不能为 0（位置 %d）" % tok[2]
                        )
            self._emit(("BIN", op))
            left_type = result_type
            left_pos = tok[2]
        return left_type, left_pos

    def _check_binary(
        self, op: str, left_type: str, right_type: str, pos: int
    ) -> str:
        if op in ("+", "-", "*", "/", "%"):
            if left_type != _NUM or right_type != _NUM:
                raise BillingError(
                    "运算符 '%s' 需要数值操作数，不支持字符串（位置 %d）" % (op, pos)
                )
            return _NUM
        if op in ("<", "<=", ">", ">="):
            if left_type != _NUM or right_type != _NUM:
                raise BillingError(
                    "比较运算符 '%s' 只支持数值（位置 %d）" % (op, pos)
                )
            return _NUM
        if op in ("==", "!="):
            return _NUM
        raise BillingError("不支持的运算符 '%s'（位置 %d）" % (op, pos))

    def _parse_unary(self, depth: int) -> Tuple[str, int]:
        if depth > MAX_RECURSION_DEPTH:
            raise BillingError(
                "计费表达式嵌套过深（最多 %d 层）" % MAX_RECURSION_DEPTH
            )
        tok = self._peek()
        if tok[0] == "op" and tok[1] in ("!", "-", "+"):
            self._advance()
            operand_type, operand_pos = self._parse_unary(depth + 1)
            if tok[1] == "!":
                self._emit(("UN", "!"))
                return _NUM, tok[2]
            if operand_type != _NUM:
                raise BillingError(
                    "一元运算符 '%s' 需要数值操作数（位置 %d）" % (tok[1], tok[2])
                )
            self._emit(("UN", tok[1]))
            return _NUM, tok[2]
        return self._parse_primary(depth)

    def _parse_primary(self, depth: int) -> Tuple[str, int]:
        tok = self._peek()
        kind, value, pos = tok
        if kind == "num":
            self._advance()
            self._emit(("PUSH", value))
            return _NUM, pos
        if kind == "str":
            self._advance()
            self._emit(("PUSH", value))
            return _STR, pos
        if kind == "op" and value == "(":
            self._advance()
            inner_type, inner_pos = self._parse_expr(depth + 1)
            closing = self._peek()
            if not (closing[0] == "op" and closing[1] == ")"):
                raise BillingError("缺少右括号 ')'（位置 %d）" % closing[2])
            self._advance()
            return inner_type, pos
        if kind == "ident":
            name = value
            nxt = self._peek(1)
            if nxt[0] == "op" and nxt[1] == "(":
                return self._parse_call(name, pos, depth)
            return self._parse_bare_ident(name, pos)
        if kind == "eof":
            raise BillingError("计费表达式不完整（位置 %d）" % pos)
        raise BillingError("意外的符号 %r（位置 %d）" % (value, pos))

    def _parse_bare_ident(self, name: str, pos: int) -> Tuple[str, int]:
        if name in _VARIABLES:
            self._advance()
            self._emit(("LOAD", name))
            return _NUM, pos
        # weekday / hour may be written without parentheses and then use the
        # configured timezone: ``weekday <= 5``, ``hour >= 9``.  The default
        # my-model expression relies on this form.
        if name in ("weekday", "hour"):
            self._advance()
            self._emit(("CALL", name, 0))
            return _NUM, pos
        if name == "tier":
            raise BillingError("tier 是函数，必须写作 tier(name, expr)（位置 %d）" % pos)
        raise BillingError("未知变量或函数 '%s'（位置 %d）" % (name, pos))

    def _parse_call(self, name: str, pos: int, depth: int) -> Tuple[str, int]:
        self._advance()  # identifier
        self._advance()  # '('
        if name in _VARIABLES:
            raise BillingError("'%s' 是变量，不能作为函数调用（位置 %d）" % (name, pos))
        if name not in _FUNCTIONS:
            raise BillingError("未知函数 '%s'（位置 %d）" % (name, pos))
        arg_types: List[Tuple[str, int]] = []
        arg_ranges: List[Tuple[int, int]] = []
        if not (self._peek()[0] == "op" and self._peek()[1] == ")"):
            while True:
                arg_start = len(self.code)
                arg_type, arg_pos = self._parse_expr(depth + 1)
                arg_end = len(self.code)
                arg_types.append((arg_type, arg_pos))
                arg_ranges.append((arg_start, arg_end))
                sep = self._peek()
                if sep[0] == "op" and sep[1] == ",":
                    self._advance()
                    continue
                break
        closing = self._peek()
        if not (closing[0] == "op" and closing[1] == ")"):
            raise BillingError("函数调用缺少右括号 ')'（位置 %d）" % closing[2])
        self._advance()

        if name in ("weekday", "hour"):
            if len(arg_types) > 1:
                raise BillingError(
                    "%s() 最多接受 1 个时区参数（位置 %d）" % (name, pos)
                )
            if arg_types:
                if arg_types[0][0] != _STR:
                    raise BillingError(
                        "%s() 的参数必须是时区名称字符串（位置 %d）"
                        % (name, arg_types[0][1])
                    )
                start, end = arg_ranges[0]
                # When the timezone argument is a plain string literal (also
                # through parentheses), reject unsupported names statically.
                if end - start == 1:
                    instr = self.code[start]
                    if instr[0] == "PUSH" and isinstance(instr[1], str):
                        try:
                            _parse_timezone_spec(instr[1])
                        except BillingError as exc:
                            raise BillingError("%s（位置 %d）" % (str(exc), pos))
            self._emit(("CALL", name, len(arg_types)))
            return _NUM, pos

        # tier(name, expr): record tier name, return expr value.
        if len(arg_types) != 2:
            raise BillingError(
                "tier() 需要 2 个参数：tier(name, expr)（位置 %d）" % pos
            )
        if arg_types[0][0] != _STR:
            raise BillingError(
                "tier() 的第一个参数必须是时段名称字符串（位置 %d）" % arg_types[0][1]
            )
        if arg_types[1][0] != _NUM:
            raise BillingError(
                "tier() 的第二个参数必须是数值表达式（位置 %d）" % arg_types[1][1]
            )
        self._emit(("TIER",))
        return _NUM, pos


def _check_expr_text(expr: Any) -> None:
    if not isinstance(expr, str):
        raise BillingError("计费表达式必须是字符串")
    if len(expr) > MAX_EXPR_LENGTH:
        raise BillingError(
            "计费表达式过长（最多 %d 个字符，当前 %d）" % (MAX_EXPR_LENGTH, len(expr))
        )
    if not expr.strip():
        raise BillingError("计费表达式不能为空")


def _compile(expr: Any) -> List[Tuple[Any, ...]]:
    """Tokenize, validate and compile an expression to stack-machine code."""
    _check_expr_text(expr)
    try:
        tokens = _tokenize(expr)
        return _Parser(tokens).parse()
    except RecursionError:
        raise BillingError(
            "计费表达式嵌套过深（最多 %d 层）" % MAX_RECURSION_DEPTH
        )


# ---------------------------------------------------------------------------
# Evaluator (iterative stack machine)
# ---------------------------------------------------------------------------


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value != ""
    return bool(value)


def _ensure_numeric(value: Any, context: str) -> Any:
    if not isinstance(value, (int, float)):
        raise BillingError("%s需要数值，但得到字符串" % context)
    return value


def _finite(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        raise BillingError("数值运算溢出")
    return value


def _arithmetic(op: str, left: Any, right: Any) -> Any:
    _ensure_numeric(left, "运算符 '%s' " % op)
    _ensure_numeric(right, "运算符 '%s' " % op)
    if op in ("/", "%") and right == 0:
        if op == "/":
            raise BillingError("除数不能为 0")
        raise BillingError("取模运算的除数不能为 0")
    try:
        if op == "+":
            result = left + right
        elif op == "-":
            result = left - right
        elif op == "*":
            result = left * right
        elif op == "/":
            result = left / right
        elif op == "%":
            result = left % right
        else:
            raise BillingError("不支持的运算符 '%s'" % op)
    except BillingError:
        raise
    except ZeroDivisionError:
        if op == "/":
            raise BillingError("除数不能为 0")
        raise BillingError("取模运算的除数不能为 0")
    except (OverflowError, ValueError):
        raise BillingError("数值运算溢出")
    except ArithmeticError:
        raise BillingError("数值运算失败")
    return _finite(result)


def _values_equal(left: Any, right: Any) -> bool:
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if isinstance(left, str) and isinstance(right, str):
        return left == right
    return False


def _compare(op: str, left: Any, right: Any) -> bool:
    _ensure_numeric(left, "比较运算")
    _ensure_numeric(right, "比较运算")
    if op == "<":
        return left < right
    if op == "<=":
        return left <= right
    if op == ">":
        return left > right
    if op == ">=":
        return left >= right
    raise BillingError("不支持的比较运算符 '%s'" % op)


def _run(
    code: List[Tuple[Any, ...]],
    env: Dict[str, int],
    time_ctx: _TimeContext,
) -> Tuple[Any, str]:
    """Execute compiled instructions; return ``(raw_value, tier_name)``."""
    stack: List[Any] = []
    tier_name = ""
    pc = 0
    total = len(code)
    while pc < total:
        instr = code[pc]
        opcode = instr[0]
        if opcode == "PUSH":
            stack.append(instr[1])
            pc += 1
        elif opcode == "LOAD":
            stack.append(env[instr[1]])
            pc += 1
        elif opcode == "UN":
            op = instr[1]
            value = stack.pop()
            if op == "!":
                stack.append(not _truthy(value))
            elif op == "-":
                _ensure_numeric(value, "一元 '-' ")
                stack.append(_finite(-value))
            else:
                _ensure_numeric(value, "一元 '+' ")
                stack.append(_finite(+value))
            pc += 1
        elif opcode == "BIN":
            op = instr[1]
            right = stack.pop()
            left = stack.pop()
            if op == "==":
                stack.append(_values_equal(left, right))
            elif op == "!=":
                stack.append(not _values_equal(left, right))
            elif op in ("<", "<=", ">", ">="):
                stack.append(_compare(op, left, right))
            else:
                stack.append(_arithmetic(op, left, right))
            pc += 1
        elif opcode == "AND_JMP":
            value = stack.pop()
            if _truthy(value):
                pc += 1
            else:
                stack.append(False)
                pc = instr[1]
        elif opcode == "OR_JMP":
            value = stack.pop()
            if _truthy(value):
                stack.append(True)
                pc = instr[1]
            else:
                pc += 1
        elif opcode == "TO_BOOL":
            stack.append(_truthy(stack.pop()))
            pc += 1
        elif opcode == "JF":
            value = stack.pop()
            pc = pc + 1 if _truthy(value) else instr[1]
        elif opcode == "JMP":
            pc = instr[1]
        elif opcode == "CALL":
            name = instr[1]
            argc = instr[2]
            tz_name = None
            if argc:
                tz_name = stack.pop()
                if not isinstance(tz_name, str):
                    raise BillingError("%s() 的参数必须是时区名称字符串" % name)
            hour, weekday = time_ctx.local_parts(tz_name)
            stack.append(weekday if name == "weekday" else hour)
            pc += 1
        elif opcode == "TIER":
            tier_value = stack.pop()
            name_value = stack.pop()
            if not isinstance(name_value, str):
                raise BillingError("tier() 的第一个参数必须是时段名称字符串")
            _ensure_numeric(tier_value, "tier() 的第二个参数")
            tier_name = name_value
            stack.append(tier_value)
            pc += 1
        else:
            raise BillingError("计费表达式内部错误：未知指令")
    if len(stack) != 1:
        raise BillingError("计费表达式内部错误：操作栈不平衡")
    return stack[0], tier_name


# ---------------------------------------------------------------------------
# Input validation and result rounding
# ---------------------------------------------------------------------------


def _require_token_count(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise BillingError("%s 必须是非负整数" % name)
    if value < 0:
        raise BillingError("%s 不能为负数" % name)
    return value


def _normalize_at(at: Any) -> Any:
    if at is None:
        return timeutil.now_ts()
    if isinstance(at, bool) or not isinstance(at, (int, float)):
        raise BillingError("at 必须是 Unix 时间戳（秒）")
    if isinstance(at, float) and not math.isfinite(at):
        raise BillingError("at 必须是有限数值")
    return at


def _normalize_tz_offset(tz_offset: Any) -> int:
    if isinstance(tz_offset, bool) or not isinstance(tz_offset, int):
        raise BillingError("tz_offset 必须是 -12 到 14 之间的整数")
    if tz_offset < -12 or tz_offset > 14:
        raise BillingError("tz_offset 超出范围（-12 到 14）")
    return tz_offset


def _finalize_result(raw_value: Any, tier_name: str, expression: str) -> BillingResult:
    if isinstance(raw_value, bool):
        raw_number: Any = int(raw_value)
    elif isinstance(raw_value, (int, float)):
        raw_number = raw_value
    else:
        raise BillingError("计费表达式的结果必须是数值，不能是字符串")
    if isinstance(raw_number, float) and not math.isfinite(raw_number):
        raise BillingError("计费结果不是有限数值")
    try:
        raw_float = float(raw_number)
    except (OverflowError, ValueError):
        raise BillingError("计费结果超出可表示范围")
    if not math.isfinite(raw_float):
        raise BillingError("计费结果超出可表示范围")
    try:
        quota = max(0, int(round(raw_number)))
    except (OverflowError, ValueError):
        raise BillingError("计费结果无法取整")
    return BillingResult(
        quota=quota, tier=tier_name, expression=expression, raw=raw_float
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def validate_expr(expr: str) -> None:
    """Statically validate ``expr``; raise :class:`BillingError` if invalid.

    Checks length, tokenization, grammar, variable/function names, arity,
    operand types, result type, literal timezone names, literal zero divisors
    and the nesting limit.  Pure static validation cannot detect runtime
    problems such as ``p / (c - c)`` or arithmetic overflow; those raise
    :class:`BillingError` from :func:`evaluate_expr`.
    """
    _compile(expr)


def evaluate_expr(
    expr: str,
    *,
    p: int,
    c: int,
    cr: int,
    at: Optional[int] = None,
    tz_offset: int = 8,
) -> BillingResult:
    """Evaluate a billing expression for the given token counts.

    ``p``/``c``/``cr`` are non-negative integers.  ``at`` is Unix seconds and
    defaults to the current time; ``tz_offset`` (default +8) is the timezone
    used by bare ``weekday``/``hour``.  Invalid expressions and invalid inputs
    raise :class:`BillingError`.
    """
    p_value = _require_token_count("p", p)
    c_value = _require_token_count("c", c)
    cr_value = _require_token_count("cr", cr)
    at_value = _normalize_at(at)
    tz_value = _normalize_tz_offset(tz_offset)
    code = _compile(expr)
    time_ctx = _TimeContext(at_value, tz_value)
    raw_value, tier_name = _run(
        code, {"p": p_value, "c": c_value, "cr": cr_value}, time_ctx
    )
    return _finalize_result(raw_value, tier_name, expr)


def get_billing_config(db: Any) -> Dict[str, Any]:
    """Read billing options, tolerating missing values and corrupt JSON.

    Returns ``{"quota_per_unit": int, "default_expr": str,
    "expressions": {model: expr}}``.  A missing/blank ``billing.default_expr``
    falls back to ``defaults.DEFAULT_BILLING_FALLBACK``; missing or invalid
    ``billing.expressions`` JSON falls back to the default my-model mapping.
    Non-string entries in ``expressions`` are ignored.  Expressions are not
    validated here: an invalid configured formula is reported by
    :func:`compute_quota` as :class:`BillingError` so the relay can apply its
    fallback and mark the request.
    """
    quota_per_unit = get_quota_per_unit(db, defaults.DEFAULT_QUOTA_PER_UNIT)
    if (
        isinstance(quota_per_unit, bool)
        or not isinstance(quota_per_unit, int)
        or quota_per_unit <= 0
    ):
        quota_per_unit = defaults.DEFAULT_QUOTA_PER_UNIT

    raw_default = get_option(db, "billing.default_expr", None)
    if isinstance(raw_default, str) and raw_default.strip():
        default_expr = raw_default
    else:
        default_expr = defaults.DEFAULT_BILLING_FALLBACK

    raw_expressions = get_json_option(db, "billing.expressions", None)
    if isinstance(raw_expressions, dict):
        expressions: Dict[str, str] = {}
        for key, value in raw_expressions.items():
            if isinstance(key, str) and isinstance(value, str):
                expressions[key] = value
        if raw_expressions and not expressions:
            # Present but entirely unusable (e.g. numbers/lists as values).
            expressions = {
                defaults.DEFAULT_MODEL_NAME: defaults.DEFAULT_BILLING_EXPR_MODEL
            }
    else:
        expressions = {
            defaults.DEFAULT_MODEL_NAME: defaults.DEFAULT_BILLING_EXPR_MODEL
        }

    return {
        "quota_per_unit": quota_per_unit,
        "default_expr": default_expr,
        "expressions": expressions,
    }


def compute_quota(
    db: Any,
    model: str,
    *,
    prompt_tokens: int,
    completion_tokens: int,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    at: Optional[int] = None,
) -> BillingResult:
    """Compute quota units for a request using the configured formula.

    The model-specific expression in ``billing.expressions`` wins; otherwise
    ``billing.default_expr`` is used.  The timezone offset comes from the
    ``timezone_offset`` option (default +8).  If the selected expression is
    invalid or fails at runtime, :class:`BillingError` propagates to the
    caller (the relay is responsible for its documented fallback).
    """
    p_value = _require_token_count("prompt_tokens", prompt_tokens)
    c_value = _require_token_count("completion_tokens", completion_tokens)
    cr_value = _require_token_count("cache_read_tokens", cache_read_tokens)
    # cache_creation_tokens is accepted for interface compatibility and
    # validated, but it is not exposed to expressions: per the data contract
    # p (prompt_tokens) already includes cache-write tokens.
    _require_token_count("cache_creation_tokens", cache_creation_tokens)

    config = get_billing_config(db)
    expressions = config["expressions"]
    expression = None
    if isinstance(model, str):
        candidate = expressions.get(model)
        if isinstance(candidate, str):
            expression = candidate
    if expression is None:
        expression = config["default_expr"]
    tz_offset = get_timezone_offset(db, defaults.DEFAULT_TIMEZONE_OFFSET)
    return evaluate_expr(
        expression,
        p=p_value,
        c=c_value,
        cr=cr_value,
        at=at,
        tz_offset=tz_offset,
    )
