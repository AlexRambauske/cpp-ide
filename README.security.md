# Secure C++ IDE deployment

## Required production setup

1. Install Python dependencies:
   `python -m pip install -r requirements.txt`
2. Install Docker and start Docker Desktop or the Docker daemon.
3. Pre-pull the isolated compiler image:
   `docker pull gcc:14`
4. Set a persistent secret with at least 32 random characters:
   `CPP_IDE_SESSION_SECRET`
5. Set `APP_ENV=production` and run behind an HTTPS reverse proxy.
6. Do not expose the Flask development server directly to the internet. Use a WSGI
   server (for example, Gunicorn or Waitress) and restrict network access.

Example Windows deployment variables:

```powershell
$env:APP_ENV="production"
$env:CPP_IDE_SESSION_SECRET="<long-random-secret>"
$env:CPP_IDE_HOST="127.0.0.1"
$env:CPP_IDE_PORT="6502"
```

The application stores password hashes and SQLite state in `data/`. Back up this
directory and restrict operating-system permissions to the service account.

## Execution isolation

Code is never compiled or run on the host. Execution requires Docker and uses:

- Linux container isolation
- no network access
- read-only container root filesystem
- memory, CPU, process, and temporary-output limits
- dropped Linux capabilities and no-new-privileges
- a non-root container user
- five-second execution timeout

If Docker or the configured image is unavailable, `/run` fails with HTTP 503.
This is intentional: the IDE will never silently use an unsafe host fallback.

Set `CPP_RUNNER_IMAGE` if a different pinned GCC image is required. Keep it a
trusted Linux image and pre-pull it before deployment.
