#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14"
# dependencies = ["pillow", "pyte"]
#
# [tool.uv]
# no-build = true
# exclude-newer = "1 week"
# ///
"""Records the README's animation: the real paru and vetaur, on two made-up packages.

usage: dev/demo/record.py          record, and draw
       dev/demo/record.py --draw   only draw the last recording again

It runs in a container without a network, where inside/aur.py stands in for the AUR.
Needs Docker, paru, a signed-in Claude Code, and user ID 1000, as in the container.
Claude runs outside the container, and its answers are the real ones: each recording
makes four paid calls, and differs a little. Look at the result before you commit it.
"""

import contextlib
import fcntl
import json
import os
import pty
import re
import select
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pyte
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
OUTPUT = ROOT / "docs/media/demo.webp"
DOCKER = "/usr/bin/docker"
NAME = "vetaur-demo"
LAST = Path(f"/run/user/{os.getuid()}/{NAME}.json")

COLUMNS, ROWS = 92, 27
SIZE, LINE, PADDING, BAR = 20, 27, 22, 38
FONTS = "/usr/share/fonts/Adwaita/AdwaitaMono-{}.ttf"
BACKGROUND, TEXT, FAINT = "#1d2032", "#e6e7ef", "#8b90a8"
COLOURS = {
    "default": TEXT,
    "black": "#5b6078",
    "red": "#ff7b72",
    "green": "#8bd58b",
    "brown": "#f0c674",  # What pyte calls yellow.
    "blue": "#82aaff",
    "magenta": "#d8a0e8",
    "cyan": "#7fd6d6",
    "white": TEXT,
}
# Nobody wants to watch Claude think or makepkg run.
LONGEST_WAIT = 1.6
LAST_FRAME = 5.0
# But makepkg starts as soon as a review ends, so stop there to read it.
END_OF_REVIEW, READING = b"not the software it downloads", 3.5

# What to type when the text before the cursor looks like this, and how long to wait
# first, as a person would who reads it.
STEPS = (
    (r"\$ $", "paru -S paperlamp\n", 0.8),
    (r"installation\? \[Y/n\]:? ?$", "y\n", 1.0),
    (r"\$ $", "clear\n", 3.0),
    (r"\$ $", "paru -S lanternfish\n", 0.6),
    (r"installation\? \[Y/n\]:? ?$", "y\n", 1.0),
    (r"shows the changes\): $", "\n", 6.0),
)

# The only call that the container may make. None is text, which gives no access.
CALL = (
    *("-p", "--model", "opus", "--effort", "medium"),
    *("--restricted", "--safe-mode", "--tools", "", "--strict-mcp-config"),
    *("--no-session-persistence", "--output-format", "json"),
    *("--system-prompt", None, "--json-schema", None),
)


def is_allowed(args: list[str]) -> bool:
    """Say whether these are exactly the arguments that vetaur gives Claude."""
    return len(args) == len(CALL) and all(b in (None, a) for a, b in zip(args, CALL, strict=True))


def relay(address: Path) -> None:
    """Answer calls from the container with the real Claude, in an empty directory."""
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(address))
    server.listen()

    def answer(client: socket.socket) -> None:
        with client, client.makefile("rw") as file, tempfile.TemporaryDirectory() as empty:
            call = json.load(file)
            args = call["args"]
            if not is_allowed(args):
                raise ValueError("this is not a call from vetaur")
            env = {"HOME": str(Path.home()), "PATH": "/usr/bin"}
            command = ["/usr/bin/claude", *args]
            result = subprocess.run(
                command, cwd=empty, env=env, input=call["prompt"], capture_output=True, text=True
            )
            json.dump({"code": result.returncode, "output": result.stdout}, file)
            with contextlib.suppress(ValueError):
                cost = json.loads(result.stdout).get("total_cost_usd")
                print(f"Claude answered, reported cost ${cost:.2f}", file=sys.stderr)

    while True:
        threading.Thread(target=answer, args=(server.accept()[0],), daemon=True).start()


