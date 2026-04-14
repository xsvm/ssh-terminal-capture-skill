import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import textwrap
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

import paramiko

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # pragma: no cover - optional dependency
    Image = None
    ImageDraw = None
    ImageFont = None


DEFAULT_FONT_SIZE = 18
DEFAULT_PADDING = 24
DEFAULT_MAX_OUTPUT_LINES = 80
CHAR_WIDTH_FACTOR = 0.62
LINE_HEIGHT_FACTOR = 1.45
WRAP_TARGET_WIDTH = 620
RIGHT_SAFE_PADDING = 240

PROMPT_USER_COLOR = "#16c172"
PROMPT_PATH_COLOR = "#2f7df6"
PROMPT_COMMAND_COLOR = "#f8f8f2"
STDOUT_COLOR = "#f8f8f2"
STDERR_COLOR = "#ff6b6b"
EXIT_COLOR = "#f6c177"
BACKGROUND_COLOR = "#2b0f28"


@dataclass
class Segment:
    text: str
    color: str


@dataclass
class RenderLine:
    segments: list[Segment]


def char_display_width(char: str) -> int:
    if not char:
        return 0
    if unicodedata.combining(char):
        return 0
    if unicodedata.east_asian_width(char) in {"W", "F"}:
        return 2
    return 1


def text_display_width(text: str) -> int:
    return sum(char_display_width(char) for char in text)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Execute SSH commands from a JSON plan and render a terminal-style image."
    )
    parser.add_argument("--plan", required=True, help="Path to the plan JSON file.")
    parser.add_argument(
        "--config",
        help="Path to the SSH config JSON file. Defaults to ../config.json next to the skill.",
    )
    return parser.parse_args()


