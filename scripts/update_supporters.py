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

    columns = 4
    width = 800
    height = 24 + 34 * ((len(names) + columns - 1) // columns)
    svg = ET.Element("svg", {
        "xmlns": "http://www.w3.org/2000/svg", "viewBox": f"0 0 {width} {height}",
    })
    ET.SubElement(svg, "style").text = """
        .name { animation: colors 7s ease-in-out infinite; }
        @keyframes colors {
            0%, 100% { fill: #a5e8ff; }
            25% { fill: #d6bcff; }
            50% { fill: #ffcfac; }
            75% { fill: #adf0d2; }
        }
        @media (prefers-reduced-motion: reduce) { .name { animation: none; } }
    """
    ET.SubElement(svg, "rect", width=str(width), height=str(height), rx="14", fill="#080e1b")

    for index, name in enumerate(names):
        row, column = divmod(index, columns)
        x = 12 + column * 196
        y = 12 + row * 34
        ET.SubElement(svg, "rect", x=str(x), y=str(y), width="188", height="29",
                      rx="6", fill="#111b2d")
        label = ET.SubElement(svg, "text", {
            "class": "name", "x": str(x + 94), "y": str(y + 20),
            "text-anchor": "middle", "font-family": "system-ui, sans-serif",
            "font-size": "16", "font-weight": "600", "fill": "#a5e8ff",
            "style": f"animation-delay: -{(row + column) % 7}s",
        })
        if len(name) > 16:
            label.set("textLength", "172")
            label.set("lengthAdjust", "spacingAndGlyphs")
        label.text = name

    ET.indent(svg)
    output = Path(__file__).resolve().parents[1] / "docs" / "supporter-wall.svg"
    output.write_bytes(ET.tostring(svg, encoding="utf-8") + b"\n")
    print(f"Updated {len(names)} supporter names")


if __name__ == "__main__":
    main()
