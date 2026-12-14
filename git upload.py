import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

# ---- Config (relative to this script's location, not the working directory) ----
SCRIPT_DIR = Path(__file__).resolve().parent
SAVES_DIR = SCRIPT_DIR / "data/users"
REPO_DIR = SCRIPT_DIR / "repo"
BRANCH = "main"
REMOTE = "origin"
COMMIT_MESSAGE = f"auto {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"

# Top-level names in REPO_DIR that are never deleted (and never overwritten)
PROTECTED = {".git", ".gitignore"}


def git(*args, check=True):
    print(f"$ git {' '.join(args)}")
    return subprocess.run(["git", *args], cwd=REPO_DIR, check=check,
                          capture_output=False, text=True)


def git_out(*args):
    return subprocess.run(["git", *args], cwd=REPO_DIR, check=True,
                          capture_output=True, text=True).stdout


def remove(path: Path):
    if path.is_symlink() or path.is_file():
        path.unlink()
    else:
        shutil.rmtree(path)


def sync_files():
    # 1. Delete everything in the repo except git-related files
    for item in REPO_DIR.iterdir():
        if item.name in PROTECTED:
            continue
        remove(item)

    # 2. Copy everything from saves (saves is only read, never modified)
    for item in SAVES_DIR.iterdir():
        if item.name in PROTECTED:
            continue
        dest = REPO_DIR / item.name
        if item.is_dir():
            shutil.copytree(item, dest)
        else:
            shutil.copy2(item, dest)


def commit_and_push():
    # Make sure we're on the target branch (works even on a fresh, empty repo)
    git("symbolic-ref", "HEAD", f"refs/heads/{BRANCH}")

    # Base our commit on the remote branch (if it exists) without touching the
    # working tree. That way the push is always a fast-forward, so no force
    # push is needed, while the files still end up exactly equal to SAVES_DIR.
    # ls-remote exit codes: 0 = branch exists, 2 = branch missing (e.g. brand
    # new empty remote), anything else = real error (auth, network, bad URL).
    probe = subprocess.run(["git", "ls-remote", "--exit-code", "--heads",
                            REMOTE, BRANCH], cwd=REPO_DIR,
                           capture_output=True, text=True)
    if probe.returncode == 0:
        git("fetch", REMOTE, BRANCH)
        git("reset", "--quiet", f"{REMOTE}/{BRANCH}")
    elif probe.returncode != 2:
        sys.exit("Cannot reach the remote (authentication or network problem):\n"
                 f"{probe.stderr.strip()}\n"
                 "Fix git credentials/access for this repo and run again.")

    # -A stages additions, modifications and deletions; --force makes sure files
    # matched by .gitignore or a global ignore are still included, so the repo
    # matches SAVES_DIR exactly.
    git("add", "-A", "--force")

    has_commits = subprocess.run(["git", "rev-parse", "--verify", "-q", "HEAD"],
                                 cwd=REPO_DIR, capture_output=True).returncode == 0

    if not git_out("status", "--porcelain").strip():
        if not has_commits:
            sys.exit("Nothing to commit and the repo has no commits yet; "
                     f"is {SAVES_DIR} empty?")
        print("Nothing to commit, repo already matches saves.")
        # Still push in case an earlier run committed but failed to push.
        git("push", REMOTE, f"HEAD:{BRANCH}")
        return

    git("commit", "-m", COMMIT_MESSAGE)
    git("push", REMOTE, f"HEAD:{BRANCH}")

def main():
    if not SAVES_DIR.is_dir():
        sys.exit(f"Saves dir not found: {SAVES_DIR}")
    if not (REPO_DIR / ".git").exists():
        sys.exit(f"Repo dir is not a git repository: {REPO_DIR}")

    # Safety: never wipe the repo because saves is empty or the path is wrong.
    if not any(p.name not in PROTECTED for p in SAVES_DIR.iterdir()):
        sys.exit(f"Saves dir is empty, refusing to wipe the repo: {SAVES_DIR}")

    print(f"Saves: {SAVES_DIR}\nRepo:  {REPO_DIR}")
    sync_files()
    commit_and_push()
    print("Done.")


if __name__ == "__main__":
    main()