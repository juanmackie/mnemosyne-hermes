# Agent Setup Runbook

Step-by-step installation and verification guide for an agent setting up
`mnemosyne-hermes` on a Hermes host.

## 1. Clone or update

```bash
git clone https://github.com/juanmackie/mnemosyne-hermes.git ~/mnemosyne-hermes
# or if already cloned:
cd ~/mnemosyne-hermes && git pull --ff-only
```

## 2. Dry-run and install

```bash
cd ~/mnemosyne-hermes
./install.sh --dry-run
./install.sh --yes
```

On native Windows:

```powershell
.\install.ps1 -DryRun
.\install.ps1 -Yes
```

## 3. Verify

```bash
hermes mnemosyne doctor --no-fix   # must exit 0
hermes memory status               # mnemosyne active
scripts/maintenance/install-crons.sh --list
```

## 4. Migrate an existing BEAM 3.15.1 database (optional)

```bash
hermes mnemosyne migrate-from-beam --source /path/to/legacy.db --dry-run
hermes mnemosyne migrate-from-beam --source /path/to/legacy.db
```

## 5. Keep updated

```bash
scripts/update.sh --check   # exit 10 when updates exist; read-only
scripts/update.sh --apply   # fast-forward, reinstall, verify doctor; rolls back on failure
```

Restart the Hermes gateway after an install or update.