def prepare(shared: Path) -> None:
    """Start the container, and wait until both packages have an update."""
    subprocess.run([DOCKER, "build", "--quiet", "--tag", NAME, HERE], check=True)
    mounts = {shared: "/run/demo", ROOT / ".git": "/repo/.git"}
    mounts |= {Path(path): path for path in ("/usr/bin/paru", "/etc/paru.conf")}
    command = [DOCKER, "run", "--rm", "--detach", "--name", NAME, "--network", "none"]
    command += ["--hostname", "arch", "--add-host", "aur.archlinux.org:127.0.0.1"]
    for source, target in mounts.items():
        command += ["--volume", f"{source}:{target}:ro"]
    subprocess.run([*command, NAME, "/opt/demo/prepare.sh"], check=True)
    logs = subprocess.Popen(
        [DOCKER, "logs", "--follow", NAME],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert logs.stdout
    for line in logs.stdout:
        print("  ", line, end="", file=sys.stderr)
        if line == "prepared\n":
            logs.terminate()
            return
    sys.exit("the packages could not be prepared")


def perform() -> Iterator[tuple[float, bytes]]:
    """Type the commands like a person, and return what appears, and when."""
    pid, terminal = pty.fork()
    if pid == 0:
        shell = ["bash", "--norc", "-i"]
        env = ["--env", "TERM=xterm-256color", "--env", r"PS1=\[\e[1;32m\]\$\[\e[m\] "]
        env += ["--env", "HOME=/home/demo", "--workdir", "/home/demo", "--user", "demo"]
        os.execv(DOCKER, [DOCKER, "exec", "-it", *env, NAME, *shell])  # noqa: S606
    fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack("4H", ROWS, COLUMNS, 0, 0))
    screen = pyte.Screen(COLUMNS, ROWS)
    stream = pyte.ByteStream(screen)
    started = time.monotonic()
    steps = list(STEPS)
    typing = ""
    due = 0.0
    while time.monotonic() - started < 180:
        if select.select([terminal], [], [], 0.02)[0]:
            data = os.read(terminal, 65536)
            stream.feed(data)
            yield time.monotonic() - started, data
            continue
        now = time.monotonic()
        before = screen.display[screen.cursor.y][: screen.cursor.x]
        if typing:
            if now >= due:
                os.write(terminal, typing[0].encode())
                typing, due = typing[1:], now + (0.5 if typing[1:2] == "\n" else 0.055)
        elif steps and re.search(steps[0][0], before):
            _, typing, wait = steps.pop(0)
            due = now + wait
        elif not steps and re.search(r"^\$ $", before):
            os.close(terminal)
            return
    sys.exit(f"it stopped before: {steps}")


def draw(screen: pyte.Screen, fonts: dict[bool, ImageFont.FreeTypeFont]) -> Image.Image:
    """Draw the screen in a window, twice as large as it will be shown."""
    advance = fonts[False].getlength("M")
    width, height = round(COLUMNS * advance) + 2 * PADDING, ROWS * LINE + PADDING + BAR
    image = Image.new("RGBA", (width, height))
    pen = ImageDraw.Draw(image)
    pen.rounded_rectangle((0, 0, width - 1, height - 1), 14, BACKGROUND, "#3a3f5c")
    for index, colour in enumerate(("#ff6b6b", "#f0c674", "#8bd58b")):
        pen.ellipse((20 + 22 * index, 14, 32 + 22 * index, 26), colour)
    for y in range(ROWS):
        for x, cell in screen.buffer[y].items():
            if cell.data.strip():
                colour = COLOURS.get(cell.fg, TEXT)
                position = (PADDING + x * advance, BAR + y * LINE)
                pen.text(position, cell.data, colour, fonts[cell.bold])
    if not screen.cursor.hidden:
        left, top = PADDING + screen.cursor.x * advance, BAR + screen.cursor.y * LINE
        pen.rectangle((left, top + 2, left + advance, top + LINE - 3), FAINT)
    return image


def render(events: list[tuple[float, bytes]]) -> None:
    """Turn the events into an animation, with one frame for each visible change."""
    fonts = {
        bold: ImageFont.truetype(FONTS.format("Bold" if bold else "Regular"), SIZE)
        for bold in (False, True)
    }
    screen = pyte.Screen(COLUMNS, ROWS)
    stream = pyte.ByteStream(screen)
    frames: list[Image.Image] = []
    times: list[float] = []
    for index, (when, data) in enumerate(events):
        stream.feed(data)
        following = events[index + 1][0] if index + 1 < len(events) else when + LAST_FRAME
        # Output that arrives in pieces is one change.
        reading = END_OF_REVIEW in data
        if following - when < 0.04 and not reading:
            continue
        image = draw(screen, fonts)
        # Reading is slower than waiting: only cut waits that show nothing new to read.
        question = screen.display[screen.cursor.y][: screen.cursor.x].endswith((": ", "$ "))
        longest = LAST_FRAME if question else LONGEST_WAIT
        if frames and image.tobytes() == frames[-1].tobytes():
            times[-1] = min(times[-1] + following - when, longest)
            continue
        frames.append(image)
        times.append(READING if reading else min(following - when, longest))
    OUTPUT.parent.mkdir(exist_ok=True)
    frames[0].save(
        OUTPUT,
        save_all=True,
        append_images=frames[1:],
        duration=[round(seconds * 1000) for seconds in times],
        loop=0,
        lossless=True,
        quality=100,
        method=2,
    )
    size = OUTPUT.stat().st_size // 1024
    print(f"{OUTPUT}: {len(frames)} frames, {sum(times):.0f} s, {size} KB", file=sys.stderr)


def main(args: list[str]) -> None:
    if args == ["--draw"]:
        render(
            [
                (when, text.encode("utf-8", "surrogateescape"))
                for when, text in json.loads(LAST.read_text())
            ]
        )
        return
    with tempfile.TemporaryDirectory() as temporary:
        shared = Path(temporary)
        shared.chmod(0o755)
        threading.Thread(target=relay, args=(shared / "claude.sock",), daemon=True).start()
        try:
            prepare(shared)
            events = list(perform())
        finally:
            subprocess.run([DOCKER, "rm", "--force", NAME], capture_output=True)
    # Surrogates, because a piece of output can end inside a character.
    LAST.write_text(json.dumps([(w, d.decode("utf-8", "surrogateescape")) for w, d in events]))
    render(events)


if __name__ == "__main__":
    main(sys.argv[1:])
