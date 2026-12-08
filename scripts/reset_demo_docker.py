"""Replace the selected local WeldERP database with demo data, preserving the previous data."""

import argparse
from datetime import datetime
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1]
TARGETS = {
    8000: ("docker-compose.yml", "welderp_user", "welderp_db", "uploads"),
    8016: ("docker-compose.preview.yml", "warehouse_test", "warehouse_preview",
           ".test-artifacts/warehouse-preview-uploads"),
}


def reset_demo(port, *, presentation=False):
    compose_file, user, database, upload_path = TARGETS[port]
    compose = ["docker", "compose", "-f", compose_file]
    database_exec = [*compose, "exec", "-T", "db"]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    old_schema = f"welderp_before_demo_{stamp}"
    failed_schema = f"welderp_failed_demo_{stamp}"
    backup_dir = ROOT / "backups"
    backup_path = backup_dir / f"demo_reset_{port}_{stamp}.sql"
    uploads = ROOT / upload_path
    old_uploads = backup_dir / f"demo_uploads_{port}_{stamp}"
    failed_uploads = backup_dir / f"failed_demo_uploads_{port}_{stamp}"

    def run(command, **kwargs):
        return subprocess.run(command, cwd=ROOT, check=True, **kwargs)

    def execute_sql(statement):
        run([*database_exec, "psql", "-U", user, "-d", database,
             "-v", "ON_ERROR_STOP=1", "--single-transaction", "-c", statement])

    run([*compose, "up", "-d", "--wait", "db"])
    run([*compose, "stop", "backend"])
    replaced_schema = False
    moved_uploads = False
    try:
        backup_dir.mkdir(mode=0o700, exist_ok=True)
        backup_path.touch(mode=0o600, exist_ok=False)
        with backup_path.open("wb") as output:
            run([*database_exec, "pg_dump", "-U", user, "-d", database,
                 "--schema=public", "--no-owner", "--no-acl"], stdout=output)
        with backup_path.open("rb") as dump:
            dump.seek(max(0, backup_path.stat().st_size - 4096))
            if b"PostgreSQL database dump complete" not in dump.read():
                raise RuntimeError("Kopia bazy jest niekompletna. Reset został zatrzymany.")
        print(f"Kopia bazy: {backup_path}", flush=True)

        execute_sql(f'ALTER SCHEMA public RENAME TO "{old_schema}"; CREATE SCHEMA public;')
        replaced_schema = True
        if uploads.exists():
            uploads.rename(old_uploads)
            moved_uploads = True
        run([*compose, "run", "--rm", "--no-deps", "-T", "backend", "python", "-m",
             "backend.seed_demo", "--with-warehouse", "--without-legacy-account",
             "--backup-file", f"/app/backups/{backup_path.name}",
             *(["--presentation"] if presentation else [])])
        run([*compose, "up", "-d", "--wait", "backend"])
    except Exception:
        if replaced_schema:
            run([*compose, "stop", "backend"])
            execute_sql(f'ALTER SCHEMA public RENAME TO "{failed_schema}"; '
                        f'ALTER SCHEMA "{old_schema}" RENAME TO public;')
        if moved_uploads:
            if uploads.exists():
                uploads.rename(failed_uploads)
            old_uploads.rename(uploads)
        run([*compose, "up", "-d", "backend"])
        raise

    print(f"WeldERP z nowymi danymi demo: http://127.0.0.1:{port}/")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, choices=TARGETS, required=True, help="Port instancji do zresetowania")
    parser.add_argument("--presentation", action="store_true", help="Wczytaj krótszy zestaw do prezentacji")
    args = parser.parse_args()
    try:
        reset_demo(args.port, presentation=args.presentation)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Reset przerwany: {error}\n")


if __name__ == "__main__":
    main()
