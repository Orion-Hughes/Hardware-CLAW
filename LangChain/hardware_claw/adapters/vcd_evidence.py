"""Bounded structural VCD checks, not a circuit-specific waveform verdict."""
import re


def vcd_info(text):
    if "$enddefinitions" not in text or not re.search(r"\$var\s+\w+\s+\d+\s+\S+", text):
        raise ValueError("VCD lacks signal declarations or enddefinitions")
    timebase = re.search(r"\$timescale\s+(.+?)\s+\$end", text, re.S)
    timestamps = [int(t) for t in re.findall(r"(?m)^#(\d+)\s*$", text)]
    changes = re.findall(r"(?m)^(?:[01xXzZ]\S+|[bBrR]\S+\s+\S+)\s*$", text)
    if not timebase or not timestamps or not changes:
        raise ValueError("VCD has no timescale, timestamps or recorded values")
    if any(a > b for a, b in zip(timestamps, timestamps[1:])):
        raise ValueError("VCD timestamps are not monotonic")
    return {"format": "vcd", "structurally_valid": True,
            "timescale": " ".join(timebase[1].split()), "timestamp_count": len(timestamps),
            "value_change_records": len(changes), "first_timestamp": timestamps[0],
            "last_timestamp": timestamps[-1], "functional_verdict": "not_assessed"}
