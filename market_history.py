"""Prepare attributed, local NSE history. Network access is CLI-only, never a GUI side effect."""

import argparse
import csv
from datetime import date, datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
from urllib.request import Request, urlopen
import zipfile

from ppn_data import ARCHIVE, DATA_DIR, download_archive, integer, number, parse_options


HISTORY_PATH = DATA_DIR / "nifty_history_2026.json"
TRI_URL = "https://www.niftyindices.com/BackPage/getTotalReturnIndexString"
BENCHMARKS = {"nifty50": "NIFTY 50", "midcap150": "NIFTY MIDCAP 150"}


def snapshot_digest(snapshot):
    content = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(content).hexdigest()


def parse_indices(content, expected_date):
    rows = list(csv.DictReader(io.StringIO(content.decode("utf-8-sig"))))
    result = {}
    for key, name in BENCHMARKS.items():
        matches = [r for r in rows if r.get("Index Name", "").strip().upper() == name]
        if len(matches) != 1:
            raise ValueError(f"{expected_date}: expected one {name} observation.")
        row = matches[0]
        if datetime.strptime(row["Index Date"], "%d-%m-%Y").date() != expected_date:
            raise ValueError("Index archive date mismatch.")
        result[key] = number(row["Closing Index Value"], "index close", 0.01)
    return result


def parse_futures(content, expected_date, spot):
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        members = archive.infolist()
        if len(members) != 1 or members[0].file_size > 128 * 1024**2:
            raise ValueError("Unexpected futures archive contents.")
        rows = csv.DictReader(io.StringIO(archive.read(members[0]).decode("utf-8-sig")))
        result = []
        seen = set()
        for row in rows:
            if row["TckrSymb"] != "NIFTY" or row["FinInstrmTp"] != "IDF":
                continue
            if row["TradDt"] != expected_date.isoformat() or row["Sgmt"] != "FO" or row["Src"] != "NSE":
                raise ValueError("Futures date or exchange mismatch.")
            if abs(number(row["UndrlygPric"], "futures underlying", 0.01) - spot) > 0.01:
                raise ValueError("Futures underlying disagrees with index close.")
            expiry = date.fromisoformat(row["FininstrmActlXpryDt"])
            if expiry <= expected_date:
                continue
            if expiry in seen:
                raise ValueError("Duplicate NIFTY future expiry.")
            seen.add(expiry)
            result.append({
                "expiry": expiry.isoformat(),
                "price": number(row["ClsPric"], "future price"),
                "volume": integer(row["TtlTradgVol"], "future volume"),
                "trades": integer(row["TtlNbOfTxsExctd"], "future trades"),
                "open_interest_units": integer(row["OpnIntrst"], "future open interest"),
            })
    return result


def decode_tri(content, name, start, end):
    payload = json.loads(content)
    if isinstance(payload, dict) and "d" in payload:
        payload = payload["d"]
    rows = json.loads(payload) if isinstance(payload, str) else payload
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"No official total-return observations for {name}.")
    values = {}
    for row in rows:
        day = datetime.strptime(row["Date"], "%d %b %Y").date()
        if row["Index Name"].strip().upper() != name or not start <= day <= end:
            raise ValueError("Unexpected TRI index name or date.")
        if day.isoformat() in values:
            raise ValueError("Duplicate TRI date.")
        values[day.isoformat()] = number(row["TotalReturnsIndex"], "total-return index", 0.01)
    return dict(sorted(values.items()))


