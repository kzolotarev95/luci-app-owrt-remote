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

    height = 20 + 42 * ((len(names) + 1) // 2)
    svg = ET.Element("svg", {
        "xmlns": "http://www.w3.org/2000/svg", "viewBox": f"0 0 640 {height}",
    })
    ET.SubElement(svg, "style").text = """
        .snow { animation: fall 4s linear infinite; }
        @keyframes fall { to { transform: translateY(84px); } }
        @media (prefers-reduced-motion: reduce) { .snow { animation: none; } }
    """
    ET.SubElement(svg, "rect", width="640", height=str(height), rx="14", fill="#080e1b")
    snow = ET.SubElement(svg, "g", {"class": "snow", "fill": "#73bddf"})
    for y in range(-84, height, 42):
        for x in (7, 318, 323, 633):
            ET.SubElement(snow, "circle", cx=str(x), cy=str(y + x % 23), r="1.4")

    for index, name in enumerate(names):
        x = 16 + index % 2 * 312
        y = 10 + index // 2 * 42
        ET.SubElement(svg, "rect", x=str(x), y=str(y), width="296", height="36",
                      rx="8", fill="#111b2d")
        label = ET.SubElement(svg, "text", {
            "x": str(x + 148), "y": str(y + 24), "text-anchor": "middle",
            "font-family": "system-ui, sans-serif", "font-size": "20", "fill": "#eff6ff",
        })
        if len(name) > 23:
            label.set("textLength", "270")
            label.set("lengthAdjust", "spacingAndGlyphs")
        label.text = name

    ET.indent(svg)
    output = Path(__file__).resolve().parents[1] / "docs" / "supporters.svg"
    output.write_bytes(ET.tostring(svg, encoding="utf-8") + b"\n")
    print(f"Updated {len(names)} supporter names")


if __name__ == "__main__":
    main()
