"""Generate favicon.png and favicon.ico for the camouflage status page."""
import os
from PIL import Image, ImageDraw

OUT = os.path.join(os.path.dirname(__file__), "favicon")

SIZE = 64
img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
d = ImageDraw.Draw(img)

# Rounded-rect gradient (top-left orange -> bottom-right pink).
for y in range(SIZE):
    for x in range(SIZE):
        t = (x + y) / (2 * (SIZE - 1))
        r = int(255 * (1 - t) + 61 * t)
        g = int(122 * (1 - t) + 61 * t)
        b = int(24 * (1 - t) + 110 * t)
        img.putpixel((x, y), (r, g, b, 255))

# Rounded corners via mask.
mask = Image.new("L", (SIZE, SIZE), 0)
md = ImageDraw.Draw(mask)
md.rounded_rectangle([0, 0, SIZE - 1, SIZE - 1], radius=14, fill=255)
img.putalpha(mask)

# White ring + centre dot (match favicon.svg).
d = ImageDraw.Draw(img)
d.ellipse([15, 15, 48, 48], outline=(255, 255, 255, 255), width=5)
d.ellipse([26, 26, 37, 37], fill=(255, 255, 255, 255))

png32 = os.path.join(os.path.dirname(__file__), "favicon.png")
img.save(png32, "PNG")

# Build a Vista+ ICO embedding the PNG.
png_bytes = open(png32, "rb").read()
ico = bytearray()
ico += (0).to_bytes(2, "little")       # reserved
ico += (1).to_bytes(2, "little")       # type: icon
ico += (1).to_bytes(2, "little")       # image count
ico += (SIZE).to_bytes(1, "little")    # width (0 means 256)
ico += (SIZE).to_bytes(1, "little")    # height
ico += (0).to_bytes(1, "little")       # palette
ico += (0).to_bytes(1, "little")       # reserved
ico += (1).to_bytes(2, "little")       # color planes
ico += (32).to_bytes(2, "little")      # bpp
ico += len(png_bytes).to_bytes(4, "little")  # data size
ico += (22).to_bytes(4, "little")      # offset (6 + 16 header)
ico += png_bytes

ico_path = os.path.join(os.path.dirname(__file__), "favicon.ico")
with open(ico_path, "wb") as f:
    f.write(ico)

print("wrote", png32, os.path.getsize(png32), "bytes")
print("wrote", ico_path, os.path.getsize(ico_path), "bytes")
