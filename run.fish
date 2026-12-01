#!/usr/bin/env fish

set -l script_dir (dirname (realpath (status filename)))
set -l venv_dir   "$script_dir/venv"
set -l marker     "$venv_dir/.deps_installed"

cd $script_dir

# ── Create virtual environment if it doesn't exist ────────────────────────────
if not test -d $venv_dir
    echo "[ setup ] Creating virtual environment…"
    python -m venv $venv_dir
    or begin
        echo "[ error ] Failed to create virtual environment."
        exit 1
    end
end

# ── Use the venv's interpreter directly ───────────────────────────────────────
# Not `source activate.fish`: a venv hard-codes the path it was created at, so
# after the project folder moves, activation puts a dead bin/ on PATH and `pip`
# silently falls through to the system one (PEP 668 "externally-managed" error).
set -l py "$venv_dir/bin/python"

# ── Install / sync dependencies when requirements.txt is newer than marker ───
if not test -f $marker; or test requirements.txt -nt $marker
    echo "[ setup ] Installing / updating dependencies…"
    $py -m pip install --quiet -r requirements.txt
    and begin
        echo "[ setup ] Downloading Camoufox browser…"
        $py -m camoufox fetch
    end
    and touch $marker
    or begin
        echo "[ error ] Dependency installation failed."
        exit 1
    end
end

# ── Launch application ────────────────────────────────────────────────────────
echo "[ run ]   Starting FA & Inkbunny Downloader…"
$py gui.py
