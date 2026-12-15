from html.parser import HTMLParser
from pathlib import Path
from urllib.request import urlopen
from xml.etree import ElementTree as ET


class Supporters(HTMLParser):
    def __init__(self):
        super().__init__()
        self.names = []
        self.name_tag = None
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if "donor-name" in (dict(attrs).get("class") or "").split():
            self.name_tag = tag
            self.parts = []

    def handle_data(self, data):
        if self.name_tag:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == self.name_tag:
            name = " ".join("".join(self.parts).split())
            if name:
                self.names.append(name)
            self.name_tag = None


def main():
    supporters = Supporters()
    with urlopen("https://donate.zks95.ugnss.ru/donate", timeout=30) as response:
        supporters.feed(response.read().decode("utf-8"))
    names = list(dict.fromkeys(supporters.names))
    if not names:
        raise SystemExit("No donor names found")

    height = 32 + 30 * ((len(names) + 1) // 2)
    svg = ET.Element("svg", {
        "xmlns": "http://www.w3.org/2000/svg", "viewBox": f"0 0 640 {height}",
    })
    ET.SubElement(svg, "style").text = """
        .signal { animation: travel 3s ease-out both; }
        @keyframes travel { from { stroke-dashoffset: 210; } to { stroke-dashoffset: -210; } }
        @media (prefers-reduced-motion: reduce) { .signal { display: none; } }
    """
    ET.SubElement(svg, "rect", width="640", height=str(height), rx="14", fill="#080e1b")
    trace = "M 28 14 H 252 L 264 22 H 376 L 388 14 H 612"
    ET.SubElement(svg, "path", d=trace, fill="none", stroke="#284459")
    ET.SubElement(svg, "path", {"class": "signal", "d": trace, "fill": "none",
                              "stroke": "#7dd3fc", "stroke-width": "2",
                              "stroke-linecap": "round", "stroke-dasharray": "32 700",
                              "pathLength": "200"})
    rails = ET.SubElement(svg, "path", stroke="#284459")
    last_row = 42 + 30 * ((len(names) - 1) // 2)
    rails.set("d", f"M 28 14 V {last_row} M 340 22 V {last_row}")

    for index, name in enumerate(names):
        x = 28 + index % 2 * 312
        y = 42 + index // 2 * 30
        ET.SubElement(svg, "path", d=f"M {x} {y} h 12", stroke="#284459")
        ET.SubElement(svg, "circle", cx=str(x), cy=str(y), r="3", fill="#7dd3fc")
        label = ET.SubElement(svg, "text", {
            "x": str(x + 20), "y": str(y + 6),
            "font-family": "system-ui, sans-serif", "font-size": "20", "fill": "#eff6ff",
        })
        if len(name) > 20:
            label.set("textLength", "250")
            label.set("lengthAdjust", "spacingAndGlyphs")
        label.text = name

    ET.indent(svg)
    output = Path(__file__).resolve().parents[1] / "docs" / "supporters.svg"
    output.write_bytes(ET.tostring(svg, encoding="utf-8") + b"\n")
    print(f"Updated {len(names)} supporter names")


if __name__ == "__main__":
    main()
