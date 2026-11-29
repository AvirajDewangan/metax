"""Offline tests: run with `python -m pytest tests` or `python tests/test_fetch.py`."""
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import fetch_news as fn  # noqa: E402
import yaml  # noqa: E402

RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
{items}
</channel></rss>"""
ITEM = "<item><title>{t}</title><link>{l}</link><description><![CDATA[<p>{d}</p>]]></description><pubDate>{p}</pubDate></item>"


def feed_file(tmp, name, entries):
    now = time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime())
    body = "".join(ITEM.format(t=t, l=l, d=d, p=now) for t, l, d in entries)
    path = Path(tmp) / f"{name}.xml"
    path.write_text(RSS.format(items=body), encoding="utf-8")
    return str(path)


def config(tmp):
    cfg = yaml.safe_load((ROOT / "feeds.yaml").read_text())
    focus = feed_file(tmp, "focus", [
        ("Altera ships Quartus 26.3 with QuartusIQ for Agilex FPGAs", "https://example.com/a?utm_source=x", "New release adds an AI companion."),
        ("Synopsys adds UVM debug to VCS", "https://example.com/b", "SystemVerilog testbench debug improvements."),
        ("BAE Systems wins rad-hard ASIC contract from the Pentagon", "https://example.com/c", "Radiation-hardened 45nm chips for satellites."),
        ("Zephyr 4.5 brings new STM32 board support", "https://example.com/d", "The RTOS adds 26 boards."),
    ])
    general = feed_file(tmp, "general", [
        ("Best budget headphones of the year", "https://example.org/e", "Audio gear roundup."),
        ("TSMC raises 2nm capacity as HBM demand grows", "https://example.org/f", "Foundry expansion."),
        ("Automotive radar SoC adds GaN power stage", "https://example.org/g", "A radar chip for cars."),
        ("Altera ships Quartus 26.3 with QuartusIQ for Agilex FPGA", "https://example.org/dup", "Same story, other outlet."),
        ("Not https", "http://example.org/h", "skipped"),
    ])
    cfg["feeds"] = [
        {"name": "Focus", "url": focus, "focus": True, "beat": "industry"},
        {"name": "General", "url": general, "focus": False},
        {"name": "Broken", "url": str(Path(tmp) / "missing.xml"), "focus": True},
    ]
    return cfg


def test_pipeline():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = config(tmp)
        cfg_path = Path(tmp) / "feeds.yaml"
        cfg_path.write_text(yaml.safe_dump(cfg))
        out = Path(tmp) / "news.json"
        assert fn.main(["--config", str(cfg_path), "--out", str(out)]) == 0
        data = json.loads(out.read_text())
        items = {i["title"]: i for i in data["items"]}

        altera = [i for t, i in items.items() if t.startswith("Altera ships Quartus")]
        assert len(altera) == 1 and altera[0]["beat"] == "fpga", "duplicate story kept or misfiled"
        assert items["Synopsys adds UVM debug to VCS"]["beat"] == "rtl"
        bae = items["BAE Systems wins rad-hard ASIC contract from the Pentagon"]
        assert bae["beat"] == "defense" and bae["defense"]
        assert items["Zephyr 4.5 brings new STM32 board support"]["beat"] == "embedded"
        assert items["TSMC raises 2nm capacity as HBM demand grows"]["beat"] == "industry"
        assert "Best budget headphones of the year" not in items, "off-topic item from a general feed kept"
        assert not items["Automotive radar SoC adds GaN power stage"]["defense"], "car radar wrongly flagged as defense"
        assert "Not https" not in items
        broken = [f for f in data["feeds"] if f["name"] == "Broken"][0]
        assert not broken["ok"]

        # Second run with the first as --previous keeps the archive and first_seen.
        out2 = Path(tmp) / "news2.json"
        assert fn.main(["--config", str(cfg_path), "--previous", str(out), "--out", str(out2)]) == 0
        data2 = json.loads(out2.read_text())
        assert len(data2["items"]) == len(data["items"])
        print(f"ok: {len(data['items'])} items; beats {data['counts']}")


def test_clean_and_url():
    assert fn.clean_text("<p>Hi &amp; bye</p><p>The post X appeared first on Y.</p>") == "Hi & bye"
    assert fn.norm_url("https://www.Example.com/a/?utm_source=x&id=2") == "https://example.com/a?id=2"
    assert fn.strip_google_suffix("Chip news - Reuters", "Google News") == ("Chip news", "Reuters")


if __name__ == "__main__":
    test_clean_and_url()
    test_pipeline()
