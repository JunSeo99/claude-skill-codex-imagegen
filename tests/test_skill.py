from __future__ import annotations

import binascii
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
import time
import tempfile
import unittest
from unittest import mock
import zipfile
import zlib


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skill"
RUNNER_PATH = SKILL / "scripts" / "run_codex_imagegen.py"
ALPHA_PATH = SKILL / "scripts" / "verify_png_alpha.py"
BUNDLE_PATH = ROOT / "dist" / "codex-imagegen.skill"
TRANSPARENT_FIXTURE = ROOT / "tests" / "fixtures" / "transparent-e2e.png"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RUNNER = load_module("run_codex_imagegen", RUNNER_PATH)
ALPHA = load_module("verify_png_alpha", ALPHA_PATH)
sys.path.insert(0, str(SKILL / "scripts"))
PROJECT = load_module("image_project", SKILL / "scripts" / "image_project.py")


def png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = binascii.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def write_rgba_png(path: Path, width: int, height: int, pixels: list[tuple[int, int, int, int]]) -> None:
    if len(pixels) != width * height:
        raise ValueError("pixel count does not match dimensions")
    scanlines = bytearray()
    for row_index in range(height):
        scanlines.append(0)
        row = pixels[row_index * width : (row_index + 1) * width]
        for pixel in row:
            scanlines.extend(pixel)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    path.write_bytes(
        ALPHA.PNG_SIGNATURE
        + png_chunk(b"IHDR", ihdr)
        + png_chunk(b"IDAT", zlib.compress(bytes(scanlines)))
        + png_chunk(b"IEND", b"")
    )


class FakeCodex:
    """Stand in for `subprocess.Popen` and record exactly how the launcher starts Codex.

    `reply` gets the command line while the launcher's temporary folder still exists.
    """

    pid = 0

    def __init__(self, reply) -> None:
        self.reply = reply
        self.commands: list[list[str]] = []
        self.options: list[dict] = []
        self.prompts: list[str | None] = []

    def __call__(self, command, **options) -> FakeCodex:
        self.args = list(command)
        self.commands.append(self.args)
        self.options.append(options)
        return self

    def __enter__(self) -> FakeCodex:
        return self

    def __exit__(self, *_exc) -> None:
        pass

    def communicate(self, input=None, timeout=None) -> tuple[None, str]:
        self.prompts.append(input)
        self.returncode, stderr = self.reply(self.args)
        return None, stderr

    def poll(self) -> int:
        return self.returncode


