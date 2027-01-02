"""Does Claude Code sign in to `wardowl mcp` through Keycloak? (README.md, V30). Linux only.

Runs Claude Code's own commands, `claude mcp add`, `login` and `list`, in an empty home folder. They need no Claude
account and ask no model. Keycloak and the proxy run as for mcp_sign_in.py.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import pty
import re
import select
import ssl
import struct
import subprocess
import tempfile
import termios
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import mcp_command as v29
import mcp_sign_in as v30

SHOWN = ("client_id", "scope", "redirect_uri", "resource", "code_challenge_method")


def plain(text: str) -> str:
    """What a terminal would show, without its control codes."""
    return re.sub(r"\x1b\][^\x07\x1b]*(\x07|\x1b\\)|\x1b\[[0-9;?<>=]*[A-Za-z]|\x1b[=>78]", "", text)


def login(keycloak: v30.Keycloak, env: dict, work: Path) -> dict:
    """`claude mcp login` in a terminal: open the address it prints, sign in, and paste the address that comes back."""
    pid, terminal = pty.fork()
    if pid == 0:
        os.chdir(work)
        os.execvpe("claude", ["claude", "mcp", "login", "knowledge", "--no-browser"], env)  # noqa: S606
    fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 4000, 0, 0))  # wide enough for one line
    address = re.compile(re.escape(v30.LOGIN) + r"/realms/acme/protocol/openid-connect/auth\?\S+")
    seen, asked, start = "", None, time.time()
    while time.time() - start < 120:
        if select.select([terminal], [], [], 2)[0]:
            try:
                seen += os.read(terminal, 65536).decode(errors="replace")
            except OSError:  # it has ended
                break
        elif asked is None and (found := address.search(plain(seen))):
            query = parse_qs(urlsplit(found[0]).query)
            asked = {name: query.get(name, [None])[0] for name in SHOWN}
            back = keycloak.browse(found[0], "ann")
            if "to" not in back:
                raise SystemExit("Keycloak sent nothing back to Claude Code")
            os.write(terminal, back["to"].encode())
            time.sleep(1)
            os.write(terminal, b"\r")
    last = [line.strip() for line in plain(seen).replace("\r", "\n").splitlines() if line.strip()][-1:]
    return {"asked for": asked, "exit": os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), "said": last}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pem", type=Path, required=True, help="certificate and key of both names")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    keycloak = v30.Keycloak(ssl.create_default_context(cafile=str(args.pem)))
    keycloak.realm("acme")
    groups = {g: keycloak.create("/acme/groups", {"name": g}) for g in v29.GROUPS[:2]}
    v29.USERS[0] = keycloak.person("acme", "ann", groups)
    with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as home:
        work = Path(home, "work")
        work.mkdir()
        _, settings, extra = v29.store("chroma", Path(folder), v29.World(1))
        command = v29.Command(Path(folder), args.pem.resolve(), 0, v29.listen())
        identity = (
            f'[identity]\nkind = "oidc"\nissuer = "{v30.LOGIN}/realms/acme"\naudience = "knowledge"\n'
            f'jwks_url = "{v30.LOGIN}/realms/acme/protocol/openid-connect/certs"\nscopes = ["knowledge"]\n'
        )
        env = {"PATH": os.environ["PATH"], "HOME": home, "NODE_EXTRA_CA_CERTS": str(args.pem.resolve())}
        env |= {"TERM": "xterm-256color", "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}

        def claude(*words: str) -> str:
            done = subprocess.run(
                ["claude", *words],
                env=env,
                cwd=work,
                capture_output=True,
                text=True,
                timeout=120,
                stdin=subprocess.DEVNULL,
            )
            return plain(done.stdout + done.stderr).strip()

        out: dict = {"version": claude("--version")}
        with v30.Serving(command, identity, f'[store]\nkind = "chroma"\n{settings}\n', extra):
            known = ("--client-id", "assistant", "--callback-port", "8080")
            claude("mcp", "add", "--transport", "http", *known, "knowledge", v30.SERVER)
            out["before"] = claude("mcp", "list").splitlines()[-1]
            out["sign-in"] = login(keycloak, env, work)
            out["after"] = claude("mcp", "list").splitlines()[-1]
        for file in Path(home).rglob(".credentials.json"):
            for kept in json.loads(file.read_text()).get("mcpOAuth", {}).values():
                token = v30.claims(kept["accessToken"])
                out["its token names the audience"] = "knowledge" in token["aud"]
                out["its token names ann's groups"] = sorted(token["groups"]) == sorted(groups)
    print(json.dumps(out, indent=1, ensure_ascii=False))
    if args.out:
        args.out.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
