import os
import io
import base64
import zipfile
import requests

# ----------------------------------------------------------------------
# Configuration (all global, no user input / no CLI parameters)
# ----------------------------------------------------------------------
GIST_ID = "10caccb12fdfbaae95a3488c9778136b"          # <-- put the gist id here
TOKEN = ""            # optional personal access token; "" = unauthenticated

# Destination is relative to the SCRIPT location, not the current working dir.
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEST_FOLDER = os.path.join(
    SCRIPT_DIR, "data", "users", "e0919191-ce87-4fc2-bddc-bfcfb2a5dc81", "saves"
)

FILENAME_SEPARATOR = "___"   # how folders were encoded in the gist filenames
B64_SUFFIX = ".b64"          # suffix used for binary files
API_BASE = "https://api.github.com"
TIMEOUT = 120                # seconds


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def build_headers():
    headers = {"Accept": "application/vnd.github+json"}
    if TOKEN:
        headers["Authorization"] = f"token {TOKEN}"
    return headers


def fetch_gist_meta():
    """Return (owner_username, latest_sha) of the gist."""
    resp = requests.get(
        f"{API_BASE}/gists/{GIST_ID}",
        headers=build_headers(),
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()
    
    owner = data.get("owner", {}).get("login")
    history = data.get("history") or []
    sha = history[0].get("version") if history else None
    
    return owner, sha


def download_zip_bytes(owner, sha):
    """
    Download the full gist zip archive using web URLs without REST API headers.
    """
    candidates = []
    if owner and sha:
        candidates.append(f"https://gist.github.com/{owner}/{GIST_ID}/archive/{sha}.zip")
    if owner:
        candidates.append(f"https://gist.github.com/{owner}/{GIST_ID}/archive/head.zip")

    # Use standard web headers instead of API JSON accept headers
    web_headers = {"User-Agent": "Python-requests"}
    if TOKEN:
        web_headers["Authorization"] = f"token {TOKEN}"

    last_err = None
    for url in candidates:
        try:
            resp = requests.get(
                url,
                headers=web_headers,
                timeout=TIMEOUT,
                allow_redirects=True,
            )
            # Check for standard Zip file magic number (PK\x03\x04)
            if resp.status_code == 200 and resp.content[:4] == b"PK\x03\x04":
                return resp.content
            last_err = f"HTTP {resp.status_code} from {url}"
        except requests.RequestException as e:
            last_err = f"{e} from {url}"

    raise RuntimeError(f"Failed to download gist zip (last error: {last_err})")


def local_path_for(gist_filename):
    """Convert 'dir___sub___file.txt' -> DEST_FOLDER/dir/sub/file.txt"""
    parts = [
        p for p in gist_filename.split(FILENAME_SEPARATOR)
        if p and p not in (".", "..")
    ]
    if not parts:
        raise ValueError("empty filename after decoding")

    dest = os.path.join(DEST_FOLDER, *parts)

    # Safety: never allow escaping the destination folder.
    root = os.path.abspath(DEST_FOLDER)
    if os.path.commonpath([root, os.path.abspath(dest)]) != root:
        raise ValueError("unsafe path")

    return dest


def write_bytes(dest, data):
    parent = os.path.dirname(dest)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(dest, "wb") as f:
        f.write(data)

# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------
def main():
    if not GIST_ID:
        print("ERROR: GIST_ID is not set at the top of the script.")
        return

    print(f"Gist        : {GIST_ID}")
    print(f"Destination : {DEST_FOLDER}")

    print("Fetching latest revision info...")
    try:
        owner, sha = fetch_gist_meta()
    except requests.HTTPError as e:
        print(f"Failed to fetch gist metadata: {e}")
        return
    print(f"Owner       : {owner or '(unknown)'}")
    print(f"Latest sha  : {sha or '(unknown)'}")

    print("Downloading zip archive (full, untruncated)...")
    try:
        zip_bytes = download_zip_bytes(owner, sha)
    except Exception as e:
        print(f"Failed to download zip: {e}")
        return
    print(f"Downloaded {len(zip_bytes)} bytes.")

    os.makedirs(DEST_FOLDER, exist_ok=True)

    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as e:
        print(f"Invalid zip archive: {e}")
        return

    count = 0
    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue

            # The gist zip wraps everything in a single top-level dir
            # (e.g. "abc123/..."), so basename gives the flat gist filename.
            name = os.path.basename(info.filename)
            if not name:
                continue

            try:
                with zf.open(info) as src:
                    raw = src.read()

                if name.endswith(B64_SUFFIX):
                    # Binary file that was uploaded base64-encoded.
                    dest = local_path_for(name)[:-len(B64_SUFFIX)]
                    data = base64.b64decode(raw)
                else:
                    dest = local_path_for(name)
                    data = raw

                write_bytes(dest, data)
                count += 1
                print(f"  OK   {name}")
            except Exception as e:
                print(f"  FAIL {name}: {e}")

    print(f"Done. Extracted {count} files into {DEST_FOLDER}")


if __name__ == "__main__":
    main()