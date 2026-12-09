"""Структурная проверка Xcode-проекта OWRTHub без Xcode.

Проверяет:
- сбалансированность скобок/кавычек project.pbxproj;
- наличие всех файлов из группы OWRTHub и ресурсов на диске;
- соответствие BlueprintIdentifier в shared scheme UUID таргета;
- валидность Info.plist и JSON-манифестов ассетов;
- размер и формат AppIcon.png.

Использование: python ios/scripts/validate_project.py
"""
import json
import plistlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # repo root
IOS = ROOT / "ios"
PROJ = IOS / "OWRTHub.xcodeproj" / "project.pbxproj"
SCHEME = IOS / "OWRTHub.xcodeproj" / "xcshareddata" / "xcschemes" / "OWRTHub.xcscheme"
SRC = IOS / "OWRTHub"
ASSETS = SRC / "Assets.xcassets"

failures = []


def check(name, cond, detail=""):
    status = "OK" if cond else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


# 1. pbxproj text sanity
pbx = PROJ.read_text(encoding="utf-8")
check("pbxproj: начинается с заголовка", pbx.startswith("// !$*UTF8*$!"))
check("pbxproj: фигурные скобки сбалансированы", pbx.count("{") == pbx.count("}"),
      f"{{={pbx.count('{')} }}={pbx.count('}')}")
check("pbxproj: круглые скобки сбалансированы", pbx.count("(") == pbx.count(")"),
      f"(={pbx.count('(')} )={pbx.count(')')}")
check("pbxproj: есть rootObject", "rootObject = " in pbx)
check("pbxproj: есть ProductType application", "com.apple.product-type.application" in pbx)

# 2. Файлы, объявленные в группе OWRTHub, существуют
declared = re.findall(r"path = ([A-Za-z0-9_.]+); sourceTree = \"<group>\";", pbx)
declared = [d for d in declared if d != "OWRTHub.app"]
for name in sorted(set(declared)):
    p = SRC / name
    check(f"файл существует: OWRTHub/{name}", p.exists(), str(p))

# 3. Схема ссылается на корректный target UUID
scheme_text = SCHEME.read_text(encoding="utf-8")
target_uuid = "A00000000000000000000005"
check("scheme: BlueprintIdentifier = таргет OWRTHub",
      scheme_text.count(f'BlueprintIdentifier = "{target_uuid}"') >= 3,
      f"найдено {scheme_text.count(f'BlueprintIdentifier = \"{target_uuid}\"')}")
check("scheme: BuildableName = OWRTHub.app", "BuildableName = \"OWRTHub.app\"" in scheme_text)

# 4. Info.plist
info = SRC / "Info.plist"
if info.exists():
    with info.open("rb") as f:
        pl = plistlib.load(f)
    check("Info.plist: CFBundleIdentifier использует переменную",
          pl.get("CFBundleIdentifier") == "$(PRODUCT_BUNDLE_IDENTIFIER)")
    check("Info.plist: CFBundleDisplayName = OWRTHub Hub", pl.get("CFBundleDisplayName") == "OWRT Hub")
    check("Info.plist: нет UIApplicationSceneManifest", "UIApplicationSceneManifest" not in pl)
else:
    check("Info.plist существует", False)

# 5. Ассеты
for rel, expect in [
    ("Contents.json", None),
    ("AppIcon.appiconset/Contents.json", None),
    ("AccentColor.colorset/Contents.json", None),
]:
    p = ASSETS / rel
    if not p.exists():
        check(f"ассет существует: {rel}", False)
        continue
    try:
        json.loads(p.read_text(encoding="utf-8"))
        check(f"ассет валидный JSON: {rel}", True)
    except json.JSONDecodeError as e:
        check(f"ассет валидный JSON: {rel}", False, str(e))

# 6. Иконка
icon = ASSETS / "AppIcon.appiconset" / "AppIcon.png"
if icon.exists():
    data = icon.read_bytes()
    is_png = data[:8] == b"\x89PNG\r\n\x1a\n"
    check("AppIcon.png: сигнатура PNG", is_png)
    # ширина/высота из IHDR (big-endian, 16..24 байт)
    w = int.from_bytes(data[16:20], "big")
    h = int.from_bytes(data[20:24], "big")
    check("AppIcon.png: 1024x1024", w == 1024 and h == 1024, f"{w}x{h}")
else:
    check("AppIcon.png существует", False)

print()
if failures:
    print(f"Провалено проверок: {len(failures)}: {', '.join(failures)}")
    sys.exit(1)
print("Все проверки прошли.")
