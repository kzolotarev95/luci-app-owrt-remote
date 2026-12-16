"""Числовое меню TLS (1-4) в интерактивном мастере vps/install.sh.

Закрепляет контракт выбора режима TLS в актуальной реализации мастера:

* хелпер ``prompt`` читает значение с /dev/tty и при пустом вводе (Enter)
  возвращает default; без tty тоже возвращает default и не зацикливается;
* выбор режима — ``case "$(prompt ...)"`` внутри ``configure_wizard``:
  ``1|managed``, ``2|sni-mux``, ``3|external``, ``4|none``, иначе ``die``;
* мастер с ``HUB_CONFIRM=1`` не показывает меню (неинтерактивный путь) и
  сохраняет переданный режим;
* интерактивные сценарии (1/2/3/4, Enter, неверный ввод) проверяются под
  псевдо-tty (WSL ``script``), если он доступен.

Правки: только vps/install.sh (меню TLS) и этот тест. Функции
``tls_mode_from_choice``/``read_tls_mode`` из прежней версии мастера заменены
на ``prompt`` + inline-``case``; тест обновлён под эту реализацию.
"""
import os
import re
from pathlib import Path
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
INSTALL = (ROOT / 'vps/install.sh').read_text(encoding='utf-8')


def posix_shell():
    shell = shutil.which('sh')
    if shell:
        return shell
    if os.name == 'nt':
        candidate = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'Git/usr/bin/sh.exe'
        if candidate.is_file():
            return str(candidate)
    return None


SH = posix_shell()


def extract(source, *names):
    """Определения функций из sh-скрипта, как есть (закрывающая `}` в 1-й колонке)."""
    lines = source.splitlines()
    chunks = []
    for name in names:
        start = None
        for index, line in enumerate(lines):
            if line.startswith(name + '() {'):
                start = index
                break
        if start is None:
            raise AssertionError('функция не найдена: ' + name)
        index = start + 1
        while index < len(lines):
            if lines[index] == '}':
                break
            index += 1
        else:
            raise AssertionError('не закрыта функция: ' + name)
        chunks.append('\n'.join(lines[start:index + 1]) + '\n')
    return '\n'.join(chunks)


def extract_mode_case(source):
    """inline-``case "$(prompt ...)"`` выбора режима TLS (до закрывающего esac)."""
    lines = source.splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.strip().startswith('case "$(prompt'):
            start = index
            break
    if start is None:
        raise AssertionError('case "$(prompt ...)" не найден')
    indent = len(lines[start]) - len(lines[start].lstrip())
    for index in range(start + 1, len(lines)):
        if lines[index].strip() == 'esac' and len(lines[index]) - len(lines[index].lstrip()) == indent:
            return '\n'.join(lines[start:index + 1]) + '\n'
    raise AssertionError('esac для меню выбора режима не найден')


MODE_CASE = extract_mode_case(INSTALL)
PROMPT_FN = extract(INSTALL, 'prompt')


def run(script, timeout=120):
    """Скрипт подаётся в stdin байтами (text=True на Windows ломает CRLF)."""
    result = subprocess.run([SH, '-s'], input=script.encode('utf-8'),
                            capture_output=True, timeout=timeout)
    return subprocess.CompletedProcess(
        result.args, result.returncode,
        result.stdout.decode('utf-8', 'replace'),
        result.stderr.decode('utf-8', 'replace'))


