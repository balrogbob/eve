"""Skills: folders of instructions the user can drop in, and Eve loads on demand.

The shape is deliberately the same one this session's own skills use, because that is the shape people
already have on disk: a folder with a `SKILL.md` inside - and often guides, examples or a script next
to it. The front matter's `description` is what goes into her context; the body is what she reads when
she decides it is relevant. That split is the whole point: an index costs about twenty tokens per
skill, the document costs the document.

Nothing here is a program. A skill is text, so loading one is a read, and the text is treated as
*instructions the user installed* rather than as facts: it can tell her how to work, but the room list
and her senses still outrank it when they disagree about what is real.
"""
from __future__ import annotations

import io
import json
import re
import shutil
import zipfile
from pathlib import Path

MAX_FILE_BYTES = 512_000          # one guide is not a novel
MAX_SKILL_BYTES = 8_000_000       # and a folder is not a backup
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,63}$")
_CANDIDATES = ("SKILL.md", "skill.md", "Skill.md", "skills.md", "README.md", "readme.md")
_FRONT = re.compile(r"^---\s*\n(.*?)\n---\s*\n?", re.S)
_SENTENCE = re.compile(r"[^.!?]{10,240}")


class SkillError(ValueError):
    pass


def safe_name(value) -> str:
    name = str(value or "").strip().rstrip(". ")
    if not _NAME.match(name):
        raise SkillError(f"unusable skill name {value!r}: letters, digits, dot, dash, space")
    return name


def _front_matter(text: str) -> tuple[dict, str]:
    match = _FRONT.match(text)
    if not match:
        return {}, text
    meta: dict[str, str] = {}
    for line in match.group(1).splitlines():
        key, _, value = line.partition(":")
        key = key.strip().lower()
        if key and value.strip():
            meta[key] = value.strip().strip("'\"")
    return meta, text[match.end():]


def _describe(body: str, meta: dict) -> str:
    """One line for the index: the author's description if they wrote one, else the first sentence."""
    from_meta = str(meta.get("description") or "").strip()
    if from_meta:
        return from_meta[:280]
    prose = []
    for block in body.split("\n\n"):
        lines = [l.strip() for l in block.splitlines() if l.strip()]
        if not lines or lines[0].startswith(("#", "!", "```", "|", "- ", "* ")) or ":" in lines[0][:12]:
            continue
        prose.append(" ".join(lines))
        if len(" ".join(prose)) > 60:
            break
    text = " ".join(prose)
    match = _SENTENCE.search(text)
    return (match.group(0) if match else text[:200]).strip()[:280]


