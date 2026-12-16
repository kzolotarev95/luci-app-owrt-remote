#!/usr/bin/env bash
#
# OWRT Hub iOS — воспроизводимая сборка arm64 Release и упаковка IPA для TrollStore.
#
# Согласовано с агентом «ios»:
#   Схема (scheme)      : OWRTHub
#   Bundle ID           : ru.owrthub.app
#   Имя продукта        : OWRTHub  (Payload/OWRTHub.app)
#   Deployment target   : 16.0
#   Архитектура         : arm64 (TARGETED_DEVICE_FAMILY=1,2; ONLY_ACTIVE_ARCH=NO)
#   Подпись             : отключена (CODE_SIGNING_ALLOWED=NO) — TrollStore фейк-подписывает
#                         через ldid при установке. Аккаунт Apple / сертификат не нужны.
#   Каталог артефактов  : artifacts/ios/  (OWRTHub.ipa, OWRTHub.ipa.sha256, build.log)
#
# Запуск (только на macOS с Xcode):
#   bash ios/build.sh
#
set -euo pipefail

# ---------------------------------------------------------------------------
# Конфигурация (при необходимости правится здесь)
# ---------------------------------------------------------------------------
SCHEME="OWRTHub"
BUNDLE_ID="ru.owrthub.app"
PRODUCT_NAME="OWRTHub"
PROJECT_NAME="OWRTHub"
CONFIGURATION="Release"
DESTINATION="generic/platform=iOS"

# ---------------------------------------------------------------------------
# Пути
# ---------------------------------------------------------------------------
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
ARTIFACTS_DIR="${REPO_ROOT}/artifacts/ios"
BUILD_DIR="${SCRIPT_DIR}/build"
ARCHIVE_PATH="${BUILD_DIR}/${PROJECT_NAME}.xcarchive"
DERIVED_DATA="${BUILD_DIR}/DerivedData"
LOG="${ARTIFACTS_DIR}/build.log"

# ---------------------------------------------------------------------------
# Проверка окружения
# ---------------------------------------------------------------------------
if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "ОШИБКА: сборка iOS требует macOS. Текущая ОС: $(uname -s)." >&2
  echo "Выполните этот скрипт на Mac с установленным Xcode." >&2
  exit 1
fi

if ! command -v xcodebuild >/dev/null 2>&1; then
  echo "ОШИБКА: xcodebuild не найден. Установите Xcode и запустите: sudo xcode-select -s /Applications/Xcode.app" >&2
  exit 1
fi

XCODE_VERSION="$(xcodebuild -version | tr '\n' ' ')"
echo "== Xcode: ${XCODE_VERSION}"

# ---------------------------------------------------------------------------
# Обнаружение проекта Xcode
# ---------------------------------------------------------------------------
if [[ -d "${SCRIPT_DIR}/${PROJECT_NAME}.xcworkspace" ]]; then
  PROJECT="${SCRIPT_DIR}/${PROJECT_NAME}.xcworkspace"
elif [[ -d "${SCRIPT_DIR}/${PROJECT_NAME}.xcodeproj" ]]; then
  PROJECT="${SCRIPT_DIR}/${PROJECT_NAME}.xcodeproj"
else
  echo "ОШИБКА: не найден ${PROJECT_NAME}.xcodeproj или ${PROJECT_NAME}.xcworkspace в ${SCRIPT_DIR}" >&2
  exit 1
fi

echo "== Проект: ${PROJECT}"
echo "== Схема: ${SCHEME} | Bundle ID: ${BUNDLE_ID} | Конфигурация: ${CONFIGURATION} | Destination: ${DESTINATION}"

mkdir -p "${ARTIFACTS_DIR}" "${BUILD_DIR}"
: > "${LOG}"

# ---------------------------------------------------------------------------
# Исходный SHA (для воспроизводимости фиксируется в build.log)
# ---------------------------------------------------------------------------
if git -C "${REPO_ROOT}" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  SRC_HEAD="$(git -C "${REPO_ROOT}" rev-parse HEAD 2>/dev/null || echo unknown)"
  SRC_ORIGIN_MAIN="$(git -C "${REPO_ROOT}" rev-parse origin/main 2>/dev/null || echo unknown)"
else
  SRC_HEAD="unknown (не git-репозиторий)"
  SRC_ORIGIN_MAIN="unknown (не git-репозиторий)"