def wsl_script_available():
    if os.name != 'nt' or shutil.which('wsl') is None:
        return False
    try:
        result = subprocess.run(['wsl', '-e', 'sh', '-c', 'command -v script'],
                                capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and 'script' in (result.stdout or '')


def sh_quote(value):
    return "'" + str(value).replace("'", "'\\''") + "'"


class PromptDefaultTests(unittest.TestCase):
    """Без tty/на EOF ``prompt`` возвращает default и не зацикливается."""

    def default_of(self, default):
        result = run(PROMPT_FN + "\n"
                     f"printf 'value=%s\\n' \"$(prompt 'Выберите режим' {sh_quote(default)})\"\n")
        return result

    def test_no_tty_returns_managed_by_default(self):
        result = self.default_of('managed')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('value=managed', result.stdout)

    def test_no_tty_returns_a_numbered_default(self):
        result = self.default_of('2')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('value=2', result.stdout)


class ModeCaseTests(unittest.TestCase):
    """inline-case: ввод -> имя режима, без tty (prompt заменён заглушкой)."""

    def mode_of(self, choice):
        harness = (
            "set -u\n"
            "die() { printf 'ERROR: %s\\n' \"$*\" >&2; exit 2; }\n"
            "prompt() { printf '%s\\n' \"${TEST_CHOICE:-}\"; }\n"
            "default_mode=1\n"
            "OWRT_REMOTE_TLS_MODE=\n"
            f"TEST_CHOICE={sh_quote(choice)}\n"
            + MODE_CASE +
            "printf 'mode=%s\\n' \"$OWRT_REMOTE_TLS_MODE\"\n"
        )
        result = run(harness)
        return result.returncode, result.stdout

    def test_numbers_map_to_mode_names(self):
        for number, mode in (('1', 'managed'), ('2', 'sni-mux'),
                             ('3', 'external'), ('4', 'none')):
            with self.subTest(number=number):
                rc, out = self.mode_of(number)
                self.assertEqual(rc, 0, out)
                self.assertIn('mode=' + mode + '\n', out)

    def test_mode_names_are_accepted_as_is(self):
        for mode in ('managed', 'sni-mux', 'external', 'none'):
            with self.subTest(mode=mode):
                rc, out = self.mode_of(mode)
                self.assertEqual(rc, 0, out)
                self.assertIn('mode=' + mode + '\n', out)

    def test_invalid_input_fails_without_output(self):
        for bad in ('0', '5', '11', 'foo', 'managed-', ' 2'):
            with self.subTest(bad=bad):
                rc, out = self.mode_of(bad)
                self.assertNotEqual(rc, 0, out)
                self.assertNotIn('mode=', out)


class MenuStructureTests(unittest.TestCase):
    def test_menu_and_helpers_are_defined(self):
        self.assertIn('prompt() {', INSTALL)
        self.assertIn('case "$(prompt', INSTALL)
        self.assertIn('1|managed) OWRT_REMOTE_TLS_MODE=managed ;;', INSTALL)
        self.assertIn('2|sni-mux) OWRT_REMOTE_TLS_MODE=sni-mux ;;', INSTALL)
        self.assertIn('3|external) OWRT_REMOTE_TLS_MODE=external ;;', INSTALL)
        self.assertIn('4|none) OWRT_REMOTE_TLS_MODE=none ;;', INSTALL)

    def test_numeric_menu_is_shown(self):
        self.assertIn('Как открыть панель Hub?', INSTALL)
        for line in ('1. Настроить HTTPS на этом VPS',
                     '2. Использовать HTTPS и Reality на порту 443',
                     '3. Использовать уже настроенный обратный прокси',
                     '4. Открыть панель по HTTP'):
            self.assertIn(line, INSTALL)

    def test_old_free_text_prompt_is_gone(self):
        self.assertNotIn('TLS-режим (managed/sni-mux/external/none)', INSTALL)
        self.assertNotIn('read_tls_mode() {', INSTALL)
        self.assertNotIn('tls_mode_from_choice() {', INSTALL)


class NonInteractiveWizardTests(unittest.TestCase):
    """HUB_CONFIRM=1 пропускает мастер (и меню) полностью, сохраняя режим."""

    FUNCTIONS = extract(INSTALL, 'apply_mode_defaults', 'configure_wizard')

    def test_hub_confirm_skips_the_menu(self):
        result = run('set -u\nHUB_CONFIRM=1\n'
                     'info() { printf "%s\\n" "$*"; }\n'
                     'warn() { printf "WARN: %s\\n" "$*" >&2; }\n'
                     'die()  { printf "ERROR: %s\\n" "$*" >&2; exit 1; }\n'
                     'OWRT_REMOTE_TLS_MODE=managed\n' + self.FUNCTIONS + "\n"
                     "configure_wizard\n"
                     "printf 'mode=%s\\n' \"$OWRT_REMOTE_TLS_MODE\"\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Неинтерактивный режим', result.stdout)
        self.assertIn('mode=managed', result.stdout)
        # Меню не печатается и не читается.
        self.assertNotIn('Как открыть панель Hub?', result.stdout)
        self.assertNotIn('Выберите режим', result.stdout)


@unittest.skipUnless(wsl_script_available(), 'WSL script pty required')
class InteractiveMenuTests(unittest.TestCase):
    """Интерактивные сценарии меню под псевдо-tty (WSL script)."""

    HARNESS = ('set -u\n'
               "die() { printf 'ERROR: %s\\n' \"$*\" >&2; exit 2; }\n"
               "default_mode=1\n"
               "OWRT_REMOTE_TLS_MODE=managed\n"
               + PROMPT_FN + MODE_CASE +
               "printf 'mode=%s\\n' \"$OWRT_REMOTE_TLS_MODE\"\n")

    def write_harness(self):
        result = subprocess.run(['wsl', '-e', 'sh', '-c', 'cat > /tmp/owrt-tls-menu-test.sh'],
                                input=self.HARNESS.encode('utf-8'), capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)

    def drive(self, input_bytes):
        result = subprocess.run(
            ['wsl', '-e', 'script', '-qefc', 'sh /tmp/owrt-tls-menu-test.sh', '/dev/null'],
            input=input_bytes, capture_output=True, timeout=60)
        output = result.stdout.decode('utf-8', 'replace')
        return result.returncode, output

    @classmethod
    def setUpClass(cls):
        cls().write_harness()

    def final_mode(self, output):
        # `mode=` печатается на той же строке, что и приглашение prompt (без \n).
        for line in reversed(output.splitlines()):
            match = re.search(r'mode=(\S+)$', line.strip())
            if match:
                return match.group(1)
        return None

    def test_numbers(self):
        for number, mode in (('1', 'managed'), ('2', 'sni-mux'),
                             ('3', 'external'), ('4', 'none')):
            with self.subTest(number=number):
                rc, out = self.drive((number + '\n').encode('utf-8'))
                self.assertEqual(rc, 0, out)
                self.assertEqual(self.final_mode(out), mode, out)

    def test_enter_selects_managed(self):
        rc, out = self.drive(b'\n')
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.final_mode(out), 'managed', out)

    def test_invalid_input_dies(self):
        rc, out = self.drive(b'5\n')
        self.assertNotEqual(rc, 0, out)
        self.assertIn('Выберите режим от 1 до 4', out)


if __name__ == '__main__':
    unittest.main()
