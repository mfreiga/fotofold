"""Rebuild the offline place data in photosorter/data/ from GeoNames dumps.

Download these three files from https://download.geonames.org/export/dump/
into one folder and unzip cities1000.zip:

    cities1000.txt, admin1CodesASCII.txt, countryInfo.txt

Then run:

    python scripts/build_places.py /path/to/that/folder

GeoNames data is licensed CC BY 4.0 (https://www.geonames.org).
"""

import gzip
import sys
from pathlib import Path

# Feature codes for parts of a city, historical or abandoned places.
# Leaving them out keeps trip names at the level of real towns.
SKIP_FEATURES = {"PPLX", "PPLH", "PPLQ", "PPLW", "PPLCH"}

OUT = Path(__file__).resolve().parent.parent / "photosorter" / "data"


def main(src: Path) -> None:
    OUT.mkdir(parents=True, exist_ok=True)

    rows = 0
    with open(src / "cities1000.txt", encoding="utf-8") as f, gzip.open(
        OUT / "places.tsv.gz", "wt", encoding="utf-8", compresslevel=9
    ) as out:
        for line in f:
            p = line.rstrip("\n").split("\t")
            if p[7] in SKIP_FEATURES:
                continue
            name, lat, lon, cc, admin1, pop = p[1], p[4], p[5], p[8], p[10], p[14] or "0"
            out.write(f"{name}\t{float(lat):.4f}\t{float(lon):.4f}\t{cc}\t{admin1}\t{pop}\n")
            rows += 1

    with open(src / "admin1CodesASCII.txt", encoding="utf-8") as f, open(
        OUT / "admin1.tsv", "w", encoding="utf-8"
    ) as out:
        for line in f:
            p = line.rstrip("\n").split("\t")
            out.write(f"{p[0]}\t{p[1]}\n")

    with open(src / "countryInfo.txt", encoding="utf-8") as f, open(
        OUT / "countries.tsv", "w", encoding="utf-8"
    ) as out:
        for line in f:
            if line.startswith("#"):
                continue
            p = line.rstrip("\n").split("\t")
            out.write(f"{p[0]}\t{p[4]}\n")

    print(f"Wrote {rows} places to {OUT}")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