fi
echo "== Исходный SHA: HEAD=${SRC_HEAD} origin/main=${SRC_ORIGIN_MAIN}" | tee -a "${LOG}"

# ---------------------------------------------------------------------------
# 1. Archive (arm64 Release, без подписи — TrollStore)
# ---------------------------------------------------------------------------
echo "== Шаг 1/4: xcodebuild archive ..."
xcodebuild \
  -project "${PROJECT}" \
  -scheme "${SCHEME}" \
  -configuration "${CONFIGURATION}" \
  -destination "${DESTINATION}" \
  -archivePath "${ARCHIVE_PATH}" \
  -derivedDataPath "${DERIVED_DATA}" \
  CODE_SIGNING_ALLOWED=NO \
  CODE_SIGNING_REQUIRED=NO \
  archive 2>&1 | tee -a "${LOG}"

APP="${ARCHIVE_PATH}/Products/Applications/${PRODUCT_NAME}.app"
if [[ ! -d "${APP}" ]]; then
  echo "ОШИБКА: ${APP} не найден после archive." >&2
  exit 1
fi

# ---------------------------------------------------------------------------
# 2. Проверка фактических параметров до упаковки
# ---------------------------------------------------------------------------
echo "== Шаг 2/4: проверка Info.plist и архитектуры"
ACTUAL_BUNDLE_ID="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "${APP}/Info.plist" 2>/dev/null || echo "<нет>")"
ACTUAL_MIN_OS="$(/usr/libexec/PlistBuddy -c 'Print :MinimumOSVersion' "${APP}/Info.plist" 2>/dev/null || echo "<нет>")"
ARCHS="$(lipo -info "${APP}/${PRODUCT_NAME}" 2>/dev/null || echo "<lipo недоступен>")"
echo "== CFBundleIdentifier = ${ACTUAL_BUNDLE_ID}" | tee -a "${LOG}"
echo "== MinimumOSVersion    = ${ACTUAL_MIN_OS}" | tee -a "${LOG}"
echo "== Архитектуры         = ${ARCHS}" | tee -a "${LOG}"

if [[ "${ACTUAL_BUNDLE_ID}" != "${BUNDLE_ID}" ]]; then
  echo "ПРЕДУПРЕЖДЕНИЕ: фактический Bundle ID (${ACTUAL_BUNDLE_ID}) отличается от ожидаемого (${BUNDLE_ID})." | tee -a "${LOG}"
fi

# ---------------------------------------------------------------------------
# 3. Упаковка Payload/OWRTHub.app -> OWRTHub.ipa (unsigned)
# ---------------------------------------------------------------------------
echo "== Шаг 3/4: упаковка IPA"
STAGE="${BUILD_DIR}/ipa-stage"
rm -rf "${STAGE}"
mkdir -p "${STAGE}/Payload"
cp -R "${APP}" "${STAGE}/Payload/${PRODUCT_NAME}.app"
IPA="${ARTIFACTS_DIR}/${PRODUCT_NAME}.ipa"
rm -f "${IPA}"
(cd "${STAGE}" && zip -qr -y "${IPA}" Payload)

echo "== Содержимое IPA (первые строки Payload):" | tee -a "${LOG}"
unzip -l "${IPA}" | grep -E 'Payload/[^/]*\.app/' | head -n 6 | tee -a "${LOG}"
unzip -l "${IPA}" | grep -E "Payload/${PRODUCT_NAME}\.app/Info\.plist" | tee -a "${LOG}"

# ---------------------------------------------------------------------------
# 4. Размер и SHA256
# ---------------------------------------------------------------------------
echo "== Шаг 4/4: контрольные суммы"
SIZE="$(stat -f '%z' "${IPA}")"
SHA256="$(shasum -a 256 "${IPA}" | awk '{print $1}')"
printf '%s  %s\n' "${SHA256}" "$(basename "${IPA}")" > "${IPA}.sha256"

echo "== IPA    : ${IPA}" | tee -a "${LOG}"
echo "== Размер : ${SIZE} байт ($(awk -v s="${SIZE}" 'BEGIN{printf "%.2f MiB", s/1048576}'))" | tee -a "${LOG}"
echo "== SHA256 : ${SHA256}" | tee -a "${LOG}"

echo ""
echo "ГОТОВО. Перенесите ${IPA} на iPhone и импортируйте через TrollStore (см. BUILD-OWNER-INSTRUCTIONS.md)."