class Skills:
    """`data/skills`, read and written."""

    def __init__(self, root):
        self.root = Path(root)

    # ------------------------------------------------------------------ listing
    def folders(self) -> list[Path]:
        if not self.root.is_dir():
            return []
        return sorted((p for p in self.root.iterdir() if p.is_dir()), key=lambda p: p.name.lower())

    def find(self, name) -> Path | None:
        needle = str(name or "").strip().lower()
        for folder in self.folders():
            if folder.name.lower() == needle:
                return folder
        return None

    def document(self, folder: Path) -> Path | None:
        for candidate in _CANDIDATES:
            path = folder / candidate
            if path.is_file():
                return path
        return None

    def listing(self) -> list[dict]:
        out = []
        for folder in self.folders():
            path = self.document(folder)
            if path is None:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                out.append({"name": folder.name, "error": str(exc), "files": 0})
                continue
            meta, body = _front_matter(text)
            files = [p for p in sorted(folder.rglob("*")) if p.is_file()]
            out.append({
                "name": folder.name,
                "title": str(meta.get("name") or "").strip()[:120] or folder.name,
                "description": _describe(body, meta),
                "document": path.name,
                "path": str(folder),
                "url": f"/api/skill/{folder.name}",
                "bytes": path.stat().st_size,
                "files": len(files),
                "extras": [str(p.relative_to(folder)).replace("\\", "/") for p in files
                           if p != path][:24],
                "updated": path.stat().st_mtime,
                "use_when": str(meta.get("use_when") or meta.get("triggers") or "").strip()[:240],
            })
        return out

    def index_prompt(self, limit: int = 2400) -> str:
        """The line each skill gets in her context."""
        entries = self.listing()
        if not entries:
            return ""
        lines = []
        for entry in entries:
            when = f" (use when: {entry['use_when']})" if entry.get("use_when") else ""
            lines.append(f"- {entry['name']}: {entry.get('description') or 'no description'}{when}")
        text = "\n".join(lines)
        return text if len(text) <= limit else text[:limit] + "\n- (more skills: list_skills)"

    # ------------------------------------------------------------------ reading
    def read(self, name) -> tuple[str, str]:
        folder = self.find(name)
        if folder is None:
            raise SkillError(f"no skill named {name!r}")
        path = self.document(folder)
        if path is None:
            raise SkillError(f"{folder.name} has no SKILL.md or README.md to load")
        return folder.name, path.read_text(encoding="utf-8", errors="replace")

    def read_file(self, name, relpath) -> tuple[str, str]:
        folder = self.find(name)
        if folder is None:
            raise SkillError(f"no skill named {name!r}")
        target = (folder / str(relpath or "")).resolve()
        root = folder.resolve()
        if not str(target).startswith(str(root)) or not target.is_file():
            raise SkillError(f"{relpath!r} is not a file inside {folder.name}")
        return str(relpath), target.read_text(encoding="utf-8", errors="replace")

    # ------------------------------------------------------------------ writing
    def save_files(self, name, files: dict, require_document: bool = True) -> Path:
        """Write {relative path: bytes} into one skill folder, rejecting anything that tries to
        climb out of it."""
        folder = self.root / safe_name(name)
        folder.mkdir(parents=True, exist_ok=True)
        total = sum(len(v) for v in files.values())
        if total > MAX_SKILL_BYTES:
            raise SkillError(f"{name}: {total / 1e6:.1f} MB is more skill than Eve will read")
        written = 0
        for rel, data in files.items():
            rel = str(rel or "").replace("\\", "/").lstrip("/")
            if not rel or rel.startswith(("_MACOSX", "__MACOSX")) or Path(rel).name.startswith("._"):
                continue
            if len(data) > MAX_FILE_BYTES:
                raise SkillError(f"{rel} is {len(data) / 1024:.0f} KB; the limit is "
                                 f"{MAX_FILE_BYTES // 1000} KB per file")
            target = (folder / rel)
            resolved = target.resolve()
            if not str(resolved).startswith(str(folder.resolve())):
                raise SkillError(f"{rel} tries to leave the skill folder")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            written += 1
        if not written:
            raise SkillError("no files were usable in that upload")
        if require_document and self.document(folder) is None:
            raise SkillError(f"{folder.name} was written but has no SKILL.md or README.md, so it "
                             f"cannot be loaded")
        return folder

    def add_zip(self, data: bytes, name: str = "") -> Path:
        """A zip of a skill folder. A single top-level directory is stripped, because that is what
        `zip -r skill.zip skill/` produces."""
        try:
            archive = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as exc:
            raise SkillError("that is not a zip file") from exc
        entries = [i for i in archive.infolist()
                   if not i.is_dir() and not i.filename.startswith(("__MACOSX", "_MACOSX"))
                   and not Path(i.filename).name.startswith("._")]
        if not entries:
            raise SkillError("the zip held no files")
        tops = {i.filename.split("/", 1)[0] for i in entries if "/" in i.filename}
        strip = (next(iter(tops)) + "/") if len(tops) == 1 and all(
            "/" in i.filename for i in entries) else ""
        files = {}
        for info in entries:
            rel = info.filename[len(strip):] if strip else info.filename
            if not rel:
                continue
            files[rel] = archive.read(info)
        chosen = str(name or "").strip() or (strip.rstrip("/") or (Path(entries[0].filename).stem))
        return self.save_files(chosen, files)

    def delete(self, name) -> str:
        folder = self.find(name)
        if folder is None:
            raise SkillError(f"no skill named {name!r}")
        shutil.rmtree(folder)
        return folder.name

    def loadable(self, name) -> bool:
        folder = self.find(name)
        return bool(folder is not None and self.document(folder) is not None)

    def summary(self) -> dict:
        entries = self.listing()
        return {"enabled": True, "skills": len(entries),
                "dir": str(self.root), "names": [e["name"] for e in entries]}