def download_tri(key, start, end, raw_dir):
    name = BENCHMARKS[key]
    path = raw_dir / f"tri_{key}_{start:%Y%m%d}_{end:%Y%m%d}.json"
    info = {"name": name, "startDate": start.strftime("%d-%b-%Y"),
            "endDate": end.strftime("%d-%b-%Y"), "indexName": name}
    request_body = {"cinfo": json.dumps(info)}
    if path.exists():
        content = path.read_bytes()
    else:
        request = Request(
            TRI_URL, data=json.dumps(request_body).encode(),
            headers={"Content-Type": "application/json; charset=UTF-8", "User-Agent": "Mozilla/5.0",
                     "Referer": "https://www.niftyindices.com/reports/historical-data"},
        )
        with urlopen(request, timeout=40) as response:
            content = response.read(10 * 1024**2 + 1)
        if len(content) > 10 * 1024**2:
            raise ValueError("TRI response exceeds size limit.")
        decode_tri(content, name, start, end)
        path.write_bytes(content)
    values = decode_tri(content, name, start, end)
    return values, {
        "provider": "NSE Indices", "url": TRI_URL, "request": request_body, "file": path.name,
        "sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content),
        "cached_at_utc": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(),
    }


def prepare_history(start=date(2026, 1, 2), end=date(2026, 6, 30), data_dir=DATA_DIR, progress=print):
    if start >= end or (end - start).days > 365 or end >= date.today():
        raise ValueError("Use a completed historical period of at most 365 days.")
    data_dir = Path(data_dir)
    raw_dir = data_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    tris, sources = {}, []
    for key in BENCHMARKS:
        tris[key], source = download_tri(key, start, end, raw_dir)
        sources.append(source)
    calendar = sorted(tris["nifty50"])
    if calendar != sorted(tris["midcap150"]) or calendar[0] != start.isoformat() or calendar[-1] != end.isoformat():
        raise ValueError("Both TRI calendars must cover the exact requested trading-date endpoints.")
    days = {}
    for index, value in enumerate(calendar):
        day = date.fromisoformat(value)
        index_bytes, source = download_archive(f"indices/ind_close_all_{day:%d%m%Y}.csv", raw_dir)
        sources.append(source)
        prices = parse_indices(index_bytes, day)
        option_bytes, source = download_archive(f"fo/BhavCopy_NSE_FO_0_0_0_{day:%Y%m%d}_F_0000.csv.zip", raw_dir)
        sources.append(source)
        days[value] = {
            "indices": prices, "tri": {key: tris[key][value] for key in BENCHMARKS},
            "options": parse_options(option_bytes, day, day + timedelta(days=366), prices["nifty50"]),
            "futures": parse_futures(option_bytes, day, prices["nifty50"]),
        }
        if index % 20 == 0 or index == len(calendar) - 1:
            progress(f"Prepared {index + 1}/{len(calendar)} sessions ({value})")
    history = {
        "schema_version": 1, "start": start.isoformat(), "end": end.isoformat(), "days": days,
        "sources": sources, "processed_at_utc": datetime.now(timezone.utc).isoformat(),
        "attribution": "National Stock Exchange of India and NSE Indices. Local educational use; no redistribution.",
        "premium_field": "ClsPric; reported EOD close, not an executable bid/ask.",
        "calendar_source": "Common official NIFTY 50 and NIFTY Midcap 150 TRI sessions.",
        "snapshot_hashes": {day: snapshot_digest(snapshot) for day, snapshot in days.items()},
    }
    destination = data_dir / HISTORY_PATH.name
    temporary = destination.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(history, separators=(",", ":"), allow_nan=False), encoding="utf-8")
    temporary.replace(destination)
    return destination


