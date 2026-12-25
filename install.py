#!/usr/bin/env python3
"""Sets up Openclaw Finance. Safe to run again: it keeps your settings.

    ./install.py --check    what is missing on this computer
    ./install.py            set it up
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent
HOME = Path.home()
UNITS = HOME / ".config/systemd/user"
MARK = ".made-by-openclaw-addon"   # in a workspace this installer made
MODEL = "qwen3.5:4b"

# program: how to get it
PROGRAMS = {
    "openclaw": "https://docs.openclaw.ai/install",
    "ollama": "https://ollama.com/download",
}
OPTIONAL = {}
FOLDERS = [HOME / ".local/bin", Path("/snap/bin"), Path("/home/linuxbrew/.linuxbrew/bin")]

todo = []   # what the person still has to do


def find(name):
    names = [name, "brave", "brave-browser-stable"] if name == "brave-browser" else [name]
    path = os.pathsep.join([os.environ.get("PATH", ""), *map(str, FOLDERS)])
    return next((p for p in (shutil.which(n, path=path) for n in names) if p), None)


def check():
    missing = []
    for group, needed in ((PROGRAMS, True), (OPTIONAL, False)):
        for name, how in group.items():
            if not find(name):
                print(f"  {'missing' if needed else 'optional'}: {name:14} {how}")
                missing += [name] if needed else []
    if find("ollama"):
        have = subprocess.run([find("ollama"), "list"], capture_output=True, text=True).stdout
        if MODEL not in have:
            print(f"  missing: the local model   ollama pull {MODEL}   (about 3.3 GB)")
            missing.append(MODEL)
    if not missing:
        print("  Everything needed is installed.")
    return missing


def run(*args, **kw):
    done = subprocess.run([str(a) for a in args], text=True, **kw)
    if done.returncode:
        sys.exit(f"\nStopped: this step failed: {' '.join(map(str, args[:4]))} ...\n{done.stderr or ''}")
    return done


class Openclaw:
    def __init__(self, profile):
        self.base = [find("openclaw"), *(["--profile", profile] if profile else [])]
        default = HOME / (f".openclaw-{profile}" if profile else ".openclaw")
        self.state = default if profile else Path(os.environ.get("OPENCLAW_STATE_DIR", default))
        if not (self.state / "openclaw.json").exists():
            sys.exit(f"Openclaw is not set up yet ({self.state}/openclaw.json is missing). Run: openclaw onboard")

    def __call__(self, *args, **kw):
        return run(*self.base, *args, **kw)

    def get(self, path):
        done = subprocess.run([*self.base, "config", "get", path, "--json"], capture_output=True, text=True)
        try:
            return json.loads(done.stdout) if not done.returncode else None
        except ValueError:
            return None

    def set(self, **values):
        batch = [{"path": k.replace("__", "."), "value": v} for k, v in values.items()]
        self("config", "set", "--batch-json", json.dumps(batch), stdout=subprocess.DEVNULL)

    def agent(self, name, tools, rules):
        """Add an agent, or refresh the one this installer made. Never touches somebody else's."""
        folder = self.state / f"workspace-{name}"
        if self.get(f"agents.entries.{name}") is None:
            self("agents", "add", name, "--workspace", folder, "--model", f"ollama/{MODEL}",
                 "--non-interactive", stdout=subprocess.DEVNULL)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / MARK).write_text("Made by openclaw-finance/install.py\n")
        elif not (folder / MARK).exists():
            sys.exit(f'Openclaw already has its own agent called "{name}", so nothing was changed for it.\n'
                     "Remove or rename that agent first, or try this in a separate profile: --profile test")
        shutil.copy(rules, folder / "AGENTS.md")
        # The small local model is slower and no better at these tasks with thinking on.
        self.set(**{f"agents__entries__{name}__tools": tools, f"agents__entries__{name}__thinkingDefault": "off"})


def example(target, source, private=False):
    """Make a settings file from its example. Returns True when the file is new."""
    if target.exists():
        return False
    target.parent.mkdir(mode=0o700 if private else 0o755, parents=True, exist_ok=True)
    shutil.copy(source, target)
    if private:
        target.chmod(0o600)
    return True