class AlphaValidatorTests(unittest.TestCase):
    def test_live_end_to_end_fixture_keeps_real_alpha(self) -> None:
        metrics = ALPHA.inspect_alpha(TRANSPARENT_FIXTURE, require_transparent_corners=True)
        self.assertEqual(metrics["color_type"], "rgba")
        self.assertEqual(metrics["alpha_min"], 0)
        self.assertEqual(metrics["alpha_max"], 255)
        self.assertGreater(metrics["transparent_pixels"], 0)
        self.assertGreater(metrics["partial_pixels"], 0)
        self.assertGreater(metrics["opaque_pixels"], 0)

    def test_accepts_real_alpha_and_transparent_corners(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "transparent.png"
            pixels = [(255, 128, 0, 0)] * 9
            pixels[1] = (255, 128, 0, 128)
            pixels[4] = (255, 128, 0, 255)
            write_rgba_png(path, 3, 3, pixels)

            metrics = ALPHA.inspect_alpha(path, require_transparent_corners=True)

            self.assertEqual(metrics["alpha_min"], 0)
            self.assertEqual(metrics["alpha_max"], 255)
            self.assertEqual(metrics["corner_alpha"], [0, 0, 0, 0])
            self.assertEqual(metrics["partial_pixels"], 1)

    def test_solidify_raises_near_opaque_alpha_only(self) -> None:
        solidify = load_module("solidify_png_alpha", SKILL / "scripts" / "solidify_png_alpha.py")
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "cutout.png"
            write_rgba_png(source, 2, 2, [(1, 2, 3, 0), (1, 2, 3, 120), (1, 2, 3, 251), (1, 2, 3, 255)])
            png, changed = solidify.solidify(source, 240)
            output = Path(temp_dir) / "solid.png"
            output.write_bytes(png)
            metrics = ALPHA.inspect_alpha(output, require_transparent_corners=False)
            self.assertEqual(changed, 1)
            self.assertEqual(
                (metrics["transparent_pixels"], metrics["partial_pixels"], metrics["opaque_pixels"]), (1, 1, 2)
            )

    def test_rejects_opaque_png(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "opaque.png"
            write_rgba_png(path, 2, 2, [(0, 0, 0, 255)] * 4)
            with self.assertRaises(SystemExit):
                ALPHA.inspect_alpha(path, require_transparent_corners=True)


class LauncherBoundaryTests(unittest.TestCase):
    def test_environment_is_allowlisted(self) -> None:
        source = {
            "HOME": "/tmp/home",
            "PATH": "/usr/bin",
            "PROJECT_ACCESS_TOKEN": "must-not-pass",
            "UNRELATED_VALUE": "must-not-pass",
        }
        with mock.patch.dict(os.environ, source, clear=True):
            environment = RUNNER.sanitized_environment()
        self.assertEqual(environment, {"HOME": "/tmp/home", "PATH": "/usr/bin"})

    def test_environment_allowlist_holds_exactly_the_reviewed_names(self) -> None:
        # A name such as CODEX_API_KEY could move the user from the subscription to API billing.
        self.assertEqual(RUNNER.SAFE_ENV_NAMES, {
            "CODEX_HOME", "COLORTERM", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "LOGNAME", "NO_COLOR", "PATH",
            "SSL_CERT_DIR", "SSL_CERT_FILE", "TEMP", "TERM", "TMP", "TMPDIR", "USER",
            # Windows
            "APPDATA", "COMSPEC", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "PATHEXT", "SYSTEMDRIVE",
            "SYSTEMROOT", "USERNAME", "USERPROFILE", "WINDIR",
        })

    def test_environment_keeps_windows_variables_a_child_process_needs(self) -> None:
        needed = {
            "SYSTEMROOT": r"C:\Windows",
            "WINDIR": r"C:\Windows",
            "USERPROFILE": r"C:\Users\someone",
            "APPDATA": r"C:\Users\someone\AppData\Roaming",
            "LOCALAPPDATA": r"C:\Users\someone\AppData\Local",
            "PATHEXT": ".COM;.EXE;.BAT;.CMD",
            "COMSPEC": r"C:\Windows\System32\cmd.exe",
        }
        source = {**needed, "PROJECT_ACCESS_TOKEN": "must-not-pass", "UNRELATED_VALUE": "must-not-pass"}
        with mock.patch.dict(os.environ, source, clear=True):
            environment = RUNNER.sanitized_environment()
        self.assertEqual(environment, needed)

    def test_codex_subprocess_decodes_output_as_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            prompt = Path(temp_dir) / "brief.txt"
            prompt.write_text("$imagegen\nUne tasse \u00e9l\u00e9gante.", encoding="utf-8")
            codex = FakeCodex(lambda command: (1, "boom"))
            with mock.patch.object(sys, "argv", ["runner", "--prompt-file", str(prompt)]), \
                mock.patch.object(RUNNER.shutil, "which", return_value="codex"), \
                mock.patch.object(RUNNER.subprocess, "Popen", codex), \
                mock.patch("sys.stderr", new_callable=io.StringIO):
                with self.assertRaises(SystemExit):
                    RUNNER.main()
            self.assertEqual(codex.options[0]["encoding"], "utf-8")
            self.assertEqual(codex.options[0]["errors"], "replace")
            self.assertEqual(codex.prompts, ["Une tasse \u00e9l\u00e9gante."])

    def test_structured_paths_must_stay_inside_generated_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "generated_images"
            trusted = root / "session" / "asset.png"
            trusted.parent.mkdir(parents=True)
            write_rgba_png(trusted, 2, 2, [(0, 0, 0, 0), (0, 0, 0, 255)] * 2)

            valid = json.dumps({"generated_png_paths": [str(trusted)]})
            self.assertEqual(RUNNER.extract_generated_paths(valid, root.resolve()), [trusted.resolve()])

            escaped = json.dumps({"generated_png_paths": [str(Path(temp_dir) / "outside.png")]})
            self.assertEqual(RUNNER.extract_generated_paths(escaped, root.resolve()), [])
            self.assertEqual(RUNNER.extract_generated_paths(f"prefix {valid}", root.resolve()), [])
            self.assertEqual(
                RUNNER.extract_generated_paths(
                    json.dumps({"generated_png_paths": [str(trusted)], "extra": "data"}),
                    root.resolve(),
                ),
                [],
            )
            duplicate = json.dumps({"generated_png_paths": [str(trusted), str(trusted)]})
            self.assertEqual(RUNNER.extract_generated_paths(duplicate, root.resolve()), [])

    def test_launcher_starts_codex_with_exactly_the_isolated_command(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()
            prompt = root / "brief.txt"
            prompt.write_text("One cup.", encoding="utf-8")
            source = root / "source.png"
            source.write_bytes(TRANSPARENT_FIXTURE.read_bytes())
            files: dict[str, str] = {}

            def reply(command):
                files["instructions"] = (Path(command[command.index("--cd") + 1]) / "relay.txt").read_text(encoding="utf-8")
                files["schema"] = Path(command[command.index("--output-schema") + 1]).read_text(encoding="utf-8")
                return 1, ""

            codex = FakeCodex(reply)
            environment = {name: temp_dir for name in RUNNER.SAFE_ENV_NAMES}
            forbidden = {"OPENAI_" + "API_KEY": "must-not-pass", "PROJECT_ACCESS_TOKEN": "must-not-pass", "PYTHONPATH": "x"}
            argv = ["runner", "--prompt-file", str(prompt), "--image", str(source)]
            with mock.patch.dict(os.environ, {**environment, **forbidden}, clear=True), \
                mock.patch.object(sys, "argv", argv), \
                mock.patch.object(RUNNER.shutil, "which", return_value="codex"), \
                mock.patch.object(RUNNER.subprocess, "Popen", codex), \
                mock.patch("sys.stderr", new_callable=io.StringIO):
                with self.assertRaises(SystemExit):
                    RUNNER.main()

        command, options = codex.commands[0], codex.options[0]
        work = Path(command[command.index("--cd") + 1])
        self.assertEqual(command, [
            "codex", "exec",
            "-m", "gpt-6-luna",
            "-c", 'model_reasoning_effort="none"',
            "--skip-git-repo-check",
            "--ephemeral",
            "--ignore-user-config",
            "--ignore-rules",
            "-c", "model_instructions_file=" + json.dumps(str(work / "relay.txt")),
            "-c", "skills.include_instructions=false",
            "-c", "include_permissions_instructions=false",
            "-c", "include_collaboration_mode_instructions=false",
            "-c", 'web_search="disabled"',
            "--enable", "skip_host_skill_discovery",
            "--disable", "memories",
            "--disable", "goals",
            "--sandbox", "read-only",
            "--disable", "shell_tool",
            "--disable", "unified_exec",
            "--disable", "hooks",
            "--disable", "plugins",
            "--disable", "apps",
            "--disable", "browser_use",
            "--disable", "computer_use",
            "--disable", "multi_agent",
            "--cd", str(work),
            "--output-schema", str(work / "output-schema.json"),
            "--output-last-message", str(work / "last-message.json"),
            "--color", "never",
            "--image", str(work / "image-1.png"),
            "--", "-",
        ])
        self.assertEqual(options["env"], environment)
        self.assertEqual(Path(options["cwd"]), work)
        self.assertNotEqual(work, root)
        self.assertFalse(work.exists(), "the working folder is temporary")
        self.assertFalse(options.get("shell"))
        self.assertEqual(options["stdout"], subprocess.DEVNULL)
        self.assertEqual(codex.prompts, ["One cup."])
        self.assertEqual(files["instructions"], RUNNER.RELAY_INSTRUCTIONS)
        self.assertEqual(json.loads(files["schema"]), RUNNER.OUTPUT_SCHEMA)

    def run_launcher_with_pictures(self, root: Path, pictures: list[Path], reply) -> tuple[FakeCodex, str]:
        """Run the launcher on these pictures and return the fake Codex and stdout."""
        prompt = root / "brief.txt"
        prompt.write_text("Make the cup green.", encoding="utf-8")
        argv = ["runner", "--prompt-file", str(prompt)]
        for picture in pictures:
            argv += ["--image", str(picture)]
        codex = FakeCodex(reply)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(root / "codex-home")}), \
            mock.patch.object(sys, "argv", argv), \
            mock.patch.object(RUNNER.shutil, "which", return_value="codex"), \
            mock.patch.object(RUNNER.subprocess, "Popen", codex), \
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout, \
            mock.patch("sys.stderr", new_callable=io.StringIO):
            with contextlib.suppress(SystemExit):
                RUNNER.main()
        return codex, stdout.getvalue()

    def test_attached_pictures_reach_codex_despite_commas_and_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()
            folder = root / "cup, green"
            folder.mkdir()
            contents = {
                "base.png": TRANSPARENT_FIXTURE.read_bytes(),
                "style, warm.JPG": b"\xff\xd8\xff" + b"jpeg",
                "logo.webp": b"RIFF\0\0\0\0WEBP" + b"webp",
            }
            for name, data in contents.items():
                (folder / name).write_bytes(data)
            seen = []

            def reply(command):
                values = [value for flag, value in zip(command, command[1:]) if flag == "--image"]
                # Codex splits each --image value at commas.
                for path in (Path(part) for value in values for part in value.split(",")):
                    seen.append((path.name, path.read_bytes() if path.is_file() else None))
                return 1, ""

            self.run_launcher_with_pictures(root, [folder / name for name in contents], reply)
            self.assertEqual(seen, list(zip(["image-1.png", "image-2.jpg", "image-3.webp"], contents.values())))

    def test_attached_copy_is_refused_when_the_temporary_folder_is_trusted(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()
            trusted = root / "codex-home" / "generated_images"
            trusted.mkdir(parents=True)
            picture = root / "base.png"
            picture.write_bytes(TRANSPARENT_FIXTURE.read_bytes())

            def reply(command):
                Path(command[command.index("--output-last-message") + 1]).write_text(
                    json.dumps({"generated_png_paths": [command[command.index("--image") + 1]]}), encoding="utf-8")
                return 0, ""

            with mock.patch.object(RUNNER.tempfile, "tempdir", str(trusted)):
                codex, stdout = self.run_launcher_with_pictures(root, [picture], reply)
            self.assertEqual(len(codex.commands), 1)
            self.assertEqual(stdout, "")

    def test_original_of_an_attached_picture_is_refused_as_the_result(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()
            original = root / "codex-home" / "generated_images" / "earlier-session" / "exec-1.png"
            original.parent.mkdir(parents=True)
            original.write_bytes(TRANSPARENT_FIXTURE.read_bytes())
            approved = root / "image-1.png"  # what image_project.py passes on instead of the original
            approved.write_bytes(original.read_bytes())

            def reply(command):  # the relay can know the original path from the brief
                Path(command[command.index("--output-last-message") + 1]).write_text(
                    json.dumps({"generated_png_paths": [str(original)]}), encoding="utf-8")
                return 0, ""

            for attached in (original, approved):
                with self.subTest(attached=attached.name):
                    _, stdout = self.run_launcher_with_pictures(root, [attached], reply)
                    self.assertEqual(stdout, "")

    def test_copy_of_an_attached_picture_in_the_session_folder_is_not_a_result(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()
            picture = root / "base.png"
            picture.write_bytes(TRANSPARENT_FIXTURE.read_bytes())
            session = root / "codex-home" / "generated_images" / "00000000-0000-4000-8000-000000000001"
            session.mkdir(parents=True)
            (session / "exec-1.png").write_bytes(picture.read_bytes())

            def reply(_command):
                return 0, f"session id: {session.name}\n"

            _, stdout = self.run_launcher_with_pictures(root, [picture], reply)
            self.assertEqual(stdout, "")
            # A new picture next to the copy is still delivered, because it is already paid for.
            made = session / "exec-2.png"
            write_rgba_png(made, 2, 2, [(0, 0, 0, 255)] * 4)
            _, stdout = self.run_launcher_with_pictures(root, [picture], reply)
            self.assertEqual(stdout, f"{made}\n")

    def test_more_pictures_than_codex_takes_are_refused_before_the_call(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()
            picture = root / "base.png"
            picture.write_bytes(TRANSPARENT_FIXTURE.read_bytes())
            for count, calls in ((5, 1), (6, 0)):
                codex, _ = self.run_launcher_with_pictures(root, [picture] * count, lambda command: (1, ""))
                self.assertEqual(len(codex.commands), calls)

    def test_attached_picture_is_never_returned_as_the_result(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()
            earlier = root / "codex-home" / "generated_images" / "earlier-session" / "exec-1.png"
            earlier.parent.mkdir(parents=True)
            earlier.write_bytes(TRANSPARENT_FIXTURE.read_bytes())

            def reply(command):
                attached = command[command.index("--image") + 1]
                Path(command[command.index("--output-last-message") + 1]).write_text(
                    json.dumps({"generated_png_paths": [attached]}), encoding="utf-8")
                return 0, "session id: 00000000-0000-4000-8000-000000000001\n"

            _, stdout = self.run_launcher_with_pictures(root, [earlier], reply)
            self.assertEqual(stdout, "")

    def test_temporary_folder_with_a_comma_is_refused(self) -> None:
        with tempfile.TemporaryDirectory(prefix="a,b") as temp_dir:
            root = Path(temp_dir).resolve()
            picture = root / "base.png"
            picture.write_bytes(TRANSPARENT_FIXTURE.read_bytes())
            with mock.patch.object(RUNNER.tempfile, "tempdir", str(root)):
                codex, _ = self.run_launcher_with_pictures(root, [picture], lambda command: (0, ""))
            self.assertEqual(codex.commands, [])

    def test_session_directory_is_used_instead_of_model_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()
            session = root / "01a17317-f8b2-7b32-9303-b424e92e5cf0"
            session.mkdir()
            image = session / "exec-1.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 8)
            (session / "notes.txt").write_text("x")
            (session / "fake.png").write_bytes(b"not a png")
            stderr = "model: gpt-6-luna\nsession id: 01a17317-f8b2-7b32-9303-b424e92e5cf0\n"
            self.assertEqual(RUNNER.session_generated_paths(stderr, root), [image])
            self.assertEqual(RUNNER.session_generated_paths("session id: ../etc\n", root), [])
            self.assertEqual(RUNNER.session_generated_paths("no header\n", root), [])

    def test_imagegen_mention_is_stripped(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            brief = Path(temp_dir) / "brief.txt"
            brief.write_text("$imagegen\nOne cup. Not a $imagegen skill call.\n", encoding="utf-8")
            self.assertEqual(RUNNER.read_prompt(str(brief)), "One cup. Not a imagegen skill call.")

    def test_status_reports_ready_without_model_calls(self) -> None:
        status = load_module("codex_status", SKILL / "scripts" / "codex_status.py")
        warning = "WARNING: a harmless notice\n"
        # Codex writes the login state to stderr, where its warnings go too.
        replies = {
            "--version": ("codex-cli 0.164.0\n", ""),
            "login": ("", "Logged in using ChatGPT\n"),
            "debug": (json.dumps({"models": [{"slug": "gpt-6-luna"}]}), ""),
        }

        def check(prefix: str, login: str) -> tuple[int, str]:
            calls = []

            def fake_run(command, **_options):
                calls.append(command[1])
                stdout, stderr = {**replies, "login": ("", login)}[command[1]]
                return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr=prefix + stderr)

            with mock.patch.object(status.shutil, "which", return_value="codex"), \
                mock.patch.object(status.subprocess, "run", side_effect=fake_run), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
                with self.assertRaises(SystemExit) as exit_info:
                    status.main()
            self.assertNotIn("exec", calls)
            return exit_info.exception.code, stdout.getvalue()

        for prefix in ("", warning):
            with self.subTest(prefix=prefix):
                code, output = check(prefix, "Logged in using ChatGPT\n")
                self.assertEqual(code, 0, output)
                self.assertIn("Ready: yes", output)
                self.assertIn("login: Logged in using ChatGPT", output)
                self.assertIn("gpt-6-luna: available", output)
                self.assertNotIn("harmless", output)
        code, output = check(warning, "Not logged in\n")
        self.assertEqual(code, 1)
        self.assertIn("FAIL login", output)

    def test_relay_requests_native_transparency(self) -> None:
        self.assertIn("transparent_background=true", RUNNER.RELAY_INSTRUCTIONS)

    def test_model_arguments(self) -> None:
        self.assertEqual(RUNNER.model_arguments(None, None), [])
        self.assertEqual(RUNNER.model_arguments("gpt-6-luna", None), ["-m", "gpt-6-luna"])
        self.assertEqual(
            RUNNER.model_arguments("gpt-6-luna", "none"),
            ["-m", "gpt-6-luna", "-c", 'model_reasoning_effort="none"'],
        )

    def test_codex_error_message_reads_only_the_structured_error(self) -> None:
        stderr = "\n".join(
            (
                "model: bogus-model",
                "user",
                "$imagegen secret brief line that must never be echoed",
                "warning: Model metadata for `bogus-model` not found.",
                'ERROR: {"type":"error","status":400,"error":{"type":"invalid_request_error",'
                '"message":"The \'bogus-model\' model is not supported when using Codex with a ChatGPT account."}}',
            )
        )
        message = RUNNER.codex_error_message(stderr)
        self.assertEqual(
            message,
            "The 'bogus-model' model is not supported when using Codex with a ChatGPT account.",
        )
        self.assertNotIn("secret brief", message)
        self.assertTrue(RUNNER.model_was_rejected(stderr))
        self.assertFalse(RUNNER.model_was_rejected("user\n$imagegen brief\nERROR: not json"))
        self.assertEqual(RUNNER.codex_error_message("plain failure text"), "")
        long_message = json.dumps({"error": {"message": "x" * 1000}})
        self.assertEqual(len(RUNNER.codex_error_message(f"ERROR: {long_message}")), RUNNER.MAX_ERROR_MESSAGE_CHARS)

    def test_launcher_retries_once_on_default_model_when_slug_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            codex_home = Path(temp_dir) / "codex-home"
            trusted = codex_home / "generated_images" / "session" / "exec-1.png"
            trusted.parent.mkdir(parents=True)
            write_rgba_png(trusted, 2, 2, [(0, 0, 0, 0), (0, 0, 0, 255)] * 2)
            prompt_file = Path(temp_dir) / "brief.txt"
            prompt_file.write_text("$imagegen\nUse case: test\n", encoding="utf-8")

            def reply(command):
                if "-m" in command:
                    return (
                        1,
                        'ERROR: {"error":{"message":"The \'gpt-old\' model is not supported when using Codex with a ChatGPT account."}}',
                    )
                last_message = Path(command[command.index("--output-last-message") + 1])
                last_message.write_text(json.dumps({"generated_png_paths": [str(trusted)]}), encoding="utf-8")
                return 0, ""

            codex = FakeCodex(reply)
            commands = codex.commands
            argv = [
                "run_codex_imagegen.py",
                "--prompt-file",
                str(prompt_file),
                "--model",
                "gpt-old",
                "--reasoning-effort",
                "none",
                "--allow-default-model-fallback",
            ]
            # Path.home() is evaluated eagerly and needs HOME (POSIX) or USERPROFILE (Windows).
            environment = {"CODEX_HOME": str(codex_home), "PATH": "/usr/bin", "HOME": temp_dir, "USERPROFILE": temp_dir}
            with mock.patch.dict(os.environ, environment, clear=True), \
                mock.patch.object(RUNNER.shutil, "which", return_value="/usr/bin/codex"), \
                mock.patch.object(RUNNER.subprocess, "Popen", codex), \
                mock.patch.object(sys, "argv", argv), \
                mock.patch("sys.stdout") as stdout, \
                mock.patch("sys.stderr") as stderr:
                RUNNER.main()

            self.assertEqual(len(commands), 2)
            self.assertEqual(commands[0][:2], ["/usr/bin/codex", "exec"])
            self.assertEqual(commands[0][2:6], ["-m", "gpt-old", "-c", 'model_reasoning_effort="none"'])
            self.assertNotIn("-m", commands[1])
            self.assertNotIn('model_reasoning_effort="none"', commands[1])
            self.assertIn("skills.include_instructions=false", commands[1])
            for command in commands:
                self.assertEqual(command[-2:], ["--", "-"])
                self.assertIn("--ignore-user-config", command)
            printed = "".join(call.args[0] for call in stdout.write.call_args_list)
            self.assertEqual(printed.strip(), str(trusted.resolve()))
            notices = "".join(call.args[0] for call in stderr.write.call_args_list)
            self.assertIn("retrying with the account default model", notices)
            self.assertNotIn("Use case: test", notices)

    def test_default_is_light_relay_and_no_automatic_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            prompt = Path(temp_dir) / "brief.txt"
            prompt.write_text("$imagegen\nOne image of a cup.")
            codex = FakeCodex(lambda command: (1, 'ERROR: {"error":{"message":"model is not supported"}}'))
            with mock.patch.object(sys, "argv", ["runner", "--prompt-file", str(prompt)]), \
                mock.patch.object(RUNNER.shutil, "which", return_value="codex"), \
                mock.patch.object(RUNNER.subprocess, "Popen", codex), \
                mock.patch("sys.stderr", new_callable=io.StringIO):
                with self.assertRaises(SystemExit):
                    RUNNER.main()
            self.assertEqual(len(codex.commands), 1)
            command = codex.commands[0]
            self.assertEqual(command[command.index("-m") + 1], "gpt-6-luna")
            self.assertIn('model_reasoning_effort="none"', command)
            self.assertIn("skills.include_instructions=false", command)
            self.assertEqual(codex.prompts, ["One image of a cup."])
            self.assertIn("include_permissions_instructions=false", command)

    def test_rejects_disguised_png_and_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            fake = root / "fake.png"
            fake.write_text("not an image")
            payload = json.dumps({"generated_png_paths": [str(fake)]})
            self.assertEqual(RUNNER.extract_generated_paths(payload, root), [])
            link = root / "link.png"
            try:
                link.symlink_to(TRANSPARENT_FIXTURE)
            except OSError as error:  # Windows without Developer Mode or elevation
                self.skipTest(f"cannot create symlinks here: {error}")
            self.assertEqual(RUNNER.extract_generated_paths(json.dumps({"generated_png_paths": [str(link)]}), root), [])


class ProjectTests(unittest.TestCase):
    def make_plan(self, root: Path) -> Path:
        (root / "a.txt").write_text("$imagegen\nOne cup, no text.")
        (root / "b.txt").write_text("$imagegen\nOne paper cup, no text.")
        path = root / "plan.json"
        path.write_text(json.dumps({"title": "<script>private</script>", "jobs": [
            {"id": "a", "label": '<img onerror="alert(1)">', "prompt_file": "a.txt"},
            {"id": "b", "prompt_file": "b.txt"}]}))
        return path

    def test_preflight_rejects_bad_second_job_before_any_generation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            path = self.make_plan(root)
            (root / "b.txt").unlink()
            with mock.patch.object(sys, "argv", ["project", "--plan", str(path), "--out-dir", str(root / "out")]), \
                mock.patch.object(PROJECT.subprocess, "run") as run, mock.patch("sys.stderr", new_callable=io.StringIO):
                with self.assertRaises(SystemExit):
                    PROJECT.main()
            run.assert_not_called()

    def test_resume_skips_completed_and_gallery_escapes_labels(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            path = self.make_plan(root)
            out = root / "out"
            source = root / "source.png"
            shutil_copy = TRANSPARENT_FIXTURE.read_bytes()
            source.write_bytes(shutil_copy)
            argv = ["project", "--plan", str(path), "--out-dir", str(out), "--workers", "1"]
            good = subprocess.CompletedProcess([], 0, stdout=str(source) + "\n")
            bad = subprocess.CompletedProcess([], 1, stdout="")
            with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(PROJECT.subprocess, "run", side_effect=[good, bad]), \
                mock.patch("sys.stderr", new_callable=io.StringIO):
                with self.assertRaises(SystemExit):
                    PROJECT.main()
            state = json.loads((out / "manifest.json").read_text())
            self.assertEqual(list(state["completed"]), ["a"])
            first = (out / "a.png").read_bytes()
            with mock.patch.object(sys, "argv", argv + ["--resume"]), \
                mock.patch.object(PROJECT.subprocess, "run", return_value=good) as run, \
                mock.patch("sys.stderr", new_callable=io.StringIO), mock.patch("sys.stdout", new_callable=io.StringIO):
                PROJECT.main()
            self.assertEqual(run.call_count, 1)
            self.assertIn(str((root / "b.txt").resolve()), run.call_args.args[0])
            self.assertEqual((out / "a.png").read_bytes(), first)
            page = (out / "index.html").read_text()
            self.assertNotIn("<script>", page)
            self.assertIn("&lt;img", page)
            self.assertEqual(len(json.loads((out / "manifest.json").read_text())["completed"]), 2)

    def test_worker_lock_is_exclusive_until_released(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / ".worker.lock"
            with path.open("a") as first, path.open("a") as second:
                PROJECT.lock_file(first)
                with self.assertRaises(BlockingIOError):
                    PROJECT.lock_file(second)
                PROJECT.unlock_file(first)
                PROJECT.lock_file(second)
                PROJECT.unlock_file(second)

    def test_lock_falls_back_to_msvcrt_when_fcntl_is_missing(self) -> None:
        fake_msvcrt = mock.MagicMock(LK_NBLCK=2, LK_UNLCK=0)
        handle = mock.MagicMock()
        handle.fileno.return_value = 7
        with mock.patch.object(PROJECT, "fcntl", None), mock.patch.object(PROJECT, "msvcrt", fake_msvcrt, create=True):
            PROJECT.lock_file(handle)
            fake_msvcrt.locking.assert_called_with(7, 2, 1)
            PROJECT.unlock_file(handle)
            fake_msvcrt.locking.assert_called_with(7, 0, 1)
            fake_msvcrt.locking.side_effect = PermissionError("locked")
            with self.assertRaises(BlockingIOError):
                PROJECT.lock_file(handle)

    def test_module_imports_without_fcntl(self) -> None:
        fake_msvcrt = mock.MagicMock()
        with mock.patch.dict(sys.modules, {"fcntl": None, "msvcrt": fake_msvcrt}):
            module = load_module("image_project_without_fcntl", SKILL / "scripts" / "image_project.py")
        self.assertIsNone(module.fcntl)
        self.assertIs(module.msvcrt, fake_msvcrt)

    def test_plan_hash_changes_with_reference_or_brief(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            path = self.make_plan(root)
            first = PROJECT.read_plan(path)[1]
            (root / "a.txt").write_text("$imagegen\nChanged cup.")
            self.assertNotEqual(first, PROJECT.read_plan(path)[1])

    def test_workers_overlap_and_stop_queued_jobs_after_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir)
            plan = {"jobs": [{"id": name} for name in ("a", "b", "c")]}
            state = {"completed": {}}
            barrier = threading.Barrier(2)
            started = []
            def generate(job, out, relay_args=()):
                started.append(job["id"])
                barrier.wait(timeout=3)
                if job["id"] == "a":
                    raise RuntimeError("quota exhausted")
                time.sleep(0.1)
                return {"path": "b.png"}
            with mock.patch.object(PROJECT, "generate_one", side_effect=generate):
                PROJECT.run_jobs(plan, state, target, 2)
            self.assertCountEqual(started, ["a", "b"])
            self.assertEqual(state["status"], "failed")
            self.assertIn("b", state["completed"])
            self.assertIn("a", state["errors"])

    def test_background_detaches_and_status_does_not_generate(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            path = self.make_plan(root)
            out = root / "out"
            with mock.patch.object(sys, "argv", ["project", "--plan", str(path), "--out-dir", str(out), "--background"]), \
                mock.patch.object(PROJECT.subprocess, "Popen") as popen, \
                mock.patch.object(PROJECT, "run_jobs") as run, mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
                popen.return_value.pid = 123
                PROJECT.main()
            run.assert_not_called()
            self.assertEqual(json.loads(stdout.getvalue())["status"], "started")
            self.assertTrue(popen.call_args.kwargs["start_new_session"])
            self.assertTrue(popen.call_args.kwargs["close_fds"])
            self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
            self.assertNotIn("--background", popen.call_args.args[0])
            self.assertEqual(PROJECT.read_plan(out / ".request-plan.json")[1], PROJECT.read_plan(path)[1])
            with mock.patch.object(sys, "argv", ["project", "--out-dir", str(out), "--status"]), \
                mock.patch.object(PROJECT.subprocess, "run") as run, mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
                PROJECT.main()
            run.assert_not_called()
            self.assertEqual(json.loads(stdout.getvalue())["status"], "queued")

    def test_relay_options_reach_background_worker_and_launcher(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            path = self.make_plan(root)
            out = root / "out"
            relay = ["--model", "gpt-6-astra", "--reasoning-effort", "low", "--timeout", "600",
                     "--allow-default-model-fallback"]
            with mock.patch.object(sys, "argv", ["project", "--plan", str(path), "--out-dir", str(out),
                                                 "--background", *relay]), \
                mock.patch.object(PROJECT.subprocess, "Popen") as popen, mock.patch("sys.stdout", new_callable=io.StringIO):
                popen.return_value.pid = 123
                PROJECT.main()
            child = popen.call_args.args[0]
            self.assertEqual(child[-len(relay):], relay)
            source = root / "source.png"
            source.write_bytes(TRANSPARENT_FIXTURE.read_bytes())
            job = {"id": "a", "prompt_file": str(root / "a.txt"), "images": []}
            done = subprocess.CompletedProcess([], 0, stdout=str(source) + "\n")
            with mock.patch.object(PROJECT.subprocess, "run", return_value=done) as run:
                PROJECT.generate_one(job, root, relay)
            launcher = run.call_args.args[0]
            self.assertIn("run_codex_imagegen.py", launcher[1])
            for flag in relay:
                self.assertIn(flag, launcher)
        with mock.patch.object(sys, "argv", ["project", "--plan", "p.json", "--out-dir", "o", "--model", 'x"y']), \
            mock.patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
            PROJECT.main()

    @unittest.skipIf(os.name == "nt", "the fake codex is a shebang script, which Windows cannot execute")
    def test_detached_workers_complete_in_parallel_with_fake_codex(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            plan = self.make_plan(root)
            binary_dir = root / "bin"
            binary_dir.mkdir()
            home = root / "codex-home"
            home.mkdir()
            fake = binary_dir / "codex"
            fake.write_text(f'''#!{sys.executable}
import json, os, pathlib, shutil, sys, time
started = time.time()
home = pathlib.Path(os.environ["CODEX_HOME"])
(home / ("started-" + str(os.getpid()))).touch()
# Finish only after the test releases the gate and both workers have started:
# a serial run would wait here for a second worker that never starts and fail.
limit = time.monotonic() + 60
while not ((home / "release").exists() and len(list(home.glob("started-*"))) >= 2):
    if time.monotonic() > limit:
        sys.exit("gate timeout")
    time.sleep(0.05)
folder = home / "generated_images" / str(os.getpid())
folder.mkdir(parents=True)
image = folder / "image.png"
shutil.copyfile({str(TRANSPARENT_FIXTURE)!r}, image)
pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1]).write_text(json.dumps({{"generated_png_paths": [str(image)]}}))
(home / (str(os.getpid()) + ".json")).write_text(json.dumps({{"started": started, "ended": time.time()}}))
''')
            fake.chmod(0o755)
            out = root / "out"
            env = {**os.environ, "PATH": str(binary_dir) + os.pathsep + os.environ.get("PATH", ""), "CODEX_HOME": str(home)}
            launch = subprocess.run([sys.executable, str(SKILL / "scripts/image_project.py"), "--plan", str(plan),
                "--out-dir", str(out), "--background", "--workers", "2"], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(launch.returncode, 0, launch.stderr)
            self.assertEqual(json.loads(launch.stdout)["status"], "started")
            # The launcher returned while no job can have finished (the gate is still closed): it detached.
            self.assertEqual(list(home.glob("*.json")), [])
            (home / "release").touch()
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                state = json.loads((out / "manifest.json").read_text())
                if state["status"] in {"complete", "failed"}:
                    break
                time.sleep(0.1)
            self.assertEqual(state["status"], "complete", (out / "worker.log").read_text())
            self.assertEqual(len(state["completed"]), 2)
            timings = [json.loads(p.read_text()) for p in home.glob("*.json")]
            self.assertEqual(len(timings), 2)
            self.assertLess(max(t["started"] for t in timings), min(t["ended"] for t in timings))

    def test_single_prompt_shortcut_validates_without_generation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            prompt = root / "brief.txt"
            prompt.write_text("$imagegen\nA cup.")
            with mock.patch.object(sys, "argv", ["project", "--prompt-file", str(prompt), "--out-dir", str(root / "out"), "--dry-run"]), \
                mock.patch.object(PROJECT.subprocess, "run") as run, mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
                PROJECT.main()
            self.assertEqual(json.loads(stdout.getvalue())["generation_calls"], 1)
            self.assertFalse((root / "out").exists())
            run.assert_not_called()

    def test_rejects_duplicate_ids_path_escape_and_unsupported_controls(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            path = self.make_plan(root)
            original = json.loads(path.read_text())
            for extra in [{"id": "../escape"}, {"id": "a"}, {"image_model": "sunburst"}]:
                plan = json.loads(json.dumps(original))
                plan["jobs"][1].update(extra)
                path.write_text(json.dumps(plan))
                with self.assertRaises(ValueError):
                    PROJECT.read_plan(path)


class RepositoryTests(unittest.TestCase):
    def test_skill_frontmatter_and_size(self) -> None:
        skill_text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(skill_text.startswith("---\n"))
        frontmatter = skill_text.split("---", 2)[1]
        keys = {line.split(":", 1)[0] for line in frontmatter.splitlines() if ":" in line}
        self.assertEqual(keys, {"name", "description"})
        self.assertIn("name: codex-imagegen", frontmatter)
        self.assertLess(len(skill_text.split()), 950)

    def test_forbidden_security_and_obsolete_transparency_claims_are_absent(self) -> None:
        forbidden_skill = (
            "dangerously-" + "bypass-approvals-and-sandbox",
            "OPENAI_" + "API_KEY",
            "gpt-image-" + "1.5",
            "remove_" + "chroma_key",
            "shell" + "=True",
            "os." + "system(",
        )
        for path in SKILL.rglob("*"):
            if (
                not path.is_file()
                or "__pycache__" in path.parts
                or path.suffix.lower() in {".pyc", ".png", ".jpg", ".jpeg", ".webp"}
            ):
                continue
            text = path.read_text(encoding="utf-8")
            for phrase in forbidden_skill:
                self.assertNotIn(phrase, text, f"{phrase!r} found in {path}")

        repository_text = "\n".join(
            path.read_text(encoding="utf-8")
            for path in ROOT.rglob("*.md")
            if ".git" not in path.parts
        ).lower()
        for phrase in (
            "does not support native " + "transparent",
            "no transparent png on " + "gpt-image-2",
            "gpt-image-2 has no native " + "transparent background",
        ):
            self.assertNotIn(phrase, repository_text)

    def test_bundle_leaves_out_hidden_files(self) -> None:
        package = load_module("package_skill", ROOT / "scripts" / "package_skill.py")
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir)
            (source / "references" / ".cache").mkdir(parents=True)
            for name in ("SKILL.md", ".DS_Store", "references/editing.md", "references/.DS_Store", "references/.cache/x.md"):
                (source / name).write_text("x")
            with mock.patch.object(package, "SOURCE", source):
                names = [path.relative_to(source).as_posix() for path in package.source_files()]
        self.assertEqual(names, ["SKILL.md", "references/editing.md"])

    def test_bundle_matches_distributed_skill(self) -> None:
        expected = {
            path.relative_to(SKILL).as_posix(): path.read_bytes()
            for path in SKILL.rglob("*")
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
            and not any(part.startswith(".") for part in path.relative_to(SKILL).parts)
        }
        with zipfile.ZipFile(BUNDLE_PATH) as bundle:
            actual = {
                name.removeprefix("codex-imagegen/"): bundle.read(name)
                for name in bundle.namelist()
                if not name.endswith("/")
            }
        self.assertEqual(actual, expected)

    def test_entrypoint_references_are_self_contained(self) -> None:
        skill_md = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        import re
        for target in re.findall(r"\]\((references/[^)]+)\)", skill_md):
            self.assertTrue((SKILL / target).is_file(), target)

    def test_readme_uses_skills_cli_and_cites_transparency(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("npx skills add", readme)
        self.assertIn("--skill codex-imagegen", readme)
        self.assertIn("developers.openai.com/api/docs/guides/image-generation", readme)

    def test_scripts_compile(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "py_compile", *map(str, (SKILL / "scripts").glob("*.py"))],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