def load_history(path=HISTORY_PATH, verify_derivatives=False):
    path = Path(path)
    history = json.loads(path.read_text(encoding="utf-8"))
    if history["schema_version"] != 1 or not history["days"]:
        raise ValueError("Unsupported or empty market history.")
    days = list(history["days"])
    if days != sorted(set(days)) or days[0] != history["start"] or days[-1] != history["end"]:
        raise ValueError("Market history dates are inconsistent.")
    for source in history["sources"]:
        filename = source["file"]
        if Path(filename).name != filename:
            raise ValueError("Source archive name must not contain a path.")
        raw = (path.parent / "raw" / filename).read_bytes()
        if len(raw) != source["bytes"] or hashlib.sha256(raw).hexdigest() != source["sha256"]:
            raise ValueError(f"History archive checksum mismatch: {filename}.")
    if len(history["sources"]) != 2 + 2 * len(days):
        raise ValueError("History requires two TRI sources and two daily archives per session.")
    if set(history.get("snapshot_hashes", {})) != set(days):
        raise ValueError("Reprepare market_history.py to validate the processed snapshot checksums.")
    sources = {source["file"]: source for source in history["sources"]}
    if len(sources) != len(history["sources"]):
        raise ValueError("Duplicate history source archive.")
    start, end = date.fromisoformat(history["start"]), date.fromisoformat(history["end"])
    tris = {}
    expected_sources = set()
    for key, name in BENCHMARKS.items():
        filename = f"tri_{key}_{start:%Y%m%d}_{end:%Y%m%d}.json"
        expected_sources.add(filename)
        source = sources[filename]
        if source["url"] != TRI_URL:
            raise ValueError("Unexpected TRI source URL.")
        info = json.loads(source["request"]["cinfo"])
        if info != {"name": name, "startDate": start.strftime("%d-%b-%Y"),
                    "endDate": end.strftime("%d-%b-%Y"), "indexName": name}:
            raise ValueError("TRI request does not match the stored period or index.")
        tris[key] = decode_tri((path.parent / "raw" / filename).read_bytes(), name, start, end)
        if list(tris[key]) != days:
            raise ValueError("History calendar disagrees with official TRI observations.")
    for day, snapshot in history["days"].items():
        parsed = date.fromisoformat(day)
        for key in BENCHMARKS:
            number(snapshot["indices"][key], "benchmark price", 0.01)
            number(snapshot["tri"][key], "benchmark TRI", 0.01)
            if snapshot["tri"][key] != tris[key][day]:
                raise ValueError(f"{day}: processed TRI disagrees with its raw source.")
        if not isinstance(snapshot["options"], list) or not isinstance(snapshot["futures"], list):
            raise ValueError("Invalid snapshot observations.")
        if snapshot_digest(snapshot) != history["snapshot_hashes"][day]:
            raise ValueError(f"{day}: processed snapshot checksum mismatch.")
        index_name = f"ind_close_all_{parsed:%d%m%Y}.csv"
        option_name = f"BhavCopy_NSE_FO_0_0_0_{parsed:%Y%m%d}_F_0000.csv.zip"
        for filename, folder in ((index_name, "indices"), (option_name, "fo")):
            expected_sources.add(filename)
            if sources[filename]["url"] != f"{ARCHIVE}/{folder}/{filename}":
                raise ValueError("Unexpected daily source URL.")
        indices = parse_indices((path.parent / "raw" / index_name).read_bytes(), parsed)
        if snapshot["indices"] != indices:
            raise ValueError(f"{day}: processed price index disagrees with its raw source.")
        if verify_derivatives:
            content = (path.parent / "raw" / option_name).read_bytes()
            options = parse_options(content, parsed, parsed + timedelta(days=366), indices["nifty50"])
            if snapshot["options"] != options or snapshot["futures"] != parse_futures(content, parsed, indices["nifty50"]):
                raise ValueError(f"{day}: processed derivatives disagree with their raw source.")
    if set(sources) != expected_sources:
        raise ValueError("History sources do not match the requested sessions.")
    return history


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2026, 1, 2))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2026, 6, 30))
    parser.add_argument("--verify", action="store_true", help="Reparse every cached derivative archive and verify the processed history, without downloading.")
    args = parser.parse_args()
    try:
        if args.verify:
            history = load_history(verify_derivatives=True)
            print(f"Verified all raw and processed observations for {len(history['days'])} sessions.")
        else:
            print(f"Saved {prepare_history(args.start, args.end)}", flush=True)
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as error:
        raise SystemExit(f"Market history preparation failed: {error}") from error