def venv(folder, *packages):
    python = folder / ".venv/bin/python"
    if not python.exists():
        done = subprocess.run([sys.executable, "-m", "venv", folder / ".venv"])
        if done.returncode:
            sys.exit("Python could not make its own environment. Run: sudo apt install python3-venv")
    run(python, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--upgrade", *packages)
    return python


def unit(name, text):
    UNITS.mkdir(parents=True, exist_ok=True)
    (UNITS / name).write_text(text)


def timer(name, what, folder, commands, at):
    lines = "\n".join("ExecStart=" + " ".join(f'"{c}"' for c in map(str, command)) for command in commands)
    unit(f"{name}.service", f"[Unit]\nDescription={what}\n\n[Service]\nType=oneshot\nWorkingDirectory={folder}\n{lines}\n")
    unit(f"{name}.timer", f"[Unit]\nDescription={what}, every day at {at}\n\n[Timer]\nOnCalendar=*-*-* {at}:00\n"
                          "Persistent=true\n\n[Install]\nWantedBy=timers.target\n")


def start(*names):
    run("systemctl", "--user", "daemon-reload")
    run("systemctl", "--user", "enable", "--now", *names)


def finance(oc, services):
    python = venv(REPO, "-r", REPO / "requirements.txt")
    example(REPO / "config.json", REPO / "config.example.json", private=True)
    config = json.loads((REPO / "config.json").read_text())
    login = REPO / "credentials/imap.json"
    if "imap" in config["mailboxes"]:
        example(login, REPO / "imap.example.json", private=True)
    server = oc.get("mcp.servers.finance")
    if server and str(REPO) not in json.dumps(server):
        sys.exit('Openclaw already has its own "finance" server, so nothing was changed for it.')
    oc.agent("finance", {"profile": "minimal", "alsoAllow": ["bundle-mcp"]}, REPO / "agent/AGENTS.md")
    oc.set(mcp__servers__finance={"command": str(python), "args": [str(REPO / "scripts/finance_mcp.py")],
                                  "cwd": str(REPO), "requestTimeoutMs": 30000})
    run(python, "-c", "import db; c = db.create(); db.apply_config(c); c.commit()", cwd=REPO / "scripts")

    ready = config["owner"] != "Your Name"
    if "imap" in config["mailboxes"]:
        ready &= json.loads(login.read_text())["email"] != "you@example.com"
    if "gmail" in config["mailboxes"]:
        ready &= (REPO / "credentials/gmail_token.json").exists()
    if not ready:
        todo.append("Fill in config.json and the mail sign-in (see README.md), "
                    "then run ./install.py again to start the daily sync")
        return
    if services:
        timer("openclaw-finance", "Openclaw finance sync", REPO,
              [[python, "scripts/run_pipeline.py"], [python, "scripts/export_csv.py"]], "07:00")
        unit("openclaw-finance-dashboard.service",
             f"[Unit]\nDescription=Openclaw finance dashboard\n\n[Service]\nWorkingDirectory={REPO}/scripts\n"
             f'ExecStart="{python}" dashboard.py\nRestart=on-failure\n\n[Install]\nWantedBy=default.target\n')
        start("openclaw-finance.timer", "openclaw-finance-dashboard.service")
        todo.append("Finance dashboard: http://localhost:8765. First sync now: "
                    "systemctl --user start openclaw-finance.service")
    oc("cron", "add", "--name", "Daily money update", "--declaration-key", "openclaw-finance", "--agent", "finance",
       "--cron", "0 8 * * *", "--exact", "--session", "isolated", "--command-argv",
       json.dumps([str(python), str(REPO / "scripts/daily_summary.py")]), "--command-cwd", REPO,
       "--announce", "--channel", "last", stdout=subprocess.DEVNULL)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--check", action="store_true", help="only list what is missing")
    p.add_argument("--profile", help="use a separate Openclaw profile, for trying things out")
    p.add_argument("--no-services", action="store_true", help="do not add the daily timer")
    a = p.parse_args()
    if sys.version_info < (3, 10):
        sys.exit("Python 3.10 or newer is needed.")
    print("Checking programs:")
    missing = check()
    if a.check:
        return
    if missing:
        sys.exit("\nInstall what is missing, then run this again.")
    oc = Openclaw(a.profile)
    print("Setting up ...")
    finance(oc, not a.no_services)
    todo.append("Restart Openclaw so it loads the changes: openclaw gateway restart")
    print("\nDone. Left for you:" if todo else "\nDone.")
    for n, line in enumerate(todo, 1):
        print(f"  {n}. {line}")


if __name__ == "__main__":
    main()
