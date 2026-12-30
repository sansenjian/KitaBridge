"""Check the Git index, optional published history and built distributions offline."""
import argparse
from pathlib import Path
import re
import subprocess
import tarfile
import tomllib
import zipfile


ROOT = Path(__file__).resolve().parents[1]
SOURCES = {"src/kitabridge/" + x + ".py" for x in
           ("__init__", "__main__", "_remote", "_worker", "cli", "providers", "client", "dsw", "kaggle_jobs",
            "_kaggle_batch", "colab")}
FILES = SOURCES | {".gitattributes", ".gitignore", "README.md", "README.en.md", "LICENSE", "SECURITY.md",
                   "CONTRIBUTING.md", "pyproject.toml", ".github/workflows/ci.yml", "examples/demo.json",
                   "tests/test_contract.py", "tests/test_kaggle.py", "tests/test_colab.py",
                   "skills/kitabridge/SKILL.md", "scripts/audit.py"}
SECRET = re.compile(
    r"(?:ya29\.|1//)[\w.-]{20,}|"
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|(?:github_pat_|gh[pousr]_)[a-zA-Z0-9_]{20,}|"
    r"AKIA[A-Z0-9]{16}|(?i:bearer\s+[a-z0-9_.-]{24,}|[?&](?:authcode|access_token|signature)=[^\s&]{8,}|"
    r"KGAT_[a-z0-9_-]{16,}|(?:AUTODL_TOKEN|KAGGLE_API_TOKEN|KAGGLE_KEY|password|cookie|api_key)\s*[:=]\s*[\"']?[a-z0-9_+/=-]{20,})"
)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def check(name, raw):
    if len(raw) > 256_000 or b"\0" in raw or SECRET.search(raw.decode("utf8", "replace")):
        raise SystemExit("Inspect possible private or binary content in " + name)


def tree(ref):
    entries = git("ls-tree", "-rz", ref) if ref else git("ls-files", "-sz")
    names = set()
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        meta, path = entry.decode().split("\t", 1)
        parts = meta.split()
        if path not in FILES or parts[0] != "100644":
            raise SystemExit("Unexpected Git entry: " + path)
        check(path, git("cat-file", "blob", parts[2] if ref else parts[1]))
        names.add(path)
    if not ref and names != FILES:
        raise SystemExit("Incomplete release index: " + str(sorted(FILES - names)))
    return len(names)


def distribution(path):
    wheel = path.suffix == ".whl"
    found = set()

    def visit(name, data):
        if wheel:
            code = "src/" + name
            valid = code in SOURCES or re.fullmatch(
                r"kitabridge-[\d.]+\.dist-info/(?:METADATA|WHEEL|entry_points.txt|top_level.txt|RECORD|(?:licenses/)?LICENSE)", name)
        else:
            code = name.partition("/")[2]
            valid = code in FILES | {"PKG-INFO", "setup.cfg"} or re.fullmatch(
                r"src/kitabridge\.egg-info/(?:PKG-INFO|SOURCES.txt|dependency_links.txt|entry_points.txt|requires.txt|top_level.txt)", code)
        if not valid or code in found or ".." in Path(name).parts:
            raise SystemExit("Unexpected distribution entry: " + name)
        found.add(code)
        check(name, data)

    if wheel:
        with zipfile.ZipFile(path) as z:
            for name in z.namelist():
                visit(name, z.read(name))
    else:
        with tarfile.open(path) as t:
            for item in t:
                if item.isdir():
                    continue
                if not item.isfile():
                    raise SystemExit("Unexpected non-file archive entry")
                visit(item.name, t.extractfile(item).read())
    if not SOURCES <= found:
        raise SystemExit("Missing package sources")
    print(path.name, len(found), "files checked")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--history", action="store_true")
    parser.add_argument("--dist", action="store_true")
    args = parser.parse_args()
    print("index", tree(None), "files checked")
    if args.history:
        commits = git("rev-list", "--all").decode().split()
        for sha in commits:
            tree(sha)
            check("commit", git("cat-file", "commit", sha))
        print("history", len(commits), "commits checked")
    if args.dist:
        version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf8"))["project"]["version"]
        for pattern in (f"kitabridge-{version}-*.whl", f"kitabridge-{version}.tar.gz"):
            files = list((ROOT / "dist").glob(pattern))
            if not files:
                raise SystemExit("Missing " + pattern)
            for path in files:
                distribution(path)


if __name__ == "__main__":
    main()
