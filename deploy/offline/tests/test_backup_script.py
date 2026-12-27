from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
BACKUP_SCRIPT = ROOT / "deploy/backup/backup.sh"


class TestBackupScript:
    def test_backup_runs_pgbackrest_as_postgres_user_matching_wal_archiving(self) -> None:
        result = subprocess.run(
            ["bash", str(BACKUP_SCRIPT), "--dry-run", "--type", "full"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        output = result.stdout
        assert "pgbackrest --stanza=sextans stanza-create" in output
        assert "exec -T -u postgres postgres pgbackrest --stanza=sextans --type=full" in output
        assert output.index("stanza-create") < output.index("--type=full")
        assert "--postgres-backup-label dry-run-backup-label" in output
        assert "exec -T postgres pgbackrest" not in output
