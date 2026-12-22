"""Command line entry point.

  python -m editor run talk1.mp4 talk2.mp4 screen.png [--final] [--no-llm] [--fixture words.json]
  python -m editor render <job> [--final]     re-render after editing words.json / plan.json
  python -m editor replan <job>               rebuild cuts + captions from an edited words.json
  python -m editor check                      verify ffmpeg, NVENC, fonts and API keys
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from editor import ff, llm
from editor.config import secret, settings
from editor.job import Job
from editor.models import Clip, Role, Word


def _roles(pairs: list[str]) -> dict[str, Role]:
    out = {}
    for p in pairs or []:
        name, _, role = p.rpartition("=")
        out[name] = Role(role)
    return out


def cmd_run(a) -> int:
    from editor.pipeline import run
    files = [Path(f) for f in a.files]
    for f in files:
        if not f.exists():
            print(f"File not found: {f}", file=sys.stderr)
            return 2
    job, stats = run(files, fixture=Path(a.fixture) if a.fixture else None, use_llm=not a.no_llm,
                     quality="final" if a.final else "preview", name=a.name, roles=_roles(a.role))
    print(json.dumps(stats, indent=2))
    return 0


def cmd_render(a) -> int:
    from editor.pipeline import render_job
    out = render_job(Job.open(a.job), "final" if a.final else "preview")
    print(out)
    return 0


def cmd_replan(a) -> int:
    from editor.pipeline import plan_from_words
    job = Job.open(a.job)
    plan = plan_from_words(job, job.load("clips.json", list[Clip]), job.load("words.json", list[Word]))
    print(f"plan v{plan.version}: {len(plan.ranges)} ranges, {len(plan.captions)} caption groups")
    return 0


def cmd_check(_a) -> int:
    s = settings()
    ok = True

    def line(label: str, good: bool, detail: str = "") -> None:
        nonlocal ok
        ok &= good or label.startswith("key ")
        print(f"  [{'ok' if good else '--'}] {label}{(' - ' + detail) if detail else ''}")

    print("Tools")
    try:
        ff.run(["-version"])
        line("ffmpeg", True)
    except Exception as e:  # noqa: BLE001
        line("ffmpeg", False, str(e))
    line("NVENC (h264_nvenc)", ff.nvenc_available(), "falls back to libx264 if missing")
    line("caption font", Path(s.captions.font_file).exists(), s.captions.font_file)
    print("API keys (.env in the project root)")
    for k in ["DEEPGRAM_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY", "EXA_API_KEY", "PEXELS_API_KEY"]:
        line(f"key {k}", bool(secret(k)))
    print(f"LLM providers ready: {', '.join(llm.available()) or 'none'}")
    return 0 if ok else 1


def cmd_serve(a) -> int:
    from editor.web.app import serve
    serve(a.host, a.port, a.open)
    return 0


def cmd_music(a) -> int:
    from editor import music
    tracks = music.scan() if a.action == "scan" else music.load_manifest()
    for t in tracks:
        print(f"{t.file:40.40}  {t.mood:10} {t.energy:6} {t.bpm:5.0f} bpm  {t.lufs:6.1f} LUFS  {t.duration:5.0f}s")
    print(f"{len(tracks)} track(s) in {music.music_dir()}")
    return 0


def cmd_export(a) -> int:
    from editor.export import export_bundle
    from editor.job import Job
    print(export_bundle(Job.open(a.job)))
    return 0


def cmd_install_service(a) -> int:
    """Writes start-editor.vbs (runs the server with no console window) and prints the Task
    Scheduler command. Nothing is registered automatically - you run that command yourself."""
    import shutil as sh

    from editor import ROOT
    uv = sh.which("uv") or "uv"
    log_file = ROOT / "editor-server.log"
    vbs = ROOT / "start-editor.vbs"
    cmd = f'cmd /c cd /d ""{ROOT}"" && ""{uv}"" run python -m editor serve >> ""{log_file}"" 2>&1'
    vbs.write_text('Set sh = CreateObject("WScript.Shell")\r\n'
                   f'sh.Run "{cmd}", 0, False\r\n', encoding="utf-8")
    print(f"Wrote {vbs}")
    print("\nTo start the editor automatically when you log in, run this once in PowerShell:\n")
    print(f'  schtasks /Create /TN "AI Shorts Editor" /TR "wscript.exe \\"{vbs}\\"" /SC ONLOGON /RL LIMITED /F')
    print("\nTo remove it again:\n")
    print('  schtasks /Delete /TN "AI Shorts Editor" /F')
    print(f"\nServer output goes to {log_file}")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per image download is noise
    p = argparse.ArgumentParser(prog="editor", description="AI Shorts editor")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="edit a new Short from one or more files (in order)")
    r.add_argument("files", nargs="+")
    r.add_argument("--final", action="store_true", help="render full 1080x1920 instead of a preview")
    r.add_argument("--no-llm", action="store_true", help="skip the LLM polish pass")
    r.add_argument("--fixture", help="use a transcript JSON instead of calling an API (testing)")
    r.add_argument("--name", help="short name added to the job folder")
    r.add_argument("--role", action="append", metavar="FILE=ROLE",
                   help="override a file's role: talk, broll or still (repeatable)")
    r.set_defaults(fn=cmd_run)

    rr = sub.add_parser("render", help="re-render an existing job")
    rr.add_argument("job")
    rr.add_argument("--final", action="store_true")
    rr.set_defaults(fn=cmd_render)

    rp = sub.add_parser("replan", help="rebuild cuts/captions after editing words.json")
    rp.add_argument("job")
    rp.set_defaults(fn=cmd_replan)

    c = sub.add_parser("check", help="verify tools and keys")
    c.set_defaults(fn=cmd_check)

    m = sub.add_parser("music", help="music library: 'scan' measures new tracks in music/")
    m.add_argument("action", choices=["scan", "list"])
    m.set_defaults(fn=cmd_music)

    i = sub.add_parser("install-service", help="write a hidden launcher + print the autostart command")
    i.set_defaults(fn=cmd_install_service)

    e = sub.add_parser("export", help="build the DaVinci/Premiere export zip for a job")
    e.add_argument("job")
    e.set_defaults(fn=cmd_export)

    s = sub.add_parser("serve", help="start the review web app")
    s.add_argument("--host", help='default from settings: "auto" = Tailscale IP')
    s.add_argument("--port", type=int)
    s.add_argument("--open", action="store_true", help="open the browser too (used by the desktop shortcut)")
    s.set_defaults(fn=cmd_serve)

    a = p.parse_args(argv)
    return a.fn(a)
