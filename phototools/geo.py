"""GeoNames city lookup using one-degree buckets and great-circle distance."""

from dataclasses import dataclass
import math
from .config import slug

COUNTRIES = dict(pair.split(":") for pair in (
    "kr:korea qa:qatar jp:japan fr:france us:usa vn:vietnam in:india gb:uk "
    "cn:china tw:taiwan hk:hong-kong mo:macau th:thailand sg:singapore my:malaysia "
    "id:indonesia ph:philippines kh:cambodia la:laos mm:myanmar np:nepal lk:sri-lanka "
    "ae:uae sa:saudi-arabia om:oman bh:bahrain kw:kuwait tr:turkey il:israel jo:jordan "
    "eg:egypt za:south-africa ma:morocco ke:kenya tz:tanzania au:australia nz:new-zealand "
    "ca:canada mx:mexico br:brazil ar:argentina cl:chile pe:peru co:colombia "
    "de:germany it:italy es:spain pt:portugal nl:netherlands be:belgium ch:switzerland "
    "at:austria cz:czechia pl:poland hu:hungary gr:greece se:sweden no:norway "
    "dk:denmark fi:finland is:iceland ie:ireland ru:russia ua:ukraine hr:croatia "
    "pa:panama zw:zimbabwe bw:botswana ly:libya"
).split())


def country_slug(cc):
    return COUNTRIES.get(cc.lower(), cc.lower())


def haversine(lat1, lon1, lat2, lon2):
    a, b = math.radians(lat1), math.radians(lat2)
    h = math.sin((b - a) / 2) ** 2 + math.cos(a) * math.cos(b) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 6371.0088 * 2 * math.asin(math.sqrt(min(1, max(0, h))))


def valid_gps(lat, lon):
    return (isinstance(lat, (float, int)) and isinstance(lon, (float, int))
            and math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180)


@dataclass(frozen=True)
class City:
    name: str
    lat: float
    lon: float
    cc: str
    population: int


class Cities:
    def __init__(self, cities):
        self.grid = {}
        for city in cities:
            self.grid.setdefault((math.floor(city.lat), math.floor(city.lon)), []).append(city)

    def nearest(self, lat, lon):
        if not valid_gps(lat, lon):
            raise ValueError("Invalid GPS coordinates")
        if not self.grid:
            raise ValueError("No cities loaded")
        x, y = math.floor(lat), math.floor(lon)
        best = None
        # Visit occupied buckets in expanding rings. Latitude lower bound safely
        # prunes buckets; longitude pruning alone is unsafe near the poles.
        buckets = sorted(self.grid, key=lambda p: max(abs(p[0] - x), min(abs(p[1] - y), 360 - abs(p[1] - y))))
        for bx, by in buckets:
            lower_km = max(0, bx - lat, lat - (bx + 1)) * math.pi / 180 * 6371.0088
            if best is not None and lower_km > best[2]:
                continue
            for city in self.grid[bx, by]:
                km = haversine(lat, lon, city.lat, city.lon)
                candidate = (city, city.cc, km)
                if best is None or (km, -city.population, city.name) < (best[2], -best[0].population, best[0].name):
                    best = candidate
        city, cc, km = best
        return slug(city.name) or cc.lower(), cc.lower(), km


def load_cities(path):
    cities = []
    with open(path, encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip() or line.startswith("#"):
                continue
            fields = line.rstrip("\n").split("\t")
            try:
                city = City(fields[1], float(fields[4]), float(fields[5]), fields[8], int(fields[14]))
                if not valid_gps(city.lat, city.lon):
                    raise ValueError("Invalid GPS")
                cities.append(city)
            except (IndexError, ValueError) as error:
                raise ValueError(f"Invalid GeoNames row {number}") from error
    return Cities(cities)