def load_json(path: Path, label: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SystemExit(f"{label} file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise SystemExit(f"invalid JSON in {label} file: {exc}") from exc

    if not isinstance(payload, dict):
        raise SystemExit(f"{label} file must contain a JSON object")
    return payload


def load_plan(plan_path: Path) -> dict[str, Any]:
    return load_json(plan_path, "plan")


def load_config(config_path: Path) -> dict[str, Any]:
    return load_json(config_path, "config")


def resolve_output_path(base_dir: Path, raw_path: str, fallback_name: str) -> Path:
    target = Path(raw_path) if raw_path else Path(fallback_name)
    if not target.is_absolute():
        target = base_dir / target
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def merge_nested(base: dict[str, Any], override: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    merged = dict(base)
    merged.update(override)
    for key in keys:
        base_value = base.get(key)
        override_value = override.get(key)
        if isinstance(base_value, dict) and isinstance(override_value, dict):
            nested = dict(base_value)
            nested.update(override_value)
            merged[key] = nested
    return merged


def get_auth(connection: dict[str, Any]) -> tuple[str | None, str | None]:
    password = connection.get("password")
    password_env = connection.get("password_env")
    key_file = connection.get("key_file")

    if password_env and not password:
        password = os.environ.get(password_env)

    chosen = [bool(password), bool(key_file)]
    if sum(chosen) != 1:
        raise SystemExit("connection must provide exactly one of password/password_env or key_file")

    return password, key_file


def create_client(connection: dict[str, Any]) -> paramiko.SSHClient:
    password, key_file = get_auth(connection)
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    connect_kwargs: dict[str, Any] = {
        "hostname": connection["host"],
        "port": int(connection.get("port", 22)),
        "username": connection["user"],
        "timeout": int(connection.get("timeout", 10)),
    }
    if key_file:
        connect_kwargs["key_filename"] = key_file
    else:
        connect_kwargs["password"] = password
        connect_kwargs["look_for_keys"] = False
        connect_kwargs["allow_agent"] = False

    client.connect(**connect_kwargs)
    return client


def build_remote_command(cwd: str | None, raw_command: str) -> str:
    steps: list[str] = []
    if cwd:
        steps.append(f"cd {shlex.quote(cwd)}")
    steps.append(raw_command)
    return " && ".join(steps)


def iso_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def wrap_text(text: str, width_chars: int) -> list[str]:
    if not text:
        return [""]

    wrapped: list[str] = []
    for original_line in text.splitlines():
        if not original_line:
            wrapped.append("")
            continue
        wrapped.extend(
            textwrap.wrap(
                original_line,
                width=width_chars,
                replace_whitespace=False,
                drop_whitespace=False,
                break_long_words=True,
                break_on_hyphens=False,
            )
        )
    return wrapped or [""]


def wrap_segments(segments: list[Segment], width_chars: int) -> list[RenderLine]:
    if not segments:
        return [RenderLine([Segment("", STDOUT_COLOR)])]

    wrapped_lines: list[RenderLine] = []
    current_segments: list[Segment] = []
    current_width = 0

    for segment in segments:
        parts = segment.text.split("\n")
        for index, part in enumerate(parts):
            remaining_text = part
            while remaining_text:
                available = max(1, width_chars - current_width)
                remaining_width = text_display_width(remaining_text)
                if remaining_width <= available:
                    current_segments.append(Segment(remaining_text, segment.color))
                    current_width += remaining_width
                    remaining_text = ""
                    continue

                chunk = ""
                chunk_width = 0
                for char in remaining_text:
                    char_width = char_display_width(char)
                    if chunk and chunk_width + char_width > available:
                        break
                    if not chunk and char_width > available:
                        chunk = char
                        chunk_width = char_width
                        break
                    chunk += char
                    chunk_width += char_width

                current_segments.append(Segment(chunk, segment.color))
                wrapped_lines.append(RenderLine(current_segments))
                current_segments = []
                current_width = 0
                remaining_text = remaining_text[len(chunk):]

            if index < len(parts) - 1:
                wrapped_lines.append(RenderLine(current_segments or [Segment("", segment.color)]))
                current_segments = []
                current_width = 0

    if current_segments:
        wrapped_lines.append(RenderLine(current_segments))

    return wrapped_lines or [RenderLine([Segment("", STDOUT_COLOR)])]


def build_prompt_segments(command_record: dict[str, Any], connection: dict[str, Any]) -> list[Segment]:
    prompt = command_record.get("prompt", {})
    user = prompt.get("user") or connection["user"]
    host = prompt.get("host") or connection["host"]
    cwd = prompt.get("cwd") or command_record.get("cwd") or connection.get("cwd") or "~"
    command = sanitize_command_for_display(command_record["command"])

    return [
        Segment(f"{user}@{host}", PROMPT_USER_COLOR),
        Segment(":", PROMPT_COMMAND_COLOR),
        Segment(cwd, PROMPT_PATH_COLOR),
        Segment("$ ", PROMPT_COMMAND_COLOR),
        Segment(command, PROMPT_COMMAND_COLOR),
    ]


def sanitize_command_for_display(command: str) -> str:
    sanitized = command
    sanitized = re.sub(r"""printf\s+['"][^'"]*\\n['"]\s+\|\s+""", "", sanitized)
    sanitized = re.sub(r"""<<'EOF'\n[^\n]*\nEOF""", "", sanitized)
    sanitized = re.sub(r"""<<'EOF'\nEOF""", "", sanitized)
    sanitized = re.sub(r"""\n{2,}""", "\n", sanitized).strip()
    return sanitized


def build_render_lines(
    transcript: dict[str, Any],
    font_size: int,
    include_exit_code: bool,
    max_output_lines: int,
) -> list[RenderLine]:
    width_chars = max(20, int(WRAP_TARGET_WIDTH / max(font_size * CHAR_WIDTH_FACTOR, 1)))
    lines: list[RenderLine] = []

    for command_record in transcript["commands"]:
        if not command_record.get("include_in_image", True):
            continue

        lines.extend(
            wrap_segments(
                build_prompt_segments(command_record, transcript["connection"]),
                width_chars,
            )
        )

        raw_output_limit = command_record.get("output_limit")
        output_limit = int(raw_output_limit) if raw_output_limit is not None else max_output_lines
        output_count = 0
        for field_name, color in (("stdout", STDOUT_COLOR), ("stderr", STDERR_COLOR)):
            field_value = command_record.get(field_name, "")
            if not field_value:
                continue
            for wrapped_line in wrap_text(field_value, width_chars):
                if output_count >= output_limit:
                    break
                lines.append(RenderLine([Segment(wrapped_line, color)]))
                output_count += 1
            if output_count >= output_limit:
                lines.append(RenderLine([Segment("... (output truncated)", EXIT_COLOR)]))
                break

        if include_exit_code and command_record["exit_code"] != 0:
            lines.append(
                RenderLine(
                    [Segment(f"[exit {command_record['exit_code']}]", EXIT_COLOR)]
                )
            )

    return lines


def render_svg(lines: list[RenderLine], font_size: int, padding: int, output_path: Path) -> None:
    line_height = int(font_size * LINE_HEIGHT_FACTOR)
    max_chars = max(
        20,
        max(
            sum(text_display_width(segment.text) for segment in line.segments)
            for line in lines or [RenderLine([Segment("", STDOUT_COLOR)])]
        ),
    )
    width = int(max_chars * font_size * CHAR_WIDTH_FACTOR + padding * 2 + RIGHT_SAFE_PADDING)
    height = line_height * max(len(lines), 1) + padding * 2

    svg_lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        f'<rect width="{width}" height="{height}" fill="{BACKGROUND_COLOR}" rx="14" ry="14"/>',
        (
            f'<style>text {{ font-family: "Microsoft YaHei UI", "Microsoft YaHei", '
            f'"DengXian", "SimHei", "Cascadia Code", "JetBrains Mono", '
            f'"SFMono-Regular", Consolas, monospace; font-size: {font_size}px; }}</style>'
        ),
    ]

    y = padding + font_size
    x_step = font_size * CHAR_WIDTH_FACTOR
    for line in lines or [RenderLine([Segment("", STDOUT_COLOR)])]:
        svg_lines.append(f'<text x="{padding}" y="{y}" xml:space="preserve">')
        cursor_x = padding
        for segment in line.segments:
            safe_text = escape(segment.text)
            svg_lines.append(
                f'<tspan x="{cursor_x:.1f}" y="{y}" fill="{segment.color}">{safe_text}</tspan>'
            )
            cursor_x += text_display_width(segment.text) * x_step
        svg_lines.append("</text>")
        y += line_height

    svg_lines.append("</svg>")
    output_path.write_text("\n".join(svg_lines), encoding="utf-8")


def locate_font(font_size: int) -> Any:
    if ImageFont is None:
        return None

    candidates = [
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/msyhbd.ttc",
        "C:/Windows/Fonts/Deng.ttf",
        "C:/Windows/Fonts/Dengb.ttf",
        "C:/Windows/Fonts/simhei.ttf",
        "C:/Windows/Fonts/simsun.ttc",
        "C:/Windows/Fonts/consola.ttf",
        "C:/Windows/Fonts/CascadiaMono.ttf",
        "C:/Windows/Fonts/lucon.ttf",
    ]
    for candidate in candidates:
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, font_size)
    return ImageFont.load_default()


def measure_text(draw: Any, text: str, font: Any) -> tuple[int, int]:
    if not text:
        return 0, 0
    bbox = draw.textbbox((0, 0), text, font=font)
    return max(0, bbox[2] - bbox[0]), max(0, bbox[3] - bbox[1])


def render_png(lines: list[RenderLine], font_size: int, padding: int, output_path: Path) -> None:
    if Image is None or ImageDraw is None or ImageFont is None:
        render_png_with_powershell(lines, font_size, padding, output_path)
        return

    font = locate_font(font_size)
    sample_text = "Ag中文"
    probe_image = Image.new("RGB", (10, 10))
    probe_draw = ImageDraw.Draw(probe_image)
    _, sample_height = measure_text(probe_draw, sample_text, font)
    line_height = max(font_size + 8, sample_height + 10)

    max_line_width = 0
    for line in lines or [RenderLine([Segment("", STDOUT_COLOR)])]:
        line_width = 0
        for segment in line.segments:
            segment_width, _ = measure_text(probe_draw, segment.text, font)
            line_width += segment_width
        max_line_width = max(max_line_width, line_width)

    width = max(800, max_line_width + padding * 2 + RIGHT_SAFE_PADDING)
    height = line_height * max(len(lines), 1) + padding * 2
    image = Image.new("RGB", (width, height), BACKGROUND_COLOR)
    draw = ImageDraw.Draw(image)

    y = padding
    for line in lines or [RenderLine([Segment("", STDOUT_COLOR)])]:
        x = padding
        for segment in line.segments:
            draw.text((x, y), segment.text, font=font, fill=segment.color)
            segment_width, _ = measure_text(draw, segment.text, font)
            x += segment_width
        y += line_height

    image.save(output_path)


def render_png_with_powershell(
    lines: list[RenderLine], font_size: int, padding: int, output_path: Path
) -> None:
    line_height = int(font_size * LINE_HEIGHT_FACTOR)
    max_chars = max(
        20,
        max(
            sum(text_display_width(segment.text) for segment in line.segments)
            for line in lines or [RenderLine([Segment("", STDOUT_COLOR)])]
        ),
    )
    char_width = max(8, int(font_size * CHAR_WIDTH_FACTOR))
    width = max(800, max_chars * char_width + padding * 2 + RIGHT_SAFE_PADDING)
    height = line_height * max(len(lines), 1) + padding * 2

    payload = {
        "output_path": str(output_path),
        "width": width,
        "height": height,
        "padding": padding,
        "font_size": font_size,
        "line_height": line_height,
        "background": BACKGROUND_COLOR,
        "lines": [
            [{"text": segment.text, "color": segment.color} for segment in line.segments]
            for line in (lines or [RenderLine([Segment("", STDOUT_COLOR)])])
        ],
    }

    with tempfile.TemporaryDirectory() as temp_dir:
        payload_path = Path(temp_dir) / "png-payload.json"
        payload_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        ps_script = r"""
$payload = Get-Content -Raw -Encoding UTF8 $args[0] | ConvertFrom-Json
Add-Type -AssemblyName System.Drawing

$bitmap = New-Object System.Drawing.Bitmap($payload.width, $payload.height)
$graphics = [System.Drawing.Graphics]::FromImage($bitmap)
$graphics.TextRenderingHint = [System.Drawing.Text.TextRenderingHint]::ClearTypeGridFit
$graphics.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::HighQuality
$graphics.Clear([System.Drawing.ColorTranslator]::FromHtml($payload.background))

$fontNames = @("Microsoft YaHei UI", "Microsoft YaHei", "DengXian", "SimHei", "NSimSun", "Cascadia Mono", "Consolas", "Lucida Console")
$font = $null
foreach ($name in $fontNames) {
  try {
    $font = New-Object System.Drawing.Font($name, $payload.font_size)
    break
  } catch {
  }
}
if ($null -eq $font) {
  $font = New-Object System.Drawing.Font("Consolas", $payload.font_size)
}

$y = $payload.padding
foreach ($line in $payload.lines) {
  $x = $payload.padding
  foreach ($segment in $line) {
    $brush = New-Object System.Drawing.SolidBrush([System.Drawing.ColorTranslator]::FromHtml($segment.color))
    $graphics.DrawString([string]$segment.text, $font, $brush, [float]$x, [float]$y)
    $size = $graphics.MeasureString([string]$segment.text, $font)
    $x += [Math]::Ceiling($size.Width)
    $brush.Dispose()
  }
  $y += $payload.line_height
}

$bitmap.Save($payload.output_path, [System.Drawing.Imaging.ImageFormat]::Png)
$font.Dispose()
$graphics.Dispose()
$bitmap.Dispose()
"""
        command = (
            "$script = @'\n"
            + ps_script
            + "\n'@; "
            + f"& ([ScriptBlock]::Create($script)) '{str(payload_path)}'"
        )
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", command],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if result.returncode != 0:
            stderr = result.stderr.strip() or result.stdout.strip() or "unknown powershell png render error"
            raise SystemExit(f"failed to render PNG without Pillow: {stderr}")


def render_transcript(transcript: dict[str, Any], render_config: dict[str, Any], output_path: Path) -> None:
    font_size = int(render_config.get("font_size", DEFAULT_FONT_SIZE))
    padding = int(render_config.get("padding", DEFAULT_PADDING))
    include_exit_code = bool(render_config.get("include_exit_code", False))
    max_output_lines = int(render_config.get("max_output_lines", DEFAULT_MAX_OUTPUT_LINES))
    lines = build_render_lines(transcript, font_size, include_exit_code, max_output_lines)

    if output_path.suffix.lower() == ".png":
        render_png(lines, font_size, padding, output_path)
        return

    render_svg(lines, font_size, padding, output_path)


def execute_plan(plan: dict[str, Any]) -> dict[str, Any]:
    connection = plan.get("connection")
    commands = plan.get("commands")
    if not isinstance(connection, dict):
        raise SystemExit("plan.connection must be an object")
    if not isinstance(commands, list) or not commands:
        raise SystemExit("plan.commands must be a non-empty array")

    transcript: dict[str, Any] = {
        "generated_at": iso_now(),
        "connection": {
            "host": connection["host"],
            "port": int(connection.get("port", 22)),
            "user": connection["user"],
            "cwd": connection.get("cwd"),
        },
        "commands": [],
    }

    client = create_client(connection)
    try:
        for raw_record in commands:
            if not isinstance(raw_record, dict) or "command" not in raw_record:
                raise SystemExit("each command entry must be an object with a command field")

            command_cwd = raw_record.get("cwd") or connection.get("cwd")
            remote_command = build_remote_command(command_cwd, raw_record["command"])
            started_at = iso_now()
            _, stdout, stderr = client.exec_command(remote_command)
            exit_code = stdout.channel.recv_exit_status()
            stdout_text = stdout.read().decode("utf-8", errors="replace")
            stderr_text = stderr.read().decode("utf-8", errors="replace")

            transcript["commands"].append(
                {
                    "command": raw_record["command"],
                    "cwd": command_cwd,
                    "include_in_image": bool(raw_record.get("include_in_image", True)),
                    "output_limit": raw_record.get("output_limit"),
                    "prompt": raw_record.get("prompt", {}),
                    "started_at": started_at,
                    "completed_at": iso_now(),
                    "exit_code": exit_code,
                    "stdout": stdout_text,
                    "stderr": stderr_text,
                }
            )
    finally:
        client.close()

    return transcript


def save_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def main() -> int:
    args = parse_args()
    plan_path = Path(args.plan).resolve()
    default_config_path = Path(__file__).resolve().parent.parent / "config.json"
    config_path = Path(args.config).resolve() if args.config else default_config_path

    config = load_config(config_path)
    plan = load_plan(plan_path)
    merged_plan = merge_nested(config, plan, ("connection", "render"))
    transcript = execute_plan(merged_plan)

    render_config = merged_plan.get("render", {})
    output_path = resolve_output_path(plan_path.parent, render_config.get("path", ""), "terminal-output.svg")
    transcript_path = resolve_output_path(
        plan_path.parent,
        merged_plan.get("transcript_path", ""),
        "terminal-output.json",
    )

    save_json(transcript_path, transcript)
    render_transcript(transcript, render_config, output_path)

    sys.stdout.write(f"image: {output_path}\n")
    sys.stdout.write(f"transcript: {transcript_path}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
